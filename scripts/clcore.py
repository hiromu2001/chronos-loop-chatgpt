"""Chronos-Loop コア: パス解決・検証・原子的保存・プロセス間ロック・証拠確認（標準ライブラリのみ）。"""
import sys
sys.dont_write_bytecode = True  # 診断（--check）等が通常起動でも .pyc を書かないようにする

import contextlib, errno, hashlib, json, os, re, shutil, stat, tempfile, time, unicodedata, uuid  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from pathlib import Path  # noqa: E402

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = 2
STATUSES = ("ready", "running", "waiting", "unknown", "done", "failed", "cancelled")
ACTIVE = ("ready", "running", "waiting", "unknown")
ROLES = ("design", "implement", "review")
# ロック待ちの上限。プロセス起動・終了を含めて「10秒以内に終了コード4」（T05）を保証するため、待ちは9.5秒で打ち切る
LOCK_TIMEOUT = 9.5
FAKE_EVIDENCE = {"false", "true", "none", "null", "nil", "0", "1", "no", "yes", "n/a", "na", "-",
                 "todo", "tbd", "なし", "未", "済", "ok"}
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
V1_KEYS = {"id", "title", "owner", "status", "created", "started", "finished", "evidence"}
V1_STATUSES = ("ready", "running", "done")


class ChronosError(Exception):
    """code: 1=入力/遷移/証拠の拒否 2=未初期化・破損 3=競合 4=ロック待ち時間切れ
    5=置換済みだが永続化(fsync)を確認できない／I/O失敗"""
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code, self.msg = code, msg


# ---------- パス・時刻 ----------
def private_dir():
    env = os.environ.get("CHRONOS_PRIVATE_DIR")
    return Path(env).resolve() if env else ROOT / "private"

def ledger_path(): return private_dir() / "ledger.json"
def bak_path(): return private_dir() / "ledger.json.bak"
def lock_path(): return private_dir() / "ledger.lock"
def evidence_dir(): return private_dir() / "evidence"
def handoff_dir(): return private_dir() / "handoff"
def exec_dir(): return private_dir() / "exec"

def ensure_private():
    d = private_dir()
    if not d.exists():
        d.mkdir(parents=True, mode=0o700)
    return d

def protected_paths():
    """export先・証拠として指定できない保護対象（台帳・退避・ロック・設定・鍵・分野設定）。"""
    p = private_dir()
    names = ("ledger.json", "ledger.json.bak", "ledger.lock", "settings.json", "settings.lock",
             "settings.key", "domains.local.json", "settled.json")
    return [p / n for n in names]

ROOT_PUBLIC_FILES = {".gitignore", ".publiccheck-allow", "AGENTS.md", "DESIGN_V2.md",
                     "INSTALL_FOR_CHATGPT.md", "LICENSE", "README.md"}

def is_protected_target(path):
    """path（未作成でもよい）が保護対象か。シンボリックリンクは解決して判定する。
    private/ 配下は原則すべて保護する（台帳・設定・鍵・証拠・引き渡し・実行記録・模擬仕様・
    一時ファイル・任意の私的ファイル。内部利用はこの判定を通さない経路だけに限る）。
    リポジトリ直下の公開文書と scripts/tests/templates/examples/.git 配下、既定の private/ も保護する。"""
    try:
        rp = Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return True
    pd = private_dir().resolve()
    if rp == pd or pd in rp.parents:
        return True
    root = ROOT.resolve()
    if rp == root:
        return True
    if rp.parent == root and rp.name in ROOT_PUBLIC_FILES:
        return True
    for sub in ("scripts", "tests", "templates", "examples", ".git", "private"):
        base = (root / sub).resolve()
        if rp == base or base in rp.parents:
            return True
    if re.match(r"^\..*\.tmp$", rp.name):  # 原子的書込みの一時ファイル名（.ledger.*.tmp 等）
        return True
    return False

def is_registered_evidence(path, data):
    """path（解決後）が台帳に登録済みの file 証拠のいずれかと一致するか。"""
    try:
        rp = Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return True
    for t in (data or {}).get("tasks", []):
        for e in t.get("evidence", []):
            if e.get("kind") != "file":
                continue
            for key in ("path", "snapshot"):
                if not e.get(key):
                    continue
                ep = evidence_real_path({"path": e[key]})
                if ep is None:
                    continue
                with contextlib.suppress(OSError, RuntimeError):
                    if rp == ep.resolve():
                        return True
    # 台帳（本体・.bak）が登録を失っていても、ローカルの確定記録に残る元証拠・写しは保護する（G-1/G-3）
    for ep in settled_evidence_paths():
        if ep is None:
            return True  # 確定記録を読めないときは、保護対象かを否定できない
        with contextlib.suppress(OSError, RuntimeError):
            if rp == ep.resolve():
                return True
    return False

def now():
    """UTC現在時刻。時刻注入は CHRONOS_TEST=1 のときだけ有効。"""
    if os.environ.get("CHRONOS_TEST") == "1" and os.environ.get("CHRONOS_NOW"):
        return parse_ts(os.environ["CHRONOS_NOW"])
    return datetime.now(timezone.utc)

def iso(dt): return dt.astimezone(timezone.utc).isoformat(timespec="seconds")

def parse_ts(s):
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

def utc_stamp(): return now().strftime("%Y%m%dT%H%M%SZ")

def unique_path(path):
    p, n = Path(path), 1
    while p.exists():
        p = p.with_name(f"{Path(path).stem}-{n}{Path(path).suffix}"); n += 1
    return p


# ---------- 正規化 ----------
def norm(s): return " ".join(unicodedata.normalize("NFKC", s or "").casefold().split())
def legacy_key(title, domain): return norm(title) + "|" + norm(domain)


def make_key(title, domain):
    """Canonical pair encoding. It contains no literal pipe, unlike v2 legacy keys."""
    return json.dumps([norm(title), norm(domain)], ensure_ascii=False,
                      separators=(",", ":")).replace("|", "\\u007c")


def task_key(task):
    """Derive identity, never split or compare an ambiguous legacy stored key."""
    return make_key(task["title"], task.get("domain"))


def valid_task_key(task):
    return task["key"] in (task_key(task), legacy_key(task["title"], task.get("domain")))

def new_id(): return uuid.uuid4().hex[:8]

def check_id(tid):
    """保存ファイル名に使うIDの形式検証（外部由来のIDを信用しない）。"""
    if not isinstance(tid, str) or not ID_RE.match(tid):
        raise ChronosError(1, f"作業IDの形式が不正です（英数字・_・- のみ、先頭は英数字、64文字以内）: {str(tid)[:40]!r}")
    return tid

def inside(base, path):
    """path（解決後）が base（解決後）の直下以下にあるか。"""
    try:
        b, p = Path(base).resolve(), Path(path).resolve()
    except (OSError, RuntimeError):
        return False
    return p == b or b in p.parents


# ---------- 検証 ----------
def _req(cond, msg):
    if not cond:
        raise ValueError(msg)

def _isint(x): return isinstance(x, int) and not isinstance(x, bool)

def validate_evidence_entry(e):
    _req(isinstance(e, dict) and e.get("kind") in ("file", "legacy"), "evidence.kind 不正")
    if e["kind"] == "file":
        _req(isinstance(e.get("path"), str) and e["path"], "file証拠.path 不正")
        _req(isinstance(e.get("sha256"), str) and SHA_RE.match(e["sha256"]), "file証拠.sha256 不正")
        _req(_isint(e.get("size")) and e["size"] >= 1, "file証拠.size 不正")
        pp = Path(e["path"])
        _req(pp.is_absolute() or ".." not in pp.parts, "file証拠.path に .. を含む相対パス")
        _req(e.get("imported") in (None, True), "file証拠.imported 不正")
        _req(e.get("op") is None or (isinstance(e["op"], str) and ID_RE.match(e["op"]) is not None), "file証拠.op（登録操作ID）不正")
        _req(e.get("eid") is None or (isinstance(e["eid"], str) and ID_RE.match(e["eid"]) is not None), "file証拠.eid（証拠ID）不正")
        if e.get("snapshot") is not None:
            sp = e["snapshot"]
            _req(isinstance(sp, str) and sp and (Path(sp).is_absolute() or ".." not in Path(sp).parts), "file証拠.snapshot 不正")
    else:
        _req(isinstance(e.get("text"), str), "legacy証拠不正")
        _req(e.get("verified") is False, "legacy証拠は未検証(verified=false)のみ")

HIST_KINDS = ("exec_begin", "exec_end", "exec_stale_end", "reconcile")

def _validate_history_entry(h):
    """履歴の既知フィールドの型を厳密に検証する（bool を整数扱いしない。型混同で承認・実行照合を迂回させない）。"""
    def opt(key, ok, msg):
        if key in h:
            _req(ok(h[key]), f"history.{key} {msg}")
    opt("from", lambda v: v is None or v in STATUSES, "列挙外")
    for k in ("rev", "generation", "epoch", "bound_epoch", "current_epoch", "current_generation",
              "prompt_bytes", "out_bytes", "na_attempts", "na_for_gen"):
        opt(k, lambda v: _isint(v) and v >= 0, "は0以上の整数が必要")
    opt("rc", _isint, "は整数が必要")
    opt("timeout", lambda v: (isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0),
        "は0以上の数値が必要")
    for k in ("by", "why", "ledger_id", "cli", "outcome", "reason", "new_approach", "na_key", "liveness"):
        opt(k, lambda v: isinstance(v, str), "は文字列が必要")
    opt("kind", lambda v: v in HIST_KINDS, "列挙外")
    opt("role", lambda v: v is None or v in ROLES, "列挙外")
    for k in ("exec_id", "na_id", "na_consumed"):
        opt(k, lambda v: isinstance(v, str) and ID_RE.match(v) is not None, "の形式が不正")
    for k in ("exe_sha256", "prompt_sha256", "out_sha256"):
        opt(k, lambda v: isinstance(v, str) and SHA_RE.match(v) is not None, "の形式が不正")
    opt("basis_generation", lambda v: _isint(v) and v >= 0, "は0以上の整数が必要")
    for k in ("confirmed_at", "confirmed_by"):
        opt(k, lambda v: isinstance(v, str), "は文字列が必要")
    opt("basis_task", lambda v: isinstance(v, str) and ID_RE.match(v) is not None, "の形式が不正")
    for k in ("distinct_from", "basis_exec_ids", "basis_evidence"):
        opt(k, lambda v: isinstance(v, list) and all(isinstance(x, str) and ID_RE.match(x) for x in v), "はID文字列の配列が必要")
    for k in ("simulation", "stale", "exec_ended_confirmed", "restored", "not_performed_confirmed"):
        opt(k, lambda v: isinstance(v, bool), "は真偽値が必要")
    opt("argv", lambda v: isinstance(v, list) and all(isinstance(x, str) for x in v),
        "は文字列の配列が必要")
    opt("na_revoked", lambda v: isinstance(v, list)
        and all(isinstance(x, str) and ID_RE.match(x) for x in v), "はID文字列の配列が必要")

def _validate_recovery_confirmed(lc, label):
    """復旧時に個別確認したID。{"execs":[実行ID], "tasks":[作業ID]} だけを認める（GP-06）。"""
    if lc is None:
        return
    _req(isinstance(lc, dict) and set(lc) <= {"execs", "tasks"}, f"{label} 不正")
    for k in ("execs", "tasks"):
        _req(isinstance(lc.get(k, []), list) and all(isinstance(x, str) and ID_RE.match(x) for x in lc.get(k, [])), f"{label}.{k} 不正")

RECOVERY_SUMMARY_KEYS = ("at", "restored_revision", "cleared", "why", "quarantined", "reconciled", "lost_execs", "lost_tasks", "lost_confirmed")

def recovery_resolved_history(*recs):
    """解決済みの復旧履歴（未解決の pending と分離して持つ）。新しい復旧操作（restore/import）が recovery を作り直しても、
    過去の解除記録（解除時刻・理由・個別確認したID）を消さないために使う（GP-06）。重複は取り除く。"""
    out, seen = [], set()
    def push(row):
        k = json.dumps(row, sort_keys=True, ensure_ascii=False)
        if k not in seen:
            seen.add(k); out.append(row)
    for r in recs:
        if not isinstance(r, dict):
            continue
        for row in r.get("resolved", []) or []:
            if isinstance(row, dict):
                push(json.loads(json.dumps(row)))
        if not r.get("pending") and r.get("cleared"):
            push({k: json.loads(json.dumps(r[k])) for k in RECOVERY_SUMMARY_KEYS if k in r})
    return out

