#!/usr/bin/env python3
"""担当（モデル）選択: auto推奨・手動固定・外部CLIの段階制許可。

段0 未検出 / 段1 検出のみ（起動しない） / 段2 --version のみ可 / 段3 工程を指定して実行可
（段3は --ack-external-send と --ack-billing の両方が必要）。login/auth/課金系は一切呼ばない。

外部CLIの安全条件（P0-01）:
- 実外部CLIは、版確認（--version）を含め一切起動しない（REAL_CLI_EXEC_VERIFIED=False はソース固定値。環境変数・設定では解除できない）。
  未検証CLIは段2以上へ昇格させず、auto でも選ばない。模擬モード（CHRONOS_EXEC_SIMULATION=1）は独立した模擬実行器で、
  private/sim-bin/ の印付き模擬CLIだけを起動できる（PATH上の実CLIは探さない）。
- 対応CLIの許可リスト（SUPPORTED_CLIS）にあるものだけ段2/3にできる。
- 許可時に実行ファイルを解決・固定（realpath＋sha256＋サイズ/mtime/inode）し、署名（HMAC）付きで保存する。
  実行時はPATHを再探索せず、固定したファイルだけを起動する。変更・手編集された許可は無効。
- exec は台帳の running 作業（--task/--token）・固定した担当・許可した工程と一致するときだけ。
  送信の前後を台帳 history と永続記録（private/exec/）に残し、同じ世代での再送はしない。タイムアウト後は unknown（副作用不明）にする。
- 起動直前の最終確認と起動は設定ロックの下で行い、許可の取消し・再許可と順序が確定する。遅延結果は成功出力にも設定変更にも反映しない。
"""
import sys
sys.dont_write_bytecode = True

import argparse, contextlib, hashlib, hmac, json, os, re, shutil, signal, stat, subprocess, tempfile, time, uuid  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clcore as c  # noqa: E402
from clcore import ChronosError  # noqa: E402

DEFAULTS = {
    "schema": 1,
    "roles": {r: {"mode": "auto", "assignee": None, "fallback_ok": False} for r in c.ROLES},
    "preference": ["cli:codex", "cli:claude", "cli:gemini"],
    "detect": ["codex", "claude", "gemini"],
    "cli": {},
}
FORBIDDEN = {"login", "logout", "auth", "signin", "sign-in", "signup", "billing", "purchase", "subscribe",
             "upgrade", "pay", "payment", "checkout", "buy", "token", "setup-token"}
AUTH_HINTS = ("not logged in", "login required", "please log in", "please login", "unauthorized", "not authenticated", "api key")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
ASSIGNEE_RE = re.compile(r"^(chatgpt|cli:[a-z0-9][a-z0-9._-]*|external:[a-z0-9][a-z0-9._-]*)$")
# 対応CLI。段2/3にできるのはここにあるものだけ。
SUPPORTED_CLIS = ("codex", "claude", "gemini")
# --version がネットワークを必要とするCLIは段2の対象から外す（現状の対応CLIは該当なしと想定。実機確認は未実施）。
NETWORK_VERSION_CLIS = ()
# 設定の args に許す引数（CLIごとの完全一致の許可リスト・コマンド形状全体）
ALLOWED_ARGS = {"codex": {"exec", "-"}, "claude": {"-p", "--print"}, "gemini": {"-p"}}
ALLOWED_ARGV_SHAPES = {
    "codex": {(), ("exec", "-")},
    "claude": {(), ("-p",), ("--print",)},
    "gemini": {(), ("-p",)},
}
# 実機での --version ネットワーク遮断・実行引数形状は未確認。確認が終わるまで、実外部CLIは「起動も版確認も段2以上への昇格もしない」。
# この値はソース上の固定値で、環境変数・設定・運用ルールでは解除できない（Astra P0-01追加）。
REAL_CLI_EXEC_VERIFIED = False
# 模擬試験は、実CLIを選べない独立したデータ駆動の模擬実行器で行う。模擬モード（環境変数 CHRONOS_EXEC_SIMULATION=1）でも、
# 許可するのは private/sim-bin/ 直下の JSON 仕様ファイル（format=chronos-sim-cli-1）のみで、任意のシェルスクリプトは一切起動しない。
# 模擬ワーカーは空環境（env={}）かつ最小標準ライブラリ（json/os/sys/time）のみで動作し、外部バイナリ起動・通信機能を持たない。
SIMULATION_ENV = "CHRONOS_EXEC_SIMULATION"
SIM_DIRNAME = "sim-bin"
SIM_FORMAT = "chronos-sim-cli-1"
SIM_MAX_BYTES = 64 * 1024
SIM_MAX_DELAY = 30.0
SIM_KEYS = {
    "format", "version", "version_rc", "version_stderr", "version_delay",
    "stdout", "stderr", "rc", "delay", "after_delay",
    "signal_file", "wait_file", "mark_file", "echo_stdin",
}
MAX_PROMPT = 2_000_000

SIM_WORKER_CODE = """
import json, os, sys, time
head = sys.stdin.readline()
spec = json.loads(head)
prompt = sys.stdin.read()
MARK_LINES = {"", "--version", "exec -", "-p", "--print"}
def _append_mark(p, line):
    if not p:
        return
    # 既存ファイルが模擬専用印（既知の印行だけ）でなければ追記しない（別ファイルの汚染防止）。
    # 新規なら排他作成（O_EXCL）。既存なら O_NOFOLLOW で開いた同じ fd を検査し、その fd へ追記する（検査後の差替えを許さない。P2-3）
    nf = getattr(os, "O_NOFOLLOW", 0)
    created = False
    try:
        fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY | nf, 0o600)
        created = True
    except FileExistsError:
        try:
            fd = os.open(p, os.O_RDWR | os.O_APPEND | nf)
        except OSError:
            sys.stderr.write("sim mark_file unreadable\\n"); sys.exit(126)
    except OSError:
        sys.stderr.write("sim mark_file unreadable\\n"); sys.exit(126)
    try:
        if not created:
            try:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX)
            except (ImportError, OSError):
                pass
            st = os.fstat(fd)
            if (st.st_mode & 0o170000) != 0o100000 or st.st_size > 1048576:
                sys.stderr.write("sim mark_file is not a sim mark file\\n"); sys.exit(126)
            cur = b""
            while len(cur) < st.st_size:
                chunk = os.pread(fd, st.st_size - len(cur), len(cur))
                if not chunk:
                    break
                cur += chunk
            try:
                bad = any(l not in MARK_LINES for l in cur.decode("utf-8").splitlines())
            except UnicodeDecodeError:
                bad = True
            if bad:
                sys.stderr.write("sim mark_file is not a sim mark file\\n"); sys.exit(126)
        os.write(fd, (line + "\\n").encode("utf-8", "replace"))
    finally:
        os.close(fd)
def _write_signal(p):
    if not p:
        return
    # 新規作成のみ。既存のファイルは（空でも）開き直さず、書き込まずに失敗する（他のファイルの汚染・切り捨て防止）
    try:
        fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        sys.stderr.write("sim signal_file already exists\\n"); sys.exit(126)
    try:
        os.write(fd, b"x\\n")
    finally:
        os.close(fd)
_append_mark(spec.get("mark_file"), " ".join(spec.get("argv", [])))
if spec.get("delay", 0) > 0:
    time.sleep(spec["delay"])
_write_signal(spec.get("signal_file"))
wf = spec.get("wait_file")
if wf:
    deadline = time.monotonic() + 30.0
    while not os.path.exists(wf):
        if time.monotonic() >= deadline:
            sys.stderr.write("sim wait_file timeout\\n")
            sys.exit(124)
        time.sleep(0.05)
if spec.get("after_delay", 0) > 0:
    time.sleep(spec["after_delay"])
out = spec.get("stdout", "")
if spec.get("echo_stdin"):
    out = out + prompt
if out:
    sys.stdout.write(out)
    sys.stdout.flush()
err = spec.get("stderr", "")
if err:
    sys.stderr.write(err)
    sys.stderr.flush()
sys.exit(int(spec.get("rc", 0)))
"""


def exec_simulation():
    return os.environ.get(SIMULATION_ENV) == "1"

def sim_dir(): return c.private_dir() / SIM_DIRNAME

def _is_nonbool_int(v):
    return isinstance(v, int) and not isinstance(v, bool)

