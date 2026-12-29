#!/usr/bin/env python3
"""作業台帳CLI（schema 2）: 二重実行防止・証拠必須・リース/世代・照合。

終了コード: 0=成功/冪等 1=入力・遷移・証拠の拒否 2=未初期化・破損 3=競合 4=ロック待ち時間切れ
"""
import argparse, hashlib, json, os, shutil, socket, sys, uuid
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clcore as c  # noqa: E402
from clcore import ChronosError  # noqa: E402

MAX_AUTO_RETRY = 3


def holder(): return f"{os.getpid()}@{socket.gethostname()}"

def find(tx_or_data, tid):
    data = getattr(tx_or_data, "data", tx_or_data)
    for t in data["tasks"]:
        if t["id"] == tid:
            return t
    raise ChronosError(1, f"見つかりません: {tid}")

def deny(t, cmd, code=1):
    raise ChronosError(code, f"遷移拒否: status={t['status']} に対して {cmd} はできません")

def check_token(t, token, gen=None):
    lease = t.get("lease")
    if t["status"] != "running" or not lease or not token or lease["token"] != token \
            or (gen is not None and gen != t["generation"]):
        raise ChronosError(3, "遅延書き込みを拒否: token/generation が現行と一致しません（台帳は変更していません）")

def collect_evidence(args, tx, t, required=True):
    """検証済み証拠レコードのリスト（ファイル化もここで行う）。"""
    files = list(args.evidence_file or [])
    texts = list(args.evidence_text or []) + list(getattr(args, "evidence", None) or [])
    if required and not files and not texts:
        raise ChronosError(1, "証拠なしに完了できません（--evidence-file / --evidence-text）")
    recs, warns = [], []
    for f in files:
        r, w = c.check_evidence_file(f); recs.append(r); warns += w
    clean = [c.check_evidence_text(x) for x in texts]  # 先に全部検証してから保存
    n = len(t["evidence"]) + len(recs)
    for x in clean:
        n += 1; recs.append(c.store_text_evidence(t["id"], n, x))
    for w in warns:
        print(w, file=sys.stderr)
    return recs

def move(tx, t, to, why="", by=None):
    c.hist(tx, t, t["status"], to, by or holder(), why)
    t["status"] = to
    if to != "running":
        t["lease"] = None


# ---------- コマンド ----------
def cmd_init(a):
    res, _ = c.init_ledger()
    d = c.load_state()[1]
    return {"message": "台帳を作成しました" if res == "created" else "既存の台帳を保持しました（何も変更していません）",
            "revision": d.get("revision") if isinstance(d, dict) else None}

def cmd_add(a):
    with c.ledger_tx(a.expect_rev) as tx:
        key = c.make_key(a.title, a.domain)
        if not c.norm(a.title):
            raise ChronosError(1, "タイトルが空です")
        for t in tx.data["tasks"]:
            if t["key"] == key and t["status"] in c.ACTIVE:
                tx.skip()
                return {"message": f"重複防止: 既に存在します id={t['id']} status={t['status']}", "task": t}
        if not a.again:
            for t in tx.data["tasks"]:
                if t["key"] == key and t["status"] in ("done", "cancelled"):
                    tx.skip()
                    raise ChronosError(1, f"同じ作業が {t['status']} 済みです id={t['id']}（やり直しは --again）")
        t = {"id": c.new_id(), "key": key, "title": a.title.strip(), "domain": a.domain, "role": a.role,
             "owner": a.owner, "status": "ready", "generation": 0, "lease": None, "attempts": 0,
             "evidence": [], "note": "", "history": []}
        while any(x["id"] == t["id"] for x in tx.data["tasks"]):
            t["id"] = c.new_id()
        c.hist(tx, t, None, "ready", holder(), "add")
        tx.data["tasks"].append(t)
        return {"message": f"追加 id={t['id']} {t['title']}", "task": t}

def write_handoff(t, role, assignee):
    c.ensure_private(); c.handoff_dir().mkdir(mode=0o700, exist_ok=True)
    p = c.handoff_dir() / f"{t['id']}.md"
    c.atomic_write_text(p, f"""# 引き渡しメモ {t['id']}

- 作業: {t['title']}
- 工程: {role}
- 引き渡し先: {assignee}
- 状態: waiting（結果待ち）

## 依頼
上の作業を担当してください。このメモは本人が手で渡します（自動送信はしていません）。

## 返却方法
結果物をファイルにして、次のコマンドで台帳へ受け取ります。
python3 scripts/ledger.py done {t['id']} --evidence-file <結果ファイル>
""")
    return p

