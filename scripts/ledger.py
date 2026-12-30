#!/usr/bin/env python3
"""作業台帳CLI（schema 2）: 二重実行防止・証拠必須・リース/世代・照合。

終了コード: 0=成功/冪等 1=入力・遷移・証拠の拒否 2=未初期化・破損 3=競合 4=ロック待ち時間切れ
            5=置換済みだが永続化を確認できない／I/O失敗
"""
import sys
sys.dont_write_bytecode = True

import argparse, contextlib, copy, hashlib, json, os, re, shutil, socket, uuid  # noqa: E402
from datetime import timedelta  # noqa: E402
from pathlib import Path  # noqa: E402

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

def sha_text(s): return hashlib.sha256(s.encode("utf-8")).hexdigest()

def check_token(t, token, gen=None):
    lease = t.get("lease")
    if t["status"] != "running" or not lease or not token or lease["token"] != token \
            or (gen is not None and gen != t["generation"]):
        raise ChronosError(3, "遅延書き込みを拒否: token/generation が現行と一致しません（台帳は変更していません）")

def check_waiting(t, a):
    """waiting への結果返却の照合。
    - 提示された識別子は現行と必ず一致が必要（不一致は終了コード3）。
    - 識別子なしの無条件受領は拒否。現行の (--handoff-id と --generation)、--token、
      または明示確認（--manual-confirm --why <5文字以上>）のいずれかが必須。"""
    h = t.get("handoff") or {}
    gen, tok, hid = getattr(a, "generation", None), getattr(a, "token", None), getattr(a, "handoff_id", None)
    manual = bool(getattr(a, "manual_confirm", False))
    why = (getattr(a, "why", None) or "").strip()
    stale = ChronosError(3, "古い実行者の結果を拒否: generation/token/handoff-id が現行の引き渡しと一致しません（台帳は変更していません）")
    if gen is not None and gen != t["generation"]:
        raise stale
    if tok and (not h.get("token_sha256") or sha_text(tok) != h["token_sha256"]):
        raise stale
    if hid and hid != h.get("id"):
        raise stale
    has_handoff_proof = bool(hid and gen is not None and h.get("id") and hid == h["id"] and gen == t["generation"])
    has_token_proof = bool(tok and h.get("token_sha256") and sha_text(tok) == h["token_sha256"])
    has_manual_proof = manual and len("".join(why.split())) >= 5
    if not (has_handoff_proof or has_token_proof or has_manual_proof):
        raise ChronosError(3, "waiting への返却には現行の --handoff-id と --generation、または --token、"
                              "または本人の明示確認（--manual-confirm --why <5文字以上>）が必要です（台帳は変更していません）")

def task_exec_ids(t):
    """この作業の全実行ID。台帳履歴の exec_begin に加え、永続記録（private/exec/begin-*.json）にだけ残る実行も含める（P0-02）。"""
    ids = [h["exec_id"] for h in t.get("history", []) if h.get("kind") == "exec_begin" and h.get("exec_id")]
    for eid in c.journal_begin_ids_for_task(t["id"]):
        if eid not in ids:
            ids.append(eid)
    return ids

def check_no_live_exec(t, strict=False, confirmed=False):
    """生存中、または生存を否定できない外部CLI実行があれば競合（終了コード3）で拒否する。
    終了済みの実行でも、実行ロックを子孫が保持していれば生存とみなす。strict=True（照合・取消し）または
    永続的な開始記録（begin-*.json）がある未終了実行でロックが欠落している場合も『生存を確認できない』として拒否する
    （confirmed=True は missing のみ本人確認済みとして許可し、alive/unreadable は決して許可しない）。"""
    journal_begins = c.journal_begin_ids_for_task(t["id"])
    _, ends_j, _ = c.journal_records()
    confirms = c.journal_confirm_ids()
    for eid in task_exec_ids(t):
        lv = c.exec_liveness(eid)
        if lv == "alive":
            raise ChronosError(3, "外部CLIが実行中です（子孫プロセスを含む）。完了またはタイムアウトを待ってください（台帳は変更していません）")
        if lv == "unreadable":
            raise ChronosError(3, "外部CLIの実行ロックを読めず、生存を確認できません。未確定として扱い、状態を変更しません"
                                  "（実行ロックの権限・リンクを確認してください）")
        # timeout・終了確認不能の exec_end は終了の根拠にならない（ロック欠落後に『結果不明』と『終了確定』を取り違えない。G-2）
        if lv == "missing" and (strict or eid in journal_begins) and not confirmed and not c.exec_end_proven(t, eid, ends_j, confirms):
            raise ChronosError(3, f"終了記録の無い外部実行 {eid} の実行ロックが無く、終了を確認できません。"
                                  "外部処理が終了したと本人が確認できたときだけ --confirm-exec-ended と --why（5文字以上）を付けてください")

def _close_confirmed_execs(tx, t):
    """本人が --confirm-exec-ended で終了を確認した未終了実行を、履歴の exec_end と
    永続記録 end-<id>.json の両方で閉じる（確認後も start/cancel が永久拒否にならないように）。
    生存中・生存確認不能の実行は check_no_live_exec(confirmed=True) が先に拒否している前提。"""
    _, ends_j, _ = c.journal_records()
    confirms = c.journal_confirm_ids()
    begin_gen = {h["exec_id"]: h.get("generation") for h in t.get("history", [])
                 if h.get("kind") == "exec_begin" and h.get("exec_id")}
    for eid in task_exec_ids(t):
        if c.exec_end_proven(t, eid, ends_j, confirms):
            continue
        gen = begin_gen.get(eid)
        t["history"].append({"at": c.iso(c.now()), "rev": tx.rev, "from": t["status"], "to": t["status"],
                             "by": holder(), "why": "exec_end_confirmed_by_user", "kind": "exec_end",
                             "exec_id": eid, "generation": gen if isinstance(gen, int) else t["generation"],
                             "ledger_id": tx.data["ledger_id"], "epoch": tx.data.get("epoch", 0),
                             "outcome": "confirmed_ended", "stale": False, "exec_ended_confirmed": True})
        rec_c = {"exec_id": eid, "ledger_id": tx.data["ledger_id"], "task": t["id"],
                 "generation": gen if isinstance(gen, int) else t["generation"],
                 "outcome": "confirmed_ended", "stale": False, "ended_confirmed": True, "at": c.iso(c.now())}
        if eid not in ends_j:
            with contextlib.suppress(FileExistsError):
                c.journal_write("end", eid, rec_c)
        with contextlib.suppress(FileExistsError):  # 既存の終了記録が未確定（timeout等）でも、本人の確認を別記録で永続化する
            c.journal_write("confirm", eid, rec_c)

def _commit_dead_open_exec(data, t):
    """生存プロセスが無い未終了 exec_begin（世代を問わない）を unknown へ隔離して確定させる。"""
    dead = [e for e in c.open_execs(t) if not c.is_exec_alive(e.get("exec_id"))]
    if not dead:
        return False
    tx = c.Tx(data)
    move(tx, t, "unknown", "exec_result_unknown(送信済みで結果未確認)")
    t["note"] = "送信済みで結果が記録されていません。副作用不明のため reconcile で照合してください"
    data["revision"] += 1
    data["updated"] = c.iso(c.now())
    c.write_ledger(data)
    return True

def _reverify_created(recs, created):
    """保存した写し・テキスト証拠が、登録するsha256・サイズと一致し続けているかを確定直前に再検査する（P0-03）。"""
    cs = set(created)
    for r in recs:
        for k in ("path", "snapshot"):
            pth = r.get(k)
            if pth in cs:
                try:
                    ok = c.sha256_file(pth) == r["sha256"] and os.stat(pth).st_size == r["size"]
                except OSError:
                    ok = False
                if not ok:
                    raise ChronosError(1, f"保存した証拠が登録確定前に変更されました。登録しません: {c.display_path(pth)}")

@contextlib.contextmanager
def collect_evidence(args, tx, t, required=True):
    """検証済み証拠レコードのリスト。全証拠FDを確定直前まで保持し、変更・差し替えがあれば何も登録しない。
    作成した成果物（写し・テキスト証拠）は台帳への確定に失敗したら tx 経由で削除される（保存成功・台帳保存失敗の孤児を残さない）。
    各証拠には登録操作ID（op）を付け、操作の経過を private/exec/reg-<op>.json に残す（強制終了後に『保存しただけ／結果不明／登録済み』を識別する。P0-03）。"""
    files = list(args.evidence_file or [])
    texts = list(args.evidence_text or []) + list(getattr(args, "evidence", None) or [])
    if required and not files and not texts:
        raise ChronosError(1, "証拠なしに完了できません（--evidence-file / --evidence-text）")
    recs, warns, held, created = [], [], [], []
    committed = False
    op = uuid.uuid4().hex[:16]
    reg = {"op": op, "task": t["id"], "ledger_id": tx.data["ledger_id"], "state": "intent", "artifacts": [], "at": c.iso(c.now())}
    reg_open = False
    try:
        for f in files:
            r, w, h = c.check_evidence_file(f, keep_open=True)
            recs.append(r); warns += w; held.append(h)
        clean = [c.check_evidence_text(x) for x in texts]  # 先に全部検証してから保存
        if recs or clean:
            c.reg_write(op, reg, new=True); reg_open = True  # 成果物を作る前に操作を記録する
        n = len(t["evidence"]) + len(recs)
        for x in clean:
            n += 1
            r = c.store_text_evidence(t["id"], n, x)
            recs.append(r); created.append(r["path"])
            reg["artifacts"] = [str(p) for p in created]; c.reg_write(op, reg)
        c.verify_held_evidence(held)  # 確定直前に全証拠ファイルの不変性を再確認
        for r, (fd, _, _) in zip(recs[:len(held)], held):  # 検証済みの内容を変更不能な写しとして確定（登録するsha256と一致必須）
            snap = c.snapshot_evidence(t["id"], r, fd)
            r["snapshot"] = snap; created.append(snap)
            reg["artifacts"] = [str(p) for p in created]; c.reg_write(op, reg)
        for i_, r in enumerate(recs, 1):
            r["op"] = op  # 登録操作ID（持ち出し・取込後も元証拠との対応に使う）
            r["eid"] = f"{op}-{i_}"  # 証拠ごとの識別子（同一内容の複数証拠でも一対一に対応させる。G-3）
        if recs:
            reg["state"] = "created"; c.reg_write(op, reg)
        yield recs
        c.verify_held_evidence(held)  # 呼び出し側の追加検査後にもう一度確認
        _reverify_created(recs, created)
        committed = True
        for pth in created:
            tx.cleanup_unless_committed(pth)  # 台帳へ確定できなければ tx が消す
        if reg_open:
            tx.register_op(op)  # 台帳置換の直前に committing、直後に committed へ進める
        for w in warns:
            print(w, file=sys.stderr)
    finally:
        for fd, _, _ in held:
            with contextlib.suppress(OSError):
                os.close(fd)
        if not committed:
            for pth in created:
                with contextlib.suppress(OSError):
                    os.unlink(pth)
            if reg_open:
                with contextlib.suppress(OSError, ValueError, ChronosError):
                    c.reg_set_state(op, "aborted")