def _is_nonbool_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)

def _validate_sim_path(raw, key):
    if not isinstance(raw, str) or not raw:
        raise ChronosError(1, f"模擬CLI仕様の {key} が不正です")
    p = Path(raw).expanduser()
    if p.is_symlink():
        raise ChronosError(1, f"模擬CLI仕様の {key} にシンボリックリンクは指定できません")
    try:
        rp = p.resolve(strict=False)
    except (OSError, RuntimeError):
        raise ChronosError(1, f"模擬CLI仕様の {key} を解決できません")
    if c.is_protected_target(rp) or c.inside(c.private_dir(), rp):
        raise ChronosError(1, f"模擬CLI仕様の {key} に保護対象・private/ 配下は指定できません")
    tmp_root = Path(tempfile.gettempdir()).resolve()
    if not c.inside(tmp_root, rp):
        raise ChronosError(1, f"模擬CLI仕様の {key} は一時ディレクトリ配下に限ります")
    return str(rp)

MARK_LINES = {"", "--version", "exec -", "-p", "--print"}

def _check_mark_file(path):
    """mark_file の既存内容が模擬専用印（既知の印行だけ）でなければ拒否する。無ければ可。"""
    p = Path(path)
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return
    except OSError:
        raise ChronosError(1, "模擬CLI仕様の mark_file を確認できません")
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size > 1048576:
        raise ChronosError(1, "模擬CLI仕様の mark_file が通常ファイルではありません")
    try:
        cur = p.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise ChronosError(1, "模擬CLI仕様の mark_file を読めません")
    if any(line not in MARK_LINES for line in cur.splitlines()):
        raise ChronosError(1, "模擬CLI仕様の mark_file は模擬専用印ファイル以外を指定できません（既存ファイルを汚染しません）")

def read_sim_spec_raw(path):
    """模擬仕様ファイルの生バイトを1回だけ読む（場所・リンク・サイズ・読取安定性を検証）。
    承認SHAと照合したこの生バイトだけを parse_sim_spec へ渡し、読み直しで差し替えを許さない。"""
    try:
        p = Path(path)
        if p.is_symlink() or sim_dir().is_symlink():
            raise ValueError("symlink")
        rp = p.resolve(strict=True)
        if rp.parent != sim_dir().resolve():
            raise ValueError("outside sim-bin")
        fd = os.open(str(rp), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            st1 = os.fstat(fd)
            if not stat.S_ISREG(st1.st_mode) or st1.st_size > SIM_MAX_BYTES:
                raise ValueError("not regular or too large")
            chunks = []
            while True:
                b = os.read(fd, 65536)
                if not b:
                    break
                chunks.append(b)
            raw = b"".join(chunks)
            st2 = os.fstat(fd)
            if (st1.st_size, st1.st_mtime_ns, st1.st_ino, st1.st_dev) != \
                    (st2.st_size, st2.st_mtime_ns, st2.st_ino, st2.st_dev) or len(raw) != st1.st_size:
                raise ValueError("changed while reading")
        finally:
            os.close(fd)
        if b"\0" in raw:
            raise ValueError("binary")
        return raw
    except (OSError, ValueError, RuntimeError):
        raise ChronosError(1, "模擬CLI仕様として不正です（private/sim-bin/ 直下の JSON 仕様のみ許可。シェルスクリプトは起動しません）")

def parse_sim_spec(raw):
    """生バイトから模擬CLI仕様を厳密検証して返す。シェルスクリプト・未知キーは一切受け付けない。"""
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ChronosError(1, "模擬CLI仕様として不正です（private/sim-bin/ 直下の JSON 仕様のみ許可。シェルスクリプトは起動しません）")
    if not isinstance(obj, dict) or obj.get("format") != SIM_FORMAT:
        raise ChronosError(1, f"模擬CLI仕様の format は {SIM_FORMAT!r} が必要です")
    unknown = set(obj) - SIM_KEYS
    if unknown:
        raise ChronosError(1, f"模擬CLI仕様に未許可の項目があります: {sorted(unknown)}")
    for k in ("version", "version_stderr", "stdout", "stderr"):
        if k in obj and not isinstance(obj[k], str):
            raise ChronosError(1, f"模擬CLI仕様の {k} は文字列が必要です")
    for k in ("version_rc", "rc"):
        if k in obj and not _is_nonbool_int(obj[k]):
            raise ChronosError(1, f"模擬CLI仕様の {k} は整数が必要です")
    for k in ("version_delay", "delay", "after_delay"):
        if k in obj and (not _is_nonbool_num(obj[k]) or not (0.0 <= float(obj[k]) <= SIM_MAX_DELAY)):
            raise ChronosError(1, f"模擬CLI仕様の {k} は 0〜{SIM_MAX_DELAY} の数値が必要です")
    if "echo_stdin" in obj and not isinstance(obj["echo_stdin"], bool):
        raise ChronosError(1, "模擬CLI仕様の echo_stdin は真偽値が必要です")
    out = {
        "format": SIM_FORMAT,
        "version": obj.get("version", "sim 1.0"),
        "version_rc": int(obj.get("version_rc", 0)),
        "version_stderr": obj.get("version_stderr", ""),
        "version_delay": float(obj.get("version_delay", 0.0)),
        "stdout": obj.get("stdout", ""),
        "stderr": obj.get("stderr", ""),
        "rc": int(obj.get("rc", 0)),
        "delay": float(obj.get("delay", 0.0)),
        "after_delay": float(obj.get("after_delay", 0.0)),
        "echo_stdin": bool(obj.get("echo_stdin", False)),
    }
    for k in ("signal_file", "wait_file", "mark_file"):
        if obj.get(k) is not None:
            out[k] = _validate_sim_path(obj[k], k)
    if out.get("mark_file"):
        _check_mark_file(out["mark_file"])
    return out

def load_sim_spec(path):
    """private/sim-bin/ 直下のデータ駆動模擬CLI仕様（JSON）を厳密検証して返す。"""
    return parse_sim_spec(read_sim_spec_raw(path))

def is_sim_spec(path):
    try:
        load_sim_spec(path)
        return True
    except ChronosError:
        return False

def _sim_append_mark(path, line):
    """模擬専用印ファイルへ1行追記する。新規は排他作成。既存は O_NOFOLLOW で開いた fd をその場で検査し、同じ fd へ追記する
    （パスを開き直さないので、検査と追記の間の差替え・リンク化で別ファイルを汚染しない。P2-3）。"""
    if not path:
        return
    nf = getattr(os, "O_NOFOLLOW", 0)
    created = False
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | nf, 0o600)
        created = True
    except FileExistsError:
        try:
            fd = os.open(path, os.O_RDWR | os.O_APPEND | nf)
        except OSError:
            raise ChronosError(1, "模擬CLI仕様の mark_file を確認できません")
    except OSError:
        raise ChronosError(1, "模擬CLI仕様の mark_file を確認できません")
    try:
        if not created:
            with contextlib.suppress(ImportError, OSError):
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > 1048576:
                raise ChronosError(1, "模擬CLI仕様の mark_file が通常ファイルではありません")
            cur = b""
            while len(cur) < st.st_size:
                chunk = os.pread(fd, st.st_size - len(cur), len(cur))
                if not chunk:
                    break
                cur += chunk
            try:
                bad = any(l not in MARK_LINES for l in cur.decode("utf-8").splitlines())
            except UnicodeDecodeError:
                raise ChronosError(1, "模擬CLI仕様の mark_file を読めません")
            if bad:
                raise ChronosError(1, "模擬CLI仕様の mark_file は模擬専用印ファイル以外を指定できません（既存ファイルを汚染しません）")
        os.write(fd, (line + "\n").encode("utf-8", "replace"))
    finally:
        os.close(fd)

def run_sim_version(path, spec=None):
    """データ駆動の模擬版確認（外部プロセス起動・環境変数継承・シェル実行なし）。
    spec を渡された場合は読み直さず、その検証済み内容だけを使う。"""
    if spec is None:
        spec = load_sim_spec(path)
    _sim_append_mark(spec.get("mark_file"), "--version")
    if spec["version_delay"] > 0:
        time.sleep(min(spec["version_delay"], 5.0))
    out = (spec["version"] or spec["version_stderr"] or "").strip()
    if spec["version_rc"] != 0 or not out:
        return False, f"取得失敗: 終了コード{spec['version_rc']}" + ("" if out else "（出力なし）")
    return True, out.splitlines()[0][:200]