def validate(d):
    _req(isinstance(d, dict), "ルートがオブジェクトではない")
    _req(d.get("schema") == SCHEMA, "schema が 2 ではない")
    _req(isinstance(d.get("ledger_id"), str) and d["ledger_id"], "ledger_id 不正")
    _req(_isint(d.get("revision")) and d["revision"] >= 0, "revision 不正")
    _req(isinstance(d.get("updated"), str), "updated 不正")
    _req(isinstance(d.get("tasks"), list), "tasks 不正")
    _req(d.get("epoch", 0) is not None and _isint(d.get("epoch", 0)) and d.get("epoch", 0) >= 0, "epoch 不正")
    rec = d.get("recovery")
    if rec is not None:
        _req(isinstance(rec, dict) and isinstance(rec.get("pending"), bool)
             and isinstance(rec.get("quarantined", []), list)
             and all(isinstance(x, str) and ID_RE.match(x) for x in rec.get("quarantined", []))
             and isinstance(rec.get("reconciled", []), list)
             and all(isinstance(x, str) and ID_RE.match(x) for x in rec.get("reconciled", [])), "recovery 不正")
        if "restored_revision" in rec:
            _req(_isint(rec["restored_revision"]) and rec["restored_revision"] >= 0, "recovery.restored_revision 不正")
        for lk in ("lost_execs", "lost_tasks"):
            if lk in rec:
                _req(isinstance(rec[lk], list) and all(isinstance(x, str) and ID_RE.match(x) for x in rec[lk]), f"recovery.{lk} 不正")
        for sk in ("at", "why", "cleared"):
            if sk in rec:
                _req(isinstance(rec[sk], str), f"recovery.{sk} 不正")
        _validate_recovery_confirmed(rec.get("lost_confirmed"), "recovery.lost_confirmed")
        if "resolved" in rec:
            _req(isinstance(rec["resolved"], list), "recovery.resolved 不正")
            for r_ in rec["resolved"]:
                _req(isinstance(r_, dict), "recovery.resolved の要素不正")
                for lk in ("quarantined", "reconciled", "lost_execs", "lost_tasks"):
                    if lk in r_:
                        _req(isinstance(r_[lk], list) and all(isinstance(x, str) and ID_RE.match(x) for x in r_[lk]), f"recovery.resolved.{lk} 不正")
                for sk in ("at", "why", "cleared"):
                    if sk in r_:
                        _req(isinstance(r_[sk], str), f"recovery.resolved.{sk} 不正")
                if "restored_revision" in r_:
                    _req(_isint(r_["restored_revision"]) and r_["restored_revision"] >= 0, "recovery.resolved.restored_revision 不正")
                _validate_recovery_confirmed(r_.get("lost_confirmed"), "recovery.resolved.lost_confirmed")
    seen = set()
    active_keys = set()
    for t in d["tasks"]:
        _req(isinstance(t, dict), "task がオブジェクトではない")
        for k, ty in (("id", str), ("key", str), ("title", str), ("owner", str), ("status", str),
                      ("generation", int), ("attempts", int), ("evidence", list), ("history", list), ("note", str)):
            _req(isinstance(t.get(k), ty) and not isinstance(t.get(k), bool), f"task.{k} 不正")
        _req(ID_RE.match(t["id"]) is not None, "task.id の形式が不正")
        _req(t["id"] not in seen, "id 重複"); seen.add(t["id"])
        _req(t["status"] in STATUSES, "status 列挙外")
        _req(t.get("domain") is None or isinstance(t["domain"], str), "domain 不正")
        _req(t.get("role") in (None,) + ROLES, "role 列挙外")
        _req(valid_task_key(t), "task.key が title/domain の正規化と一致しません")
        if t["status"] in ACTIVE:
            _req(task_key(t) not in active_keys, "同一活動キーの稼働タスクが重複しています")
            active_keys.add(task_key(t))
        _req(t["generation"] >= 0 and t["attempts"] >= 0, "数値が負")
        _req(t.get("legacy_unverified") in (None, True), "legacy_unverified 不正")
        lease = t.get("lease", "missing")
        if t["status"] == "running":
            _req(isinstance(lease, dict) and all(isinstance(lease.get(k), str) for k in ("token", "holder", "expires")), "running の lease 不正")
            parse_ts(lease["expires"])
        else:
            _req(lease is None, "running 以外の lease は null")
        ho = t.get("handoff")
        if t["status"] == "waiting":
            if ho is not None:
                _req(isinstance(ho, dict) and isinstance(ho.get("id"), str) and ID_RE.match(ho["id"])
                     and _isint(ho.get("generation")) and ho["generation"] == t["generation"]
                     and (ho.get("token_sha256") is None or isinstance(ho.get("token_sha256"), str)), "handoff 不正")
                if ho.get("path") is not None:
                    _req(isinstance(ho["path"], str) and not Path(ho["path"]).is_absolute()
                         and ".." not in Path(ho["path"]).parts, "handoff.path 不正")
        else:
            _req(ho is None, "waiting 以外の handoff は null")
        eids = [e["eid"] for e in t["evidence"] if isinstance(e, dict) and e.get("kind") == "file" and isinstance(e.get("eid"), str) and e["eid"]]
        _req(len(eids) == len(set(eids)), "file証拠.eid が作業内で重複しています")
        for e in t["evidence"]:
            validate_evidence_entry(e)
            if e["kind"] == "legacy":
                _req(t.get("legacy_unverified") is True, "legacy証拠はv1移行の未検証doneにだけ許される")
        if t["status"] == "done":
            _req(len(t["evidence"]) > 0 or t.get("legacy_unverified") is True, "done なのに証拠が無い")
        if t.get("legacy_unverified"):
            _req(t["status"] == "done", "legacy_unverified は done にだけ許される")
        for h in t["history"]:
            _req(isinstance(h, dict) and isinstance(h.get("at"), str) and isinstance(h.get("to"), str), "history 不正")
            _req(h["to"] in STATUSES, "history.to 列挙外")
            _validate_history_entry(h)


def validate_v1(obj):
    """v1台帳として厳密に認める条件。満たさなければ ValueError（読み飛ばさない）。"""
    _req(isinstance(obj, dict) and set(obj) == {"tasks"} and isinstance(obj["tasks"], list), "v1のトップレベルは {tasks:[...]} のみ")
    seen = set()
    for i, o in enumerate(obj["tasks"]):
        _req(isinstance(o, dict), f"tasks[{i}] がオブジェクトではない")
        _req(set(o) <= V1_KEYS, f"tasks[{i}] にv1に無い要素: {sorted(set(o) - V1_KEYS)}")
        _req(isinstance(o.get("title"), str) and o["title"].strip(), f"tasks[{i}].title 不正")
        _req("status" in o and o.get("status") in V1_STATUSES, f"tasks[{i}].status が欠落またはv1の既知状態ではない: {o.get('status')!r}")
        _req(o.get("owner", "chatgpt") is not None and isinstance(o.get("owner", "chatgpt"), str), f"tasks[{i}].owner 不正")
        _req(o.get("evidence") is None or isinstance(o.get("evidence"), str), f"tasks[{i}].evidence 不正")
        for k in ("created", "started", "finished"):
            _req(o.get(k) is None or isinstance(o.get(k), str), f"tasks[{i}].{k} 不正")
        if "id" in o:
            _req(isinstance(o["id"], str), f"tasks[{i}].id 不正")
            _req(o["id"] not in seen, f"tasks[{i}].id 重複")
            seen.add(o["id"])


def new_ledger():
    return {"schema": SCHEMA, "ledger_id": str(uuid.uuid4()), "revision": 0, "epoch": 0,
            "updated": iso(now()), "tasks": []}


# ---------- 読み込み（状態分類） ----------
def load_state():
    """('ok'|'v1'|'missing'|'missing_bak'|'corrupt', data_or_reason)"""
    p, b = ledger_path(), bak_path()
    if not p.exists():
        return ("missing_bak" if b.exists() else "missing"), None
    try:
        obj = json.loads(p.read_bytes().decode("utf-8"))
    except (ValueError, UnicodeDecodeError, OSError) as e:
        return "corrupt", f"JSONとして読めない: {e}"
    if isinstance(obj, dict) and "schema" not in obj and "tasks" in obj:
        try:
            validate_v1(obj)
        except ValueError as e:
            return "corrupt", f"v1形式として不正（読み飛ばしません）: {e}"
        return "v1", obj
    try:
        validate(obj)
    except (ValueError, KeyError, TypeError) as e:
        return "corrupt", f"スキーマ違反: {e}"
    return "ok", obj

def state_error(st, info):
    if st == "missing":
        return ChronosError(2, "未初期化: python3 scripts/setup_chatgpt.py を実行してください")
    if st == "missing_bak":
        return ChronosError(2, "異常: ledger.json が無く .bak だけ残っています。自動作成しません。ledger.py restore --from-backup を使ってください")
    if st == "v1":
        return ChronosError(2, "v1台帳です。ledger.py migrate（または setup）で移行してください")
    return ChronosError(2, f"台帳が破損しています（{info}）。何も書き換えていません。ledger.py restore --from-backup を使ってください")


# ---------- ロック ----------
_BUDGET_DEADLINE = None  # 単調時計。コマンド全体（複数ロックの合計）で共有する待ち期限（P1-01）

@contextlib.contextmanager
def command_budget(seconds=None):
    """この区間のロック待ちの合計を共有期限（単調時計）で制限する。入れ子では早い方の期限が勝つ。"""
    global _BUDGET_DEADLINE
    prev = _BUDGET_DEADLINE
    new = time.monotonic() + (LOCK_TIMEOUT if seconds is None else seconds)
    _BUDGET_DEADLINE = new if prev is None else min(prev, new)
    try:
        yield
    finally:
        _BUDGET_DEADLINE = prev

@contextlib.contextmanager
def lock(exclusive=True, path=None):
    if fcntl is None:
        if exclusive:
            raise ChronosError(1, "未対応環境: fcntl が無いため書き換え系コマンドは使えません")
        yield; return
    lp = Path(path) if path else lock_path()
    if exclusive:
        ensure_private()
        f = open(lp, "a+")
    else:
        if not lp.exists():
            yield; return
        try:
            f = open(lp, "rb")  # 読み取りロックはファイルを新規作成しない
        except FileNotFoundError:
            yield; return
    try:
        deadline = time.monotonic() + LOCK_TIMEOUT
        if _BUDGET_DEADLINE is not None:
            deadline = min(deadline, _BUDGET_DEADLINE)
        flag = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        while True:
            try:
                fcntl.flock(f, flag | fcntl.LOCK_NB); break
            except OSError:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise ChronosError(4, "ロック待ちが9.5秒を超えました（他のプロセスが使用中）")
                time.sleep(min(0.05, rem))
        yield
    finally:
        f.close()


# ---------- 外部実行中ロック・未終了exec判定 ----------
def exec_lock_path(exec_id):
    check_id(exec_id)
    return safe_child(exec_dir(), f"{exec_id}.lock")

def open_execs(t, generation=None):
    """対応する exec_end / exec_stale_end が無い exec_begin のリストを返す。"""
    hist_list = t.get("history") or []
    begins = [h for h in hist_list if h.get("kind") == "exec_begin"
              and (generation is None or h.get("generation") == generation)]
    ended_ids = {h.get("exec_id") for h in hist_list
                 if h.get("kind") in ("exec_end", "exec_stale_end") and h.get("exec_id")}
    # exec_id の無い旧形式（テスト互換）の件数対応
    legacy_ended_by_gen = {}
    for h in hist_list:
        if h.get("kind") in ("exec_end", "exec_stale_end") and not h.get("exec_id"):
            g = h.get("generation")
            legacy_ended_by_gen[g] = legacy_ended_by_gen.get(g, 0) + 1
    out = []
    for b in begins:
        eid = b.get("exec_id")
        if eid:
            if eid not in ended_ids:
                out.append(b)
        else:
            g = b.get("generation")
            if legacy_ended_by_gen.get(g, 0) > 0:
                legacy_ended_by_gen[g] -= 1
            else:
                out.append(b)
    return out