def move(tx, t, to, why="", by=None):
    c.hist(tx, t, t["status"], to, by or holder(), why)
    t["status"] = to
    if to != "running":
        t["lease"] = None
    if to != "waiting":
        t["handoff"] = None


# ---------- 出力（実行権トークンなどを持ち出さない） ----------
def public_task(t, keep_lease=False):
    o = copy.deepcopy(t)
    if o.get("lease") and not keep_lease:
        o["lease"] = {k: v for k, v in o["lease"].items() if k != "token"}
        o["lease"]["token_redacted"] = True
    if o.get("handoff"):
        o["handoff"].pop("token_sha256", None)
    for e in o.get("evidence", []):
        if e.get("kind") == "file":
            e["path"] = c.display_path(e["path"])
            if e.get("snapshot"):
                e["snapshot"] = c.display_path(e["snapshot"])
    return o


# ---------- コマンド ----------
def cmd_init(a):
    res, d = c.init_ledger()
    return {"message": "台帳を作成しました" if res == "created" else "既存の台帳を保持しました（何も変更していません）",
            "revision": d.get("revision") if isinstance(d, dict) else None}

PORTABLE_LABEL_RE = re.compile(r"^(.*) \[portable:[0-9a-f]+\]$", re.S)

def _portable_candidates(data, title, domain, key):
    """匿名化で業務キーが変わる入力（個人パスを含む等）について、移行済み（匿名化ラベルを持つ）作業のうち
    匿名化後の表示が一致するものを返す。移行先では元の入力と別の業務キーになるため、再入力を自動で新規確定させない（GP-03）。
    匿名化で変わらない入力は通常の同一性（業務キー）で判定するので空を返す。"""
    red_title = c.redact_note(title, normalized=True)
    red_domain = c.redact_note(domain, normalized=True)
    if c.make_key(red_title, red_domain) == key:
        return []
    out = []
    for t in data["tasks"]:
        m = PORTABLE_LABEL_RE.match(t["title"])
        if m and c.norm(m.group(1)) == c.norm(red_title) and c.norm(t.get("domain")) == c.norm(red_domain):
            out.append(t)
    return out

def cmd_add(a):
    with c.ledger_tx(a.expect_rev) as tx:
        key = c.make_key(a.title, a.domain)
        if not c.norm(a.title):
            raise ChronosError(1, "タイトルが空です")
        confirm_distinct = bool(getattr(a, "confirm_distinct", False))
        why_distinct = (getattr(a, "why", None) or "").strip()
        if confirm_distinct and len("".join(why_distinct.split())) < 5:
            raise ChronosError(1, "--confirm-distinct には別の作業だと確認した内容を示す --why（5文字以上）が必要です")
        same = [t for t in tx.data["tasks"] if c.task_key(t) == key]
        for t in same:
            if t["status"] in c.ACTIVE:
                tx.skip()
                return {"message": f"重複防止: 既に存在します id={t['id']} status={t['status']}", "task": t, "revision": tx.result_revision}
        for t in same:
            if t["status"] == "failed":
                tx.skip()
                raise ChronosError(1, f"同じ作業が failed です id={t['id']} attempts={t['attempts']}。"
                                      "同名の再追加で試行回数を初期化できません（retry を使ってください）")
        if not a.again:
            for t in same:
                if t["status"] in ("done", "cancelled"):
                    tx.skip()
                    raise ChronosError(1, f"同じ作業が {t['status']} 済みです id={t['id']}（やり直しは --again）")
        portable = _portable_candidates(tx.data, a.title, a.domain, key)
        distinct_from = []
        if portable and confirm_distinct:
            distinct_from = [x["id"] for x in portable]  # 本人が別の作業と明示確認した。確認した対象IDを履歴に固定する
        elif portable:
            listing = ", ".join(f"{x['id']}({x['status']})" for x in portable)
            hint = (f"移行済みの作業 {listing} の可能性があります。同じ作業ならそのIDを使ってください"
                    "（unknown は reconcile、ready は start）。別の作業なら --confirm-distinct --why <確認内容> を付けてください")
            if any(x["status"] in c.ACTIVE or x["status"] == "failed" for x in portable):
                tx.skip()
                raise ChronosError(1, "匿名化された移行済みの未解決作業と同一の可能性があるため、新規作業を自動で作りません。" + hint)
            if not a.again:
                tx.skip()
                raise ChronosError(1, "匿名化された移行済みの作業が完了/取消し済みです。" + hint + "（同じ作業のやり直しは --again）")
        carried = max([t["attempts"] for t in same] + [x["attempts"] for x in portable if not distinct_from] or [0])  # 取消し等を経由した試行上限迂回を防ぐ
        t = {"id": c.new_id(), "key": key, "title": a.title.strip(), "domain": a.domain, "role": a.role,
             "owner": a.owner, "status": "ready", "generation": 0, "lease": None, "attempts": carried,
             "evidence": [], "note": "", "history": []}
        while any(x["id"] == t["id"] for x in tx.data["tasks"]):
            t["id"] = c.new_id()
        if distinct_from:
            c.hist(tx, t, None, "ready", holder(), f"add(distinct_from={','.join(distinct_from)}): {why_distinct}",
                   distinct_from=distinct_from)
        else:
            c.hist(tx, t, None, "ready", holder(), "add" + (f"(attempts引継ぎ={carried})" if carried else ""))
        tx.data["tasks"].append(t)
        return {"message": f"追加 id={t['id']} {t['title']}", "task": t, "revision": tx.result_revision}

def write_handoff(t, role, assignee, hid):
    c.check_id(hid)
    c.ensure_private()
    fname = f"handoff-{hid}.md"
    p = c.safe_child(c.handoff_dir(), fname)
    c.atomic_write_new_text(p, f"""# 引き渡しメモ {hid}

- 作業ID: {t['id']}
- 作業: {t['title']}
- 工程: {role}
- 引き渡し先: {assignee}
- 状態: waiting（結果待ち）
- 引き渡しID: {hid}
- 世代: {t['generation']}

- モデル利用枠・応答可否: 未計測（担当として引き渡せることは、相手が今応答できることを意味しません）

## 依頼
上の作業を担当してください。このメモは本人が手で渡します（自動送信はしていません）。

## 返却方法
結果物をファイルにして、次のコマンドで台帳へ受け取ります（引き渡しIDと世代が古いと拒否されます）。
python3 scripts/ledger.py done {t['id']} --handoff-id {hid} --generation {t['generation']} --evidence-file <結果ファイル>
""")
    return p, f"handoff/{fname}"

def _max_attempts(data, key):
    return max([x["attempts"] for x in data["tasks"] if c.task_key(x) == key] or [0])

def _dead_grant_ids(t):
    dead = set()
    for h in t.get("history", []):
        if h.get("na_consumed"):
            dead.add(h["na_consumed"])
        for rid in (h.get("na_revoked") or ()):
            dead.add(rid)
    return dead

def _unconsumed_grant_ids(t):
    dead = _dead_grant_ids(t)
    return [h["na_id"] for h in t.get("history", []) if h.get("na_id") and h["na_id"] not in dead]

def _new_approach_grant(t, max_att, next_gen):
    """未消費・未失効で、業務キー・試行番号・直後の開始対象世代が全て一致する新しい方法の承認の id。無ければ None。
    承認は発行時の (業務キー, 試行番号, 開始対象世代) に固定され、一回の開始で消費・他承認も失効する（P0-04）。"""
    hist_l = t.get("history", [])
    dead = _dead_grant_ids(t)
    for h in reversed(hist_l):
        gid = h.get("na_id")
        if gid and gid not in dead and h.get("na_key") == t["key"] and h.get("na_attempts") == max_att \
                and h.get("na_for_gen") == next_gen:
            return gid
    return None

def _stamp_grant(h, na, key, max_att, for_gen, gid=None, consumed=False, revoked=None):
    gid = gid or uuid.uuid4().hex[:16]
    h.update(new_approach=na, na_id=gid, na_key=key, na_attempts=max_att, na_for_gen=for_gen)
    if consumed:
        h["na_consumed"] = gid
    if revoked:
        h["na_revoked"] = list(revoked)
    return gid