def spawn_sim_exec(path, argv, lock_fd, spec=None):
    """データ駆動の隔離模擬ワーカーを起動（env={}・シェル不使用・最小標準ライブラリのみ）。
    spec を渡された場合は読み直さず、その検証済み内容だけをワーカーへ渡す。"""
    if spec is None:
        spec = load_sim_spec(path)
    payload = {k: spec[k] for k in ("stdout", "stderr", "rc", "delay", "after_delay", "echo_stdin",
                                    "signal_file", "wait_file", "mark_file") if k in spec}
    payload["argv"] = list(argv)
    kw = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
          "text": True, "env": {}, "pass_fds": (lock_fd,)}
    if os.name == "posix":
        kw["start_new_session"] = True
    proc = subprocess.Popen([sys.executable, "-I", "-B", "-S", "-c", SIM_WORKER_CODE], **kw)
    return proc, json.dumps(payload, ensure_ascii=False) + "\n"

def exec_allowed_target(path):
    """この実行ファイルを起動してよいか。実CLIは検証済みフラグが立つまで常に不可。模擬は『模擬モード＋データ駆動仕様』だけ。"""
    if REAL_CLI_EXEC_VERIFIED:
        return True
    return exec_simulation() and is_sim_spec(path)

def require_launchable(path):
    """subprocess を起動する直前の共通ガード。通らなければ何も起動しない。"""
    if not exec_allowed_target(path):
        raise ChronosError(1, "実外部CLIの起動は保留中です（実機の版確認ネットワーク遮断・実行引数形状が未確認）。何も起動していません。"
                              "手動引渡し（external:*）を使ってください")

def settings_path(): return c.private_dir() / "settings.json"
def settings_lock_path(): return c.private_dir() / "settings.lock"
def settings_key_path(): return c.private_dir() / "settings.key"

def settings_lock():
    return c.lock(True, path=settings_lock_path())

def deep_fill(cur, defaults):
    """足りないキーだけ既定値で埋める（既存値は変えない）。"""
    if not isinstance(cur, dict):
        return cur
    out = dict(cur)
    for k, v in defaults.items():
        if k not in out:
            out[k] = json.loads(json.dumps(v))
        elif isinstance(v, dict) and isinstance(out[k], dict) and v:
            out[k] = deep_fill(out[k], v)
    return out

def validate_raw_settings(d):
    """補完（deep_fill）の前に、既存設定の不完全・矛盾を拒否する。固定担当が残っているのに mode だけ欠けて自動選択へ
    変わる、といった黙った意味変更を防ぐ。fallback_ok の欠落だけは最も安全な false で補ってよい。"""
    if not isinstance(d, dict):
        raise ChronosError(2, "settings.json のルートがオブジェクトではありません（書き換えません）")
    rl = d.get("roles")
    if rl is not None:
        if not isinstance(rl, dict):
            raise ChronosError(2, "settings.json の roles がオブジェクトではありません")
        for r, cfg in rl.items():
            if r not in c.ROLES:
                raise ChronosError(2, f"settings.json に未知の工程があります: {r!r}")
            if not isinstance(cfg, dict) or "mode" not in cfg:
                raise ChronosError(2, f"settings.json の roles.{r} に mode がありません（固定担当が自動選択へ変わるため補完しません）")
            if cfg.get("mode") == "pinned" and "assignee" not in cfg:
                raise ChronosError(2, f"settings.json の roles.{r} は pinned ですが assignee がありません")
    cl = d.get("cli")
    if cl is not None and not isinstance(cl, dict):
        raise ChronosError(2, "settings.json の cli がオブジェクトではありません")

def validate_settings(d):
    """settings.json の意味検証。不正な mode・非bool fallback_ok・不正固定先などを拒否する。"""
    if not isinstance(d, dict):
        raise ChronosError(2, "settings.json のルートがオブジェクトではありません（書き換えません）")
    if "schema" in d and (not isinstance(d["schema"], int) or isinstance(d["schema"], bool) or d["schema"] != 1):
        raise ChronosError(2, "settings.json の schema が不正です（書き換えません）")
    if not isinstance(d.get("cli"), dict) or not isinstance(d.get("roles"), dict):
        raise ChronosError(2, "settings.json の構造が不正です（書き換えません）")
    for r in c.ROLES:
        cfg = d["roles"].get(r)
        if not isinstance(cfg, dict):
            raise ChronosError(2, f"settings.json の roles.{r} がオブジェクトではありません")
        mode = cfg.get("mode")
        if mode not in ("auto", "pinned"):
            raise ChronosError(2, f"settings.json の roles.{r}.mode が不正です: {mode!r}（auto または pinned のみ）")
        fb = cfg.get("fallback_ok")
        if not isinstance(fb, bool):
            raise ChronosError(2, f"settings.json の roles.{r}.fallback_ok は真偽値（true/false）である必要があります: {fb!r}")
        asg = cfg.get("assignee")
        if mode == "pinned":
            if not isinstance(asg, str) or not ASSIGNEE_RE.match(asg):
                raise ChronosError(2, f"settings.json の roles.{r}.assignee（固定先）が不正です: {asg!r}")
        elif asg is not None and not isinstance(asg, str):
            raise ChronosError(2, f"settings.json の roles.{r}.assignee が不正です: {asg!r}")
    for key in ("preference", "detect"):
        val = d.get(key)
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ChronosError(2, f"settings.json の {key} が文字列配列ではありません")
    for name, rec in d["cli"].items():
        if not isinstance(rec, dict):
            raise ChronosError(2, f"settings.json の cli.{name} がオブジェクトではありません")
        if "args" in rec and (not isinstance(rec["args"], list) or not all(isinstance(x, str) for x in rec["args"])):
            raise ChronosError(2, f"settings.json の cli.{name}.args が文字列配列ではありません")
        tier = rec.get("tier")
        if tier is not None and (not isinstance(tier, int) or isinstance(tier, bool) or tier not in (1, 2, 3)):
            raise ChronosError(2, f"settings.json の cli.{name}.tier が不正です: {tier!r}")
        rr = rec.get("roles", [])
        if not isinstance(rr, list) or not all(isinstance(x, str) and x in c.ROLES for x in rr) or len(set(rr)) != len(rr):
            raise ChronosError(2, f"settings.json の cli.{name}.roles が不正です（design/implement/review の重複なし配列のみ）")
        if tier in (2, 3) and name not in SUPPORTED_CLIS:
            raise ChronosError(2, f"settings.json の cli.{name} は対応CLIの許可リスト外なのに段{tier}の記録があります")
        if tier == 3 and not rr:
            raise ChronosError(2, f"settings.json の cli.{name} は段3ですが許可工程（roles）がありません")
        if tier == 2 and rr:
            raise ChronosError(2, f"settings.json の cli.{name} は段2ですが許可工程（roles）が記録されています")
        if rec.get("unavailable") is not None and not isinstance(rec.get("unavailable"), str):
            raise ChronosError(2, f"settings.json の cli.{name}.unavailable が不正です")
    gs = d.get("grant_seq")
    if gs is not None:
        if not isinstance(gs, dict) or not all(isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 0
                                               for k, v in gs.items()):
            raise ChronosError(2, "settings.json の grant_seq が不正です")

def load_settings():
    p = settings_path()
    if not p.exists():
        return deep_fill({}, DEFAULTS)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        assert isinstance(d, dict)
    except (ValueError, AssertionError, OSError):
        raise ChronosError(2, f"settings.json が壊れています: {p}（書き換えません）")
    validate_raw_settings(d)  # 補完の前に不完全・矛盾を拒否する
    d = deep_fill(d, DEFAULTS)
    validate_settings(d)
    return d

def save_settings(d):
    """排他ロック（settings_lock）を持った状態で呼ぶこと。"""
    c.ensure_private()
    c.atomic_write_text(settings_path(), json.dumps(d, ensure_ascii=False, indent=2) + "\n")

def update_settings(fn):
    """読み→変更→保存を1つの排他区間で行う（古い状態で取消し等を上書きしない）。"""
    with settings_lock():
        s = load_settings()
        r = fn(s)
        save_settings(s)
        return r


