#!/usr/bin/env python3
"""冪等セットアップ（install）と診断（--check / doctor）。

install: 事前検査（読取のみ。破損・衝突があれば設定を含め変更0件で停止）
        → private作成 → 旧パス移行 → 分野設定 → settings補完 → 台帳(init/migrate) → 自己テスト（一時ディレクトリ）
--check: 何も書かない診断。OK/WARN/NG/UNKNOWN と理由1行を出す。NGがあれば終了コード1。
"""
import sys
sys.dont_write_bytecode = True

import argparse, json, os, subprocess, tempfile  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clcore as c  # noqa: E402
import roles  # noqa: E402
import check_public  # noqa: E402
from clcore import ChronosError  # noqa: E402

ROOT = c.ROOT
LEGACY = ROOT / "config" / "domains.local.json"
PLACEHOLDER_GOAL = "ここに自分の目標を書く"


def domains_path(): return c.private_dir() / "domains.local.json"
def read_bytes(p): return Path(p).read_bytes()


# ---------- install ----------
def preflight():
    """読取のみの事前検査。[(level, msg, code)] のブロッカー（NG）を返す。1件でもあれば install は何も書かない。"""
    blockers = []
    # 台帳（破損・.bakだけ残存）
    st, info = c.load_state()
    if st in ("corrupt", "missing_bak"):
        e = c.state_error(st, info)
        blockers.append(("NG", f"台帳: {e.msg}", e.code))
    # settings.json
    sp = roles.settings_path()
    if sp.exists():
        try:
            cur = json.loads(sp.read_text(encoding="utf-8"))
            if not isinstance(cur, dict):
                raise ValueError("not an object")
            roles.load_settings()
        except ChronosError as e:
            blockers.append(("NG", f"settings.json が不正です: {e.msg}", 1))
        except (ValueError, OSError):
            blockers.append(("NG", "settings.json が壊れています（書き換えません）", 1))
    # 旧パスとの衝突
    dp = domains_path()
    if LEGACY.exists() and dp.exists() and read_bytes(LEGACY) != read_bytes(dp):
        blockers.append(("NG", "衝突：config/ と private/ の domains.local.json の内容が違います。どちらを正にするか本人に確認（何も変更していません）", 1))
    # private/ が通常のディレクトリとして使えるか
    d = c.private_dir()
    if d.exists() and not d.is_dir():
        blockers.append(("NG", f"private/ がディレクトリではありません: {d}", 1))
    return blockers


def install(args):
    out, rc = [], 0
    def say(level, msg): out.append((level, msg))

    blockers = preflight()
    if blockers:
        for lv, msg, code in blockers:
            say(lv, msg); rc = max(rc, code)
        say("NG", "事前検査で問題があるため、設定・分野・台帳を含め何も変更せずに停止しました")
        return out, rc

    c.ensure_private()
    say("OK", f"private/ を確認: {c.private_dir()}")

    # 2. 旧パス移行（B7）
    dp = domains_path()
    if LEGACY.exists():
        if not dp.exists():
            c.atomic_write_bytes(dp, read_bytes(LEGACY))
            say("OK", "旧 config/domains.local.json を private/ へコピーしました")
            say("WARN", "旧ファイルが残っています。中身を確認したら削除してください（削除は本人承認）")
        else:
            say("WARN", "旧 config/domains.local.json が残っています（private側と同内容）。削除は本人承認")
    # 3. 分野設定
    if not dp.exists():
        tpl = ROOT / "templates" / "domains.example.json"
        c.atomic_write_bytes(dp, read_bytes(tpl))
        say("OK", "private/domains.local.json をテンプレートから作成しました")
    else:
        say("OK", "private/domains.local.json は既存を保持")
    # 4. settings（排他ロック下で読み→補完→保存）
    try:
        tpl = json.loads((ROOT / "templates" / "settings.example.json").read_text(encoding="utf-8"))
        sp = roles.settings_path()
        with roles.settings_lock():
            if sp.exists():
                cur = json.loads(sp.read_text(encoding="utf-8"))
                roles.validate_raw_settings(cur)  # 補完の前に不完全・矛盾（modeの欠落等）を拒否する
                new = roles.deep_fill(cur, roles.deep_fill(tpl, roles.DEFAULTS))
                roles.validate_settings(new)
                if new != cur:
                    roles.save_settings(new); say("OK", "settings.json に足りないキーを補いました（既存値は不変）")
                else:
                    say("OK", "settings.json は変更なし")
            else:
                new = roles.deep_fill(tpl, roles.DEFAULTS)
                roles.validate_settings(new)
                roles.save_settings(new); say("OK", "settings.json を作成しました")
    except (ValueError, OSError, ChronosError):
        say("NG", "settings.json が壊れています（書き換えません）"); rc = 1
    # 5. 台帳
    try:
        st, info = c.load_state()
        if st == "missing":
            c.init_ledger(); say("OK", "台帳を初期化しました")
        elif st == "v1":
            res, bk = c.migrate_v1(); say("OK", f"v1台帳を移行しました（退避: {bk}）")
        elif st == "ok":
            say("OK", f"台帳は既存を保持 (rev={info['revision']})")
        else:
            raise c.state_error(st, info)
    except ChronosError as e:
        say("NG", f"台帳: {e.msg}"); rc = max(rc, e.code)
    # 6. 自己テスト
    if args.skip_selftest or os.environ.get("CHRONOS_IN_SELFTEST") == "1":
        say("UNKNOWN", "自己テストを省略しました（--skip-selftest または実行中のテスト内）")
    elif not (ROOT / "tests").is_dir():
        say("WARN", "tests/ が無いため自己テストを省略")
    else:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, CHRONOS_PRIVATE_DIR=str(Path(tmp) / "private"), CHRONOS_IN_SELFTEST="1",
                       PYTHONDONTWRITEBYTECODE="1")
            env.pop("CHRONOS_TEST", None); env.pop("CHRONOS_NOW", None)
            cmd = [sys.executable, "-m", "unittest", "discover", "-s", str(ROOT / "tests"), "-q"]
            if args.selftest_pattern:
                cmd += ["-p", args.selftest_pattern]
            r = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=str(ROOT))
        if r.returncode == 0:
            say("OK", "自己テスト合格（一時ディレクトリで実行。本番の private/ には触れていません）")
        else:
            say("NG", "自己テスト不合格:\n" + (r.stderr or r.stdout)[-1500:]); rc = max(rc, 1)
    return out, rc