def _lease_expiry(minutes):
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes <= 0:
        raise ChronosError(1, "--lease-min は正の整数で指定してください")
    try:
        return c.iso(c.now() + timedelta(minutes=minutes))
    except (ValueError, OverflowError):
        raise ChronosError(1, "--lease-min が有効な日時の範囲を超えています")


def cmd_start(a):
    _lease_expiry(a.lease_min)
    with c.ledger_read() as d:  # 保存済みの工程を見て担当解決する（--role 省略でも迂回させない）
        saved_role = find(d, a.id).get("role")
    if a.role and saved_role and a.role != saved_role:
        raise ChronosError(1, f"保存済みの工程 {saved_role} と --role {a.role} が異なります")
    role = a.role or saved_role
    if not role:
        return _start(a, None, saved_role, None)
    import roles
    # 設定ロック → 台帳ロックの順で取得し、担当解決から start 確定までの間に設定（固定・許可・取消し）が変わらないようにする（P1-01）
    with roles.settings_lock():
        res = roles.resolve(role, roles.load_settings())
        if res["blocked"]:
            raise ChronosError(1, f"工程 {role} は blocked です: {res['reason']}")
        return _start(a, role, saved_role, res)

def _assignee_extra(res):
    """担当の選択可能性とモデル利用枠の実測状態は別項目（AST-05）。選択できても応答可否は未計測のまま。"""
    if not res:
        return None
    return {"selectable": bool(res.get("selectable")), "model_quota": res.get("model_quota")}

def _start(a, role, saved_role, res):
    with c.ledger_tx(a.expect_rev) as tx:
        expires = _lease_expiry(a.lease_min)
        t = find(tx, a.id)
        if t.get("role") != saved_role:
            raise ChronosError(3, "担当解決の後に工程が変更されました。もう一度実行してください")
        rec = tx.data.get("recovery")
        if rec and rec.get("pending"):
            raise ChronosError(1, "バックアップ復元後の未確定操作が未照合です。unknown を reconcile し recovery-ack するまで開始できません")
        if t["status"] == "running":
            raise ChronosError(3, "実行中です（別の実行が持っています）。待つか別の作業へ")
        if t["status"] != "ready":
            if t["status"] == "unknown":
                raise ChronosError(1, "照合待ち(unknown)です。再実行せず、結果物を探して reconcile してください")
            deny(t, "start")
        check_no_live_exec(t)
        if _commit_dead_open_exec(tx.data, t):
            tx.skip()
            raise ChronosError(1, "未終了の外部実行があるため start できません。作業を unknown にしました（reconcile してください）")
        max_att = _max_attempts(tx.data, c.task_key(t))
        na = (getattr(a, "new_approach", None) or "").strip()
        next_gen = t["generation"] + 1
        prior_unconsumed = _unconsumed_grant_ids(t)
        grant = None
        if max_att >= MAX_AUTO_RETRY and not na:
            grant = _new_approach_grant(t, max_att, next_gen)
            if grant is None:
                raise ChronosError(1, f"同じ作業の失敗が{max_att}回に達しています。新しい方法なしで開始できません"
                                      "（--new-approach に新しい方法を書いてください。承認は直後の開始世代限りで消費され、再利用できません）")
        t["generation"] = next_gen
        def _apply_grant_settlement(h):
            if na:
                # 明示的な別方式で開始した場合も、同一作業に残っている古い未消費承認を全て失効させる（P0-04）
                _stamp_grant(h, na, t["key"], max_att, next_gen, consumed=True, revoked=prior_unconsumed)
            elif grant:
                h["na_consumed"] = grant
                others = [x for x in prior_unconsumed if x != grant]
                if others:
                    h["na_revoked"] = others
            elif prior_unconsumed:
                h["na_revoked"] = prior_unconsumed
        if role:
            t["role"] = role; t["owner"] = res["assignee"]
        if res and res["assignee"].startswith("external:"):
            hid = uuid.uuid4().hex[:16]
            p, relp = write_handoff(t, role, res["assignee"], hid)
            move(tx, t, "waiting", f"handoff:{res['assignee']}")
            _apply_grant_settlement(t["history"][-1])
            t["handoff"] = {"id": hid, "generation": t["generation"], "token_sha256": None, "path": relp}
            t["note"] = f"外部担当 {res['assignee']} へ引き渡し待ち。メモ: {relp}"
            return {"message": f"waiting id={t['id']} 引き渡しメモ: {p}（外部送信はしていません。モデル利用枠は未計測で、引き渡せることは相手の応答可否を意味しません）",
                    "task": t, "revision": tx.result_revision, "extra": _assignee_extra(res)}
        token = str(uuid.uuid4())
        t["lease"] = {"token": token, "holder": holder(), "expires": expires}
        move(tx, t, "running", "start" + (f" new_approach: {na}" if na else ""))
        _apply_grant_settlement(t["history"][-1])
        extra = ""
        if res:
            extra = f" owner={res['assignee']}" + (" 自己レビュー" if res["self_review"] else "") + (" 代替" if res.get("substitute") else "")
        return {"message": f"running id={t['id']} {t['title']}{extra}\ntoken={token} generation={t['generation']}",
                "task": t, "issued": True, "revision": tx.rev, "extra": _assignee_extra(res)}

def cmd_renew(a):
    _lease_expiry(a.lease_min)
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        check_token(t, a.token)
        t["lease"]["expires"] = _lease_expiry(a.lease_min)
        return {"message": f"リースを延長 id={t['id']} expires={t['lease']['expires']}", "task": t, "revision": tx.result_revision}

def cmd_wait(a):
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        if t["status"] != "running":
            deny(t, "wait")
        check_token(t, a.token, a.generation)
        check_no_live_exec(t)
        if _commit_dead_open_exec(tx.data, t):
            tx.skip()
            raise ChronosError(1, "未終了の外部実行があるため wait できません。作業を unknown にしました（reconcile してください）")
        tok = t["lease"]["token"]
        move(tx, t, "waiting", a.why or "wait"); t["note"] = a.why or t["note"]
        t["handoff"] = {"id": uuid.uuid4().hex[:16], "generation": t["generation"], "token_sha256": sha_text(tok)}
        return {"message": f"waiting id={t['id']} handoff-id={t['handoff']['id']} generation={t['generation']}", "task": t, "revision": tx.result_revision}

def cmd_done(a):
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        if t["status"] == "running":
            check_token(t, a.token, a.generation)
            check_no_live_exec(t)
            if _commit_dead_open_exec(tx.data, t):
                tx.skip()
                raise ChronosError(1, "未終了の外部実行があるため done できません。作業を unknown にしました（reconcile してください）")
        elif t["status"] == "waiting":
            check_waiting(t, a)
            check_no_live_exec(t)
            if _commit_dead_open_exec(tx.data, t):
                tx.skip()
                raise ChronosError(1, "未終了の外部実行があるため done できません。作業を unknown にしました（reconcile してください）")
        else:
            deny(t, "done")
        with collect_evidence(a, tx, t) as recs:
            t["evidence"].extend(recs)
            move(tx, t, "done", a.why or "done")
        return {"message": f"done id={t['id']} {t['title']}（証拠{len(t['evidence'])}件）", "task": t, "revision": tx.result_revision}

def cmd_fail(a):
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        if t["status"] == "running":
            check_token(t, a.token, a.generation)
            check_no_live_exec(t)
            if _commit_dead_open_exec(tx.data, t):
                tx.skip()
                raise ChronosError(1, "未終了の外部実行があるため fail できません。作業を unknown にしました（reconcile してください）")
        elif t["status"] == "waiting":
            check_waiting(t, a)
            check_no_live_exec(t)
            if _commit_dead_open_exec(tx.data, t):
                tx.skip()
                raise ChronosError(1, "未終了の外部実行があるため fail できません。作業を unknown にしました（reconcile してください）")
        else:
            deny(t, "fail")
        t["attempts"] += 1
        move(tx, t, "failed", a.why or "fail"); t["note"] = a.why or ""
        return {"message": f"failed id={t['id']} attempts={t['attempts']}", "task": t, "revision": tx.result_revision}

def _record_recovery_reconcile(tx, tid):
    rec = tx.data.get("recovery")
    if rec and rec.get("pending") and tid in rec.get("quarantined", []):
        done_ids = list(rec.get("reconciled", []))
        if tid not in done_ids:
            done_ids.append(tid)
        tx.data["recovery"] = {**rec, "reconciled": done_ids}

def _confirm_ended_arg(a):
    confirmed = bool(getattr(a, "confirm_exec_ended", False))
    if confirmed and len("".join((getattr(a, "why", None) or "").split())) < 5:
        raise ChronosError(1, "--confirm-exec-ended には確認内容を示す --why（5文字以上）が必要です")
    return confirmed

