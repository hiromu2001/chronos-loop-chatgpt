"""Chronos-Loop コア: パス解決・検証・原子的保存・プロセス間ロック・証拠確認（標準ライブラリのみ）。"""
import contextlib, hashlib, json, os, re, shutil, tempfile, time, unicodedata, uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = 2
STATUSES = ("ready", "running", "waiting", "unknown", "done", "failed", "cancelled")
ACTIVE = ("ready", "running", "waiting", "unknown")
ROLES = ("design", "implement", "review")
LOCK_TIMEOUT = 10.0
FAKE_EVIDENCE = {"false", "true", "none", "null", "nil", "0", "1", "no", "yes", "n/a", "na", "-",
                 "todo", "tbd", "なし", "未", "済", "ok"}


class ChronosError(Exception):
    """code: 1=入力/遷移/証拠の拒否 2=未初期化・破損 3=競合 4=ロック待ち時間切れ"""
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

def ensure_private():
    d = private_dir()
    if not d.exists():
        d.mkdir(parents=True, mode=0o700)
    return d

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
def make_key(title, domain): return norm(title) + "|" + norm(domain)
def new_id(): return uuid.uuid4().hex[:8]


# ---------- 検証 ----------
def _req(cond, msg):
    if not cond:
        raise ValueError(msg)

def validate(d):
    _req(isinstance(d, dict), "ルートがオブジェクトではない")
    _req(d.get("schema") == SCHEMA, "schema が 2 ではない")
    _req(isinstance(d.get("ledger_id"), str) and d["ledger_id"], "ledger_id 不正")
    _req(isinstance(d.get("revision"), int) and not isinstance(d["revision"], bool) and d["revision"] >= 0, "revision 不正")
    _req(isinstance(d.get("updated"), str), "updated 不正")
    _req(isinstance(d.get("tasks"), list), "tasks 不正")
    seen = set()
    for t in d["tasks"]:
        _req(isinstance(t, dict), "task がオブジェクトではない")
        for k, ty in (("id", str), ("key", str), ("title", str), ("owner", str), ("status", str),
                      ("generation", int), ("attempts", int), ("evidence", list), ("history", list), ("note", str)):
            _req(isinstance(t.get(k), ty) and not isinstance(t.get(k), bool), f"task.{k} 不正")
        _req(t["id"] not in seen, "id 重複"); seen.add(t["id"])
        _req(t["status"] in STATUSES, "status 列挙外")
        _req(t.get("domain") is None or isinstance(t["domain"], str), "domain 不正")
        _req(t.get("role") in (None,) + ROLES, "role 列挙外")
        _req(t["generation"] >= 0 and t["attempts"] >= 0, "数値が負")
        lease = t.get("lease", "missing")
        if t["status"] == "running":
            _req(isinstance(lease, dict) and all(isinstance(lease.get(k), str) for k in ("token", "holder", "expires")), "running の lease 不正")
            parse_ts(lease["expires"])
        else:
            _req(lease is None, "running 以外の lease は null")
        for e in t["evidence"]:
            _req(isinstance(e, dict) and e.get("kind") in ("file", "legacy"), "evidence.kind 不正")
            if e["kind"] == "file":
                _req(isinstance(e.get("path"), str) and isinstance(e.get("sha256"), str) and isinstance(e.get("size"), int), "file証拠不正")
            else:
                _req(isinstance(e.get("text"), str), "legacy証拠不正")
        for h in t["history"]:
            _req(isinstance(h, dict) and isinstance(h.get("at"), str) and isinstance(h.get("to"), str), "history 不正")