# ---------- 許可の署名・実行ファイルの固定 ----------
def _key():
    try:
        k = settings_key_path().read_text(encoding="ascii").strip()
        return bytes.fromhex(k) if len(k) == 64 else None
    except (OSError, ValueError):
        return None

def _ensure_key():
    k = _key()
    if k:
        return k
    k = os.urandom(32)
    c.atomic_write_bytes(settings_key_path(), k.hex().encode("ascii") + b"\n", mode=0o600)
    return k

def fingerprint(path):
    st = os.stat(path)
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "ino": st.st_ino}

def _payload(name, rec):
    args = rec.get("args", [])
    args_enc = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
    return "|".join([name, str(rec.get("tier")), ",".join(sorted(rec.get("roles", []))), str(rec.get("path")),
                     str(rec.get("sha256")), str(rec.get("size")), str(rec.get("mtime_ns")), str(rec.get("ino")),
                     str(rec.get("granted_at")), args_enc])

def sign(key, name, rec):
    return hmac.new(key, _payload(name, rec).encode("utf-8"), hashlib.sha256).hexdigest()

def grant_check(name, rec, full=False):
    """(ok, 理由)。署名（承認の出所・整合性）と固定した実行ファイルの同一性を確認する。起動はしない。"""
    if name not in SUPPORTED_CLIS:
        return False, "対応CLIの許可リストにありません"
    if not isinstance(rec, dict) or rec.get("tier") not in (2, 3):
        return False, "許可記録がありません"
    key = _key()
    sig = rec.get("sig")
    if not key or not isinstance(sig, str) or not hmac.compare_digest(sig, sign(key, name, rec)):
        return False, "許可の署名が不正（手編集・別環境の可能性）。roles.py allow をやり直してください"
    path = rec.get("path")
    try:
        st = os.stat(path)
    except (OSError, TypeError):
        return False, "固定した実行ファイルが見つかりません"
    if not stat.S_ISREG(st.st_mode):
        return False, "固定した実行ファイルが通常ファイルではありません"
    if REAL_CLI_EXEC_VERIFIED:
        if not os.access(path, os.X_OK):
            return False, "固定した実行ファイルが通常の実行可能ファイルではありません"
    elif not (exec_simulation() and is_sim_spec(path)):
        return False, "実外部CLIの実行は保留中（模擬モード＋データ駆動仕様のみ可）"
    if (st.st_size, st.st_mtime_ns, st.st_ino) != (rec.get("size"), rec.get("mtime_ns"), rec.get("ino")):
        return False, "許可後に実行ファイルが変更されました（再許可が必要）"
    if full:
        try:
            if c.sha256_file(path) != rec.get("sha256"):
                return False, "許可後に実行ファイルの内容が変わりました（sha256不一致）"
        except OSError:
            return False, "実行ファイルを読めません"
    return True, "ok"

def detect_path(name):
    """検出（起動しない）。通常は PATH 上の realpath（表示用で、起動対象にはならない）。
    模擬モードでは PATH を探さず、private/sim-bin/ の模擬CLIだけを返す（実CLIを選べない）。"""
    if not NAME_RE.match(name):
        return None
    if exec_simulation():
        p = sim_dir() / name
        return str(p.resolve()) if is_sim_spec(p) else None
    p = shutil.which(name)
    if not p:
        return None
    rp = os.path.realpath(p)
    return rp if os.path.isfile(rp) else None


def cli_info(s, name):
    """段・パス・不可理由。起動はしない。段2/3は署名付きで固定した実行ファイルだけを指す。"""
    rec = s["cli"].get(name, {}) if isinstance(s["cli"].get(name, {}), dict) else {}
    found = detect_path(name)
    t = rec.get("tier", 1)
    tier = t if isinstance(t, int) and not isinstance(t, bool) else 1
    if tier >= 2:
        ok, why = grant_check(name, rec)
        if ok and not exec_allowed_target(rec["path"]):
            # 実外部CLIの実行は保留中。過去の許可記録があっても『実行可能な担当』としては扱わない（段1＝検出のみへ降格表示）
            ok, why = False, "実外部CLIの実行は保留中（実機の版確認ネットワーク遮断・実行引数形状が未確認）。模擬CLI以外は起動しません"
        if not ok:
            return {"tier": 1 if found else 0, "path": found, "roles": [], "unavailable": rec.get("unavailable"),
                    "invalid": why, "recorded_tier": tier, "exec_shape_verified": REAL_CLI_EXEC_VERIFIED}
        return {"tier": min(3, tier), "path": rec["path"], "roles": rec.get("roles", []) if tier >= 3 else [],
                "unavailable": rec.get("unavailable"), "version": rec.get("version"),
                "exec_shape_verified": REAL_CLI_EXEC_VERIFIED, "simulated": not REAL_CLI_EXEC_VERIFIED}
    if not found:
        return {"tier": 0, "path": None, "roles": [], "unavailable": rec.get("unavailable")}
    return {"tier": 1, "path": found, "roles": [], "unavailable": rec.get("unavailable"), "version": rec.get("version")}

# 「担当として選択できる(selectable)」と「モデルの利用枠・応答可否の実測状態(model_quota)」は別の事実（AST-05）。
# 選択可能性は設定・署名・段・工程の許可から決まるだけで、特定モデルが今応答できることは意味しない。
# 実測の観測記録（観測元・対象・観測日時・解除予測・有効期限・証拠参照）を持つ仕組みはこの版には無いため、
# 状態は常に「未計測」か、設定に残る不可の報告（unavailable）だけで、『応答可能と確認済み』には昇格させない。
QUOTA_UNMEASURED = "unmeasured"
QUOTA_REPORTED_UNAVAILABLE = "reported_unavailable"

def model_quota(s, assignee):
    """モデル利用枠の実測状態。assignee ごとに {state, observation_kind, observed_at, reset_at, evidence_ref, note}。"""
    base = {"state": QUOTA_UNMEASURED, "observation_kind": "none", "observed_at": None, "reset_at": None,
            "evidence_ref": None, "note": "未計測: 担当として選択できることは、モデルの現在の応答可否を意味しません"}
    if assignee.startswith("cli:"):
        rec = s["cli"].get(assignee[4:], {}) if isinstance(s["cli"].get(assignee[4:], {}), dict) else {}
        if rec.get("unavailable"):
            base.update(state=QUOTA_REPORTED_UNAVAILABLE, observation_kind="reported",
                        note=f"不可の報告あり（{rec['unavailable']}）。解除時刻・応答成功の実測ではありません")
    return base

def availability(s, assignee, role):
    if assignee == "chatgpt":
        return True, "選択可（モデルの応答可否は未計測）"
    if assignee.startswith("external:"):
        return True, "引き渡し（実行せず handoff メモ→waiting）"
    name = assignee[4:]
    i = cli_info(s, name)
    if i.get("invalid"):
        return False, f"許可無効（段{i['recorded_tier']}の記録）: {i['invalid']}"
    if i["tier"] == 0:
        return False, "未検出（段0）"
    if i["tier"] < 3:
        return False, f"段{i['tier']}（段3の許可なし）"
    if role not in i["roles"]:
        return False, f"段3だが {role} 工程は許可されていない"
    if i["unavailable"]:
        return False, f"unavailable: {i['unavailable']}"
    return True, f"段3許可済み（{','.join(i['roles'])}）"

def auto_pick(s, role, avoid=None):
    """決定的。(assignee, self_review, reason)"""
    cands = [a for a in s["preference"] if a.startswith("cli:") and availability(s, a, role)[0]] + ["chatgpt"]
    if role == "review" and avoid:
        others = [a for a in cands if a != avoid]
        if others:
            return others[0], False, "auto: implementと別の担当を優先"
        return cands[0], True, "auto: 別担当が使えないため自己レビュー"
    if cands[0] == "chatgpt":
        return "chatgpt", False, "auto: 許可済みCLIなし→chatgpt"
    return cands[0], False, "auto: 許可済みCLIをpreference順で選択"