def cmd_reconcile(a):
    confirmed = _confirm_ended_arg(a)
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        if t["status"] != "unknown":
            deny(t, "reconcile")
        check_no_live_exec(t, strict=(a.outcome in ("done", "not_done")), confirmed=confirmed)
        if a.outcome == "done":
            with collect_evidence(a, tx, t) as recs:
                t["evidence"].extend(recs)
                if confirmed:
                    _close_confirmed_execs(tx, t)
                move(tx, t, "done", "reconcile:done " + (a.why or ""))
            t["history"][-1].update(kind="reconcile", outcome="done")
            if confirmed:
                t["history"][-1]["exec_ended_confirmed"] = True
            _record_recovery_reconcile(tx, t["id"])
        elif a.outcome == "not_done":
            # 『未実行』と判断した根拠が無ければ unknown のまま（何も書かない）。終了確認（--confirm-exec-ended）と
            # 操作未成立の確認（根拠＋確認者）は別物として扱う（GP-05）
            why = (a.why or "").strip()
            if len("".join(why.split())) < 5:
                raise ChronosError(1, "reconcile --outcome not_done には未実行と判断した理由 --why（5文字以上）が必要です（unknown のまま変更していません）")
            exec_ids = task_exec_ids(t)
            who = (getattr(a, "confirmed_by", None) or "").strip()
            if exec_ids:
                if len(who) < 2:
                    raise ChronosError(1, "外部実行を伴う作業の not_done には、操作が成立していないと確認した確認者 --confirmed-by が必要です"
                                          "（unknown のまま変更していません）")
                if not (a.evidence_file or a.evidence_text or getattr(a, "evidence", None)):
                    raise ChronosError(1, "外部実行を伴う作業の not_done には、操作が成立していない根拠（--evidence-file / --evidence-text）が必要です。"
                                          "外部処理が終了したことの確認（--confirm-exec-ended）だけでは未成立の証明になりません（unknown のまま変更していません）")
            gen_before = t["generation"]
            with collect_evidence(a, tx, t, required=bool(exec_ids)) as recs:
                t["evidence"].extend(recs)
                if confirmed:
                    _close_confirmed_execs(tx, t)
                t["generation"] += 1
                move(tx, t, "ready", "reconcile:not_done " + why)
                basis = {"kind": "reconcile", "outcome": "not_done", "basis_task": t["id"], "basis_generation": gen_before,
                         "basis_exec_ids": list(exec_ids), "basis_evidence": [r["eid"] for r in recs if r.get("eid")],
                         "confirmed_at": c.iso(c.now())}
                if who:
                    basis["confirmed_by"] = who
                if exec_ids:
                    basis["not_performed_confirmed"] = True
                t["history"][-1].update(basis)
            if confirmed:
                t["history"][-1]["exec_ended_confirmed"] = True
            t["note"] = why
            _record_recovery_reconcile(tx, t["id"])
        else:
            if confirmed:
                _close_confirmed_execs(tx, t)
            c.hist(tx, t, "unknown", "unknown", holder(), "reconcile:unknown " + (a.why or ""))
            t["history"][-1].update(kind="reconcile", outcome="unknown")
            t["note"] = a.why or t["note"]
        return {"message": f"reconcile {a.outcome} id={t['id']} status={t['status']}", "task": t, "revision": tx.result_revision}

def cmd_cancel(a):
    confirmed = _confirm_ended_arg(a)
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        if t["status"] not in ("ready", "waiting", "unknown", "failed"):
            deny(t, "cancel" if t["status"] != "running" else "cancel（先に fail）")
        check_no_live_exec(t, strict=(t["status"] == "unknown"), confirmed=confirmed)
        if t["status"] == "unknown" and not (a.why or "").strip():
            raise ChronosError(1, "unknown の cancel には --why が必要です")
        rec = tx.data.get("recovery")
        if t["status"] == "unknown" and rec and rec.get("pending") and t["id"] in rec.get("quarantined", []) \
                and not _is_definitively_reconciled(rec, t):
            raise ChronosError(1, "復旧で隔離された未確定操作は、取消しの前に reconcile(--outcome done|not_done) で照合してください"
                                  "（取消しだけでは復旧を解除できず、照合の記録も残りません）")
        if confirmed:
            _close_confirmed_execs(tx, t)
        t["generation"] += 1
        move(tx, t, "cancelled", a.why or "cancel")
        if confirmed:
            t["history"][-1]["exec_ended_confirmed"] = True
        return {"message": f"cancelled id={t['id']}", "task": t, "revision": tx.result_revision}

def _creation_order(data):
    """作業IDごとの作成順（最初の履歴の revision、同点は台帳内の追加順）。作成が新しいほど大きい。"""
    out = {}
    for i, t in enumerate(data["tasks"]):
        first = t["history"][0].get("rev", 0) if t.get("history") else 0
        out[t["id"]] = (first if isinstance(first, int) else 0, i)
    return out

def cmd_retry(a):
    with c.ledger_tx(a.expect_rev) as tx:
        t = find(tx, a.id)
        if t["status"] not in ("waiting", "failed"):
            deny(t, "retry")
        check_no_live_exec(t)
        if _commit_dead_open_exec(tx.data, t):
            tx.skip()
            raise ChronosError(1, "未終了の外部実行があるため retry できません。作業を unknown にしました（reconcile してください）")
        order = _creation_order(tx.data)
        for o in tx.data["tasks"]:  # 同名の稼働中の作業、または『より新しい』完了済みがあるのに古い作業を再開させない
            # 過去の done は『add --again』より前の作業なので、新しい作業の再試行を妨げない（GP-07）
            if o is not t and c.task_key(o) == c.task_key(t) and (
                    o["status"] in c.ACTIVE or (o["status"] == "done" and order[o["id"]] > order[t["id"]])):
                raise ChronosError(1, f"同名の作業 id={o['id']} が {o['status']} のため、この作業は retry できません")
        why = "retry"
        na = (a.new_approach or "").strip()
        max_att = _max_attempts(tx.data, c.task_key(t))
        prior_unconsumed = _unconsumed_grant_ids(t)
        if t["status"] == "failed" and max_att >= MAX_AUTO_RETRY:
            if not na:
                raise ChronosError(1, f"失敗が{max_att}回です。同じ方法の再試行は不可: --new-approach に新しい方法を書いてください")
            why = "retry new_approach: " + na
        t["generation"] += 1
        move(tx, t, "ready", why)
        if na:
            _stamp_grant(t["history"][-1], na, t["key"], max_att, t["generation"] + 1, revoked=prior_unconsumed)  # 直後の開始世代のみ有効
        elif prior_unconsumed:
            t["history"][-1]["na_revoked"] = prior_unconsumed
        return {"message": f"ready id={t['id']}", "task": t, "revision": tx.result_revision}

def _is_definitively_reconciled(rec, t):
    tid = t["id"]
    if tid in rec.get("reconciled", []):
        return True
    restored_rev = rec.get("restored_revision", -1)
    for h in t.get("history", []):  # 理由文字列の接頭辞は信用しない（cancel --why 等で偽装できる）。構造化された照合記録だけを根拠にする
        if h.get("kind") == "reconcile" and h.get("outcome") in ("done", "not_done") and h.get("by") != "cancel" \
                and isinstance(h.get("rev"), int) and h["rev"] > restored_rev:
            return True
    return False

def _lost_exec_unproven(eid, ends_j, confirms, tasks):
    """実行ロックが欠落した実行について、終了の確定（確認できた終了記録・本人の個別確認）が無いか。"""
    if eid in confirms or (eid in ends_j and c.journal_end_confirmed(ends_j[eid])):
        return False
    for t in tasks:
        for h in t.get("history", []):
            if h.get("exec_id") == eid and h.get("exec_ended_confirmed") is True:
                return False
    return True

def cmd_recovery_ack(a):
    with c.ledger_tx(a.expect_rev) as tx:
        rec = tx.data.get("recovery")
        if not rec or not rec.get("pending"):
            tx.skip()
            return {"message": "復旧の未確定操作はありません（何もしません）", "revision": tx.data["revision"]}
        confirm_execs = set(getattr(a, "confirm_lost_exec", None) or [])
        confirm_tasks = set(getattr(a, "confirm_lost_task", None) or [])
        by_id = {t["id"]: t for t in tx.data["tasks"]}
        left = []
        for tid in rec.get("quarantined", []):
            t = by_id.get(tid)
            if t is None or t["status"] == "unknown" or not _is_definitively_reconciled(rec, t):
                left.append(tid)
        left_lost = []
        for tid in rec.get("lost_tasks", []):  # 台帳へ戻らなかった消失作業。行が戻っていれば照合を、無ければ個別の本人確認を要求する
            t = by_id.get(tid)
            if t is not None:
                if t["status"] == "unknown" or not _is_definitively_reconciled(rec, t):
                    left.append(tid)
            elif tid not in confirm_tasks:
                left_lost.append(tid)
        if left:
            raise ChronosError(1, f"未照合の隔離タスクがあります（cancelだけでは解除できません）: {', '.join(left)}。reconcile(--outcome done|not_done) してから recovery-ack してください")
        for eid in rec.get("lost_execs", []):
            if c.exec_liveness(eid) in ("alive", "unreadable"):
                raise ChronosError(3, f"復旧対象の外部実行 {eid} が生存中（または確認不能）のため recovery-ack できません")
        if left_lost:
            raise ChronosError(1, f"台帳へ戻らなかった消失作業があります: {', '.join(left_lost)}。結果物の有無を個別に確認し、"
                                  "確認した作業IDごとに --confirm-lost-task <ID> を付けて recovery-ack してください")
        _, ends_j, _ = c.journal_records()
        confirms = c.journal_confirm_ids()
        unproven = [eid for eid in rec.get("lost_execs", [])
                    if c.exec_liveness(eid) == "missing" and eid not in confirm_execs
                    and _lost_exec_unproven(eid, ends_j, confirms, tx.data["tasks"])]
        if unproven:
            raise ChronosError(1, f"実行ロックが無く終了の確認もできない外部実行があります: {', '.join(unproven)}。"
                                  "外部処理が終了したと確認できた実行IDごとに --confirm-lost-exec <ID> を付けて recovery-ack してください（再送はしません）")
        if len("".join((a.why or "").split())) < 5:
            raise ChronosError(1, "recovery-ack には --why（確認した内容。5文字以上）が必要です")
        lost_confirmed = {"execs": sorted(e for e in confirm_execs if e in rec.get("lost_execs", [])),
                          "tasks": sorted(x for x in confirm_tasks if x in rec.get("lost_tasks", []))}
        for eid in lost_confirmed["execs"]:  # 確認を永続化（再復旧で同じ確認を要求し直さない）
            with contextlib.suppress(FileExistsError):
                c.journal_write("confirm", eid, {"exec_id": eid, "ledger_id": tx.data["ledger_id"], "outcome": "confirmed_ended",
                                                 "ended_confirmed": True, "by": "recovery-ack", "at": c.iso(c.now())})
        tx.data["recovery"] = {**rec, "pending": False, "cleared": c.iso(c.now()), "why": a.why.strip(), "lost_confirmed": lost_confirmed}
        return {"message": "復旧の未確定操作を照合済みにしました。start できます", "revision": tx.rev}