def new_ledger():
    return {"schema": SCHEMA, "ledger_id": str(uuid.uuid4()), "revision": 0,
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
    if isinstance(obj, dict) and "schema" not in obj and isinstance(obj.get("tasks"), list):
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
@contextlib.contextmanager
def lock(exclusive=True):
    if fcntl is None:
        if exclusive:
            raise ChronosError(1, "未対応環境: fcntl が無いため書き換え系コマンドは使えません")
        yield; return
    if exclusive:
        ensure_private()
    elif not private_dir().exists():
        yield; return
    f = open(lock_path(), "a+")
    try:
        deadline = time.monotonic() + LOCK_TIMEOUT
        flag = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        while True:
            try:
                fcntl.flock(f, flag | fcntl.LOCK_NB); break
            except OSError:
                if time.monotonic() >= deadline:
                    raise ChronosError(4, "ロック待ちが10秒を超えました（他のプロセスが台帳を使用中）")
                time.sleep(0.1)
        yield
    finally:
        f.close()


# ---------- 原子的保存 ----------
def _fsync_dir(d):
    try:
        fd = os.open(str(d), os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)
    except OSError:
        pass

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

def dumps(data): return json.dumps(data, ensure_ascii=False, indent=2) + "\n"

def write_ledger(data):
    """検証→tmp書込→fsync→（現行が正常なら）.bak更新→ledger.jsonへ置換。例外時は本体に触れない。"""
    validate(data)
    p, b = ledger_path(), bak_path()
    ensure_private()
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".ledger.", suffix=".tmp")
    bak_tmp = None
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(dumps(data).encode("utf-8")); f.flush(); os.fsync(f.fileno())
        if p.exists() and load_state()[0] == "ok":
            fd2, bak_tmp = tempfile.mkstemp(dir=p.parent, prefix=".ledger.bak.", suffix=".tmp")
            with os.fdopen(fd2, "wb") as f:
                f.write(p.read_bytes()); f.flush(); os.fsync(f.fileno())
            os.replace(bak_tmp, b); bak_tmp = None
        os.replace(tmp, p); tmp = None
        _fsync_dir(p.parent)
    finally:
        for t in (tmp, bak_tmp):
            if t:
                with contextlib.suppress(OSError): os.unlink(t)


# ---------- トランザクション ----------
class Tx:
    def __init__(self, data):
        self.data, self.dirty = data, True
    def skip(self): self.dirty = False
    @property
    def rev(self): return self.data["revision"] + 1  # この変更が付ける revision

def hist(tx, t, frm, to, by, why=""):
    t["history"].append({"at": iso(now()), "rev": tx.rev, "from": frm, "to": to, "by": by, "why": why})

def expire_leases(tx):
    n = now()
    for t in tx.data["tasks"]:
        if t["status"] == "running" and parse_ts(t["lease"]["expires"]) <= n:
            hist(tx, t, "running", "unknown", t["lease"]["holder"], "lease_expired")
            t["status"], t["lease"] = "unknown", None
            t["note"] = "リース期限切れ。副作用の有無が不明なため reconcile で照合してください"

@contextlib.contextmanager
def ledger_tx(expect_rev=None):
    st, info = load_state()
    if st != "ok":
        raise state_error(st, info)
    with lock(True):
        st, data = load_state()
        if st != "ok":
            raise state_error(st, data)
        if expect_rev is not None and expect_rev != data["revision"]:
            raise ChronosError(3, f"revision 競合: 現在 {data['revision']} / 指定 {expect_rev}")
        tx = Tx(data)
        expire_leases(tx)
        yield tx
        if tx.dirty:
            data["revision"] += 1
            data["updated"] = iso(now())
            write_ledger(data)

@contextlib.contextmanager
def ledger_read():
    """読み取り専用（LOCK_SH）。"""
    st, info = load_state()
    if st != "ok":
        raise state_error(st, info)
    with lock(False):
        st, data = load_state()
        if st != "ok":
            raise state_error(st, data)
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