def exec_liveness(exec_id):
    """実行ロックの状態を4値で返す（P0-01/P0-02）。
    'alive'（保持者あり＝子孫を含む外部処理が生存）/ 'dead'（ロックファイルがあり保持者なし）/
    'missing'（ロックファイルなし）/ 'unreadable'（読取不能・リンク・不正ID等。生存を否定できない）。"""
    if not exec_id or not isinstance(exec_id, str) or not ID_RE.match(exec_id):
        return "unreadable"
    if fcntl is None:
        return "missing"
    ed = exec_dir()
    if ed.is_symlink():
        return "unreadable"
    if not ed.is_dir():
        return "missing"
    p = ed / f"{exec_id}.lock"
    try:
        st = os.lstat(str(p))
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return "unreadable"
    try:
        fd = os.open(str(p), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return "unreadable"
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            return "alive" if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES) else "unreadable"
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        return "dead"
    finally:
        os.close(fd)

def is_exec_alive(exec_id):
    """生存中、または生存を否定できない（読取不能）とき True。『確認不能は生存側』に倒す。"""
    return exec_liveness(exec_id) in ("alive", "unreadable")

def all_exec_lock_ids():
    """exec/ 直下にある実行ロックの exec_id 一覧（台帳に無い実行も含む）。"""
    ed = exec_dir()
    if ed.is_symlink() or not ed.is_dir():
        return []
    return sorted(p.name[:-5] for p in ed.iterdir() if p.name.endswith(".lock") and ID_RE.match(p.name[:-5] or "-"))

def assert_no_live_exec_locks():
    """台帳を置換する操作（restore/import）の前提: 生存中・生存確認不能の外部実行が1つも無いこと。"""
    ed = exec_dir()
    if ed.is_symlink():
        raise ChronosError(3, "exec/ がシンボリックリンクのため生存確認できません。台帳を置換しません")
    for eid in all_exec_lock_ids():
        lv = exec_liveness(eid)
        if lv in ("alive", "unreadable"):
            raise ChronosError(3, "外部CLIが実行中（または生存を確認できない実行がある）ため、台帳を置換できません。"
                                  f"完了またはタイムアウトを待ってください（台帳は変更していません）: {eid}")
    begins, ends, bad = journal_records()
    if bad:
        raise ChronosError(3, "外部実行の永続記録を読めないため、生存を確認できません。台帳を置換しません")
    for eid in begins:
        if eid not in ends and exec_liveness(eid) in ("alive", "unreadable"):
            raise ChronosError(3, "未終了の外部実行が生存中（または確認不能）のため、台帳を置換できません。"
                                  f"完了またはタイムアウトを待ってください（台帳は変更していません）: {eid}")


# ---------- 外部実行の永続記録（台帳の置換・復旧から独立。P0-02） ----------
def journal_path(kind, exec_id):
    check_id(exec_id)
    return safe_child(exec_dir(), f"{kind}-{exec_id}.json")

def journal_write(kind, exec_id, payload):
    """exec/ 直下へ排他的に新規作成する（上書きしない）。kind: begin / end。"""
    ensure_private()
    atomic_write_new_text(journal_path(kind, exec_id), json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")

def journal_records():
    """({exec_id: begin記録}, {exec_id: end記録}, 読めなかった記録数)。"""
    begins, ends, bad = {}, {}, 0
    ed = exec_dir()
    if ed.is_symlink() or not ed.is_dir():
        return begins, ends, bad
    for p in sorted(ed.iterdir()):
        for kind, dst in (("begin-", begins), ("end-", ends)):
            if p.name.startswith(kind) and p.suffix == ".json":
                try:
                    if p.is_symlink() or not p.is_file():
                        raise ValueError("not a regular file")
                    rec = json.loads(p.read_bytes().decode("utf-8"))
                    eid = rec["exec_id"]
                    if not (isinstance(eid, str) and ID_RE.match(eid)) or p.name != f"{kind}{eid}.json":
                        raise ValueError("bad exec_id")
                    dst[eid] = rec
                except (OSError, ValueError, KeyError, TypeError, UnicodeDecodeError):
                    bad += 1
    return begins, ends, bad


def journal_begin_ids_for_task(task_id):
    """永続的な実行開始記録のうち、この作業のもの（台帳履歴から消えていても残る）。{exec_id: begin記録}"""
    begins, _, _ = journal_records()
    return {eid: b for eid, b in begins.items() if b.get("task") == task_id}


UNCONFIRMED_OUTCOMES = ("timeout", "unconfirmed_alive", "restored_final")  # 終了の確定を意味しない結果

def journal_end_confirmed(rec):
    """永続的な終了記録が『外部処理の終了を確認できた』ことを示すか（timeout・終了確認不能は別。G-2）。"""
    if not isinstance(rec, dict):
        return False
    if "ended_confirmed" in rec:
        return rec["ended_confirmed"] is True
    return rec.get("outcome") not in UNCONFIRMED_OUTCOMES

def journal_confirm_ids():
    """本人が終了を個別確認した実行ID（private/exec/confirm-<id>.json）。"""
    out = set()
    ed = exec_dir()
    if ed.is_symlink() or not ed.is_dir():
        return out
    for p in ed.iterdir():
        if p.name.startswith("confirm-") and p.suffix == ".json":
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                rec = json.loads(p.read_bytes().decode("utf-8"))
                eid = rec["exec_id"]
                if isinstance(eid, str) and ID_RE.match(eid) and p.name == f"confirm-{eid}.json":
                    out.add(eid)
            except (OSError, ValueError, KeyError, TypeError, UnicodeDecodeError):
                continue
    return out

def exec_end_proven(t, eid, ends_j=None, confirms=None):
    """exec_id の実行について『終了した』と言える根拠があるか。timeout・終了確認不能の exec_end は根拠にならず、
    後からロックが失われても『結果不明』と『終了の確定』を取り違えない（G-2）。"""
    if ends_j is None:
        _, ends_j, _ = journal_records()
    if confirms is None:
        confirms = journal_confirm_ids()
    if eid in confirms:
        return True
    for h in (t or {}).get("history") or []:
        if h.get("exec_id") == eid and h.get("kind") in ("exec_end", "exec_stale_end"):
            if h.get("exec_ended_confirmed") is True or h.get("liveness") == "dead":
                return True
            if h.get("outcome") not in UNCONFIRMED_OUTCOMES:
                return True
    return eid in ends_j and journal_end_confirmed(ends_j[eid])


# ---------- 証拠登録操作の永続記録（P0-03: 強制終了後に『保存しただけ／登録済み／結果不明』を識別する） ----------
REG_STATES = ("intent", "created", "committing", "committed", "aborted")

def reg_path(op):
    check_id(op)
    return safe_child(exec_dir(), f"reg-{op}.json")

def reg_write(op, rec, new=False):
    ensure_private()
    text = json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n"
    (atomic_write_new_text if new else atomic_write_text)(reg_path(op), text)

def reg_set_state(op, state, **extra):
    """登録操作の状態を更新（置換）。失敗は呼び出し側へ伝える。"""
    p = reg_path(op)
    rec = json.loads(p.read_bytes().decode("utf-8"))
    rec.update(state=state, **extra)
    reg_write(op, rec)

def reg_records():
    """({op: 記録}, 読めなかった記録数)"""
    out, bad = {}, 0
    ed = exec_dir()
    if ed.is_symlink() or not ed.is_dir():
        return out, bad
    for p in sorted(ed.iterdir()):
        if p.name.startswith("reg-") and p.suffix == ".json":
            try:
                if p.is_symlink() or not p.is_file():
                    raise ValueError("not a regular file")
                rec = json.loads(p.read_bytes().decode("utf-8"))
                op = rec["op"]
                if not (isinstance(op, str) and ID_RE.match(op)) or p.name != f"reg-{op}.json" or rec.get("state") not in REG_STATES:
                    raise ValueError("bad reg")
                out[op] = rec
            except (OSError, ValueError, KeyError, TypeError, UnicodeDecodeError):
                bad += 1
    return out, bad


# ---------- 原子的保存 ----------
def _fsync_dir(d):
    """ディレクトリの同期。失敗は握りつぶさない（FSが非対応を明示する errno だけ許容）。"""
    try:
        fd = os.open(str(d), os.O_RDONLY)
    except OSError as e:
        if os.name == "nt":
            return
        raise ChronosError(5, f"ディレクトリを開けず永続化を確認できません: {e}")
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in (errno.EINVAL, errno.ENOTSUP, errno.ENOSYS):
            raise ChronosError(5, f"置換は完了しましたが、ディレクトリ同期に失敗し永続化を確認できません: {e}")
    finally:
        os.close(fd)

def atomic_write_bytes(path, raw, mode=0o600):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw); f.flush(); os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError): os.unlink(tmp)
        raise
    _fsync_dir(path.parent)

def atomic_write_text(path, text):
    atomic_write_bytes(path, text.encode("utf-8"))

def atomic_write_new_bytes(path, raw, mode=0o600):
    """既存ファイルを絶対に上書きしない新規作成（O_CREAT|O_EXCL）。"""
    path = Path(path)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw); f.flush(); os.fsync(f.fileno())
    except BaseException:
        with contextlib.suppress(OSError): os.unlink(path)
        raise
    _fsync_dir(path.parent)

def atomic_write_new_text(path, text):
    atomic_write_new_bytes(path, text.encode("utf-8"))

def dumps(data): return json.dumps(data, ensure_ascii=False, indent=2) + "\n"

def write_ledger(data, bak_same=False):
    """検証→tmp書込→fsync→.bak更新→ledger.jsonへ置換。例外時は本体に触れない。
    既定は現行（正常な場合）を .bak へ退避する。bak_same=True（import確定時）は書込み後の
    台帳そのものを .bak にも原子的に書き、直後の破損→restore が import 前へ巻き戻らないようにする。"""
    validate(data)
    p, b = ledger_path(), bak_path()
    ensure_private()
    settled_prewrite(data)  # 確定記録を台帳置換より先に更新する（失敗したら台帳に触れない）
    raw = dumps(data).encode("utf-8")
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".ledger.", suffix=".tmp")
    bak_tmp = None
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw); f.flush(); os.fsync(f.fileno())
        bak_raw = raw if bak_same else (p.read_bytes() if p.exists() and load_state()[0] == "ok" else None)
        if bak_raw is not None:
            fd2, bak_tmp = tempfile.mkstemp(dir=p.parent, prefix=".ledger.bak.", suffix=".tmp")
            with os.fdopen(fd2, "wb") as f:
                f.write(bak_raw); f.flush(); os.fsync(f.fileno())
            os.replace(bak_tmp, b); bak_tmp = None
        os.replace(tmp, p); tmp = None
        _fsync_dir(p.parent)
    finally:
        for t in (tmp, bak_tmp):
            if t:
                with contextlib.suppress(OSError): os.unlink(t)
    # 台帳は置換済みだが確定印を付けられない場合は成功扱いにしない（コード5＝永続化を確認できない。P1-1）
    try:
        settled_commit(data["ledger_id"], data["revision"])
    except ChronosError:
        raise
    except (OSError, ValueError) as e:
        raise ChronosError(5, f"台帳は置換済みですが、確定記録の確定印を書けませんでした（結果を確認してください）: {e}")


# ---------- 確定記録 settled.json（台帳・.bak と独立。確定結果・失敗回数・消費済み承認・元証拠を巻き戻さない。G-1/G-3） ----------
SETTLED_NAME = "settled.json"
SETTLED_FORMAT = "chronos-settled-1"
SETTLED_EVIDENCE_KEYS = ("eid", "op", "path", "snapshot", "sha256", "size", "imported")

def settled_path(): return private_dir() / SETTLED_NAME

def settled_archive_path(ledger_id):
    return private_dir() / f"settled.{hashlib.sha256(str(ledger_id).encode('utf-8')).hexdigest()[:16]}.json"