def _resolve(s, role, avoid=None):
    cfg = s["roles"][role]
    mode = cfg.get("mode")
    res = {"role": role, "mode": mode, "assignee": None, "reason": "", "self_review": False,
           "blocked": False, "substitute": False}
    if mode == "pinned":
        a = cfg.get("assignee") or ""
        ok, why = availability(s, a, role) if ASSIGNEE_RE.match(a) else (False, "固定先が不正")
        if ok:
            res.update(assignee=a, reason=f"pinned: {why}")
        elif cfg.get("fallback_ok") is True:
            alt, sr, r = auto_pick(s, role, avoid)
            res.update(assignee=alt, self_review=sr, substitute=True, reason=f"代替: 固定 {a} が使えない（{why}）→{r}")
        else:
            res.update(assignee=a, blocked=True, reason=f"blocked: 固定した担当 {a} が使えない（{why}）。差し替えません")
        if res["assignee"] and role == "review" and res["assignee"] == avoid:
            res["self_review"] = True
        return res
    if mode != "auto":
        res.update(blocked=True, reason=f"blocked: 担当モードが不正です（{mode!r}）。自動選択しません")
        return res
    a, sr, r = auto_pick(s, role, avoid)
    res.update(assignee=a, self_review=sr, reason=r)
    return res

def resolve(role, s=None):
    s = s or load_settings()
    avoid = None
    if role == "review":
        imp = _resolve(s, "implement")
        avoid = None if imp["blocked"] else imp["assignee"]
    res = _resolve(s, role, avoid)
    # 担当の選択可能性（blocked=false）とモデル利用枠の実測状態は別項目（AST-05）
    res["selectable"] = bool(res["assignee"]) and not res["blocked"]
    res["model_quota"] = model_quota(s, res["assignee"] or "")
    return res

def candidates(s, role):
    """各候補に selectable（担当として選べるか）と model_quota（モデル利用枠の実測状態）を別項目で持たせる。
    available は旧来の呼び出し元向けの別名（selectable と同値。応答可否の意味ではない）。"""
    out = [{"id": "chatgpt", "tier": "-", "available": True, "selectable": True, "why": "選択可（モデルの応答可否は未計測）",
            "model_quota": model_quota(s, "chatgpt")}]
    names = list(dict.fromkeys(list(s["detect"]) + list(s["cli"])))
    for n in names:
        i = cli_info(s, n); ok, why = availability(s, f"cli:{n}", role)
        out.append({"id": f"cli:{n}", "tier": i["tier"], "available": ok, "selectable": ok, "why": why,
                    "model_quota": model_quota(s, f"cli:{n}")})
    out.append({"id": "external:*", "tier": "-", "available": False, "selectable": False,
                "why": "autoでは選ばない（固定した場合のみ引き渡し）", "model_quota": model_quota(s, "external:*")})
    return out


# ---------- コマンド ----------
def cmd_show(a):
    s = load_settings()
    rows = []
    for r in c.ROLES:
        res = resolve(r, s); res["candidates"] = candidates(s, r); rows.append(res)
    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2)); return 1 if any(x["blocked"] for x in rows) else 0
    for x in rows:
        flag = " [BLOCKED]" if x["blocked"] else ""
        sr = " 自己レビュー(self_review=true)" if x["self_review"] else ""
        print(f"{x['role']}: {x['assignee']} mode={x['mode']}{sr}{flag}\n  理由: {x['reason']}")
        for cd in x["candidates"]:
            print(f"    - {cd['id']} 段={cd['tier']} {'選択可' if cd['selectable'] else '選択不可'}: {cd['why']}"
                  f"（モデル利用枠: {cd['model_quota']['state']}）")
    return 1 if any(x["blocked"] for x in rows) else 0

def cmd_set(a):
    if a.assignee == "auto":
        update_settings(lambda s: s["roles"].__setitem__(a.role, {"mode": "auto", "assignee": None, "fallback_ok": False}))
        print(f"{a.role}: auto に戻しました"); return 0
    if not ASSIGNEE_RE.match(a.assignee):
        raise ChronosError(1, "担当IDは chatgpt / cli:<name> / external:<name> / auto")
    if not a.pin:
        raise ChronosError(1, "固定するには --pin を付けてください（autoへ戻すなら 'auto'）")
    update_settings(lambda s: s["roles"].__setitem__(a.role, {"mode": "pinned", "assignee": a.assignee, "fallback_ok": bool(a.fallback_ok)}))
    res = resolve(a.role)
    print(f"{a.role}: {a.assignee} に固定しました" + (f"（--fallback-ok: 使えない時は代替）" if a.fallback_ok else "")
          + (f"\n警告: {res['reason']}" if res["blocked"] else ""))
    return 0

def _version_env():
    """版確認用の環境: プロキシ・更新確認を無効化（ネットワーク利用を避ける最善努力）。"""
    e = {k: v for k, v in os.environ.items() if not k.upper().endswith("_PROXY")}
    e.update({"CI": "1", "NO_UPDATE_NOTIFIER": "1", "DISABLE_AUTOUPDATER": "1", "NO_COLOR": "1"})
    return e

def probe_version(path, expect_sha=None):
    """固定したパスで --version だけを実行。(成功か, 表示文字列)。失敗（起動不能・タイムアウト・非0終了・出力なし）は False。
    実CLIは通信遮断下の検証が済むまで起動しない（require_launchable）。模擬モードではデータ駆動仕様のみ評価する。
    模擬仕様は生バイトを1回だけ読み、expect_sha と一致した内容だけを評価する（版確認中の差し替えを保存しない）。"""
    require_launchable(path)
    if not REAL_CLI_EXEC_VERIFIED:
        raw = read_sim_spec_raw(path)
        if expect_sha is not None and hashlib.sha256(raw).hexdigest() != expect_sha:
            return False, "版確認中に模擬仕様が変更されました（sha256不一致）"
        return run_sim_version(path, parse_sim_spec(raw))
    try:
        r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=5,
                           stdin=subprocess.DEVNULL, env=_version_env())
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"取得失敗: {type(e).__name__}"
    out = (r.stdout or r.stderr or "").strip()
    if r.returncode != 0 or not out:
        return False, f"取得失敗: 終了コード{r.returncode}" + ("" if out else "（出力なし）")
    return True, out.splitlines()[0][:200]

def cmd_allow(a):
    name = a.cli
    if not NAME_RE.match(name):
        raise ChronosError(1, "CLI名が不正です")
    if a.tier == 1:
        return cmd_revoke(a)
    if name not in SUPPORTED_CLIS:
        raise ChronosError(1, f"{name} は対応CLIの許可リスト（{', '.join(SUPPORTED_CLIS)}）にありません。段2/3にできません")
    if name in NETWORK_VERSION_CLIS:
        raise ChronosError(1, f"{name} は版確認にネットワークが必要なため段2以上の対象外です")
    if not (REAL_CLI_EXEC_VERIFIED or exec_simulation()):
        raise ChronosError(1, f"実機CLIの版確認（--version）が通信遮断下で検証できていないため、{name} を段2以上へ昇格させません。"
                              "何も起動せず、何も変更していません。手動引渡し（external:*）を使ってください")
    path = detect_path(name)
    if not path:
        raise ChronosError(1, f"{name} は PATH に見つかりません（段0）")
    roles = []
    if a.tier == 3:
        roles = [r for r in (a.roles or "").split(",") if r]
        if not roles or any(r not in c.ROLES for r in roles):
            raise ChronosError(1, "段3には --roles（design,implement,review のいずれか）が必要です")
        if not (a.ack_external_send and a.ack_billing):
            raise ChronosError(1, "段3には --ack-external-send と --ack-billing の両方が必要です。許可しません")
    if REAL_CLI_EXEC_VERIFIED and not os.access(path, os.X_OK):
        raise ChronosError(1, f"{name} の実行ファイルに実行権がありません: {path}")
    # 認可確認・版確認・保存を1つの settings_lock() 区間で直列化し、取消し/別allow と版確認開始の順序を固定する（P0-01）
    with settings_lock():
        s = load_settings()
        cur_seq = s.get("grant_seq", {}).get(name, 0)
        old = s["cli"].get(name, {}) if isinstance(s["cli"].get(name, {}), dict) else {}
        args_val = check_args(name, old["args"]) if "args" in old else []
        fp = fingerprint(path)
        sha = c.sha256_file(path)
        ok, ver = probe_version(path, expect_sha=sha)  # 許可を書く前に版確認。失敗なら許可しない
        if not ok:
            raise ChronosError(1, f"{name} の版確認に失敗したため許可しません（{ver}）。何も変更していません")
        # 結果反映時の再照合（版確認中の変化・差し替えを拒否）
        s_after = load_settings()
        if s_after.get("grant_seq", {}).get(name, 0) != cur_seq:
            raise ChronosError(3, f"{name} の版確認中に許可/取消しが変更されたため保存しませんでした（再実行してください）")
        if fingerprint(path) != fp or c.sha256_file(path) != sha:
            raise ChronosError(1, f"{name} の実行ファイルが版確認中に変更されたため許可しません")
        old_after = s_after["cli"].get(name, {}) if isinstance(s_after["cli"].get(name, {}), dict) else {}
        args_val = check_args(name, old_after["args"]) if "args" in old_after else []
        key = _ensure_key()
        rec = {"tier": a.tier, "roles": roles, "granted_at": c.iso(c.now()), "granted_by": "user",
               "path": path, "sha256": sha, "version": ver, "args": args_val, **fp}
        rec["sig"] = sign(key, name, rec)
        s_after["cli"][name] = rec
        s_after.setdefault("grant_seq", {})[name] = cur_seq + 1
        save_settings(s_after)
    print(f"{name}: 段{a.tier} を許可しました（固定: {path}）\n{name} version: {ver}")
    if not REAL_CLI_EXEC_VERIFIED:
        print("注: 実機CLIの --version ネットワーク遮断および実行引数形状は未確認です（実外部送信は保留）。")
    return 0