def migrate_v1():
    """('migrated'|'noop', backup_path|None)"""
    st, info = load_state()
    if st == "ok":
        return "noop", None
    if st != "v1":
        raise state_error(st, info)
    with lock(True):
        st, v1 = load_state()
        if st == "ok":
            return "noop", None
        if st != "v1":
            raise state_error(st, v1)
        bk = unique_path(private_dir() / f"ledger.v1-{utc_stamp()}.json")
        shutil.copyfile(ledger_path(), bk)
        data = new_ledger(); data["revision"] = 1
        ts = iso(now())
        for o in v1["tasks"]:
            if not isinstance(o, dict):
                continue
            title = str(o.get("title", ""))
            old = o.get("status", "ready")
            status = {"ready": "ready", "running": "unknown", "done": "done"}.get(old, "ready")
            ev = []
            if status == "done" and o.get("evidence"):
                ev = [{"kind": "legacy", "text": str(o["evidence"]), "verified": False}]
            why = "v1_migration" + ("(running→unknown)" if old == "running" else "")
            data["tasks"].append({
                "id": str(o.get("id") or new_id()), "key": make_key(title, None), "title": title,
                "domain": None, "role": None, "owner": str(o.get("owner", "chatgpt")), "status": status,
                "generation": 0, "lease": None, "attempts": 0, "evidence": ev,
                "note": "v1から移行（実行状況は要照合）" if status == "unknown" else "",
                "history": [{"at": str(o.get("created") or ts), "rev": 1, "from": None, "to": status, "by": "migrate", "why": why}]})
        write_ledger(data)
        return "migrated", bk

def restore_from_backup():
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
        saved = None
        if ledger_path().exists():
            saved = unique_path(private_dir() / f"ledger.corrupt-{utc_stamp()}.json")
            shutil.copyfile(ledger_path(), saved)
        atomic_write_bytes(ledger_path(), raw)
        return saved, obj


# ---------- 証拠 ----------
def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def check_evidence_file(path):
    """(record, warnings)。拒否は ChronosError(1)。"""
    p = Path(path).expanduser()
    try:
        rp = p.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ChronosError(1, f"証拠ファイルが存在しません: {path}")
    if not rp.is_file():
        raise ChronosError(1, f"証拠は通常ファイルである必要があります（ディレクトリ等は不可）: {path}")
    size = rp.stat().st_size
    if size < 1:
        raise ChronosError(1, f"証拠ファイルが0バイトです: {path}")
    warns = []
    if not any(str(rp).startswith(str(base) + os.sep) for base in (ROOT.resolve(), Path("/mnt/data"))):
        warns.append("警告: 証拠がリポジトリと /mnt/data の外にあり、消える可能性があります")
    return {"kind": "file", "path": str(rp), "sha256": sha256_file(rp), "size": size, "recorded": iso(now())}, warns

def check_evidence_text(text):
    s = (text or "").strip()
    if len("".join(s.split())) < 10:
        raise ChronosError(1, "証拠テキストは空白以外10文字以上が必要です")
    if unicodedata.normalize("NFKC", s).casefold() in FAKE_EVIDENCE:
        raise ChronosError(1, "証拠テキストが偽値リストに該当します")
    return s

def store_text_evidence(tid, n, text):
    ensure_private()
    ed = evidence_dir()
    ed.mkdir(mode=0o700, exist_ok=True)
    path = ed / f"{tid}-{n}.txt"
    atomic_write_text(path, text + "\n")
    return {"kind": "file", "path": str(path.resolve()), "sha256": sha256_file(path),
            "size": path.stat().st_size, "recorded": iso(now())}

def verify_task_evidence(t):
    """[(label, detail)] label: OK/MISSING/CHANGED/LEGACY"""
    out = []
    for e in t["evidence"]:
        if e["kind"] == "legacy":
            out.append(("LEGACY", "v1の文字列証拠（未検証）"))
            continue
        p = Path(e["path"])
        if not p.is_file():
            out.append(("MISSING", e["path"]))
        elif sha256_file(p) != e["sha256"]:
            out.append(("CHANGED", e["path"]))
        else:
            out.append(("OK", e["path"]))
    return out