def _settled_read(p):
    """('ok', doc) / ('missing', None) / ('unreadable', 理由)"""
    try:
        st = os.lstat(str(p))
    except FileNotFoundError:
        return "missing", None
    except OSError as e:
        return "unreadable", str(e)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return "unreadable", "通常ファイルではない"
    try:
        doc = json.loads(Path(p).read_bytes().decode("utf-8"))
        _req(isinstance(doc, dict) and doc.get("format") == SETTLED_FORMAT, "format")
        _req(isinstance(doc.get("ledger_id"), str) and doc["ledger_id"], "ledger_id")
        _req(isinstance(doc.get("tasks"), dict) and isinstance(doc.get("keys"), dict), "tasks/keys")
        _req(_isint(doc.get("committed_rev")), "committed_rev")
        _req(doc.get("base") is None or (isinstance(doc["base"], dict) and isinstance(doc["base"].get("tasks"), dict)
                                          and isinstance(doc["base"].get("keys"), dict)), "base")
        for rec in (doc, doc.get("base")):
            if rec is None:
                continue
            _req(all(isinstance(k, str) and _isint(n) and n >= 0 for k, n in rec["keys"].items()), "key floors")
            for tid, ent in rec["tasks"].items():
                _req(ID_RE.match(tid) is not None and isinstance(ent, dict), "task")
                for k in ("key", "title"):
                    _req(isinstance(ent.get(k), str), k)
                _req(ent.get("domain") is None or isinstance(ent["domain"], str), "domain")
                _req(valid_task_key(ent), "key が title/domain と一致しません")
                _req(_isint(ent.get("generation")) and _isint(ent.get("attempts")), "gen/attempts")
                _req(isinstance(ent.get("evidence", []), list), "evidence")
                fin = ent.get("final")
                _req(fin is None or (isinstance(fin, dict) and fin.get("status") in ("done", "cancelled") and _isint(ent.get("final_rev"))), "final")
    except (OSError, ValueError, UnicodeDecodeError) as e:
        return "unreadable", str(e)
    return "ok", doc

def settled_load(ledger_id=None):
    """ledger_id に対応する確定記録。('ok', doc) / ('missing', None) / ('unreadable', 理由)。"""
    st, doc = _settled_read(settled_path())
    if ledger_id is None or st == "unreadable":
        return st, doc
    if st == "ok" and doc["ledger_id"] == ledger_id:
        return st, doc
    st2, doc2 = _settled_read(settled_archive_path(ledger_id))
    if st2 == "ok" and doc2["ledger_id"] == ledger_id:
        return "ok", doc2
    if st2 == "unreadable":
        return st2, doc2
    return "missing", None

def settled_max_rev(doc):
    revs = [doc.get("committed_rev", 0), doc.get("pending_rev") or 0]
    revs += [e.get("final_rev") or 0 for e in doc.get("tasks", {}).values()]
    return max(revs)

def _salvage_evidence_paths(p):
    """壊れた確定記録から、読める範囲で証拠パスを拾う（JSONとして読めれば path/snapshot を走査、読めなければ文字列を正規表現で拾う）。
    保護の判定（上書きの拒否）にだけ使う。拾えなくても失敗にしない（None を返さない）。"""
    try:
        raw = Path(p).read_bytes()[:16 * 1024 * 1024].decode("utf-8", "replace")
    except OSError:
        return []
    found = []
    try:
        doc = json.loads(raw)
    except ValueError:
        doc = None
    if doc is not None:
        stack = [doc]
        while stack:
            x = stack.pop()
            if isinstance(x, dict):
                for k, v in x.items():
                    if k in ("path", "snapshot") and isinstance(v, str) and v:
                        found.append(v)
                    elif isinstance(v, (dict, list)):
                        stack.append(v)
            elif isinstance(x, list):
                stack.extend(v for v in x if isinstance(v, (dict, list)))
    else:
        for m in re.finditer(r'"(?:path|snapshot)"\s*:\s*"((?:[^"\\]|\\.)*)"', raw):
            with contextlib.suppress(ValueError):
                found.append(json.loads('"' + m.group(1) + '"'))
    return [evidence_real_path({"path": x}) for x in found]

def settled_evidence_paths():
    """確定記録（現行＋他台帳の保管分）に残る元証拠・写しの実体パス。読めない記録があれば None を含める。"""
    out = []
    pd = private_dir()
    files = [settled_path()] + (sorted(pd.glob("settled.*.json")) if pd.is_dir() else [])
    for f in files:
        if f.name.startswith("settled.corrupt-"):
            # 読めず退避された記録（再作成済み）。読めないこと自体は保護判定に含めない（export が恒久的に止まる。P2-1）が、
            # 読める部分に残る元証拠・写しのパスは保護に使う（台帳の登録喪失と確定記録の破損が重なった場合。G3）
            out.extend(_salvage_evidence_paths(f))
            continue
        st, doc = _settled_read(f)
        if st == "unreadable":
            out.append(None)
            continue
        if st != "ok":
            continue
        for ent in doc["tasks"].values():
            for e in ent.get("evidence", []):
                for k in ("path", "snapshot"):
                    if isinstance(e.get(k), str) and e[k]:
                        out.append(evidence_real_path({"path": e[k]}))
    return [x for x in out if x is not None] + ([None] if None in out else [])

def _ev_ident(e):
    return (e.get("eid") or "", e.get("op") or "", e.get("sha256"), e.get("size"), e.get("path"))

def pop_matching_evidence(e, pool):
    """pool（ローカル証拠のリスト）から e に一対一で対応するものを取り除いて返す。優先順: eid → 登録操作op → 内容（sha256・size）。
    eid を持つ者同士は eid の完全一致でのみ対応づける（op・内容へのフォールバックは、どちらかが eid を持たない旧証拠のときだけ。P1-3）。"""
    eid = e.get("eid")
    preds = (lambda b: bool(eid) and b.get("eid") == eid,
             lambda b: bool(e.get("op")) and b.get("op") == e.get("op") and not (eid and b.get("eid")),
             lambda b: not (eid and b.get("eid")))
    for pred in preds:
        for i, b in enumerate(pool):
            if b.get("sha256") == e.get("sha256") and b.get("size") == e.get("size") and pred(b):
                return pool.pop(i)
    return None

def evidence_missing(base_evs, new_evs):
    """base の file 証拠のうち、new に一対一で対応するものが無いもの（同一内容の複数証拠の欠落も検出する。G-3）。"""
    pool = [dict(e) for e in new_evs if e.get("kind") == "file"]
    return [b for b in base_evs if b.get("kind") == "file" and pop_matching_evidence(b, pool) is None]

def _dead_ids_of(t):
    dead = set()
    for h in t.get("history", []):
        if h.get("na_consumed"):
            dead.add(h["na_consumed"])
        dead.update(x for x in (h.get("na_revoked") or ()) if isinstance(x, str))
    return dead

def settled_key_floors(doc):
    """Recover pair-specific floors from persisted per-task entries (incl. old v2).

    Legacy aggregates used a delimiter and sometimes joined different pairs.
    Disambiguate only with recorded attempts. Preserve any unmatched or larger
    aggregate conservatively, rather than discard an unexplained attempt limit.
    """
    floors, legacy = {}, {}
    for ent in doc.get("tasks", {}).values():
        pair = task_key(ent)
        floors[pair] = max(floors.get(pair, 0), ent["attempts"])
        legacy.setdefault(legacy_key(ent["title"], ent.get("domain")), set()).add(pair)
    for key, n in doc.get("keys", {}).items():
        if key in floors:
            floors[key] = max(floors[key], n)
        elif key in legacy:
            pairs = legacy[key]
            if n > max(floors[pair] for pair in pairs):
                for pair in pairs:
                    floors[pair] = max(floors[pair], n)
        else:
            floors[key] = max(floors.get(key, 0), n)
    return floors


def _floor_rows(rows, key):
    # An unmatched legacy aggregate has no reliable pair to which it can be
    # attributed; retain the previous conservative fallback for that record.
    return [t for t in rows if task_key(t) == key
            or ("|" in key and legacy_key(t["title"], t.get("domain")) == key)]


def settled_merge(old, data, cur_rev=None):
    """確定記録に台帳 data を単調に反映した新しい記録を返す（値は増えるだけ・確定行は消えない）。
    cur_rev: 現在の台帳本体の revision（読めたときだけ。確定印前の直前書込みが台帳へ置換されたかの判定に使う）。"""
    rev = data["revision"]
    if isinstance(old, dict) and old.get("ledger_id") == data["ledger_id"]:
        doc = json.loads(json.dumps(old))
        ob = old.get("base")
        pend = old.get("pending_rev")
        not_applied = pend is not None and ((cur_rev < pend) if cur_rev is not None else (rev <= pend))
        if not_applied and isinstance(ob, dict) and isinstance(ob.get("tasks"), dict) and isinstance(ob.get("keys"), dict):
            # 直前の確定印前の書込みは台帳へ置換されなかった（台帳本体の revision が確定印前の revision に届いていない）。
            # その書込み由来の証拠・実行ID・世代・試行回数・確定行（G1/G2）は、確定済みの基準（base）へ戻してから今回の台帳を反映する
            doc["tasks"] = json.loads(json.dumps(ob["tasks"]))
            doc["keys"] = json.loads(json.dumps(ob["keys"]))
    else:
        doc = {"format": SETTLED_FORMAT, "ledger_id": data["ledger_id"], "committed_rev": rev - 1, "tasks": {}, "keys": {}}
    doc["keys"] = settled_key_floors(doc)
    doc["pending_rev"] = rev
    doc["epoch"] = max(doc.get("epoch", 0), data.get("epoch", 0))
    # 確定印前（final_rev > committed_rev）の確定行は、これから書く台帳（＝現行台帳の続き）がその確定を載せている場合だけ残す。
    # 台帳置換に失敗した確定行（台帳は running/ready/failed のまま）を、無関係な次の書き込みの確定印で『確定済み』にしない（P0-1）
    cur_by_id = {t["id"]: t for t in data["tasks"]}
    cr = doc.get("committed_rev", 0)
    for tid, ent in doc["tasks"].items():
        fin = ent.get("final")
        if fin and ent.get("final_rev", 0) > cr:
            row = cur_by_id.get(tid)
            if row is None or row["status"] != fin["status"]:
                ent.pop("final", None); ent.pop("final_rev", None)
    if isinstance(old, dict) and old.get("ledger_id") == data["ledger_id"]:
        # 今回の書込みが台帳へ置換されなかった場合に戻れる基準（これまでに置換済みと確認できる内容。settled_commit で除く）
        doc["base"] = {"tasks": json.loads(json.dumps(doc["tasks"])), "keys": json.loads(json.dumps(doc["keys"]))}
    for t in data["tasks"]:
        ent = doc["tasks"].setdefault(t["id"], {})
        ent.update(key=t["key"], title=t["title"], domain=t.get("domain"), role=t.get("role"), owner=t["owner"], status=t["status"])
        ent["generation"] = max(ent.get("generation", 0), t["generation"])
        ent["attempts"] = max(ent.get("attempts", 0), t["attempts"])
        ent["dead"] = sorted(set(ent.get("dead", [])) | _dead_ids_of(t))
        ent["execs"] = sorted(set(ent.get("execs", [])) | {h["exec_id"] for h in t["history"] if h.get("exec_id")})
        evs = ent.setdefault("evidence", [])
        have = {_ev_ident(x) for x in evs}
        for e in t["evidence"]:
            if e.get("kind") != "file":
                continue
            rec = {"kind": "file"}
            rec.update({k: e[k] for k in SETTLED_EVIDENCE_KEYS if e.get(k) is not None})
            if _ev_ident(rec) not in have:
                evs.append(rec); have.add(_ev_ident(rec))
        pair = task_key(t)
        doc["keys"][pair] = max(doc["keys"].get(pair, 0), t["attempts"])
        if t["status"] in ("done", "cancelled"):
            row = json.loads(json.dumps(t))
            prev = ent.get("final")
            if prev is None:
                ent["final"], ent["final_rev"] = row, rev
            elif prev.get("status") == row["status"]:
                ent["final"] = row  # 確定後に付く照合記録なども反映する（確定世代 final_rev は動かさない）
    doc["recovery"] = json.loads(json.dumps(data["recovery"])) if isinstance(data.get("recovery"), dict) else None
    return doc