def fmt(t):
    s = t["status"]
    if s == "running":
        s += "(期限切れ)" if c.parse_ts(t["lease"]["expires"]) <= c.now() else ""
    return f"{t['id']} [{s}] owner={t['owner']} {t['title']}"

def cmd_list(a):
    with c.ledger_read(a.expect_rev) as d:
        ts = [t for t in d["tasks"] if not a.status or t["status"] == a.status]
        msg = "(タスクなし)" if not ts else "\n".join(fmt(t) for t in ts)
        return {"message": msg, "revision": d["revision"], "tasks": ts}

def cmd_show(a):
    with c.ledger_read(a.expect_rev) as d:
        t = find(d, a.id)
        return {"message": json.dumps(public_task(t), ensure_ascii=False, indent=2), "task": t, "revision": d["revision"]}

def cmd_verify(a):
    """証拠の再照合。『不一致が無い』と『検証が成功した』を区別する（GP-04）。
    検証対象（証拠を持つ作業・証拠が無い done）が0件なら verified=false / status=NO_TARGETS。件数は別々に返す:
    target_count=検証対象の作業数、verified_count=全証拠が実在・一致した作業数、unverified_count=それ以外の作業数、
    unknown_count=結果不明(unknown)の作業数。"""
    bad, unv, lines = 0, 0, []
    targets = verified_tasks = unknown_tasks = 0
    with c.ledger_read(a.expect_rev) as d:
        ts = [find(d, a.id)] if a.id else d["tasks"]
        for t in ts:
            res = c.verify_task_evidence(t)
            if a.id and not res:
                res = [("NOEVIDENCE", "指定された作業に証拠が無い")]
            unknown_tasks += t["status"] == "unknown"
            if res:
                targets += 1
                verified_tasks += all(label == "OK" for label, _ in res)
            for label, detail in res:
                lines.append(f"{t['id']} {label} {detail}")
                bad += label in c.BAD_LABELS
                unv += label == "LEGACY"
        rev = d["revision"]
        total = len(ts)
    if unv:
        lines.append(f"注: 未検証の旧証拠 {unv} 件（通常の検証成功ではありません）")
    if unknown_tasks:
        lines.append(f"注: 結果不明(unknown)の作業 {unknown_tasks} 件（verify の成功では解消しません。reconcile で照合してください）")
    if targets == 0:
        lines.insert(0, "(検証対象の証拠なし: 未検証です。証拠の実在・一致は確認していません)")
    status = "FAIL" if bad else ("LEGACY" if unv else ("OK" if targets else "NO_TARGETS"))
    return {"message": "\n".join(lines), "code": 1 if (bad or unv) else 0, "revision": rev,
            "extra": {"verified": bad == 0 and unv == 0 and targets > 0, "status": status, "bad_count": bad, "legacy_count": unv,
                      "target_count": targets, "verified_count": verified_tasks,
                      "unverified_count": total - verified_tasks, "unknown_count": unknown_tasks}}

def cmd_migrate(a):
    res, bk, rev = c.migrate_v1(with_revision=True)
    return {"message": "何もしません（移行済み）" if res == "noop" else f"v1から移行しました。退避: {bk}", "revision": rev}

def cmd_restore(a):
    if not a.from_backup:
        raise ChronosError(1, "--from-backup を指定してください")
    saved, obj, raw_copy, q = c.restore_from_backup()
    return {"revision": obj["revision"], "message": f"復元しました（rev={obj['revision']} epoch={obj['epoch']}）。壊れた本体の退避: {saved or 'なし'}\n"
                       f"バックアップ原文の保全: {raw_copy}\n"
                       f"実行権は復活させていません（実行中/結果待ち {len(q)} 件を unknown へ隔離、旧トークンは全て無効）。\n"
                       "未確定操作の照合: unknown を reconcile し、確認できたら `ledger.py recovery-ack --why <確認内容>`。それまで start は拒否されます"}

def canon(obj): return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

def _redact_by(by):
    return re.sub(r"^\d+@.+$", "local", str(by or ""))

# 持ち出し台帳に含めてよい項目（許可リスト。ここに無い項目は持ち出さない。P0-06）
EXPORT_TASK_KEYS = ("id", "key", "title", "domain", "role", "owner", "status", "generation", "attempts", "note",
                    "legacy_unverified")
EXPORT_HIST_KEYS = ("at", "rev", "from", "to", "by", "why", "kind", "exec_id", "generation", "ledger_id", "epoch",
                    "bound_epoch", "current_epoch", "current_generation", "cli", "role", "exe_sha256", "argv",
                    "prompt_sha256", "prompt_bytes", "simulation", "outcome", "stale", "rc", "out_sha256", "out_bytes",
                    "reason", "timeout", "new_approach", "na_id", "na_key", "na_attempts", "na_for_gen",
                    "na_consumed", "na_revoked", "exec_ended_confirmed", "distinct_from", "basis_task", "basis_generation",
                    "basis_exec_ids", "basis_evidence", "confirmed_at", "confirmed_by", "not_performed_confirmed")
EXPORT_EVIDENCE_KEYS = ("kind", "sha256", "size", "recorded", "imported", "verified", "op", "eid")
EXPORT_HANDOFF_KEYS = ("id", "generation", "path")
EXPORT_RECOVERY_KEYS = ("pending", "at", "restored_revision", "quarantined", "reconciled", "cleared", "why",
                        "lost_execs", "lost_tasks")
_DROP = object()

def _min_value(v):
    """持ち出す値の最小化。文字列は環境依存パスを除去、数値・真偽・None はそのまま、文字列配列は各要素を最小化。他は持ち出さない。"""
    if isinstance(v, str):
        return c.redact_note(v)
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        return [c.redact_note(x) for x in v]
    return _DROP

def _pick(d, keys):
    out = {}
    for k in keys:
        if k in d:
            m = _min_value(d[k])
            if m is not _DROP:
                out[k] = m
    return out

def _export_confirmed(lc):
    """個別確認したID（実行ID・作業ID）だけを持ち出す。入れ子の辞書は一般の最小化で落ちるため専用に扱う（GP-06）。"""
    if not isinstance(lc, dict):
        return None
    return {k: sorted(x for x in lc.get(k, []) if isinstance(x, str)) for k in ("execs", "tasks")}

def _export_recovery(rec):
    out = _pick(rec, EXPORT_RECOVERY_KEYS)
    if "lost_confirmed" in rec and _export_confirmed(rec["lost_confirmed"]) is not None:
        out["lost_confirmed"] = _export_confirmed(rec["lost_confirmed"])
    resolved = []
    for row in rec.get("resolved", []) or []:
        if isinstance(row, dict):
            r = _pick(row, EXPORT_RECOVERY_KEYS)
            if _export_confirmed(row.get("lost_confirmed")) is not None:
                r["lost_confirmed"] = _export_confirmed(row["lost_confirmed"])
            resolved.append(r)
    if resolved:
        out["resolved"] = resolved
    return out

def _portable_task_labels(tasks):
    """Stable, anonymized labels for a normalized identity group.

    A transformed group receives its opaque label even in a singleton export.
    Later groups must not rename it. The anchor is the first creation revision,
    not the minimum random ID (a later --again can have a smaller ID).
    """
    groups = {}
    for src in tasks:
        groups.setdefault(c.task_key(src), []).append(src)
    projected, occupied = {}, set()
    for key, group in groups.items():
        # Derive from the normalized source pair, not one member's spelling.
        # The same group can have multiple case/whitespace variants.
        title, domain = json.loads(key)
        title = c.redact_note(title, normalized=True)
        domain = c.redact_note(domain, normalized=True)
        if c.make_key(title, domain) != key:
            anchor = min(group, key=lambda t: (
                t["history"][0].get("rev", 0) if t["history"] else 0,
                t["id"]))["id"]
            # Encode a public ID, not private text, and preserve case distinctions
            # even though label comparison itself uses casefold.
            opaque = anchor.encode("ascii").hex()
            title = f"{title} [portable:{opaque}]"
        pair = c.make_key(title, domain)
        if pair in occupied:
            # A literal user label can intentionally be spelled exactly like
            # our public alias. Never silently merge or rename an old identity.
            raise ChronosError(1, "匿名化した作業キーが既存の表示ラベルと衝突しました。台帳は変更していません")
        occupied.add(pair)
        projected[key] = (title, domain)
    return projected