def cmd_start(a):
    role = a.role
    res = None
    if role:
        import roles
        res = roles.resolve(role)
        if res["blocked"]:
            raise ChronosError(1, f"工程 {role} は blocked です: {res['reason']}")
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        if t["status"] == "running":
            raise ChronosError(3, "実行中です（別の実行が持っています）。待つか別の作業へ")
        if t["status"] != "ready":
            if t["status"] == "unknown":
                raise ChronosError(1, "照合待ち(unknown)です。再実行せず、結果物を探して reconcile してください")
            deny(t, "start")
        t["generation"] += 1
        if role:
            t["role"] = role; t["owner"] = res["assignee"]
        if res and res["assignee"].startswith("external:"):
            p = write_handoff(t, role, res["assignee"])
            move(tx, t, "waiting", f"handoff:{res['assignee']}")
            t["note"] = f"外部担当 {res['assignee']} へ引き渡し待ち。メモ: {p}"
            return {"message": f"waiting id={t['id']} 引き渡しメモ: {p}（外部送信はしていません）", "task": t}
        token = str(uuid.uuid4())
        t["lease"] = {"token": token, "holder": holder(), "expires": c.iso(c.now() + timedelta(minutes=a.lease_min))}
        move(tx, t, "running", "start")
        extra = ""
        if res:
            extra = f" owner={res['assignee']}" + (" 自己レビュー" if res["self_review"] else "") + (" 代替" if res.get("substitute") else "")
        return {"message": f"running id={t['id']} {t['title']}{extra}\ntoken={token} generation={t['generation']}", "task": t}

def cmd_renew(a):
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        check_token(t, a.token)
        t["lease"]["expires"] = c.iso(c.now() + timedelta(minutes=a.lease_min))
        return {"message": f"リースを延長 id={t['id']} expires={t['lease']['expires']}", "task": t}

def cmd_wait(a):
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        if t["status"] != "running":
            deny(t, "wait")
        check_token(t, a.token, a.generation)
        move(tx, t, "waiting", a.why or "wait"); t["note"] = a.why or t["note"]
        return {"message": f"waiting id={t['id']}", "task": t}

def cmd_done(a):
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        if t["status"] == "running":
            check_token(t, a.token, a.generation)
        elif t["status"] == "waiting":
            pass
        else:
            deny(t, "done")
        t["evidence"].extend(collect_evidence(a, tx, t))
        move(tx, t, "done", a.why or "done")
        return {"message": f"done id={t['id']} {t['title']}（証拠{len(t['evidence'])}件）", "task": t}

def cmd_fail(a):
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        if t["status"] == "running":
            check_token(t, a.token, a.generation)
        elif t["status"] != "waiting":
            deny(t, "fail")
        t["attempts"] += 1
        move(tx, t, "failed", a.why or "fail"); t["note"] = a.why or ""
        return {"message": f"failed id={t['id']} attempts={t['attempts']}", "task": t}

def cmd_reconcile(a):
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        if t["status"] != "unknown":
            deny(t, "reconcile")
        if a.outcome == "done":
            t["evidence"].extend(collect_evidence(a, tx, t))
            move(tx, t, "done", "reconcile:done " + (a.why or ""))
        elif a.outcome == "not_done":
            t["generation"] += 1
            move(tx, t, "ready", "reconcile:not_done " + (a.why or ""))
            t["note"] = a.why or ""
        else:
            c.hist(tx, t, "unknown", "unknown", holder(), "reconcile:unknown " + (a.why or ""))
            t["note"] = a.why or t["note"]
        return {"message": f"reconcile {a.outcome} id={t['id']} status={t['status']}", "task": t}

def cmd_cancel(a):
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        if t["status"] not in ("ready", "waiting", "unknown", "failed"):
            deny(t, "cancel" if t["status"] != "running" else "cancel（先に fail）")
        if t["status"] == "unknown" and not (a.why or "").strip():
            raise ChronosError(1, "unknown の cancel には --why が必要です")
        t["generation"] += 1
        move(tx, t, "cancelled", a.why or "cancel")
        return {"message": f"cancelled id={t['id']}", "task": t}

def cmd_retry(a):
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        if t["status"] not in ("waiting", "failed"):
            deny(t, "retry")
        why = "retry"
        if t["status"] == "failed" and t["attempts"] >= MAX_AUTO_RETRY:
            if not (a.new_approach or "").strip():
                raise ChronosError(1, f"失敗が{t['attempts']}回です。同じ方法の再試行は不可: --new-approach に新しい方法を書いてください")
            why = "retry new_approach: " + a.new_approach.strip()
        t["generation"] += 1
        move(tx, t, "ready", why)
        return {"message": f"ready id={t['id']}", "task": t}