def settled_write(doc):
    atomic_write_text(settled_path(), json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=1) + "\n")

def settled_prewrite(data):
    """台帳置換の直前に、これから書く台帳の内容を確定記録へ先に反映する（記録が台帳より先行する側＝保守側に倒す）。"""
    lid = data["ledger_id"]
    st, cur = _settled_read(settled_path())
    old = None
    if st == "unreadable":
        aside = unique_path(private_dir() / f"settled.corrupt-{utc_stamp()}.json")
        try:
            os.replace(str(settled_path()), str(aside))  # 読めない記録は退避して作り直す（restore/import 側は読めない記録を保守的に扱う）
        except OSError as e:
            # 退避できないまま作り直すと、壊れた記録にしか残っていない元証拠・失敗回数の手掛かりが失われる。上書きせず止める（何も書かない。G3）
            raise ChronosError(5, f"壊れた確定記録(settled.json)を退避できないため、作り直しを中止しました（何も変更していません）: {e}")
    elif st == "ok" and cur["ledger_id"] != lid:
        atomic_write_text(settled_archive_path(cur["ledger_id"]), json.dumps(cur, ensure_ascii=False, sort_keys=True, indent=1) + "\n")
        st2, d2 = _settled_read(settled_archive_path(lid))
        old = d2 if st2 == "ok" else None
    elif st == "ok":
        old = cur
    cur_rev = None
    with contextlib.suppress(Exception):
        stl, curd = load_state()
        if stl == "ok" and curd.get("ledger_id") == lid:
            cur_rev = curd["revision"]
    settled_write(settled_merge(old, data, cur_rev))

def settled_commit(ledger_id, rev):
    """台帳置換の成功後に確定印を付ける。これより前の final_rev を持つ確定行だけを『確定結果』として復旧で適用する。"""
    st, doc = _settled_read(settled_path())
    if st != "ok" or doc["ledger_id"] != ledger_id:
        raise ChronosError(5, "台帳は置換済みですが、確定記録を確認できず確定印を付けられませんでした（結果を確認してください）")
    doc["committed_rev"] = max(doc["committed_rev"], rev)
    doc.pop("pending_rev", None)
    doc.pop("base", None)
    settled_write(doc)

def settled_bootstrap(data):
    """確定記録が無い正常な台帳（旧版からの移行直後など）から、確定記録を作る。台帳が正常に読めている場合だけ使う。"""
    settled_write(settled_merge(None, data))
    settled_commit(data["ledger_id"], data["revision"])

def settled_forward_problems(new, doc, cur=None):
    """new（import する台帳）が確定記録の『続き』でない点（確定結果・失敗回数・承認消費・実行ID・証拠の巻戻し／欠落）。
    cur: 現行の台帳（正常に読めたときだけ）。確定印前（pending_rev あり）の書込みが現行台帳へ置換されていない（台帳の revision が
    pending_rev に届かない）なら、その書込み由来の確定行・証拠・実行ID・世代・試行回数は確定済みの基準（base）へ戻して判定する
    （失敗した書込みの残骸が、正常な台帳の往復 import を恒久的に拒否しない。G1/G2）。置換済み（台帳が載せている）なら確定済みとして扱う。"""
    ob = doc.get("base")
    if cur is not None and isinstance(ob, dict) and isinstance(ob.get("tasks"), dict) and isinstance(ob.get("keys"), dict) \
            and doc.get("pending_rev") is not None and cur.get("ledger_id") == doc.get("ledger_id") and cur["revision"] < doc["pending_rev"]:
        doc = dict(doc, tasks=ob["tasks"], keys=ob["keys"])
    problems = []
    new_by_id = {t["id"]: t for t in new["tasks"]}
    for tid, ent in sorted(doc["tasks"].items()):
        nt = new_by_id.get(tid)
        if nt is None:
            problems.append(f"{tid}(確定記録にある作業が消失)"); continue
        if task_key(nt) != task_key(ent):
            problems.append(f"{tid}(業務キー変更)")
        if nt["generation"] < ent["generation"]:
            problems.append(f"{tid}(generation低下)")
        if nt["attempts"] < ent["attempts"]:
            problems.append(f"{tid}(試行回数の巻戻し)")
        fin = ent.get("final")
        if fin and nt["status"] != fin["status"]:
            problems.append(f"{tid}(確定済み {fin['status']} の巻戻し)")
        if not (set(ent.get("dead", [])) <= _dead_ids_of(nt)):
            problems.append(f"{tid}(承認消費履歴の巻戻し)")
        if not (set(ent.get("execs", [])) <= {h.get("exec_id") for h in nt.get("history", []) if h.get("exec_id")}):
            problems.append(f"{tid}(実行ID消失)")
        if evidence_missing(ent.get("evidence", []), nt.get("evidence", [])):
            problems.append(f"{tid}(証拠の消失・一対一で対応しない証拠)")
        if ent.get("status") in ("running", "waiting", "unknown") and nt["status"] == "ready" and nt["generation"] <= ent["generation"]:
            problems.append(f"{tid}(readyへ巻戻し)")
    for key, n in sorted(settled_key_floors(doc).items()):
        rows = _floor_rows(new["tasks"], key)
        if rows and max(t["attempts"] for t in rows) < n:
            problems.append(f"業務キー {key[:20]}(試行回数の巻戻し)")
    return problems

def _settled_placeholder(ent, tid, obj, ts, why):
    return {"id": tid, "key": ent["key"], "title": ent["title"], "domain": ent.get("domain"), "role": ent.get("role"),
            "owner": ent.get("owner") or "chatgpt", "status": "unknown", "generation": ent["generation"] + 1,
            "lease": None, "attempts": ent["attempts"], "evidence": [],
            "note": "復元時に台帳へ無かった作業を確定記録から取り戻した作業。結果物を探して reconcile してください",
            "history": [{"at": ts, "rev": obj["revision"], "from": None, "to": "unknown", "by": "restore", "why": why}]}

def settled_apply(obj, doc, ts):
    """復元した台帳 obj に確定記録の床を適用する（確定結果・失敗回数・世代・消失作業）。
    戻り値: (追加した作業ID, {確定印前の確定行を持つ作業ID: 理由}, 取り戻せなかった作業ID)"""
    by_id = {t["id"]: t for t in obj["tasks"]}
    cr = doc.get("committed_rev", 0)
    added, uncertain, lost = [], {}, []
    for tid, ent in sorted(doc["tasks"].items()):
        fin = ent.get("final")
        pending = bool(fin) and ent["final_rev"] > cr
        row = by_id.get(tid)
        if row is None:
            new = json.loads(json.dumps(fin)) if fin and not pending else \
                _settled_placeholder(ent, tid, obj, ts, "restore_recovered_from_settled" + ("(pending)" if pending else ""))
            probe = {k: v for k, v in obj.items() if k != "tasks"}
            probe["tasks"] = obj["tasks"] + [new]
            try:
                validate(probe)
            except (ValueError, KeyError, TypeError):
                lost.append(tid)
                continue
            obj["tasks"].append(new); by_id[tid] = new; added.append(tid)
            continue
        if row["status"] in ("done", "cancelled"):
            continue
        if fin and not pending:
            new = json.loads(json.dumps(fin))
            obj["tasks"][obj["tasks"].index(row)] = new; by_id[tid] = new
            continue
        if fin and pending:
            uncertain[tid] = "settled_pending"
        # 世代・試行回数を床で引き上げる『前』に、バックアップ上の行が未実行だと証明できるかを判定する。
        # 確定記録が開始済み（running/waiting/unknown）を記録している、または世代・試行回数がバックアップより進んでいる非確定作業は、
        # 開始・実行済みかもしれない（部分破損で本体の行が失われた場合など）。個別照合（unknown 隔離）へ渡す（G-2 / 第6回）
        if tid not in uncertain:
            if ent.get("status") in ("running", "waiting", "unknown"):
                uncertain[tid] = f"settled_status:{ent['status']}"
            elif ent["generation"] > row["generation"]:
                uncertain[tid] = "settled_gen_advanced"
            elif ent["attempts"] > row["attempts"]:
                uncertain[tid] = "settled_attempts_advanced"
        row["generation"] = max(row["generation"], ent["generation"])
        row["attempts"] = max(row["attempts"], ent["attempts"])
    for key, n in sorted(settled_key_floors(doc).items()):
        rows = _floor_rows(obj["tasks"], key)
        if rows and max(t["attempts"] for t in rows) < n:
            target = [t for t in rows if t["status"] not in ("done", "cancelled")] or rows
            target[-1]["attempts"] = n
    return added, uncertain, lost


# ---------- トランザクション ----------
class Tx:
    def __init__(self, data):
        self.data, self.dirty, self.cleanups, self.regs = data, True, [], []
    def skip(self): self.dirty = False
    def cleanup_unless_committed(self, path):
        """この変更が台帳へ確定しなかった場合に削除する成果物（証拠の写し等）を登録する（P0-03）。"""
        self.cleanups.append(str(path))
    def register_op(self, op):
        """この変更が台帳へ書く証拠登録操作ID。確定直前に committing、確定後に committed へ進める。"""
        self.regs.append(op)
    def run_cleanups(self):
        for p in self.cleanups:
            with contextlib.suppress(OSError):
                os.unlink(p)
        self.cleanups = []
    def abort_regs(self):
        for op in self.regs:
            with contextlib.suppress(OSError, ValueError, ChronosError):
                reg_set_state(op, "aborted")
        self.regs = []
    @property
    def rev(self): return self.data["revision"] + 1  # この変更が付ける revision
    @property
    def result_revision(self):
        """The revision represented by a successful dirty or skipped response."""
        return self.data["revision"] + int(self.dirty)

def hist(tx, t, frm, to, by, why="", **extra):
    t["history"].append({"at": iso(now()), "rev": tx.rev, "from": frm, "to": to, "by": by, "why": why, **extra})

def expire_leases(tx):
    """期限切れの running を unknown へ。変更した件数を返す。"""
    n, cnt = now(), 0
    for t in tx.data["tasks"]:
        if t["status"] == "running" and parse_ts(t["lease"]["expires"]) <= n:
            hist(tx, t, "running", "unknown", t["lease"]["holder"], "lease_expired")
            t["status"], t["lease"] = "unknown", None
            t["note"] = "リース期限切れ。副作用の有無が不明なため reconcile で照合してください"
            cnt += 1
    return cnt

def commit_expiry(data):
    """期限切れ回収を、後続の要求の成否と独立に確定させる（要求自身の変更とは別のコミット）。"""
    tx = Tx(data)
    if expire_leases(tx):
        data["revision"] += 1
        data["updated"] = iso(now())
        write_ledger(data)
        return True
    return False

def flush_expiry():
    """他の事前拒否経路からも期限切れ回収だけを独立確定させる。"""
    st, _ = load_state()
    if st != "ok":
        return False
    with lock(True):
        st, data = load_state()
        if st != "ok":
            return False
        return commit_expiry(data)

@contextlib.contextmanager
def ledger_tx(expect_rev=None):
    st, info = load_state()
    if st != "ok":
        raise state_error(st, info)
    with lock(True):
        st, data = load_state()
        if st != "ok":
            raise state_error(st, data)
        commit_expiry(data)  # 拒否される要求でも、期限切れの事実は先に確定させる
        if expect_rev is not None and expect_rev != data["revision"]:
            raise ChronosError(3, f"revision 競合: 現在 {data['revision']} / 指定 {expect_rev}")
        tx = Tx(data)
        try:
            yield tx
            if tx.dirty:
                data["revision"] += 1
                data["updated"] = iso(now())
                for op in tx.regs:  # 台帳置換の直前: 以後は『登録済みかもしれない』状態（強制終了後の識別用）
                    reg_set_state(op, "committing")
                write_ledger(data)
                for op in tx.regs:
                    with contextlib.suppress(OSError, ValueError, ChronosError):
                        reg_set_state(op, "committed")
            else:
                tx.run_cleanups()
                tx.abort_regs()
        except BaseException as e:
            # 置換済みで永続化だけ確認できない（コード5）場合は、登録済みの可能性があるため成果物を消さない
            if not (isinstance(e, ChronosError) and e.code == 5):
                tx.run_cleanups()
                tx.abort_regs()
            raise