def cmd_revoke(a):
    def f(s):
        s["cli"].pop(a.cli, None)
        gs = s.setdefault("grant_seq", {})
        gs[a.cli] = gs.get(a.cli, 0) + 1
    update_settings(f)
    print(f"{a.cli}: 段1へ戻しました"); return 0

def pinned_for_launch(name, role=None):
    """起動直前の確認（署名・固定ファイル・sha256・工程）。(path, rec)。通らなければ ChronosError。起動はしない。"""
    s = load_settings()
    rec = s["cli"].get(name)
    ok, why = grant_check(name, rec, full=True)
    if not ok:
        raise ChronosError(1, f"{name} は起動できません: {why}")
    if role is not None:
        ok, why = availability(s, f"cli:{name}", role)
        if not ok:
            raise ChronosError(1, f"{name} を {role} 工程で実行できません: {why}")
    return rec["path"], rec, s

def cmd_version(a):
    if a.cli not in SUPPORTED_CLIS:
        raise ChronosError(1, f"{a.cli} は対応CLIの許可リストにありません")
    # 認可確認・版確認・結果反映を1つの settings_lock() 区間で直列化し、取消し/再許可との競合を排除する（P0-01）
    with settings_lock():
        s0 = load_settings()
        if cli_info(s0, a.cli)["tier"] < 2:
            raise ChronosError(1, f"{a.cli} は段2以上の許可が必要です（--version を実行しません）")
        path, rec, s0 = pinned_for_launch(a.cli)
        bound = _grant_marker(s0, a.cli)
        fp = fingerprint(path)
        sha = rec["sha256"]
        ok, ver = probe_version(path, expect_sha=sha)
        if not ok:
            raise ChronosError(1, f"版確認に失敗しました（{ver}）")
        s1 = load_settings()
        # 版確認中に取消し・再許可または実行ファイル差し替えが起きていたら、古い結果を保存しない
        if _grant_marker(s1, a.cli) != bound:
            raise ChronosError(3, f"{a.cli} の版確認中に許可が変更されたため結果を保存しませんでした（再実行してください）")
        if fingerprint(path) != fp or c.sha256_file(path) != sha:
            raise ChronosError(1, f"{a.cli} の実行ファイルが版確認中に変更されたため結果を保存しませんでした")
        ok_g, why_g = grant_check(a.cli, s1["cli"].get(a.cli), full=True)
        if not ok_g:
            raise ChronosError(1, f"{a.cli} の許可が結果反映時に無効です: {why_g}")
        s1["cli"][a.cli]["version"] = ver
        save_settings(s1)
    print(f"{a.cli} version: {ver}")
    return 0

def check_args(name, args):
    """設定の args の検査: 型・語単位禁止語・コマンド形状全体の許可リスト。"""
    if not isinstance(args, list) or not all(isinstance(x, str) for x in args):
        raise ChronosError(1, "args が文字列の配列ではありません")
    allowed = ALLOWED_ARGS.get(name, set())
    for x in args:
        words = [w for w in re.split(r"[^a-z0-9]+", x.lower()) if w]
        if x.lower().lstrip("-") in FORBIDDEN or any(w in FORBIDDEN for w in words):
            raise ChronosError(1, "login/auth/課金系の引数は呼べません")
        if x not in allowed:
            raise ChronosError(1, f"許可されていない引数です: {x!r}（{name} の許可: {sorted(allowed) or 'なし'}）")
    shapes = ALLOWED_ARGV_SHAPES.get(name, {()})
    if tuple(args) not in shapes:
        raise ChronosError(1, f"許可されていない引数形状です: {args!r}（{name} の許可形状: {sorted(shapes)}）")
    return list(args)

def _read_prompt_safe(path):
    """prompt ファイルを保護対象・シンボリックリンク・サイズ・読取安定性の検証付きで読む。"""
    p = Path(path).expanduser()
    try:
        if p.is_symlink():  # 指定そのものがリンクなら辿らず拒否（保護対象への間接指定・差し替えを防ぐ）
            raise ChronosError(1, "シンボリックリンクは --prompt-file に指定できません（実体のパスを指定してください）")
        rp = p.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ChronosError(1, "prompt ファイルを読めません")
    if c.is_protected_target(rp):
        raise ChronosError(1, "保護対象（台帳・設定・鍵・証拠・スクリプト等）を --prompt-file に指定できません")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(rp), flags)
    except OSError:
        raise ChronosError(1, "prompt ファイルを開けません（シンボリックリンク・権限の可能性）")
    try:
        st1 = os.fstat(fd)
        if not stat.S_ISREG(st1.st_mode):
            raise ChronosError(1, "prompt ファイルは通常ファイルである必要があります")
        if st1.st_size > MAX_PROMPT:
            raise ChronosError(1, "prompt ファイルが大きすぎます")
        chunks, total = [], 0
        while True:
            b = os.read(fd, 1 << 20)
            if not b:
                break
            total += len(b)
            if total > MAX_PROMPT:
                raise ChronosError(1, "prompt ファイルが大きすぎます")
            chunks.append(b)
        st2 = os.fstat(fd)
        if (st1.st_size, st1.st_mtime_ns, st1.st_ino, st1.st_dev) != (st2.st_size, st2.st_mtime_ns, st2.st_ino, st2.st_dev):
            raise ChronosError(1, "prompt ファイルが読取中に変更されました")
        raw = b"".join(chunks)
        prompt = raw.decode("utf-8")
        return raw, prompt
    except (OSError, UnicodeDecodeError):
        raise ChronosError(1, "prompt ファイルを読めません")
    finally:
        os.close(fd)

def _exec_note(tx, t, kind, **fields):
    t["history"].append({"at": c.iso(c.now()), "rev": tx.rev, "from": t["status"], "to": t["status"],
                         "by": "roles.exec", "why": fields.pop("why", kind), "kind": kind,
                         "generation": fields.pop("generation", t["generation"]), **fields})