def fmt(t):
    s = t["status"]
    if s == "running":
        s += "(期限切れ)" if c.parse_ts(t["lease"]["expires"]) <= c.now() else ""
    return f"{t['id']} [{s}] owner={t['owner']} {t['title']}"

def cmd_list(a):
    with c.ledger_read() as d:
        ts = [t for t in d["tasks"] if not a.status or t["status"] == a.status]
        msg = "(タスクなし)" if not ts else "\n".join(fmt(t) for t in ts)
        return {"message": msg, "revision": d["revision"], "tasks": ts}

def cmd_show(a):
    with c.ledger_read() as d:
        t = find(d, a.id)
        return {"message": json.dumps(t, ensure_ascii=False, indent=2), "task": t, "revision": d["revision"]}

def cmd_verify(a):
    bad, lines = 0, []
    with c.ledger_read() as d:
        ts = [find(d, a.id)] if a.id else d["tasks"]
        for t in ts:
            for label, detail in c.verify_task_evidence(t):
                lines.append(f"{t['id']} {label} {detail}")
                bad += label in ("MISSING", "CHANGED")
        rev = d["revision"]
    return {"message": "\n".join(lines) or "(検証対象の証拠なし)", "code": 1 if bad else 0, "revision": rev}

def cmd_migrate(a):
    res, bk = c.migrate_v1()
    return {"message": "何もしません（移行済み）" if res == "noop" else f"v1から移行しました。退避: {bk}"}

def cmd_restore(a):
    if not a.from_backup:
        raise ChronosError(1, "--from-backup を指定してください")
    saved, obj = c.restore_from_backup()
    return {"message": f"復元しました（rev={obj['revision']}）。壊れた本体の退避: {saved or 'なし'}"}

def canon(obj): return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

def cmd_export(a):
    with c.ledger_read() as d:
        meta = [{"task": t["id"], **{k: e.get(k) for k in ("path", "sha256", "size")}}
                for t in d["tasks"] for e in t["evidence"] if e["kind"] == "file"]
        doc = {"format": "chronos-export-1", "exported": c.iso(c.now()), "ledger": d, "evidence_meta": meta}
    doc["sha256"] = hashlib.sha256(canon(doc).encode("utf-8")).hexdigest()
    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    if a.out:
        c.atomic_write_text(a.out, text)
        return {"message": f"export しました: {a.out}（sha256={doc['sha256'][:12]}…）。本人へ提示してください"}
    a.json = False
    return {"message": text.rstrip("\n")}

def cmd_import(a):
    try:
        doc = json.loads(Path(a.file).read_text(encoding="utf-8"))
        want = doc.pop("sha256")
        assert doc["format"] == "chronos-export-1"
    except (OSError, ValueError, KeyError, AssertionError, AttributeError):
        raise ChronosError(1, "export ファイルとして読めません")
    if hashlib.sha256(canon(doc).encode("utf-8")).hexdigest() != want:
        raise ChronosError(1, "sha256 が一致しません（改ざんまたは破損）。取り込みません")
    new = doc["ledger"]
    try:
        c.validate(new)
    except (ValueError, KeyError, TypeError) as e:
        raise ChronosError(1, f"台帳スキーマ不正: {e}")
    with c.lock(True):
        st, cur = c.load_state()
        replaced = None
        if st == "ok" and not cur["tasks"]:
            pass
        elif st == "missing":
            pass
        else:
            if st == "v1":
                raise c.state_error(st, cur)
            if not a.replace:
                raise ChronosError(1 if st == "ok" else 2,
                                   "現行台帳が空でない/異常のため --replace が必要です（本人承認が必要な操作）")
            if c.ledger_path().exists():
                replaced = c.unique_path(c.private_dir() / f"ledger.replaced-{c.utc_stamp()}.json")
                shutil.copyfile(c.ledger_path(), replaced)
        new["revision"] += 1
        new["updated"] = c.iso(c.now())
        for t in new["tasks"]:
            if t["status"] == "running":
                t["generation"] += 1
                t["history"].append({"at": c.iso(c.now()), "rev": new["revision"], "from": "running", "to": "unknown",
                                     "by": "import", "why": "import_running"})
                t["status"], t["lease"] = "unknown", None
                t["note"] = "import時に running だった作業。結果物を探して reconcile してください"
        c.write_ledger(new)
    return {"message": f"import しました（{len(new['tasks'])}件, rev={new['revision']}）。証拠の実体は戻りません: verify で MISSING を確認してください"
            + (f" 退避: {replaced}" if replaced else "")}