@contextlib.contextmanager
def ledger_read(expect_rev=None):
    """読み取り専用（LOCK_SH）。"""
    st, info = load_state()
    if st != "ok":
        raise state_error(st, info)
    with lock(False):
        st, data = load_state()
        if st != "ok":
            raise state_error(st, data)
        if expect_rev is not None and expect_rev != data["revision"]:
            raise ChronosError(3, f"revision 競合: 現在 {data['revision']} / 指定 {expect_rev}")
        yield data


# ---------- init / migrate / restore ----------
def init_ledger():
    """('created'|'kept', data)。壊れていれば ChronosError(2)。"""
    st, info = load_state()
    if st == "ok" or st == "v1":
        return "kept", info
    if st != "missing":
        raise state_error(st, info)
    with lock(True):
        st, info = load_state()
        if st == "missing":
            data = new_ledger()
            write_ledger(data)
            return "created", data
        if st in ("ok", "v1"):
            return "kept", info
        raise state_error(st, info)

def migrate_v1(*, with_revision=False):
    """('migrated'|'noop', backup_path|None)。不正要素・未知の状態は読み飛ばさず拒否（何も書かない）。"""
    st, info = load_state()
    if st == "ok":
        return ("noop", None, info["revision"]) if with_revision else ("noop", None)
    if st != "v1":
        raise state_error(st, info)
    with lock(True):
        st, v1 = load_state()
        if st == "ok":
            return ("noop", None, v1["revision"]) if with_revision else ("noop", None)
        if st != "v1":
            raise state_error(st, v1)
        bk = unique_path(private_dir() / f"ledger.v1-{utc_stamp()}.json")
        shutil.copyfile(ledger_path(), bk)
        data = new_ledger(); data["revision"] = 1
        ts = iso(now())
        used = set()
        for o in v1["tasks"]:
            title = str(o["title"])
            old = o["status"]
            status = {"ready": "ready", "running": "unknown", "done": "done"}[old]
            ev = []
            if status == "done" and o.get("evidence"):
                ev = [{"kind": "legacy", "text": str(o["evidence"]), "verified": False}]
            why = "v1_migration" + ("(running→unknown)" if old == "running" else "")
            tid = o.get("id")
            if not (isinstance(tid, str) and ID_RE.match(tid)) or tid in used:
                orig = repr(tid)[:40]
                tid = new_id()
                while tid in used:
                    tid = new_id()
                why += f"(id再発行: 元={orig})"
            used.add(tid)
            t = {"id": tid, "key": make_key(title, None), "title": title,
                 "domain": None, "role": None, "owner": str(o.get("owner", "chatgpt")), "status": status,
                 "generation": 0, "lease": None, "attempts": 0, "evidence": ev,
                 "note": "v1から移行（実行状況は要照合）" if status == "unknown" else "",
                 "history": [{"at": str(o.get("created") or ts), "rev": 1, "from": None, "to": status, "by": "migrate", "why": why}]}
            if status == "done":
                t["legacy_unverified"] = True
                t["note"] = "v1のdone（証拠は未検証）。必要なら実体を確認してください"
            data["tasks"].append(t)
        write_ledger(data)
        return ("migrated", bk, data["revision"]) if with_revision else ("migrated", bk)

def _registered_artifact_names(t):
    """バックアップ上のタスクに登録済みの証拠ファイル名（原本・写し）。"""
    names = set()
    for e in t.get("evidence", []):
        if e.get("kind") == "file":
            for k in ("path", "snapshot"):
                if e.get(k):
                    names.add(Path(e[k]).name)
    return names

def _scan_uncertain_from_artifacts(obj, corrupt_raw, expected_ids=()):
    """バックアップ本体以外に、開始済み・未確定の可能性があるタスクID集合と理由を返す。
    戻り値: (uncertain {tid: reason}, unreadable_current, seen_attempts {tid: 最大試行数}, 読めた退避・現行の文書のリスト)
    expected_ids: 確定記録に残る作業ID。現行本体にバックアップ・確定記録にある作業行が欠けていれば、完全に読めた現行台帳として扱わない。
    確定済み（バックアップ上で done/cancelled）のタスクは、古い退避状態・成果物の存在だけでは決して巻き戻さない（P0-02）。"""
    bak_by_id = {t["id"]: t for t in obj["tasks"]}
    uncertain = {}
    seen_attempts = {}
    docs = []
    unreadable_current = False

    def final(tid):  # 確定済み（バックアップ上で done/cancelled）
        return bak_by_id[tid]["status"] in ("done", "cancelled")

    def inspect_doc(doc, label):
        """読めて、かつ全タスク行が完全な形のときだけ True。不完全な行があれば読取不能として保守的に扱う（読み飛ばさない）。"""
        if not isinstance(doc, dict) or not isinstance(doc.get("tasks"), list):
            return False
        for t in doc["tasks"]:
            if not isinstance(t, dict) or not isinstance(t.get("id"), str):
                return False
            if t["id"] in bak_by_id:
                if t.get("status") not in STATUSES or not _isint(t.get("generation")) or not _isint(t.get("attempts")) \
                        or not isinstance(t.get("history"), list):
                    return False
        if label == "corrupt_current":
            # 作業行そのものの欠落（部分破損）。残った行が完全でも、欠けた行の状態は読めていない（G-2 / 第6回）
            present = {t["id"] for t in doc["tasks"]}
            if (set(bak_by_id) | set(expected_ids)) - present:
                return False
        docs.append(doc)
        for t in doc["tasks"]:
            tid = t["id"]
            if tid not in bak_by_id:
                continue
            if _isint(t.get("attempts")):  # 失敗回数は巻き戻さない
                seen_attempts[tid] = max(seen_attempts.get(tid, 0), t["attempts"])
            if final(tid):
                continue  # 古い退避の running/unknown 等で、新しい確定済みを unknown へ戻さない
            bt = bak_by_id[tid]
            st = t.get("status")
            gen = t.get("generation")
            att = t.get("attempts")
            has_open = bool(open_execs(t))
            if st in ("running", "waiting", "unknown") or has_open or t.get("lease") or t.get("handoff"):
                uncertain.setdefault(tid, f"{label}:{st or 'active'}")
            elif _isint(gen) and gen > bt["generation"]:
                uncertain.setdefault(tid, f"{label}:gen_advanced")
            elif _isint(att) and att > bt["attempts"]:
                uncertain.setdefault(tid, f"{label}:attempts_advanced")
            elif st == "done" and bt["status"] != "done":
                uncertain.setdefault(tid, f"{label}:done")
        return True

    if corrupt_raw is None:
        unreadable_current = True  # ledger.json 欠落（.bakのみ）→ readyの未実行は証明不能
    else:
        try:
            cur_doc = json.loads(corrupt_raw.decode("utf-8"))
            if not inspect_doc(cur_doc, "corrupt_current"):
                unreadable_current = True
        except (ValueError, UnicodeDecodeError):
            unreadable_current = True

    pd = private_dir()
    for pat in ("ledger.corrupt-*", "ledger.restored-raw-*", "ledger.replaced-*", "ledger.bak-before-import-*"):
        for p in sorted(pd.glob(pat)):
            with contextlib.suppress(OSError, ValueError, UnicodeDecodeError):
                inspect_doc(json.loads(p.read_bytes().decode("utf-8")), "saved_history")

    ed = exec_dir()
    if ed.is_dir() and not ed.is_symlink():
        for p in ed.iterdir():
            if p.suffix == ".json" and p.is_file() and not p.is_symlink() and not p.name.startswith(("begin-", "end-", "reg-", "confirm-")):
                with contextlib.suppress(OSError, ValueError, UnicodeDecodeError):
                    rec = json.loads(p.read_bytes().decode("utf-8"))
                    tid = rec.get("task")
                    if tid in bak_by_id and not final(tid):
                        uncertain.setdefault(tid, "exec_record")
    # 永続的な実行開始・終了記録（台帳から独立）。バックアップの履歴に無い実行は未確定として隔離する
    begins, ends, bad = journal_records()
    for eid, b in begins.items():
        tid = b.get("task")
        if tid in bak_by_id and b.get("ledger_id") == obj.get("ledger_id") and not final(tid):
            kinds = {h.get("kind") for h in bak_by_id[tid].get("history", []) if h.get("exec_id") == eid}
            if "exec_begin" not in kinds or not ({"exec_end", "exec_stale_end"} & kinds):
                uncertain.setdefault(tid, "exec_journal")
    if bad:
        unreadable_current = True  # 実行記録を読めない＝実行有無を証明できない
    # 証拠登録操作の永続記録: 登録済み／保存しただけ／台帳置換の結果不明 を識別する（P0-03）
    regs, reg_bad = reg_records()
    if reg_bad:
        unreadable_current = True
    safe_artifacts = set()  # 台帳置換に到達していない操作の成果物は、状態を変えない孤児として扱う
    for op, r in regs.items():
        tid = r.get("task")
        if tid not in bak_by_id or r.get("ledger_id") != obj.get("ledger_id"):
            continue
        registered = any(e.get("op") == op for e in bak_by_id[tid].get("evidence", []))
        if registered or r.get("state") in ("intent", "created", "aborted"):
            safe_artifacts.update(Path(x).name for x in r.get("artifacts", []) if isinstance(x, str))
        elif not final(tid):  # committing / committed なのにバックアップに無い＝失われた現行台帳で登録済みかもしれない
            uncertain.setdefault(tid, f"evidence_op_{r.get('state')}")
    evd = evidence_dir()
    if evd.is_dir() and not evd.is_symlink():
        for p in evd.iterdir():
            if p.is_file() and not p.is_symlink() and p.name not in safe_artifacts:
                for tid, bt in bak_by_id.items():
                    if p.name.startswith(tid + "-") and not final(tid) and p.name not in _registered_artifact_names(bt):
                        uncertain.setdefault(tid, "evidence_artifact")
    hd = handoff_dir()
    if hd.is_dir() and not hd.is_symlink():
        for p in hd.iterdir():
            if p.is_file() and not p.is_symlink() and p.suffix == ".md":
                with contextlib.suppress(OSError, UnicodeDecodeError):
                    head = p.read_text(encoding="utf-8")[:400]
                    for tid in bak_by_id:
                        if tid in head and not final(tid):
                            uncertain.setdefault(tid, "handoff_artifact")
    return uncertain, unreadable_current, seen_attempts, docs

def reinsert_journal_execs(obj, rev, ts):
    """台帳の履歴から消えた実行（永続記録にだけ残る exec_begin/exec_end）を、復元した台帳の履歴へ戻す（P0-02）。
    確定済みタスクは終了記録も補う（未終了のまま残さない）。戻り値: 履歴へ戻した exec_id のリスト。"""
    begins, ends, _ = journal_records()
    by_id = {t["id"]: t for t in obj["tasks"]}
    lost = []
    for eid, b in sorted(begins.items(), key=lambda kv: str(kv[1].get("at"))):
        if b.get("ledger_id") != obj.get("ledger_id"):
            continue
        t = by_id.get(b.get("task"))
        if t is None:
            if eid not in ends:
                lost.append(eid)
            continue
        kinds = {h.get("kind") for h in t["history"] if h.get("exec_id") == eid}
        gen = b.get("generation") if _isint(b.get("generation")) else t["generation"]
        if "exec_begin" not in kinds:
            t["history"].append({"at": str(b.get("at") or ts), "rev": rev, "from": "running", "to": "running", "by": "restore",
                                 "why": "restore_reinsert_exec_begin", "kind": "exec_begin", "exec_id": eid, "generation": gen,
                                 "ledger_id": obj["ledger_id"], "epoch": b.get("epoch") if _isint(b.get("epoch")) else 0,
                                 "cli": str(b.get("cli") or ""), "role": b.get("role") if b.get("role") in ROLES else None,
                                 "restored": True})
            lost.append(eid)
        if not ({"exec_end", "exec_stale_end"} & kinds):
            e = ends.get(eid)
            final_task = t["status"] in ("done", "cancelled")
            if e is not None or final_task:
                row_end = {"at": str((e or {}).get("at") or ts), "rev": rev, "from": "running", "to": "running",
                           "by": "restore", "why": "restore_reinsert_exec_end", "kind": "exec_end", "exec_id": eid,
                           "generation": gen, "ledger_id": obj["ledger_id"],
                           "outcome": str((e or {}).get("outcome") or "restored_final"),
                           "stale": bool((e or {}).get("stale", False)), "restored": True}
                if e is not None and journal_end_confirmed(e):
                    row_end["exec_ended_confirmed"] = True  # 終了を確認できた記録だけ『終了の確定』として引き継ぐ（G-2）
                t["history"].append(row_end)
    return lost