def export_ledger(d):
    """持ち出し用の台帳コピー。許可リストの項目だけを新規に生成し、有効な実行権（lease.token・handoffの照合値）と
    環境依存情報を持ち出さない（自由入力の new_approach 等も why と同じ最小化を受ける）。"""
    led = {k: d[k] for k in ("schema", "ledger_id", "revision", "epoch", "updated") if k in d}
    if isinstance(d.get("recovery"), dict):
        led["recovery"] = _export_recovery(d["recovery"])
    led["tasks"] = []
    labels = _portable_task_labels(d["tasks"])
    for src in d["tasks"]:
        t = _pick(src, EXPORT_TASK_KEYS)
        original_identity = c.task_key(src)
        title, domain = labels[original_identity]
        if c.make_key(t["title"], t.get("domain")) != c.make_key(title, domain):
            t["title"] = title
            t["domain"] = None if src.get("domain") is None and not domain else domain
        # Derive storage key from public labels. Never export the source's
        # private, unredacted key. Unchanged legacy rows retain their v2 format.
        t["key"] = (src["key"] if c.task_key(t) == original_identity
                    else c.task_key(t))
        t["lease"] = None
        t["evidence"] = []
        for e in src["evidence"]:
            ev = _pick(e, EXPORT_EVIDENCE_KEYS)
            if e.get("kind") == "file":
                ev["path"] = c.export_path(e["path"])
                if e.get("snapshot"):
                    ev["snapshot"] = c.export_path(e["snapshot"])
            elif "text" in e:
                ev["text"] = c.redact_note(e["text"])
            t["evidence"].append(ev)
        t["history"] = [_pick(h, EXPORT_HIST_KEYS) for h in src["history"]]
        for original, h in zip(src["history"], t["history"]):
            if original.get("na_key") == src["key"]:
                h["na_key"] = t["key"]
            if "by" in h:
                h["by"] = _redact_by(h["by"])
        t["handoff"] = None
        if src.get("handoff"):
            ho = _pick(src["handoff"], EXPORT_HANDOFF_KEYS)
            ho["token_sha256"] = None
            if ho.get("path"):
                ho["path"] = c.export_path(ho["path"])
            t["handoff"] = ho
        if src["status"] == "running":
            t["generation"] += 1
            t["history"].append({"at": c.iso(c.now()), "rev": led["revision"], "from": "running", "to": "unknown",
                                 "by": "export", "why": "export_running(実行権は持ち出さない)"})
            t["status"] = "unknown"
            t["note"] = "export時に running だった作業。結果物を探して reconcile してください"
        led["tasks"].append(t)
    return led

def cmd_export(a):
    # 保存先の検査から書込み完了までを台帳の排他ロック内で行う（登録との競合で既存証拠を上書きしない。P0-06）
    with c.lock(True):
        st, d = c.load_state()
        if st != "ok":
            raise c.state_error(st, d)
        if a.expect_rev is not None and a.expect_rev != d["revision"]:
            raise ChronosError(3, f"revision 競合: 現在 {d['revision']} / 指定 {a.expect_rev}")
        if a.out:
            if c.is_registered_evidence(a.out, d):
                raise ChronosError(1, "export先に台帳登録済みの証拠ファイルは指定できません")
            if c.is_protected_target(a.out):
                raise ChronosError(1, "export先に台帳・退避・ロック・設定・証拠置き場・スクリプトなどの保護対象は指定できません")
            if Path(a.out).is_dir():
                raise ChronosError(1, "export先がディレクトリです")
        led = export_ledger(d)
        c.validate(led)
        meta = [{"task": t["id"], **{k: e.get(k) for k in ("path", "sha256", "size")}}
                for t in led["tasks"] for e in t["evidence"] if e["kind"] == "file"]
        doc = {"format": "chronos-export-1", "exported": c.iso(c.now()), "ledger": led, "evidence_meta": meta}
        doc["sha256"] = hashlib.sha256(canon(doc).encode("utf-8")).hexdigest()
        text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
        rev = d["revision"]
        if a.out:
            c.atomic_write_text(a.out, text)
    if a.out:
        return {"message": f"export しました: {a.out}（sha256={doc['sha256'][:12]}…）。本人へ提示してください\n"
                           f"証拠の実体は含まれません（証拠ファイル参照 {len(meta)} 件。復元後は verify で MISSING になります）。実行権は含めていません",
                "revision": rev}
    a.json = False
    return {"message": text.rstrip("\n"), "revision": rev}

def _hist_sig(h):
    return (
        h.get("rev"), h.get("from"), h.get("to"), h.get("kind"), h.get("exec_id"),
        h.get("generation"), h.get("ledger_id"), h.get("epoch"), h.get("outcome"), h.get("stale"),
        h.get("na_id"), h.get("na_key"), h.get("na_attempts"), h.get("na_for_gen"),
        h.get("na_consumed"), tuple(h.get("na_revoked") or ()),
    )

def _check_forward(base, new, label):
    """import が、現行（または退避）台帳の『続き』であることを確認する（P0-02）。
    台帳ID・業務キー・全実行ID・試行・世代・確定済みの結果・承認消費・証拠（op/SHA/size）・履歴を比較し、
    実行中の操作の消失、done・失敗回数・承認消費の巻戻し、古い export による履歴の消失を拒否する。"""
    problems = []
    if base.get("ledger_id") != new.get("ledger_id"):
        problems.append("台帳IDが現行と異なる（別台帳へ置換するなら、本人が現行の ledger.json と .bak を退避してから取り込む）")
    if new.get("epoch", 0) < base.get("epoch", 0):
        problems.append("epoch が現行より古い")
    new_by_id = {t["id"]: t for t in new["tasks"]}
    for t in base.get("tasks", []):
        nt = new_by_id.get(t["id"])
        if nt is None:
            problems.append(f"{t['id']}(消失)"); continue
        if c.task_key(nt) != c.task_key(t):
            problems.append(f"{t['id']}(業務キー変更)")
        if nt["generation"] < t["generation"]:
            problems.append(f"{t['id']}(generation低下)")
        if nt["attempts"] < t["attempts"]:
            problems.append(f"{t['id']}(試行回数の巻戻し)")
        hb = [_hist_sig(h) for h in t.get("history", [])]
        hn = [_hist_sig(h) for h in nt.get("history", [])]
        if hn[:len(hb)] != hb:
            problems.append(f"{t['id']}(履歴が現行の続きではない: 古いexportまたは分岐)")
        eb = {h.get("exec_id") for h in t.get("history", []) if h.get("exec_id")}
        en = {h.get("exec_id") for h in nt.get("history", []) if h.get("exec_id")}
        if eb - en:
            problems.append(f"{t['id']}(実行ID消失)")
        if not (_dead_grant_ids(t) <= _dead_grant_ids(nt)):
            problems.append(f"{t['id']}(承認消費履歴の巻戻し)")
        if t["status"] in ("done", "cancelled") and nt["status"] != t["status"]:
            problems.append(f"{t['id']}(確定済み {t['status']} の巻戻し)")
        miss = c.evidence_missing(t.get("evidence", []), nt.get("evidence", []))  # 個数・ファイルごとの一対一対応を要求する（G-3）
        if miss:
            problems.append(f"{t['id']}(証拠の消失・一対一で対応しない証拠 {len(miss)}件)")
        if (t["status"] in ("running", "waiting", "unknown") or c.open_execs(t)) and nt["status"] == "ready":
            problems.append(f"{t['id']}(readyへ巻戻し)")
    if problems:
        raise ChronosError(1, f"{label}の続きではない import は拒否します（実行中・確定済みの履歴が失われる）: {', '.join(problems)}")