# ---------- 引数 ----------
def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="機械向けJSONで出力")
    common.add_argument("--expect-rev", type=int, default=None, help="revisionが違えば終了コード3")
    ev = argparse.ArgumentParser(add_help=False)
    ev.add_argument("--evidence-file", action="append", help="実在する1バイト以上の通常ファイル（複数可）")
    ev.add_argument("--evidence-text", action="append", help="空白以外10文字以上の証拠テキスト（複数可）")
    ev.add_argument("--evidence", action="append", help="--evidence-text の別名（v1互換）")
    p = argparse.ArgumentParser(description="Chronos-Loop 作業台帳（schema 2）")
    sub = p.add_subparsers(dest="cmd", required=True)
    def mk(name, fn, help_, *parents):
        sp = sub.add_parser(name, parents=[common, *parents], help=help_, description=help_)
        sp.set_defaults(fn=fn); return sp
    mk("init", cmd_init, "台帳を初期化（既にあれば保持）")
    s = mk("add", cmd_add, "作業を追加（同じ作業は新規作成しない）")
    s.add_argument("title"); s.add_argument("--owner", default="chatgpt"); s.add_argument("--domain")
    s.add_argument("--role", choices=c.ROLES); s.add_argument("--again", action="store_true", help="done/cancelled済みの同名作業を再追加")
    s = mk("start", cmd_start, "作業を開始（tokenを発行）")
    s.add_argument("id"); s.add_argument("--role", choices=c.ROLES); s.add_argument("--lease-min", type=int, default=30)
    s = mk("renew", cmd_renew, "リースを延長"); s.add_argument("id"); s.add_argument("--token", required=True); s.add_argument("--lease-min", type=int, default=30)
    for name, fn, h in (("wait", cmd_wait, "結果待ち/引き渡し中にする"), ("fail", cmd_fail, "失敗として記録")):
        s = mk(name, fn, h); s.add_argument("id"); s.add_argument("--token"); s.add_argument("--generation", type=int); s.add_argument("--why")
    s = mk("done", cmd_done, "証拠付きで完了", ev)
    s.add_argument("id"); s.add_argument("--token"); s.add_argument("--generation", type=int); s.add_argument("--why")
    s = mk("reconcile", cmd_reconcile, "unknown を三値で照合", ev)
    s.add_argument("id"); s.add_argument("--outcome", required=True, choices=["done", "not_done", "unknown"]); s.add_argument("--why")
    s = mk("cancel", cmd_cancel, "取り消し"); s.add_argument("id"); s.add_argument("--why")
    s = mk("retry", cmd_retry, "failed/waiting を ready に戻す"); s.add_argument("id"); s.add_argument("--new-approach")
    s = mk("list", cmd_list, "一覧"); s.add_argument("--status", choices=c.STATUSES)
    s = mk("show", cmd_show, "1件の詳細"); s.add_argument("id")
    s = mk("verify", cmd_verify, "証拠の実在とsha256を再照合"); s.add_argument("id", nargs="?")
    mk("migrate", cmd_migrate, "v1台帳をschema 2へ移行")
    s = mk("restore", cmd_restore, "破損時に .bak から復元"); s.add_argument("--from-backup", action="store_true")
    s = mk("export", cmd_export, "台帳をsha256付きJSONで書き出す"); s.add_argument("--out")
    s = mk("import", cmd_import, "exportファイルを取り込む"); s.add_argument("file"); s.add_argument("--replace", action="store_true", help="現行台帳を退避して置換（本人承認が必要）")
    return p

def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        res = a.fn(a)
        code = res.get("code", 0)
        ok, err = code == 0, False
    except ChronosError as e:
        res, code, ok, err = {"message": e.msg}, e.code, False, True
    except ValueError as e:  # validate 失敗（書込み前の内部検査）
        res, code, ok, err = {"message": f"内部検証エラー: {e}"}, 2, False, True
    if a.json:
        out = {"ok": ok, "code": code, "revision": res.get("revision"), "message": res["message"]}
        t = res.get("task")
        if t is not None:
            out["task"] = t
        if "tasks" in res:
            out["tasks"] = res["tasks"]
        if out["revision"] is None and "task" in res:
            st, d = c.load_state(); out["revision"] = d.get("revision") if st == "ok" else None
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(res["message"], file=sys.stderr if err else sys.stdout)
    return code

if __name__ == "__main__":
    sys.exit(main())