def _recover_extra_tasks(obj, docs, ts):
    """バックアップに無いが、読めた現行・退避に残るタスク（バックアップ後に追加・進行した作業）を取り戻す。
    検証を通る行は（確定済み以外）未確定として隔離して戻し、通らない行は recovery.lost_tasks に記録する。"""
    have = {t["id"] for t in obj["tasks"]}
    lost, added = [], []
    for doc in docs:
        if doc.get("ledger_id") != obj.get("ledger_id"):
            continue
        for row in doc["tasks"]:
            tid = row.get("id")
            if not isinstance(tid, str) or tid in have or tid in lost:
                continue
            probe = {k: v for k, v in obj.items() if k != "tasks"}
            probe["tasks"] = obj["tasks"] + [row]
            try:
                validate(probe)
            except (ValueError, KeyError, TypeError):
                if ID_RE.match(tid):
                    lost.append(tid)
                continue
            row = json.loads(json.dumps(row))
            if row["status"] not in ("done", "cancelled", "failed"):
                old = row["status"]
                row["generation"] += 1
                row["history"].append({"at": ts, "rev": obj["revision"], "from": old, "to": "unknown", "by": "restore",
                                       "why": f"restore_recovered_task({old})"})
                row["status"], row["lease"], row["handoff"] = "unknown", None, None
                row["note"] = "復元時にバックアップへ無く、退避から取り戻した作業。結果物を探して reconcile してください"
            obj["tasks"].append(row)
            have.add(tid)
            added.append(tid)
    return added, lost

def restore_from_backup():
    """.bak の原文を別名で保全し、台帳は『実行再開を禁止した新しい世代』として書く。
    running/waiting および開始有無を確定できない ready を unknown へ隔離し、旧トークンは全て無効。
    生存中・生存確認不能の外部実行があれば置換しない（P0-02）。台帳から消えた実行は履歴へ戻し、照合対象として recovery に残す。
    確定済み（done/cancelled）は巻き戻さない。失敗回数は退避・現行の最大値を保持する。未確定操作の照合(recovery-ack)まで start 不可。"""
    with lock(True):
        st, info = load_state()
        if st == "ok":
            raise ChronosError(1, "本体は正常です。restore は不要です（何もしません）")
        b = bak_path()
        if not b.exists():
            raise ChronosError(1, ".bak がありません。復元できません")
        try:
            raw = b.read_bytes(); obj = json.loads(raw.decode("utf-8")); validate(obj)
        except (ValueError, UnicodeDecodeError, OSError) as e:
            raise ChronosError(1, f".bak も壊れています（{e}）。何も変更していません")
        assert_no_live_exec_locks()  # 生存中・確認不能の外部実行がある間は、台帳を置換しない（何も書かない）
        saved = None
        corrupt_raw = None
        if ledger_path().exists():
            corrupt_raw = ledger_path().read_bytes()
            saved = unique_path(private_dir() / f"ledger.corrupt-{utc_stamp()}.json")
            atomic_write_bytes(saved, corrupt_raw)
        raw_copy = unique_path(private_dir() / f"ledger.restored-raw-{utc_stamp()}.json")
        atomic_write_bytes(raw_copy, raw)  # 原文はこの別名で保全（本体には実行権を戻さない）
        sst, sdoc = settled_load(obj.get("ledger_id"))
        uncertain, unreadable_current, seen_attempts, docs = _scan_uncertain_from_artifacts(
            obj, corrupt_raw, expected_ids=(sdoc["tasks"].keys() if sst == "ok" else ()))
        ts = iso(now())
        # 台帳・.bak と独立した確定記録の床（確定結果・失敗回数・消失作業）を先に適用する（G-1）
        if sst != "ok":
            # 確定記録を読めない／無い＝未実行・未確定でないことも、失敗回数の床も証明できない。
            # 旧版からの移行直後など、既存の台帳・.bak があるのに確定記録が無い場合も同じく保守側に倒す（P0-2）
            unreadable_current = True
        bak_attempts = {t["id"]: t["attempts"] for t in obj["tasks"]}  # 床の適用前の試行回数（二重計上の防止。P2-2）
        obj["revision"] = max(obj["revision"], settled_max_rev(sdoc) if sst == "ok" else 0) + 1  # 確定記録の世代より巻き戻さない
        obj["epoch"] = obj.get("epoch", 0) + 1
        obj["updated"] = ts
        settled_added, settled_lost = [], []
        if sst == "ok":
            settled_added, settled_unc, settled_lost = settled_apply(obj, sdoc, ts)
            for tid_, why_ in settled_unc.items():
                uncertain.setdefault(tid_, why_)
        lost_execs = reinsert_journal_execs(obj, obj["revision"], ts)
        # 実行ロックが欠落し、終了の確定（確認できた終了記録・本人の個別確認）が無い実行は、置換を止めずに復旧情報へ残す（G-2）
        jb, je, _ = journal_records()
        jconf = journal_confirm_ids()
        for eid_, b_ in sorted(jb.items(), key=lambda kv: str(kv[1].get("at"))):
            if b_.get("ledger_id") == obj.get("ledger_id") and eid_ not in jconf and not journal_end_confirmed(je.get(eid_)) \
                    and exec_liveness(eid_) == "missing" and eid_ not in lost_execs:
                lost_execs.append(eid_)
        extra_added, lost_tasks = _recover_extra_tasks(obj, docs, ts)
        added_tasks = settled_added + extra_added
        lost_tasks = list(dict.fromkeys(settled_lost + lost_tasks))
        # 退避・現行に残る承認消費/失効履歴を回収する（復旧で承認消費を巻き戻さない。P0-04）
        consumed_by_task = {}
        for doc in docs:
            if doc.get("ledger_id") != obj.get("ledger_id"):
                continue
            for row in doc.get("tasks", []):
                rtid = row.get("id")
                if not isinstance(rtid, str):
                    continue
                s_ids = consumed_by_task.setdefault(rtid, set())
                for h in row.get("history", []):
                    if isinstance(h, dict):
                        if isinstance(h.get("na_consumed"), str) and h["na_consumed"]:
                            s_ids.add(h["na_consumed"])
                        for rid in (h.get("na_revoked") or ()):
                            if isinstance(rid, str) and rid:
                                s_ids.add(rid)
        if sst == "ok":  # 確定記録に残る消費済み・失効済み承認も復活させない
            for rtid, ent_ in sdoc["tasks"].items():
                consumed_by_task.setdefault(rtid, set()).update(ent_.get("dead", []))
        quarantined = []
        for t in obj["tasks"]:
            if t["id"] in added_tasks:
                if t["status"] == "unknown":
                    quarantined.append(t["id"])
                continue
            old = t["status"]
            reason = None
            if old in ("done", "cancelled"):
                reason = None  # 確定済みは巻き戻さない（古い退避の running/unknown・成果物の存在では隔離しない）
            elif old in ("running", "waiting"):
                reason = old
            elif old == "unknown":
                reason = "unknown"
            elif t["id"] in uncertain:
                reason = uncertain[t["id"]]
            elif open_execs(t):
                reason = "open_exec"
            elif old == "ready" and unreadable_current:
                reason = "corrupt_unreadable"
            # 実行中だった試行の結果が失われた可能性。失敗に数えて上限の迂回を防ぐ。
            # waiting は結果が返って失敗していた可能性があるため、確定記録の床が無いときは同様に数える（P0-2）。
            # 確定記録の床（失敗回数）を適用済みなら、その試行を二重に数えない（max で合わせる。P2-2）
            if old == "running" or (old == "waiting" and sst != "ok"):
                t["attempts"] = max(t["attempts"], bak_attempts.get(t["id"], t["attempts"]) + 1)
            t["attempts"] = max(t["attempts"], seen_attempts.get(t["id"], 0))
            if reason is not None:
                if old != "unknown":
                    t["generation"] += 1
                    t["history"].append({"at": ts, "rev": obj["revision"], "from": old, "to": "unknown",
                                         "by": "restore", "why": f"restore_quarantine({reason})"})
                    t["status"], t["lease"], t["handoff"] = "unknown", None, None
                    t["note"] = "バックアップ復元時に実行有無を確定できなかった作業。結果物を探して reconcile してください"
                quarantined.append(t["id"])
            # 復旧をまたいで未消費承認を持ち越さない／失われた現行台帳で消費済みの承認を復活させない（P0-04）
            prior_dead = set(consumed_by_task.get(t["id"], set()))
            for h in t["history"]:
                if isinstance(h.get("na_consumed"), str) and h["na_consumed"]:
                    prior_dead.add(h["na_consumed"])
                for rid in (h.get("na_revoked") or ()):
                    if isinstance(rid, str) and rid:
                        prior_dead.add(rid)
            unconsumed_in_bak = [h["na_id"] for h in t["history"] if isinstance(h.get("na_id"), str) and h["na_id"] not in prior_dead]
            revoke_ids = sorted(set(unconsumed_in_bak) | (consumed_by_task.get(t["id"], set()) - {
                h.get("na_consumed") for h in t["history"] if h.get("na_consumed")
            }))
            if revoke_ids:
                t["history"].append({"at": ts, "rev": obj["revision"], "from": t["status"], "to": t["status"],
                                     "by": "restore", "why": "restore_revoke_approvals", "na_revoked": revoke_ids})
        # 解除前に再度復元しても、未解決の復旧情報（隔離・消失実行・消失作業）を新しい辞書で置き換えず引き継ぐ（G-2）
        prev_rec = obj.get("recovery")
        prior = [r for r in ([obj.get("recovery")] + ([sdoc.get("recovery")] if sst == "ok" else [])
                             + [d_.get("recovery") for d_ in docs if d_.get("ledger_id") == obj.get("ledger_id")])
                 if isinstance(r, dict) and r.get("pending")]
        by_id_now = {t["id"] for t in obj["tasks"]}
        for r in prior:
            for x in r.get("lost_execs", []):
                if x not in lost_execs:
                    lost_execs.append(x)
            for x in list(r.get("lost_tasks", [])) + list(r.get("quarantined", [])):
                if x not in by_id_now and x not in lost_tasks:
                    lost_tasks.append(x)
        lost_tasks = [x for x in lost_tasks if x not in by_id_now]
        obj["recovery"] = {"pending": True, "at": ts, "restored_revision": obj["revision"] - 1,
                           "quarantined": list(dict.fromkeys(quarantined)), "reconciled": [],
                           "lost_execs": lost_execs, "lost_tasks": lost_tasks}
        resolved_before = recovery_resolved_history(
            *([prev_rec] + ([sdoc.get("recovery")] if sst == "ok" else []) + [d_.get("recovery") for d_ in docs if d_.get("ledger_id") == obj.get("ledger_id")]))
        if resolved_before:  # 解決済みの復旧履歴は新しい復旧操作で消さない。未解決(pending)とは別の欄に持つ
            obj["recovery"]["resolved"] = resolved_before
        validate(obj)
        write_ledger(obj, bak_same=True)  # 確定記録にも反映。.bak も復元後の台帳にし、直後の再破損で未解決情報を失わない
        return saved, obj, raw_copy, list(dict.fromkeys(quarantined))


# ---------- 証拠 ----------
def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def _stat_id(st):
    return (st.st_size, st.st_mtime_ns, st.st_ino, st.st_dev)