def _check_exec_safety(new, current_docs):
    """外部実行が生存中なら台帳置換を禁止し、永続的な実行記録にある実行が import 後も履歴・確定結果・世代を含め一致することを確認する。"""
    live = ChronosError(3, "外部CLIが実行中のため台帳を置換できません。完了またはタイムアウトを待ってください（台帳は変更していません）")
    for doc in current_docs:
        for t in doc.get("tasks", []):
            for e in c.open_execs(t):
                if c.is_exec_alive(e.get("exec_id")):
                    raise live
    begins, ends, bad = c.journal_records()
    if bad:
        raise ChronosError(1, "外部実行の永続記録を読めないため、台帳を置換できません（何も変更していません）")
    new_by_id = {t["id"]: t for t in new["tasks"]}
    lost = []
    for eid, b in begins.items():
        if c.is_exec_alive(eid):
            raise live
        if b.get("ledger_id") != new.get("ledger_id"):
            continue
        nt = new_by_id.get(b.get("task"))
        rows = [h for h in (nt or {}).get("history", []) if h.get("exec_id") == eid]
        beg_rows = [h for h in rows if h.get("kind") == "exec_begin"]
        end_rows = [h for h in rows if h.get("kind") in ("exec_end", "exec_stale_end")]
        if not beg_rows:
            lost.append(f"{eid}(実行の開始記録が失われる)")
        elif b.get("generation") is not None and all(h.get("generation") != b.get("generation") for h in beg_rows):
            lost.append(f"{eid}(実行世代が記録と一致しない)")
        elif eid in ends:
            if not end_rows:
                lost.append(f"{eid}(確定した実行結果が失われる)")
            else:
                want_out = ends[eid].get("outcome")
                want_stale = bool(ends[eid].get("stale", False))
                if not any(h.get("outcome") == want_out and bool(h.get("stale", False)) == want_stale for h in end_rows):
                    lost.append(f"{eid}(確定した実行結果の内容が永続記録と一致しない)")
    if lost:
        raise ChronosError(1, f"外部実行の永続記録と矛盾するため import を拒否します（実行中・実行済みの操作が消える）: {', '.join(lost)}")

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
        if st == "ok":
            c.commit_expiry(cur)  # import も期限切れ回収を独立確定させる（T18）
        cur_rev = cur["revision"] if st == "ok" else None
        if a.expect_rev is not None and a.expect_rev != cur_rev:
            raise ChronosError(3, f"revision 競合: 現在 {cur_rev} / 指定 {a.expect_rev}")
        # 台帳・.bak と独立した確定記録の『続き』であること（失敗回数・確定結果・承認消費・実行ID・証拠の巻戻しの拒否）。何かを書く前に検査する（G-1）
        sst, sdoc = c.settled_load(new["ledger_id"])
        if sst == "unreadable":
            raise ChronosError(1, "確定記録(settled.json)を読めないため import できません。ファイルを本人が退避してから実行してください（何も変更していません）")
        if sst == "missing":
            # 既存の台帳・.bak があるのに確定記録が無い（旧版からの移行直後など）。失敗回数・確定結果の床を証明できない（P0-2）
            if st == "missing_bak":
                raise ChronosError(1, "確定記録(settled.json)が無く、台帳本体も無いため import できません（失敗回数・確定結果の床を確認できません）。"
                                      "restore --from-backup を使ってください（何も変更していません）")
            if st == "ok" and cur["tasks"] and cur["ledger_id"] == new["ledger_id"]:
                c.settled_bootstrap(cur)  # 正常な現行台帳から確定記録を作り直し、その続きであることを検査する
                sst, sdoc = c.settled_load(new["ledger_id"])
        if sst == "ok":
            sp = c.settled_forward_problems(new, sdoc, cur if st == "ok" else None)
            if sp:
                raise ChronosError(1, "確定記録（失敗回数・確定結果・承認消費・実行ID・証拠）の続きではない import は拒否します。"
                                      f"復旧には restore --from-backup を使ってください: {', '.join(sp)}")
        replaced = None
        base_for_check = None
        base_epoch = 0
        bak_ids = None
        if st == "ok" and not cur["tasks"]:
            base_epoch = cur.get("epoch", 0)
            _check_exec_safety(new, [cur])
        elif st == "missing":
            _check_exec_safety(new, [])
        elif st == "missing_bak":
            if not a.replace:
                raise ChronosError(2, "ledger.json が無く .bak だけ残っています。取り込むには --replace が必要です（本人承認が必要な操作）")
            try:
                bak_raw = c.bak_path().read_bytes()
                bak_doc = json.loads(bak_raw.decode("utf-8"))
                c.validate(bak_doc)
            except (OSError, ValueError, UnicodeDecodeError) as e:
                raise ChronosError(2, f".bak を検証できないため import --replace を拒否します: {e}")
            base_for_check = bak_doc
            base_epoch = bak_doc.get("epoch", 0)
            _check_exec_safety(new, [bak_doc])
            _check_forward(base_for_check, new, "退避(.bak)台帳")
            bak_ids = {t["id"] for t in bak_doc["tasks"]}
            replaced = c.unique_path(c.private_dir() / f"ledger.bak-before-import-{c.utc_stamp()}.json")
            c.atomic_write_bytes(replaced, bak_raw)
        elif st == "ok":
            if not a.replace:
                raise ChronosError(1, "現行台帳が空でないため --replace が必要です（本人承認が必要な操作）")
            base_for_check = cur
            base_epoch = cur.get("epoch", 0)
            _check_exec_safety(new, [cur])
            _check_forward(base_for_check, new, "現行台帳")
            replaced = c.unique_path(c.private_dir() / f"ledger.replaced-{c.utc_stamp()}.json")
            shutil.copyfile(c.ledger_path(), replaced)
        else:  # corrupt / v1: 破損した現行台帳へは import --replace で進めない
            raise ChronosError(2, f"現行台帳が正常でないため import できません（{st}）。restore --from-backup か、"
                                  "壊れたファイルを手で退避してから取り込んでください（何も書き換えていません）")
        floor = max(new["revision"], cur_rev or 0, base_for_check["revision"] if base_for_check else 0,
                    c.settled_max_rev(sdoc) if sst == "ok" else 0)
        new["revision"] = floor + 1  # 現行より巻き戻さない
        if a.replace or base_for_check is not None:
            new["epoch"] = max(new.get("epoch", 0), base_epoch) + 1  # 明示的な新復旧世代
        else:
            new["epoch"] = max(new.get("epoch", 0), base_epoch)
        new["updated"] = c.iso(c.now())
        quarantined = []
        # 現行（空台帳を含む）・退避・取込の recovery を和集合で保持する（lost_execs/lost_tasks を消さない）
        base_rec = (base_for_check or (cur if st == "ok" else None) or {}).get("recovery")
        imported_rec = new.get("recovery") if isinstance(new.get("recovery"), dict) else None
        _, journal_ends, _ = c.journal_records()
        same_ledger = base_for_check is not None and base_for_check.get("ledger_id") == new.get("ledger_id")
        base_by_id = {t["id"]: t for t in base_for_check["tasks"]} if same_ledger else {}
        for t in new["tasks"]:
            bt = base_by_id.get(t["id"])
            pool = [dict(be) for be in (bt or {}).get("evidence", []) if be.get("kind") == "file"]
            if sst == "ok":  # 台帳が登録を失っていても、確定記録に残る元証拠パスを使う（G-3）
                pool += [dict(x) for x in sdoc["tasks"].get(t["id"], {}).get("evidence", [])]
            for e in t["evidence"]:
                if e.get("kind") != "file":
                    continue
                matched = c.pop_matching_evidence(e, pool)  # eid → op → 内容 の順で一対一に対応させる
                if matched is not None:
                    # 同一台帳への再取込ではローカルの元証拠パス・写し・登録IDを保持し、保護を失わない（P0-06）
                    e["path"] = matched["path"]
                    if matched.get("snapshot"):
                        e["snapshot"] = matched["snapshot"]
                    if matched.get("op") and not e.get("op"):
                        e["op"] = matched["op"]
                    if matched.get("eid") and not e.get("eid"):
                        e["eid"] = matched["eid"]
                    if matched.get("imported"):
                        e["imported"] = True
                    else:
                        e.pop("imported", None)
                else:
                    e["imported"] = True  # 実体の無い取込証拠を verify で区別する
            # 未終了の外部実行（履歴の exec_begin、または永続記録 begin のみ）を持つ作業は、
            # 状態を問わず unknown へ隔離する（restore 側と対称。照合なしの done/再実行を許さない）
            open_ids = [h.get("exec_id") for h in c.open_execs(t)]
            ended_hist = {h.get("exec_id") for h in t.get("history", [])
                          if h.get("kind") in ("exec_end", "exec_stale_end")}
            for eid in c.journal_begin_ids_for_task(t["id"]):
                if eid not in journal_ends and eid not in ended_hist and eid not in open_ids:
                    open_ids.append(eid)
            if open_ids:
                if t.get("legacy_unverified"):
                    raise ChronosError(1, f"未終了の外部実行を持つ旧形式done作業 {t['id']} は取り込めません（何も変更していません）")
                old = t["status"]
                if old != "unknown":
                    t["generation"] += 1
                    t["history"].append({"at": c.iso(c.now()), "rev": new["revision"], "from": old, "to": "unknown",
                                         "by": "import", "why": "import_quarantine(open_exec)"})
                    t["status"], t["lease"], t["handoff"] = "unknown", None, None
                    t["note"] = "import時に未終了の外部実行があった作業。結果物を探して reconcile してください"
                if t["id"] not in quarantined:
                    quarantined.append(t["id"])
            elif t["status"] in ("running", "waiting"):
                old = t["status"]
                t["generation"] += 1
                t["history"].append({"at": c.iso(c.now()), "rev": new["revision"], "from": old, "to": "unknown" if old == "running" else "waiting",
                                     "by": "import", "why": f"import_{old}"})
                if old == "running":
                    t["status"], t["lease"] = "unknown", None
                    t["note"] = "import時に running だった作業。結果物を探して reconcile してください"
                    if t["id"] not in quarantined:
                        quarantined.append(t["id"])
                else:
                    t["handoff"] = None  # 古い引き渡しIDは無効
            elif bak_ids is not None and t["status"] == "ready" and t["id"] in bak_ids:
                # .bak だけから戻す場合、現行の実態は不明。通常の restore と同様に未実行を証明できない ready は隔離する
                t["generation"] += 1
                t["history"].append({"at": c.iso(c.now()), "rev": new["revision"], "from": "ready", "to": "unknown",
                                     "by": "import", "why": "import_quarantine(ready, 現行台帳が読めない)"})
                t["status"], t["lease"], t["handoff"] = "unknown", None, None
                t["note"] = "ledger.json が無く .bak から戻した作業。結果物を探して reconcile してください"
                if t["id"] not in quarantined:
                    quarantined.append(t["id"])
        if a.replace:
            for t in new["tasks"]:
                if t["status"] == "unknown" and t["id"] not in quarantined:
                    quarantined.append(t["id"])
        settled_rec = sdoc.get("recovery") if sst == "ok" and isinstance(sdoc.get("recovery"), dict) else None
        pending_recs = [r for r in (base_rec, imported_rec, settled_rec) if r and r.get("pending")]
        # 実行ロックが欠落し終了の確定が無い実行は、置換を止めず復旧情報へ残す（restore と対称。G-2）
        jconf = c.journal_confirm_ids()
        unproven_execs = [eid_ for eid_, b_ in sorted(c.journal_records()[0].items(), key=lambda kv: str(kv[1].get("at")))
                          if b_.get("ledger_id") == new.get("ledger_id") and eid_ not in jconf
                          and not c.journal_end_confirmed(journal_ends.get(eid_)) and c.exec_liveness(eid_) == "missing"]
        if pending_recs or quarantined or unproven_execs:
            def _union(key):
                out = []
                for r in pending_recs:
                    for x in r.get(key, []):
                        if x not in out:
                            out.append(x)
                return out
            by_id = {t["id"]: t for t in new["tasks"]}
            q_all = _union("quarantined")
            for tid in quarantined:
                if tid not in q_all:
                    q_all.append(tid)
            lost_tasks = _union("lost_tasks")
            q_kept = []
            for tid in q_all:  # 台帳に無い隔離IDは lost_tasks へ移して記録を残す（ack の生存確認対象から外さない）
                if tid in by_id:
                    q_kept.append(tid)
                elif tid not in lost_tasks:
                    lost_tasks.append(tid)
            reconciled = _union("reconciled")
            for r in pending_recs:  # 各 recovery の restored_revision より後の照合記録は引き継ぐ
                for tid in r.get("quarantined", []):
                    t = by_id.get(tid)
                    if t is not None and t["status"] != "unknown" and tid not in reconciled and any(
                            h.get("kind") == "reconcile" and h.get("outcome") in ("done", "not_done")
                            and isinstance(h.get("rev"), int) and h["rev"] > r.get("restored_revision", -1)
                            for h in t.get("history", [])):
                        reconciled.append(tid)
            new["recovery"] = {"pending": True, "at": c.iso(c.now()), "restored_revision": new["revision"] - 1,
                               "quarantined": q_kept, "reconciled": reconciled,
                               "lost_execs": list(dict.fromkeys(_union("lost_execs") + unproven_execs)), "lost_tasks": lost_tasks}
            history_before = c.recovery_resolved_history(base_rec, imported_rec, settled_rec)
            if history_before:  # 解決済みの復旧履歴（解除時刻・理由・個別確認したID）を新しい復旧で消さない（GP-06）
                new["recovery"]["resolved"] = history_before
        else:
            own = c.recovery_resolved_history(imported_rec)
            extra = [r for r in c.recovery_resolved_history(base_rec, settled_rec) if r not in own]
            if extra:  # 現行台帳側にだけ残る解除記録を、置換 import で失わない
                carried_rec = dict(imported_rec) if imported_rec else {"pending": False}
                carried_rec["resolved"] = list(carried_rec.get("resolved", [])) + extra
                new["recovery"] = carried_rec
        # import確定時は import後台帳を .bak にも書く（直後の破損→restore で import前へ巻き戻さない）
        c.write_ledger(new, bak_same=True)
    return {"revision": new["revision"], "message": f"import しました（{len(new['tasks'])}件, rev={new['revision']}, epoch={new['epoch']}）。証拠の実体は戻りません: verify で MISSING を確認してください"
            + (f" 退避: {replaced}" if replaced else "")}