def _save_stale_audit(exec_id, payload):
    c.ensure_private()
    p = c.safe_child(c.exec_dir(), f"stale-{c.check_id(exec_id)}.json")
    c.atomic_write_new_text(p, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return p

def _grant_marker(s, name):
    """許可の世代・署名・実行ファイルSHAの組。送信開始時の許可と同一かを後で照合する（P0-01）。"""
    rec = s["cli"].get(name)
    if not isinstance(rec, dict):
        return None
    return (s.get("grant_seq", {}).get(name, 0), rec.get("sig"), rec.get("sha256"))

def _ledger_launch_check(L, bound, a, name):
    """起動直前の台帳確認（台帳ID・epoch・世代・実行権・期限・担当）。通らなければ ChronosError。"""
    bound_ledger_id, bound_epoch, bound_task, bound_gen, bound_tok_sha, _ = bound
    with c.ledger_tx() as tx_chk:
        if tx_chk.data["ledger_id"] != bound_ledger_id or tx_chk.data.get("epoch", 0) != bound_epoch:
            raise ChronosError(3, "台帳ID/epoch が起動直前に変わりました")
        tc = L.find(tx_chk, bound_task)
        if tc["generation"] != bound_gen or tc["status"] != "running" or not tc.get("lease") \
                or L.sha_text(tc["lease"]["token"]) != bound_tok_sha:
            raise ChronosError(3, "実行権/世代が起動直前に変わりました")
        if c.parse_ts(tc["lease"]["expires"]) <= c.now():
            raise ChronosError(3, "リースが起動直前に期限切れになりました")
        if tc["owner"] != f"cli:{name}" or tc.get("role") != a.role:
            raise ChronosError(1, "作業の担当/工程が起動直前に変わりました")
        tx_chk.skip()

def _kill_proc_tree(proc):
    """子プロセスと同一プロセスグループ（子孫を含む）を終了させる。"""
    if proc is None:
        return
    if os.name == "posix" and proc.pid:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
            return
    with contextlib.suppress(Exception):
        proc.kill()

def cmd_exec(a):
    import ledger as L
    name = a.cli
    if name not in SUPPORTED_CLIS:
        raise ChronosError(1, f"{name} は対応CLIの許可リストにありません")
    if not REAL_CLI_EXEC_VERIFIED and not exec_simulation():
        raise ChronosError(1, "実外部CLIの exec は保留中です（実機の版確認ネットワーク遮断・実行引数形状が未確認）。"
                              "何も起動せず、台帳も変更していません。手動引渡し（external:*）を使ってください。"
                              f"（{SIMULATION_ENV}=1 の模擬モードでも起動できるのは private/{SIM_DIRNAME}/ のデータ駆動仕様だけで、実CLIは起動しません）")
    raw, prompt = _read_prompt_safe(a.prompt_file)
    psha = hashlib.sha256(raw).hexdigest()
    exec_id = uuid.uuid4().hex[:16]
    lock_f = None
    lock_p = None
    proc = None
    payload_prefix = ""
    try:
        # 起動開始までの全ロック（認可・台帳exec_begin・最終確認〜Popen）を単一の共有期限で管理する（P1-01）
        with c.command_budget():
            # 1) 起動前の認可（署名（args含む）・固定ファイル・sha256・工程・引数形状・模擬/実の区別）
            path, rec, s = pinned_for_launch(name, a.role)
            require_launchable(path)
            argv = check_args(name, rec.get("args", []))
            bound_grant = _grant_marker(s, name)
            lock_p = c.exec_lock_path(exec_id)
            lock_f = open(lock_p, "a+")
            if c.fcntl is not None:
                c.fcntl.flock(lock_f, c.fcntl.LOCK_EX | c.fcntl.LOCK_NB)
            # 2) 台帳との連動と「送信前」の永続化（記録できなければ起動しない）
            unknown_now = False
            bound = None
            with c.ledger_tx() as tx:
                t = L.find(tx, a.task)
                # 生存中・生存確認不能の別実行があれば状態変更なしで拒否（コード3）
                L.check_no_live_exec(t)
                L.check_token(t, a.token)
                if t.get("role") != a.role:
                    raise ChronosError(1, f"作業の工程 {t.get('role')} と --role {a.role} が一致しません")
                res = resolve(a.role, s)
                if res["blocked"] or res["assignee"] != f"cli:{name}":
                    raise ChronosError(1, f"現在の担当解決は {res['assignee']} です。{name} への送信は固定・選択された担当と一致しません")
                if t["owner"] != f"cli:{name}":
                    raise ChronosError(1, f"作業の担当は {t['owner']} です。cli:{name} ではありません")
                begun = [h for h in t["history"] if h.get("kind") == "exec_begin" and h.get("generation") == t["generation"]]
                open_cur = c.open_execs(t, t["generation"])
                if open_cur:
                    L.move(tx, t, "unknown", "exec_result_unknown(送信済みで結果未確認)")
                    t["note"] = "送信済みで結果が記録されていません。副作用不明のため reconcile で照合してください"
                    unknown_now = True
                elif begun:
                    raise ChronosError(1, "この世代では既に送信済みです（再送しません）。結果の取込は done/fail、やり直しは新しい世代で")
                else:
                    bound = (tx.data["ledger_id"], tx.data.get("epoch", 0), a.task, t["generation"],
                             L.sha_text(t["lease"]["token"]), exec_id)
                    _exec_note(tx, t, "exec_begin", exec_id=exec_id, ledger_id=bound[0], epoch=bound[1],
                               cli=name, role=a.role, exe_sha256=rec["sha256"], argv=argv,
                               prompt_sha256=psha, prompt_bytes=len(raw), simulation=exec_simulation())
            if unknown_now:
                raise ChronosError(1, "前回の送信結果が未記録のため再送しません。作業を unknown にしました（reconcile してください）")

            bound_ledger_id, bound_epoch, bound_task, bound_gen, bound_tok_sha, bound_exec_id = bound

            def finish(outcome, **fields):
                """送信開始時の (ledger_id, epoch, task, generation, token_sha256, exec_id) と完全一致する場合のみ現行更新。
                不一致（遅延結果）は新世代・現在状態を変更せず照合記録としてのみ保全する。戻り値: 遅延（stale）か。"""
                stale = _finish_locked(outcome, **fields)
                with contextlib.suppress(OSError, ChronosError):  # 永続的な終了記録（台帳の置換・復旧から独立）
                    # ended_confirmed: 外部処理（子孫を含む）の終了を確認できた記録か。timeout・終了確認不能は『結果不明』であり終了の確定ではない
                    ended = outcome not in c.UNCONFIRMED_OUTCOMES or fields.get("liveness") == "dead"
                    c.journal_write("end", bound_exec_id, {"exec_id": bound_exec_id, "ledger_id": bound_ledger_id,
                                                           "task": bound_task, "generation": bound_gen, "outcome": outcome,
                                                           "stale": stale, "ended_confirmed": ended, "at": c.iso(c.now())})
                return stale

            def _finish_locked(outcome, **fields):
                with c.command_budget(), c.ledger_tx() as tx2:
                    if tx2.data["ledger_id"] != bound_ledger_id:
                        tx2.skip()
                        p = _save_stale_audit(bound_exec_id, {
                            "at": c.iso(c.now()), "ledger_id": bound_ledger_id, "epoch": bound_epoch,
                            "task": bound_task, "generation": bound_gen, "exec_id": bound_exec_id,
                            "outcome": outcome, "stale": True, "reason": "ledger_id_mismatch", **fields,
                        })
                        print(f"警告: 遅延結果を別台帳には書かず照合記録へ保全しました: {p}", file=sys.stderr)
                        return True
                    try:
                        t2 = L.find(tx2, bound_task)
                    except ChronosError:
                        tx2.skip()
                        p = _save_stale_audit(bound_exec_id, {
                            "at": c.iso(c.now()), "ledger_id": bound_ledger_id, "epoch": bound_epoch,
                            "task": bound_task, "generation": bound_gen, "exec_id": bound_exec_id,
                            "outcome": outcome, "stale": True, "reason": "task_missing", **fields,
                        })
                        print(f"警告: 遅延結果を照合記録へ保全しました: {p}", file=sys.stderr)
                        return True
                    same_epoch = tx2.data.get("epoch", 0) == bound_epoch
                    same_gen = t2["generation"] == bound_gen
                    same_running = t2["status"] == "running" and bool(t2.get("lease"))
                    same_tok = same_running and L.sha_text(t2["lease"]["token"]) == bound_tok_sha
                    has_open = any(e.get("exec_id") == bound_exec_id for e in c.open_execs(t2))
                    if same_epoch and same_gen and same_tok and has_open:
                        _exec_note(tx2, t2, "exec_end", outcome=outcome, stale=False, exec_id=bound_exec_id,
                                   ledger_id=bound_ledger_id, epoch=bound_epoch, generation=bound_gen, **fields)
                        if outcome in ("timeout", "unconfirmed_alive"):
                            L.move(tx2, t2, "unknown", f"exec_{outcome}(副作用不明)")
                            t2["generation"] += 1
                            t2["note"] = f"{name} の実行完了を確認できませんでした（{outcome}）。再送せず reconcile で照合してください"
                        return False
                    # 遅延結果: 現在状態・generation・lease・note は一切変更しない
                    _exec_note(tx2, t2, "exec_stale_end", why=f"stale_exec_end({outcome})", outcome=outcome, stale=True,
                               exec_id=bound_exec_id, ledger_id=bound_ledger_id, bound_epoch=bound_epoch,
                               generation=bound_gen, current_epoch=tx2.data.get("epoch", 0),
                               current_generation=t2["generation"], **fields)
                    return True

            # 3) 起動直前の一括最終確認と起動を、設定ロックを持ったまま行う（共有期限内。P0-01/P1-01）
            try:
                c.journal_write("begin", bound_exec_id, {"exec_id": bound_exec_id, "ledger_id": bound_ledger_id,
                                                        "epoch": bound_epoch, "task": bound_task, "generation": bound_gen,
                                                        "cli": name, "role": a.role, "at": c.iso(c.now())})
                with settings_lock():
                    path2, rec2, s2 = pinned_for_launch(name, a.role)
                    if path2 != path or rec2["sha256"] != rec["sha256"] or check_args(name, rec2.get("args", [])) != argv \
                            or _grant_marker(s2, name) != bound_grant:
                        raise ChronosError(1, "許可または引数が起動直前に変わりました")
                    res2 = resolve(a.role, s2)
                    if res2["blocked"] or res2["assignee"] != f"cli:{name}":
                        raise ChronosError(1, f"担当解決が起動直前に変わりました: {res2['assignee']}")
                    _ledger_launch_check(L, bound, a, name)
                    require_launchable(path2)
                    if not REAL_CLI_EXEC_VERIFIED:
                        # 仕様は生バイトを1回だけ読み、承認SHAと一致した内容だけをワーカーへ渡す（読み直し禁止）
                        raw_spec = read_sim_spec_raw(path2)
                        if hashlib.sha256(raw_spec).hexdigest() != rec2["sha256"]:
                            raise ChronosError(1, "模擬仕様が最終確認後に差し替えられました（sha256不一致）。起動しません")
                        spec = parse_sim_spec(raw_spec)
                        sig = spec.get("signal_file")
                        if sig and os.path.lexists(sig):
                            raise ChronosError(1, "模擬仕様の signal_file が既に存在するため起動しません（既存ファイルは空でも書き込みません）")
                        proc, payload_prefix = spawn_sim_exec(path2, argv, lock_f.fileno(), spec=spec)
                    else:
                        kw = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
                              "text": True, "pass_fds": (lock_f.fileno(),)}
                        if os.name == "posix":
                            kw["start_new_session"] = True
                        proc = subprocess.Popen([path2, *argv], **kw)
            except ChronosError as e:
                finish("not_launched", reason=e.msg[:200])
                raise
            except OSError as e:
                finish("not_launched", reason=type(e).__name__)
                raise ChronosError(1, f"実行失敗（起動できませんでした）: {type(e).__name__}")
    except BaseException:
        if proc is None and lock_f is not None:
            lock_f.close(); lock_f = None
            with contextlib.suppress(OSError):
                os.unlink(lock_p)
        raise

    try:
        # 4) 実行（外部処理そのものの時間は起動前ロック期限と別管理）
        try:
            out_s, err_s = proc.communicate(input=payload_prefix + prompt, timeout=a.timeout)
        except subprocess.TimeoutExpired:
            _kill_proc_tree(proc)
            with contextlib.suppress(Exception):
                proc.communicate(timeout=5)
            # ロックを閉じた上で子孫を含めた生存を確認する（生存中・確認不能ならロックファイルを削除しない）
            if lock_f is not None:
                lock_f.close(); lock_f = None
            lv = c.exec_liveness(bound_exec_id)
            stale = finish("timeout", timeout=a.timeout, liveness=lv)
            if stale:
                raise ChronosError(3, f"旧実行がタイムアウトしました（{a.timeout}秒）。遅延結果として照合記録のみ保全し、現世代は変更していません")
            raise ChronosError(1, f"実行がタイムアウトしました（{a.timeout}秒）。副作用不明のため作業を unknown にしました。再送しません")
        # 直接の子が終了した後、ロックを閉じて子孫が生存していないか確認する（P0-01）
        if lock_f is not None:
            lock_f.close(); lock_f = None
        lv = c.exec_liveness(bound_exec_id)
        if lv in ("alive", "unreadable"):
            finish("unconfirmed_alive", rc=proc.returncode, liveness=lv)
            raise ChronosError(3, "外部実行の子孫プロセスが生存中、または生存を確認できません（ロックを保持します）。完了扱い・再送はしません")
        out = (out_s or "") + (err_s or "")
        out_b = out.encode("utf-8", "replace")
        rc = proc.returncode
        authfail = rc != 0 and any(h in out.lower() for h in AUTH_HINTS)
        outcome = "auth_failed" if authfail else ("failed" if rc != 0 else "completed")
        stale = finish(outcome, rc=rc, out_sha256=hashlib.sha256(out_b).hexdigest(), out_bytes=len(out_b))
        if stale:
            # 遅延結果は成功出力として流さず、設定も変更しない。照合記録だけを保全して非0で終わる（P0-01）
            raise ChronosError(3, "旧実行の遅延結果です。結果本文は出力せず、照合記録のみ保全しました（現在の世代・許可・設定は変更していません）")
        if authfail:
            def f(s3):
                # 送信開始時と同一の許可（世代・署名・実行ファイルSHA）が現在も有効なときだけ設定へ反映する
                if _grant_marker(s3, name) == bound_grant and isinstance(s3["cli"].get(name), dict):
                    s3["cli"][name]["unavailable"] = "未ログインの可能性（本人がログインしてください）"
            with c.command_budget():
                update_settings(f)
            raise ChronosError(1, f"unavailable: 未ログインの可能性（本人がログインしてください）。{name} は以後使えない扱いにしました")
        sys.stdout.write(out_s or "")
        return rc
    finally:
        if proc is not None and proc.poll() is None:
            _kill_proc_tree(proc)
        if lock_f is not None:
            lock_f.close()
        if lock_p is not None and (proc is None or c.exec_liveness(bound_exec_id) == "dead"):
            with contextlib.suppress(OSError):
                os.unlink(lock_p)