def check_evidence_file(path, keep_open=False):
    """(record, warnings) または keep_open=True なら (record, warnings, (fd, rp, st1))。
    拒否は ChronosError(1)。読取・ハッシュ中の変更や差し替えは拒否する。"""
    p = Path(path).expanduser()
    try:
        rp = p.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ChronosError(1, f"証拠ファイルが存在しません: {path}")
    if is_protected_target(rp):
        raise ChronosError(1, f"台帳・設定・鍵・証拠/引き渡し置き場などの保護対象は証拠にできません: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(rp), flags)  # 解決後にリンクへ差し替えられていたら ELOOP で拒否
    except OSError as e:
        raise ChronosError(1, f"証拠ファイルを開けません（差し替え・権限の可能性）: {path} ({e.strerror})")
    ok = False
    try:
        st1 = os.fstat(fd)
        if not stat.S_ISREG(st1.st_mode):
            raise ChronosError(1, f"証拠は通常ファイルである必要があります（ディレクトリ等は不可）: {path}")
        if st1.st_size < 1:
            raise ChronosError(1, f"証拠ファイルが0バイトです: {path}")
        h, n = hashlib.sha256(), 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            h.update(chunk); n += len(chunk)
        st2 = os.fstat(fd)
        if _stat_id(st1) != _stat_id(st2) or n != st1.st_size:
            raise ChronosError(1, f"証拠ファイルが読取中に変更されました。登録しません: {path}")
        try:
            st3 = os.lstat(str(rp))
        except OSError:
            raise ChronosError(1, f"証拠ファイルが登録中に消えました: {path}")
        if stat.S_ISLNK(st3.st_mode) or (st3.st_ino, st3.st_dev) != (st1.st_ino, st1.st_dev):
            raise ChronosError(1, f"証拠ファイルが登録中に差し替えられました: {path}")
        warns = []
        if not any(str(rp).startswith(str(base) + os.sep) for base in (ROOT.resolve(), Path("/mnt/data"))):
            warns.append("警告: 証拠がリポジトリと /mnt/data の外にあり、消える可能性があります")
        rec = {"kind": "file", "path": str(rp), "sha256": h.hexdigest(), "size": n, "recorded": iso(now())}
        ok = True
        if keep_open:
            return rec, warns, (fd, rp, st1)
        return rec, warns
    finally:
        if not (keep_open and ok):
            os.close(fd)

def verify_held_evidence(held):
    """登録確定直前に、保持した全証拠FDが変更・差し替えされていないことを一括検証する。"""
    for fd, rp, st1 in held:
        st_now = os.fstat(fd)
        if _stat_id(st1) != _stat_id(st_now):
            raise ChronosError(1, f"証拠ファイルが登録確定前に変更されました。登録しません: {rp}")
        try:
            st_path = os.lstat(str(rp))
        except OSError:
            raise ChronosError(1, f"証拠ファイルが登録確定前に消えました: {rp}")
        if stat.S_ISLNK(st_path.st_mode) or _stat_id(st1) != _stat_id(st_path):
            raise ChronosError(1, f"証拠ファイルが登録確定前に差し替えられました: {rp}")

def check_evidence_text(text):
    s = (text or "").strip()
    if len("".join(s.split())) < 10:
        raise ChronosError(1, "証拠テキストは空白以外10文字以上が必要です")
    if unicodedata.normalize("NFKC", s).casefold() in FAKE_EVIDENCE:
        raise ChronosError(1, "証拠テキストが偽値リストに該当します")
    return s

def _safe_subdir(d):
    """private 直下の専用ディレクトリ。シンボリックリンクや private 外への解決は拒否。"""
    ensure_private()
    if d.is_symlink():
        raise ChronosError(1, f"{d.name}/ がシンボリックリンクです。拒否します")
    d.mkdir(mode=0o700, exist_ok=True)
    if not inside(private_dir(), d) or d.resolve().parent != private_dir().resolve():
        raise ChronosError(1, f"{d.name}/ が private/ の外に解決されます。拒否します")
    return d

def safe_child(dirpath, filename):
    """専用ディレクトリ直下のファイルパス。境界外・リンクは拒否。"""
    d = _safe_subdir(dirpath)
    p = d / filename
    if p.is_symlink() or p.resolve().parent != d.resolve():
        raise ChronosError(1, f"保存先が専用ディレクトリの外です: {filename}")
    return p

def store_text_evidence(tid, n, text):
    """テキスト証拠を O_EXCL の新規作成（0400）で保存する。既存ファイルは決して置換しない（P0-03）。"""
    check_id(tid)
    ed = _safe_subdir(evidence_dir())
    raw = (text + "\n").encode("utf-8")
    while True:
        path = safe_child(ed, f"{tid}-{n}.txt")
        try:
            atomic_write_new_bytes(path, raw, mode=0o400)
            break
        except FileExistsError:
            n += 1  # 既存の証拠は上書きしない（確認と作成の間に作られても拒否される）
    rec = {"kind": "file", "path": str(path.resolve()), "sha256": hashlib.sha256(raw).hexdigest(),
           "size": len(raw), "recorded": iso(now())}
    if sha256_file(path) != rec["sha256"]:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise ChronosError(1, "保存した証拠の内容が書込み直後に一致しません。登録しません")
    return rec

def snapshot_evidence(tid, rec, fd):
    """検証済みの証拠を、変更不能な保存対象（private/evidence/ 配下・読取専用・O_EXCL新規）として確定する。
    保持中のFDから読み直し、台帳へ登録する sha256/サイズと一致しなければ保存せず拒否する（登録確定までの差し替え対策）。
    戻り値: 保存先の絶対パス（文字列）。"""
    check_id(tid)
    ed = _safe_subdir(evidence_dir())
    sha12 = rec["sha256"][:12]
    k = 1
    while True:
        path = safe_child(ed, f"{tid}-snap{k}-{sha12}.bin")
        if not os.path.lexists(path):
            break
        k += 1
    os.lseek(fd, 0, os.SEEK_SET)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    out_fd = os.open(str(path), flags, 0o400)
    ok = False
    try:
        h, n = hashlib.sha256(), 0
        with os.fdopen(out_fd, "wb") as f:
            while True:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    break
                h.update(chunk); n += len(chunk); f.write(chunk)
            f.flush(); os.fsync(f.fileno())
        if h.hexdigest() != rec["sha256"] or n != rec["size"]:
            raise ChronosError(1, "証拠ファイルが登録確定前に変更されました。登録しません（保存した写しは破棄しました）")
        _fsync_dir(path.parent)
        ok = True
        return str(path.resolve())
    finally:
        if not ok:
            with contextlib.suppress(OSError):
                os.unlink(path)

def evidence_real_path(e):
    """証拠レコードの実体パス。相対パスは private 内に限る。範囲外は None。"""
    p = Path(e["path"])
    if p.is_absolute():
        return p
    q = private_dir() / p
    return q if inside(private_dir(), q) else None

def display_path(path):
    """表示用: private 内の絶対パスは相対にする（環境依存の絶対パスを持ち出さない）。"""
    p = Path(path)
    if p.is_absolute():
        with contextlib.suppress(ValueError, OSError):
            return str(p.resolve().relative_to(private_dir().resolve()))
    return str(path)

def export_path(path):
    """持ち出し用: 環境依存の絶対パスを最小化する（private/・リポジトリ内は相対、外部はbasenameのみ）。"""
    p = Path(path)
    if p.is_absolute():
        with contextlib.suppress(ValueError, OSError):
            return str(p.resolve().relative_to(private_dir().resolve()))
        # 相対証拠パスは取込後に常に private 基準で解決される。リポジトリ基準の相対化はしない（基準の不一致を防ぐ。P0-06）
        name = p.name or "evidence"
        return f"external/{name}" if name not in (".", "..") else "external/file"
    return str(path)

# 利用者名の部分: 英数字に限らない（Unicode可）・大文字小文字を区別しない・末尾の区切り文字が無くても対象（GP-02）。
# 「/」「／」・空白・引用符・山括弧・縦線・バックスラッシュで終わる。<user> の形（既に匿名化済み）には一致しない（冪等）。
HOME_PATH_RE = re.compile(r"(?i:[/\uff0f]home)[/\uff0f]([^/\uff0f\s\"'`<>|\\]+)")
_TRAILING_PUNCT_RE = re.compile(r"[,;:.!?)\]}]+$")

def _home_sub(m):
    name = m.group(1)
    tail = _TRAILING_PUNCT_RE.search(name)
    keep = tail.group(0) if tail else ""
    if keep == name:  # 句読点だけ（/home/.. 等）は利用者名ではない
        return m.group(0)
    return "/home/<user>" + keep

def redact_note(text, *, normalized=False):
    """持ち出し用の note から環境依存の絶対パス（private/・ROOT・/home/...）を除去する。"""
    s = norm(text) if normalized else str(text or "")
    for base, label in ((str(private_dir().resolve()), ""), (str(ROOT.resolve()), "")):
        if normalized:
            base = norm(base)
        if base:
            s = s.replace(base + os.sep, label)
            s = s.replace(base, "<private>" if base == (norm(str(private_dir().resolve())) if normalized else str(private_dir().resolve())) else "<repo>")
    return HOME_PATH_RE.sub(_home_sub, s)

def _is_stored_text_evidence(p):
    ed = evidence_dir()
    if ed.is_symlink() or not ed.is_dir():
        return False
    try:
        return not p.is_symlink() and p.resolve().parent == ed.resolve() and inside(private_dir(), ed)
    except (OSError, RuntimeError):
        return False

BAD_LABELS = ("MISSING", "CHANGED", "BADPATH", "NOEVIDENCE")

def _verify_one(raw_path, size, sha, imported, snapshot=False):
    """1つの実体を検証して (label, detail)。取込済み・絶対パスにも通常登録時と同じ安全条件（保護対象・リンク・サイズ・読取安定性）を適用する。"""
    tag = (" (imported)" if imported else "") + (" (snapshot)" if snapshot else "")
    p = evidence_real_path({"path": raw_path})
    if p is None:
        return ("BADPATH", raw_path + tag)
    shown = display_path(raw_path) + tag
    try:
        st0 = os.lstat(str(p))
    except FileNotFoundError:
        return ("MISSING", shown)
    except OSError:
        return ("BADPATH", shown)
    if stat.S_ISLNK(st0.st_mode) or not stat.S_ISREG(st0.st_mode):
        return ("BADPATH", shown)
    if is_protected_target(p) and not _is_stored_text_evidence(p):
        return ("BADPATH", shown)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(p), flags)
    except OSError:
        return ("BADPATH", shown)
    try:
        st1 = os.fstat(fd)
        if not stat.S_ISREG(st1.st_mode):
            return ("BADPATH", shown)
        if (st1.st_ino, st1.st_dev) != (st0.st_ino, st0.st_dev):  # 確認したパスと開いた実体が違う（差し替え）
            return ("CHANGED", shown)
        if st1.st_size < 1 or st1.st_size != size:
            return ("CHANGED", shown)
        h, n = hashlib.sha256(), 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            h.update(chunk); n += len(chunk)
        st2 = os.fstat(fd)
        try:
            st3 = os.lstat(str(p))
        except OSError:
            return ("MISSING", shown)
    finally:
        os.close(fd)
    if stat.S_ISLNK(st3.st_mode) or (st3.st_ino, st3.st_dev) != (st1.st_ino, st1.st_dev):
        return ("CHANGED", shown)  # 読取後にパスが別実体へ差し替わった
    if _stat_id(st1) != _stat_id(st2) or n != size or h.hexdigest() != sha:
        return ("CHANGED", shown)
    return ("OK", shown)

def verify_task_evidence(t):
    """[(label, detail)] label: OK/MISSING/CHANGED/BADPATH/NOEVIDENCE/LEGACY。
    登録した元ファイルと、固定した写し（snapshot）の両方を検証する。"""
    out = []
    if not t["evidence"]:
        if t["status"] == "done":
            if t.get("legacy_unverified"):
                return [("LEGACY", "v1のdone（証拠なし・未検証）")]
            return [("NOEVIDENCE", "done なのに証拠が無い")]
        return out
    for e in t["evidence"]:
        if e["kind"] == "legacy":
            out.append(("LEGACY", "v1の文字列証拠（未検証）"))
            continue
        out.append(_verify_one(e["path"], e["size"], e["sha256"], e.get("imported")))
        if e.get("snapshot"):
            out.append(_verify_one(e["snapshot"], e["size"], e["sha256"], e.get("imported"), snapshot=True))
    return out