def doctor():
    out = []
    def add(name, level, why): out.append({"item": name, "level": level, "reason": why})
    add("Python>=3.10", "OK" if sys.version_info >= (3, 10) else "NG", sys.version.split()[0])
    add("fcntl", "OK" if c.fcntl else "NG", "あり" if c.fcntl else "書き換え不可の環境（Windows等）")
    d = c.private_dir()
    probe = d if d.exists() else next((p for p in d.parents if p.exists()), d)
    add("private/ 書き込み", "OK" if os.access(probe, os.W_OK) else "NG",
        str(d) + ("" if d.exists() else "（未作成。installで作成）"))
    st, info = c.load_state()
    ledger = info if st == "ok" else None
    if st == "ok":
        add("台帳", "OK", f"rev={info['revision']} tasks={len(info['tasks'])}")
    elif st == "v1":
        add("台帳", "WARN", "v1台帳: 移行が必要（setup または ledger.py migrate）")
    elif st == "missing":
        add("台帳", "WARN", "未初期化: setup を実行")
    else:
        add("台帳", "NG", c.state_error(st, info).msg)
    add(".bak", "OK" if c.bak_path().exists() else "WARN", "あり" if c.bak_path().exists() else "無し（書き込みが1回あれば作られる）")
    if ledger is not None:
        sst, sdoc = c.settled_load(ledger.get("ledger_id"))
        if sst == "ok":
            add("確定記録", "OK", f"settled.json rev={sdoc['committed_rev']} 作業={len(sdoc['tasks'])}件（確定結果・失敗回数・元証拠の保護。削除しない）")
        elif sst == "missing":
            add("確定記録", "WARN", "settled.json が無い（次の書き込みで作られる。それまで復旧時の確定結果・失敗回数の床がない）")
        else:
            add("確定記録", "NG", f"settled.json を読めない（restore/import は保守的に扱う。本人が退避して再作成）: {sdoc}")
    if ledger is None:
        add("unknown/期限切れ", "UNKNOWN", "台帳を読めない"); add("証拠", "UNKNOWN", "台帳を読めない"); add("旧版移行・復旧", "UNKNOWN", "台帳を読めない")
    else:
        n = c.now()
        unk = sum(t["status"] == "unknown" for t in ledger["tasks"])
        exp = sum(t["status"] == "running" and c.parse_ts(t["lease"]["expires"]) <= n for t in ledger["tasks"])
        add("unknown/期限切れ", "WARN" if unk + exp else "OK", f"unknown={unk} 期限切れrunning={exp}" + ("（reconcile）" if unk + exp else ""))
        results = [(t["id"], lab) for t in ledger["tasks"] for lab, _ in c.verify_task_evidence(t)]
        bad = [f"{i}:{lab}" for i, lab in results if lab in c.BAD_LABELS]
        n_ok = len({i for i, lab in results if lab == "OK"} - {i for i, lab in results if lab != "OK"})
        if bad:
            add("証拠", "WARN", "MISSING/CHANGED: " + ",".join(bad[:10]))
        elif not results:  # 検証対象が0件。『実在・一致』とは言えない（GP-04）
            add("証拠", "UNKNOWN", "検証対象の証拠なし（未検証。証拠の実在・sha256一致は確認していません）")
        elif any(lab == "LEGACY" for _, lab in results):
            add("証拠", "WARN", f"全証拠が実在・sha256一致した作業 {n_ok} 件。ただし旧版の未検証証拠（LEGACY）が残っています")
        else:
            add("証拠", "OK", f"全証拠が実在・sha256一致した作業 {n_ok} 件")
        legacy = sum(bool(t.get("legacy_unverified")) for t in ledger["tasks"])
        rec = ledger.get("recovery") or {}
        add("旧版移行・復旧", "WARN" if (legacy or rec.get("pending")) else "OK",
            f"未検証の旧done={legacy}件" + (f" / 復旧の未確定操作が未照合（unknown={len(rec.get('quarantined', []))}件→reconcile後 recovery-ack）" if rec.get("pending") else "")
            if (legacy or rec.get("pending")) else "なし")
    # 分野設定
    dp = domains_path()
    try:
        goals = [x for x in json.loads(dp.read_text(encoding="utf-8")).get("domains", [])
                 if str(x.get("goal", "")).strip() and x.get("goal") != PLACEHOLDER_GOAL]
        add("分野設定", "OK" if goals else "WARN", f"目標あり {len(goals)}件" if goals else "未設定：分野と目標を聞く")
    except (OSError, ValueError, AttributeError):
        add("分野設定", "WARN" if not dp.exists() else "NG", "private/domains.local.json が無い" if not dp.exists() else "読めない")
    # 旧パス
    if not LEGACY.exists():
        add("旧パス config/", "OK", "なし")
    elif dp.exists() and read_bytes(LEGACY) != read_bytes(dp):
        add("旧パス config/", "NG", "衝突：内容が違う。どちらを正にするか本人に確認")
    else:
        add("旧パス config/", "WARN", "旧ファイルが残っています（削除は本人承認）")
    # 担当・CLI
    try:
        s = roles.load_settings()
        for r in c.ROLES:
            x = roles.resolve(r, s)
            add(f"担当 {r}", "NG" if x["blocked"] else "OK", f"{x['assignee']} ({x['reason']})" + (" 自己レビュー" if x["self_review"] else ""))
        names = list(dict.fromkeys(list(s["detect"]) + list(s["cli"])))
        found = [(n, roles.cli_info(s, n)) for n in names]
        found = [(n, i) for n, i in found if i["tier"] > 0]
        if not found:
            add("外部CLI", "OK", "未検出（chatgpt単独で動く）")
        for n, i in found:
            sim = bool(i.get("simulated"))
            unverified_note = ("（模擬CLIのみ。実外部CLIの起動・送信は保留中で、実機の版確認ネットワーク遮断・実行引数形状は未確認）"
                               if sim else "")
            lvl = "WARN" if (i.get("invalid") or sim) else "OK"
            desc = {1: "（検出のみ・起動しない）", 2: "（模擬CLIの--versionのみ可）" if sim else "（--versionのみ可）",
                    3: (f"（模擬CLIで{','.join(i['roles'])}を試験可。実外部送信は保留）" if sim else f"（{','.join(i['roles'])}で実行可）")}[i["tier"]]
            add(f"外部CLI {n}", lvl, f"段{i['tier']}" + desc
                + (f" 許可無効（段{i['recorded_tier']}の記録）: {i['invalid']}" if i.get("invalid") else "")
                + (f" unavailable: {i['unavailable']}" if i.get("unavailable") else "")
                + unverified_note)
    except ChronosError as e:
        add("担当", "NG", e.msg)
    add("ファイル永続性", "UNKNOWN", "ChatGPT環境では残る保証がない。export を推奨")
    ng, notes = check_public.check(ROOT)
    add("公開除外", "NG" if ng else "OK", (ng[0] + (f" ほか{len(ng) - 1}件" if len(ng) > 1 else "")) if ng else "check_public PASS" + (f"（{' / '.join(notes)}）" if notes else ""))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="Chronos-Loop セットアップ/診断")
    ap.add_argument("--check", action="store_true", help="診断のみ（何も書かない）")
    ap.add_argument("--json", action="store_true", help="機械向け出力")
    ap.add_argument("--skip-selftest", action="store_true", help="自己テストを省略")
    ap.add_argument("--selftest-pattern", help="自己テストの unittest -p パターン（既定: 全件）")
    a = ap.parse_args(argv)
    if a.check:
        items = doctor()
        rc = 1 if any(i["level"] == "NG" for i in items) else 0
        if a.json:
            print(json.dumps({"ok": rc == 0, "items": items}, ensure_ascii=False, indent=2))
        else:
            for i in items:
                print(f"{i['level']:7} {i['item']}: {i['reason']}")
        return rc
    out, rc = install(a)
    if a.json:
        print(json.dumps({"ok": rc == 0, "steps": [{"level": l, "message": m} for l, m in out]}, ensure_ascii=False, indent=2))
    else:
        for l, m in out:
            print(f"{l:7} {m}")
        print("導入処理を完了しました。次に `python3 scripts/setup_chatgpt.py --check` で診断してください。" if rc == 0
              else "NG があります。上の内容を確認してください（破損台帳は書き換えていません）。")
    return rc

if __name__ == "__main__":
    sys.exit(main())