def build_parser():
    p = argparse.ArgumentParser(description="担当選択（auto推奨・固定・外部CLI段階制）")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("show", help="工程ごとの解決結果と候補"); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_show)
    s = sub.add_parser("set", help="担当を固定/autoへ戻す"); s.add_argument("role", choices=c.ROLES); s.add_argument("assignee")
    s.add_argument("--pin", action="store_true"); s.add_argument("--fallback-ok", action="store_true"); s.set_defaults(fn=cmd_set)
    s = sub.add_parser("allow", help="外部CLIの段を上げる（本人の指示でのみ）"); s.add_argument("cli"); s.add_argument("--tier", type=int, choices=[1, 2, 3], required=True)
    s.add_argument("--roles", help="段3で許可する工程（カンマ区切り）"); s.add_argument("--ack-external-send", action="store_true"); s.add_argument("--ack-billing", action="store_true"); s.set_defaults(fn=cmd_allow)
    s = sub.add_parser("revoke", help="外部CLIを段1へ戻す"); s.add_argument("cli"); s.set_defaults(fn=cmd_revoke)
    s = sub.add_parser("version", help="段2以上のCLIで --version を実行"); s.add_argument("cli"); s.set_defaults(fn=cmd_version)
    s = sub.add_parser("exec", help="段3のCLIへプロンプトを渡して実行（台帳の running 作業に連動）"); s.add_argument("cli"); s.add_argument("--role", choices=c.ROLES, required=True)
    s.add_argument("--task", required=True, help="台帳の作業ID（running で、担当が cli:<name>）"); s.add_argument("--token", required=True, help="その作業の実行権token")
    s.add_argument("--prompt-file", required=True); s.add_argument("--timeout", type=int, default=600); s.set_defaults(fn=cmd_exec)
    return p

def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        if a.fn is cmd_exec:  # exec は起動前・結果確定の各段階ごとに待ち期限を持つ（長時間の外部実行を含まないため）
            return a.fn(a)
        with c.command_budget():  # コマンド全体で複数ロックの待ちを合計9.5秒に制限する（P1-01）
            return a.fn(a)
    except ChronosError as e:
        print(e.msg, file=sys.stderr); return e.code
    except OSError as e:
        print(f"I/Oエラー: {e}", file=sys.stderr); return 5

if __name__ == "__main__":
    sys.exit(main())