# ---------- 引数 ----------
def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="機械向けJSONで出力")
    rev = argparse.ArgumentParser(add_help=False)
    rev.add_argument("--expect-rev", type=int, default=None, help="revisionが違えば終了コード3")
    ev = argparse.ArgumentParser(add_help=False)
    ev.add_argument("--evidence-file", action="append", help="実在する1バイト以上の通常ファイル（複数可）")
    ev.add_argument("--evidence-text", action="append", help="空白以外10文字以上の証拠テキスト（複数可）")
    ev.add_argument("--evidence", action="append", help="--evidence-text の別名（v1互換）")
    p = argparse.ArgumentParser(description="Chronos-Loop 作業台帳（schema 2）")
    sub = p.add_subparsers(dest="cmd", required=True)
    def mk(name, fn, help_, *parents, expect=True):
        ps = [common] + ([rev] if expect else []) + list(parents)
        sp = sub.add_parser(name, parents=ps, help=help_, description=help_)
        sp.set_defaults(fn=fn); return sp
    mk("init", cmd_init, "台帳を初期化（既にあれば保持）", expect=False)
    s = mk("add", cmd_add, "作業を追加（同じ作業は新規作成しない）")
    s.add_argument("title"); s.add_argument("--owner", default="chatgpt"); s.add_argument("--domain")
    s.add_argument("--role", choices=c.ROLES); s.add_argument("--again", action="store_true", help="done/cancelled済みの同名作業を再追加")
    s.add_argument("--confirm-distinct", action="store_true", help="匿名化された移行済みの作業とは別の作業だと本人が確認した（--why必須）")
    s.add_argument("--why", help="--confirm-distinct の確認内容")
    s = mk("start", cmd_start, "作業を開始（tokenを発行）")
    s.add_argument("id"); s.add_argument("--role", choices=c.ROLES); s.add_argument("--lease-min", type=int, default=30)
    s.add_argument("--new-approach", help="3回失敗後の再開に必要な新しい方法")
    s = mk("renew", cmd_renew, "リースを延長"); s.add_argument("id"); s.add_argument("--token", required=True); s.add_argument("--lease-min", type=int, default=30)
    s = mk("wait", cmd_wait, "結果待ち/引き渡し中にする")
    s.add_argument("id"); s.add_argument("--token"); s.add_argument("--generation", type=int); s.add_argument("--why")
    s = mk("fail", cmd_fail, "失敗として記録")
    s.add_argument("id"); s.add_argument("--token"); s.add_argument("--generation", type=int); s.add_argument("--why")
    s.add_argument("--handoff-id", help="waiting からの返却時に引き渡しIDを照合")
    s.add_argument("--manual-confirm", action="store_true", help="waiting からの識別子なし手動受領を明示確認（--why必須）")
    s = mk("done", cmd_done, "証拠付きで完了", ev)
    s.add_argument("id"); s.add_argument("--token"); s.add_argument("--generation", type=int); s.add_argument("--why")
    s.add_argument("--handoff-id", help="waiting からの返却時に引き渡しIDを照合")
    s.add_argument("--manual-confirm", action="store_true", help="waiting からの識別子なし手動受領を明示確認（--why必須）")
    s = mk("reconcile", cmd_reconcile, "unknown を三値で照合", ev)
    s.add_argument("id"); s.add_argument("--outcome", required=True, choices=["done", "not_done", "unknown"]); s.add_argument("--why")
    s.add_argument("--confirm-exec-ended", action="store_true", help="ロック欠落の未終了実行が終了済みであることを本人が確認（--why必須）")
    s.add_argument("--confirmed-by", help="not_done: 外部操作が成立していないと確認した人（外部実行を伴う作業では必須。根拠は --evidence-file/--evidence-text）")
    s = mk("cancel", cmd_cancel, "取り消し"); s.add_argument("id"); s.add_argument("--why")
    s.add_argument("--confirm-exec-ended", action="store_true", help="ロック欠落の未終了実行が終了済みであることを本人が確認（--why必須）")
    s = mk("retry", cmd_retry, "failed/waiting を ready に戻す"); s.add_argument("id"); s.add_argument("--new-approach")
    s = mk("recovery-ack", cmd_recovery_ack, "restore 後の未確定操作を照合済みにする"); s.add_argument("--why")
    s.add_argument("--confirm-lost-exec", action="append", metavar="ID", help="実行ロックが無く終了を確認できない実行を、終了確認済みとして個別に確認（複数可）")
    s.add_argument("--confirm-lost-task", action="append", metavar="ID", help="台帳へ戻らなかった消失作業を、結果物の有無を確認済みとして個別に確認（複数可）")
    s = mk("list", cmd_list, "一覧"); s.add_argument("--status", choices=c.STATUSES)
    s = mk("show", cmd_show, "1件の詳細"); s.add_argument("id")
    s = mk("verify", cmd_verify, "証拠の実在とsha256を再照合"); s.add_argument("id", nargs="?")
    mk("migrate", cmd_migrate, "v1台帳をschema 2へ移行", expect=False)
    s = mk("restore", cmd_restore, "破損時に .bak から復元（実行権は戻さない）", expect=False); s.add_argument("--from-backup", action="store_true")
    s = mk("export", cmd_export, "台帳をsha256付きJSONで書き出す（実行権は含めない）"); s.add_argument("--out")
    s = mk("import", cmd_import, "exportファイルを取り込む"); s.add_argument("file"); s.add_argument("--replace", action="store_true", help="現行台帳を退避して置換（本人承認が必要）")
    return p

# 台帳を書き換えうるコマンド。入力検査などで拒否される場合でも、期限切れ回収の事実は先に独立して確定させる（T18）
REWRITE_CMDS = {"add", "start", "renew", "wait", "done", "fail", "reconcile", "cancel", "retry", "recovery-ack", "import"}

def _run(a):
    if a.cmd in ("start", "renew"):
        _lease_expiry(a.lease_min)
    if a.cmd in REWRITE_CMDS:
        c.flush_expiry()
    return a.fn(a)

def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        with c.command_budget():  # コマンド全体で複数ロックの待ちを合計9.5秒に制限する（P1-01）
            res = _run(a)
        code = res.get("code", 0)
        ok, err = code == 0, False
    except ChronosError as e:
        res, code, ok, err = {"message": e.msg}, e.code, False, True
    except ValueError as e:  # validate 失敗（書込み前の内部検査）
        res, code, ok, err = {"message": f"内部検証エラー: {e}"}, 2, False, True
    except OSError as e:
        res, code, ok, err = {"message": f"I/Oエラー: {e}"}, 5, False, True
    if a.json:
        out = {"ok": ok, "code": code, "revision": res.get("revision"), "message": res["message"]}
        if res.get("extra"):
            out.update(res["extra"])
        t = res.get("task")
        if t is not None:
            out["task"] = public_task(t, keep_lease=bool(res.get("issued")))  # tokenを返すのは start の発行時だけ
        if "tasks" in res:
            out["tasks"] = [public_task(x) for x in res["tasks"]]
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(res["message"], file=sys.stderr if err else sys.stdout)
    return code

if __name__ == "__main__":
    sys.exit(main())
