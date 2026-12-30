#!/usr/bin/env python3
"""公開除外検査: コミット予定の内容（gitインデックス）に個人データ・秘密が混ざっていないか調べる。

検査対象の区別:
- gitリポジトリ: 既定は **インデックス（コミット予定の内容）** をgitから直接読む。作業ツリーのファイルは読まない。
  `--worktree` を付けると作業ツリー（追跡＋未追跡・ignore除外）を検査する。
- gitの無いディレクトリ（配布用ツリー）: ファイルを走査する。
検査不能（大きすぎる・読めない・UTF-8でない/バイナリ・リンク・git失敗）は PASS にせず NG として理由を表示する。
検査不能は例外にできない（公開判定は検査不能0件が条件）。
例外: `.publiccheck-allow`（インデックス上の内容）に `rule|path|行のsha256|理由` を書いた内容の行だけが除外される（行番号ではなく行内容のsha256で結び付く）。

公開前の確定検査（P0-05）:
  --release         公開予定の必須ファイルが全て揃っていること・.gitignore のignore設定を、gitの有無にかかわらず確認する
  --compare-dist D  検査したツリー（確定インデックス／作業ツリー）と配布ツリー D のファイル一覧とSHA-256が一致することを確認する
  （--release ではコミットメタデータも検査する: 未公開コミットの作者・コミッターのメールが noreply でなければ NG。
    既に公開済み（リモート追跡ブランチから到達可能）の履歴は書き換えない方針のため、既定は注記のみ。
    公開済み履歴も NG にするには --strict-history。次のコミットの署名は --check-ident で検査できる）
"""
import sys
sys.dont_write_bytecode = True

import argparse, fnmatch, hashlib, os, re, stat, subprocess, tempfile  # noqa: E402
from pathlib import Path  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

DENY_DIRS = {"private", "evidence", "handoff", "__pycache__"}
DENY_FILES = ["*.local.json", "ledger*.json", "settled*.json", "*.bak", "*.lock", "*.corrupt-*", "*.sqlite", "*.sqlite3",
              "*.db", "*-wal", "*-shm", "*-journal", ".env", ".env.*", "*.pem", "*.key", "*.pyc", "*.pyo"]
ALLOW_FILES = ["*.example.json"]

CONTENT_RULES = [
    ("token:sk-", re.compile(r"sk-[A-Za-z0-9_-]{16,}")),
    ("token:ghp_", re.compile(r"ghp_[A-Za-z0-9]{20,}")),
    ("token:github_pat_", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("token:AKIA", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("token:slack", re.compile(r"xox[bp]-[A-Za-z0-9-]{10,}")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")),
]
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})")
HOMEPATH = re.compile(r"/home/([A-Za-z0-9._-]+)/")
HOME_PLACEHOLDERS = {"user", "username", "you", "name", "example", "your-name", "yourname"}
MAX_SCAN = 2_000_000
ALLOW_NAME = ".publiccheck-allow"
# 公開予定の必須ファイル（--release で全件の存在を要求する）
REQUIRED_FILES = (".gitignore", ".publiccheck-allow", "AGENTS.md", "DESIGN_V2.md", "INSTALL_FOR_CHATGPT.md", "LICENSE",
                  "README.md", "examples/README.md",
                  "scripts/check_public.py", "scripts/clcore.py", "scripts/ledger.py", "scripts/roles.py",
                  "scripts/setup_chatgpt.py", "templates/domains.example.json", "templates/settings.example.json",
                  "tests/helpers.py", "tests/test_hardening.py", "tests/test_ledger.py", "tests/test_public.py",
                  "tests/test_rereview2.py", "tests/test_rereview5.py", "tests/test_rereview6.py", "tests/test_rereview7.py", "tests/test_rereview8.py", "tests/test_roles.py", "tests/test_setup.py", "tests/test_store.py",
                  "tests/test_workflow_regressions.py", "tests/test_astra_review_regressions.py")
# GIT_* 環境変数（GIT_INDEX_FILE・GIT_DIR 等）で別インデックス・別リポジトリを検査させる迂回を防ぐため全て除去し、必要分のみ明示する
GIT_ENV = dict({k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
               GIT_OPTIONAL_LOCKS="0", LC_ALL="C", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")


class GitFail(Exception):
    pass


def denied_path(rel):
    parts = rel.replace("\\", "/").split("/")
    base = parts[-1]
    for d in parts[:-1]:
        if d in DENY_DIRS:
            return f"禁止ディレクトリ {d}/"
    is_template_example = len(parts) == 2 and parts[0] == "templates" and any(fnmatch.fnmatch(base, p) for p in ALLOW_FILES)
    for pat in DENY_FILES:
        if is_template_example and pat == "*.local.json":
            continue
        if fnmatch.fnmatch(base, pat):
            return f"禁止パターン {pat}"
    return None


def git(tree, *args, inp=None):
    return subprocess.run(["git", "-C", str(tree), *args], capture_output=True, input=inp, env=GIT_ENV)


def git_must(tree, *args, inp=None):
    try:
        r = git(tree, *args, inp=inp)
    except OSError as e:
        raise GitFail(f"git を実行できません: {e}")
    if r.returncode != 0:
        raise GitFail(f"git {' '.join(args[:2])} が失敗 (rc={r.returncode}): {r.stderr.decode('utf-8', 'replace').strip()[:120]}")
    return r.stdout


def git_state(tree):
    """'plain'（.git無し）/ 'git' / 'broken'（.gitがあるのにgitとして扱えない）"""
    if not (Path(tree) / ".git").exists():
        return "plain"
    try:
        r = git(tree, "rev-parse", "--show-toplevel")
    except OSError:
        return "broken"
    if r.returncode != 0:
        return "broken"
    return "git" if Path(r.stdout.decode("utf-8", "replace").strip()).resolve() == Path(tree).resolve() else "broken"


def line_hash(line):
    return hashlib.sha256(line.strip().encode("utf-8")).hexdigest()


def parse_allow(text):
    """({(rule,path,sha256)}, [形式不正の行の説明])。理由が空の行は無効。"""
    allow, bad = set(), []
    for no, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        bits = s.split("|", 3)
        if len(bits) == 4 and bits[0] == "unscannable":
            bad.append(f"{ALLOW_NAME}:{no}: 検査不能は例外にできません（公開判定は検査不能0件が条件）。この行は無効です")
        elif len(bits) == 4 and re.fullmatch(r"[0-9a-f]{64}", bits[2]) and bits[3].strip() and bits[0] and bits[1]:
            allow.add((bits[0], bits[1], bits[2]))
        else:
            bad.append(f"{ALLOW_NAME}:{no}: 形式不正（rule|path|行のsha256|理由）。この行は無効です")
    return allow, bad


def scan_text(rel, text, allow, used=None):
    out = []
    for no, line in enumerate(text.splitlines(), 1):
        hits = []
        for kind, rx in CONTENT_RULES:
            if rx.search(line):
                hits.append(kind)
        for m in EMAIL.finditer(line):
            dom = m.group(1).lower()
            if m.group(0).lower().startswith("noreply@") or dom == "example.com" or dom.endswith(".example.com"):
                continue
            hits.append("email")
            break
        for m in HOMEPATH.finditer(line):
            if m.group(1).lower() not in HOME_PLACEHOLDERS:
                hits.append("home-path")
                break
        for kind in hits:
            h = line_hash(line)
            if (kind, rel, h) in allow:
                if used is not None:
                    used.add((kind, rel, h))
                continue
            out.append(f"{rel}:{no}: {kind}  [例外にする場合: {ALLOW_NAME} に `{kind}|{rel}|{h}|<理由>`]")
    return out


# ---------- コミットメタデータ（PUB-01） ----------
def is_public_email(email):
    """公開してよい署名用メールか。noreply（GitHubの users.noreply.github.com を含む）と example.com 系だけ。"""
    e = (email or "").strip().lower()
    if not e or "@" not in e:
        return False
    dom = e.rsplit("@", 1)[1]
    return e.startswith("noreply@") or dom == "users.noreply.github.com" or dom == "example.com" or dom.endswith(".example.com")


def mask_email(email):
    """検査結果に実メールを再掲しない（先頭1文字とドメインだけ）。"""
    local, _, dom = (email or "").partition("@")
    return (local[:1] + "***@" + dom) if dom else "***"


def commit_meta(tree, strict_history=False):
    """(ng, notes)。HEAD から到達できる全コミットの作者・コミッター・メッセージ中のメール（Co-authored-by 等）を調べる。
    - 未公開（リモート追跡ブランチから到達できない）コミットに noreply でないメールがあれば NG。
    - 公開済みコミットは履歴を書き換えない方針のため注記にとどめる（strict_history=True で NG）。
    git が使えない・コミットが無い場合は検査対象なし（NGにしない）。氏名は機械判定できないため検査しない。"""
    ng, notes = [], []
    try:
        r = git(tree, "log", "--no-mailmap", "--format=%H%x1f%ae%x1f%ce%x1f%B%x1e", "HEAD")
    except OSError as e:
        return [f"検査不能: コミットメタデータを読めません: {e}"], notes
    if r.returncode != 0:
        notes.append("コミットメタデータ: コミットが無い（検査対象なし）")
        return ng, notes
    unpublished = set()
    r2 = git(tree, "rev-list", "HEAD", "--not", "--remotes")
    if r2.returncode != 0:
        return ["検査不能: 未公開コミットを判定できません（git rev-list失敗）"], notes
    unpublished = set(r2.stdout.decode("utf-8", "replace").split())
    bad_pub, bad_unpub, total = [], [], 0
    for rec in r.stdout.decode("utf-8", "replace").split("\x1e"):
        rec = rec.strip("\n")
        if not rec:
            continue
        sha, ae, ce, body = (rec.split("\x1f", 3) + ["", "", ""])[:4]
        total += 1
        emails = {ae, ce} | {m.group(0) for m in EMAIL.finditer(body)}
        bad = sorted(mask_email(x) for x in emails if x and not is_public_email(x.strip("<>")))
        if bad:
            (bad_unpub if sha in unpublished else bad_pub).append((sha[:7], bad))
    for sha7, bad in bad_unpub:
        ng.append(f"コミット署名: {sha7} に noreply でないメールがあります（{', '.join(bad)}）。未公開なので公開前に署名を noreply へ直してください")
    if bad_pub:
        listing = ", ".join(x[0] for x in bad_pub)
        msg = (f"コミット署名: 公開済みの {len(bad_pub)} 件（{listing}）に noreply でないメールがあります（PUB-01）。"
               "履歴は書き換えません。本人の公開意図の確認、または履歴への対応が必要です")
        if strict_history:
            ng.append(msg)
        else:
            notes.append(msg + "（--strict-history で NG 扱い）")
    notes.append(f"コミットメタデータ: {total} 件を検査（未公開 {len(unpublished)} 件）")
    return ng, notes


def check_ident(tree):
    """(ng, notes)。次のコミットで使われる作者・コミッターのメールが noreply か。設定済みの git 設定・環境変数を読む。"""
    ng, notes = [], []
    for var in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        try:
            r = subprocess.run(["git", "-C", str(tree), "var", var], capture_output=True, text=True,
                               env=dict(os.environ, GIT_OPTIONAL_LOCKS="0", LC_ALL="C"))
        except OSError as e:
            return [f"検査不能: git を実行できません: {e}"], notes
        m = re.search(r"<([^>]*)>", r.stdout) if r.returncode == 0 else None
        if not m:
            notes.append(f"署名: {var} が未設定（コミット時に設定が必要）")
        elif not is_public_email(m.group(1)):
            ng.append(f"署名: 次のコミットの {var} が noreply ではありません（{mask_email(m.group(1))}）。"
                      "公開用の noreply アドレスを git config user.email に設定してください")
    return ng, notes


class Report:
    def __init__(self):
        self.ng, self.notes, self.scanned, self.unscannable = [], [], 0, 0
        self.manifest = {}  # {相対パス: 検査した内容のsha256}（確定インデックス/作業ツリーと配布ツリーの照合用）
    def unscan(self, rel, why, allow=None, raw=None):
        """検査不能。例外にはできず、必ずNGにする（公開判定は検査不能0件）。"""
        self.unscannable += 1
        self.ng.append(f"検査不能: {rel} ({why})")
    def blob(self, rel, raw, allow, used):
        self.manifest[rel] = hashlib.sha256(raw[:MAX_SCAN + 1]).hexdigest() if len(raw) <= MAX_SCAN else None
        if len(raw) > MAX_SCAN:
            return self.unscan(rel, f"大きすぎる {len(raw)}B > {MAX_SCAN}B")
        if b"\0" in raw:
            return self.unscan(rel, "バイナリ（NULを含む）")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return self.unscan(rel, "UTF-8として読めない")
        self.scanned += 1
        self.ng.extend("内容: " + x for x in scan_text(rel, text, allow, used))


# ---------- 入力源 ----------
def index_items(tree):
    """[(rel, mode, sha)]（インデックス）。未解決の競合は検査不能として含める。"""
    raw = git_must(tree, "ls-files", "-s", "-z")
    items = []
    for ent in raw.split(b"\0"):
        if not ent:
            continue
        meta, _, path = ent.partition(b"\t")
        mode, sha, stage = meta.decode().split()
        items.append((os.fsdecode(path), mode, sha, stage))
    return items


def read_blobs(tree, shas):
    """git cat-file --batch で blob を一括取得。{sha: bytes}"""
    uniq = list(dict.fromkeys(shas))
    out = {}
    if not uniq:
        return out
    data = git_must(tree, "cat-file", "--batch", inp=("\n".join(uniq) + "\n").encode())
    pos = 0
    for sha in uniq:
        nl = data.find(b"\n", pos)
        if nl < 0:
            raise GitFail("cat-file の応答が途中で切れています")
        head = data[pos:nl].decode().split()
        if len(head) != 3 or head[1] != "blob":
            raise GitFail(f"blob を取得できません: {sha} ({' '.join(head)})")
        size = int(head[2])
        out[sha] = data[nl + 1: nl + 1 + size]
        if len(out[sha]) != size:
            raise GitFail("cat-file の応答が途中で切れています")
        pos = nl + 1 + size + 1
    return out


def worktree_files(tree, use_git):
    """(files, walk_errors)。gitなら追跡＋未追跡（ignore除外）、そうでなければ全走査（リンクと読取不能ディレクトリも報告）。"""
    if use_git:
        raw = git_must(tree, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        return sorted({os.fsdecode(p) for p in raw.split(b"\0") if p}), []
    out, errs = [], []
    def on_err(e):
        rel = os.path.relpath(e.filename, tree) if e.filename else "."
        errs.append((rel, f"ディレクトリを読めない: {e.strerror}"))
    for dp, dn, fn in os.walk(tree, followlinks=False, onerror=on_err):
        dn[:] = [d for d in dn if d != ".git"]
        for d in list(dn):
            if os.path.islink(os.path.join(dp, d)):
                out.append(os.path.relpath(os.path.join(dp, d), tree))
                dn.remove(d)
        for f in fn:
            out.append(os.path.relpath(os.path.join(dp, f), tree))
    return sorted(set(out)), errs


def find_git_entries(tree):
    """配布ツリーの全階層から名前が .git のもの（ディレクトリ・ファイル・リンク）を探す。
    worktree_files() は全階層で .git を走査から外すため、配布側では別に全件検出して不合格にする（G-4）。"""
    hits = []
    t = Path(tree)
    if os.path.lexists(t / ".git"):
        hits.append(".git")
    for dp, dn, fn in os.walk(tree, followlinks=False, onerror=lambda e: None):
        for name in dn + fn:
            if name == ".git":
                rel = os.path.relpath(os.path.join(dp, name), tree)
                if rel not in hits:
                    hits.append(rel)
    return sorted(hits)


def check_ignore_rules(gitignore_raw, probes, rep):
    """作業ツリー・.git/info/exclude・グローバル除外に依存せず、渡された .gitignore の内容だけで ignore を検証する。"""
    if gitignore_raw is None:
        rep.ng.append("ignoreが効いていない: .gitignore が検査対象に存在しません")
        return
    with tempfile.TemporaryDirectory() as td:
        empty_cfg = Path(td) / "cfg"
        empty_cfg.mkdir()
        repo = Path(td) / "repo"
        repo.mkdir()
        env = dict(GIT_ENV, GIT_CONFIG_NOSYSTEM="1", HOME=str(empty_cfg), XDG_CONFIG_HOME=str(empty_cfg))
        r_init = subprocess.run(["git", "-C", str(repo), "init", "-q"], capture_output=True, env=env)
        if r_init.returncode != 0:
            rep.unscannable += 1
            rep.ng.append(f"検査不能: ignore検証用の一時リポジトリ作成に失敗 (rc={r_init.returncode})")
            return
        (repo / ".gitignore").write_bytes(gitignore_raw)
        for probe in probes:
            try:
                r = subprocess.run(["git", "-C", str(repo), "check-ignore", "--no-index", "-q", probe],
                                   capture_output=True, env=env)
            except OSError as e:
                rep.unscannable += 1
                rep.ng.append(f"検査不能: ignore確認でgitを実行できません: {e}")
                break
            if r.returncode == 1:
                rep.ng.append(f"ignoreが効いていない: {probe}")
            elif r.returncode != 0:
                rep.unscannable += 1
                rep.ng.append(f"検査不能: ignore確認が失敗 (rc={r.returncode}): {probe}")


def read_worktree_file(path):
    """(raw|None, 理由)。リンクは辿らない。"""
    try:
        st = os.lstat(path)
    except OSError as e:
        return None, f"stat不能: {e.strerror}"
    if stat.S_ISLNK(st.st_mode):
        return None, "シンボリックリンク"
    if not stat.S_ISREG(st.st_mode):
        return None, "通常ファイルではない"
    if st.st_size > MAX_SCAN:
        return None, f"大きすぎる {st.st_size}B > {MAX_SCAN}B"
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as f:
            return f.read(MAX_SCAN + 1), None
    except OSError as e:
        return None, f"読めない: {e.strerror}"


def check(tree, worktree=False, release=False, strict_history=False):
    """returns (ng_list, notes)。ng は NG と検査不能の両方（検査不能も PASS にしない）。"""
    rep = check_full(tree, worktree=worktree, release=release, strict_history=strict_history)
    return rep.ng, rep.notes


def check_full(tree, worktree=False, release=False, plain_scan=False, strict_history=False):
    """検査して Report を返す。release=True なら必須ファイル全件の存在と .gitignore のignore設定を、gitの有無にかかわらず要求する。
    plain_scan=True（配布ツリー）では git の ignore を信用せず全ファイルを走査する（ignore対象の秘密ファイルを隠させない）。"""
    tree = Path(tree).resolve()
    rep = Report()
    if not tree.is_dir():
        rep.unscannable += 1
        rep.ng.append(f"検査不能: 検査対象がディレクトリとして存在しません: {tree}")
        return rep
    state = git_state(tree)
    if state == "broken":
        rep.unscannable += 1
        rep.ng.append("検査不能: .git があるのにgitリポジトリとして扱えません（git失敗）。公開してはいけません")
        return rep
    use_git = state == "git" and not plain_scan
    mode = "index" if (use_git and not worktree) else "worktree"
    items = []  # (rel, raw|None, unscan_reason|None)
    gitignore_raw = None
    try:
        if mode == "index":
            ents = index_items(tree)
            shas = [sha for rel, md, sha, stg in ents if md in ("100644", "100755") and stg == "0"]
            blobs = read_blobs(tree, shas)
            allow_raw = None
            for rel, md, sha, stg in ents:
                why = denied_path(rel)
                if why:
                    rep.ng.append(f"追跡ファイル: {rel} ({why})")
                if stg != "0":
                    rep.unscan(rel, "未解決の競合（stage≠0）")
                elif md == "120000":
                    rep.unscan(rel, "シンボリックリンク（リンク先は検査できない）")
                elif md == "160000":
                    rep.unscan(rel, "サブモジュール（中身は検査できない）")
                elif md in ("100644", "100755"):
                    items.append((rel, blobs[sha], None))
                    if rel == ALLOW_NAME:
                        allow_raw = blobs[sha]
                    elif rel == ".gitignore":
                        gitignore_raw = blobs[sha]
                else:
                    rep.unscan(rel, f"未知のmode {md}")
            diff = git_must(tree, "diff", "--name-only", "-z")
            n = len([p for p in diff.split(b"\0") if p])
            rep.notes.append("検査対象: gitインデックス（コミット予定の内容）" + (f"。作業ツリーに未ステージの変更 {n} 件（検査対象外）" if n else ""))
        else:
            allow_raw = None
            files, walk_errs = worktree_files(tree, use_git)
            for rel, why in walk_errs:
                rep.unscan(rel, why)
            for rel in files:
                why = denied_path(rel)
                if why:
                    rep.ng.append(f"{'追跡' if use_git else ''}ファイル: {rel} ({why})")
                raw, bad = read_worktree_file(tree / rel)
                items.append((rel, raw, bad))
                if rel == ALLOW_NAME and raw is not None:
                    allow_raw = raw
                elif rel == ".gitignore" and raw is not None:
                    gitignore_raw = raw
            rep.notes.append("検査対象: " + ("作業ツリー（追跡＋未追跡、ignore除外）" if use_git else ("配布ツリー全走査（ignore無視）" if plain_scan else ("ディレクトリ（git無し。ステージ検査は省略、ignore確認は実施）" if release else "ディレクトリ（git無し。ステージ検査とignore確認は省略）"))))
    except GitFail as e:
        rep.unscannable += 1
        rep.ng.append(f"検査不能: {e}")
        return rep
    allow, used = set(), set()
    if allow_raw is not None:
        try:
            allow, bad = parse_allow(allow_raw.decode("utf-8"))
            rep.ng.extend(f"例外ファイル: {b}" for b in bad)
        except UnicodeDecodeError:
            rep.ng.append(f"例外ファイル: {ALLOW_NAME} がUTF-8ではありません。例外は全て無効")
    for rel, raw, bad in items:
        if bad:
            rep.unscan(rel, bad)
        else:
            rep.blob(rel, raw, allow, used)
    if use_git or release:
        check_ignore_rules(gitignore_raw, ["private/x", "ledger.json", "a.sqlite-wal", "config/domains.local.json"], rep)
    if release:
        present = {rel for rel, _, _ in items}
        missing = [f for f in REQUIRED_FILES if f not in present]
        for f in missing:
            rep.ng.append(f"公開予定の必須ファイルが検査対象に無い: {f}")
        if not missing:
            rep.notes.append(f"必須ファイル {len(REQUIRED_FILES)} 件を確認")
    if release and use_git:  # 公開前の確定検査ではコミットメタデータ（署名メール）も対象にする（PUB-01）
        mng, mnotes = commit_meta(tree, strict_history=strict_history)
        for x in mng:
            if x.startswith("検査不能"):
                rep.unscannable += 1
        rep.ng.extend(mng)
        rep.notes.extend(mnotes)
    rep.notes.append(f"検査済み {rep.scanned} 件 / 検査不能 {rep.unscannable} 件 / 検査対象ファイル {len(items)} 件")
    return rep


def find_empty_dirs(root):
    """root 配下の空ディレクトリ（ファイルもサブディレクトリも無い）の相対パス。.git 配下は別検査なので除く。"""
    out = []
    for dp, dns, fns in os.walk(str(root), followlinks=False):
        dns[:] = [d for d in dns if d != ".git"]
        if not dns and not fns and Path(dp) != Path(root):
            out.append(os.path.relpath(dp, str(root)))
    return sorted(out)


def compare_trees(tree, dist, worktree=False, strict_history=False):
    """(ng_list, notes)。検査対象（確定インデックスまたは作業ツリー）と配布ツリーを --release 相当で検査し、
    ファイル一覧とSHA-256が完全に一致することを確認する。"""
    a = check_full(tree, worktree=worktree, release=True, strict_history=strict_history)
    b = check_full(dist, worktree=True, release=True, plain_scan=True)
    ng = list(a.ng) + [f"配布ツリー: {x}" for x in b.ng]
    for rel in find_git_entries(dist):
        ng.append(f"配布ツリーに .git があります（{rel}。git管理下・入れ子の .git は配布物として認めません。ignore対象と余分なファイルを隠せます）")
    for rel in find_empty_dirs(dist):
        ng.append(f"配布ツリーに空のディレクトリがあります（{rel}。配布物と完全一致とは言えません）")
    notes = list(a.notes) + [f"配布ツリー: {x}" for x in b.notes]
    for rel in sorted(set(a.manifest) | set(b.manifest)):
        if rel not in b.manifest:
            ng.append(f"配布ツリーに無いファイル: {rel}")
        elif rel not in a.manifest:
            ng.append(f"検査対象に無い余分なファイルが配布ツリーにある: {rel}")
        elif a.manifest[rel] != b.manifest[rel] or a.manifest[rel] is None:
            ng.append(f"内容（SHA-256）が一致しない: {rel}")
    if not ng:
        notes.append(f"検査対象と配布ツリーの一覧・SHA-256が一致（{len(a.manifest)} 件）")
    return ng, notes


HOOK = "#!/bin/sh\npython3 scripts/check_public.py --check-ident || exit 1\n"


def install_hook(tree):
    tree = Path(tree).resolve()
    if git_state(tree) != "git":
        print("git管理下ではありません", file=sys.stderr); return 1
    hook = tree / ".git" / "hooks" / "pre-commit"
    if hook.exists() and hook.read_text(encoding="utf-8", errors="replace") != HOOK:
        print("既存の pre-commit があるため上書きしません", file=sys.stderr); return 1
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(HOOK, encoding="utf-8"); hook.chmod(0o755)
    print("pre-commit フックを入れました:", hook); return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="公開除外検査（コミット予定のインデックス内容・追跡・内容・ignore）")
    ap.add_argument("--tree", default=str(ROOT), help="検査するディレクトリ（既定: リポジトリ）")
    ap.add_argument("--worktree", action="store_true", help="インデックスでなく作業ツリー（追跡＋未追跡）を検査する")
    ap.add_argument("--install-hook", action="store_true", help="pre-commitフックを入れる（本人が選んだときだけ）")
    ap.add_argument("--release", action="store_true", help="公開前の確定検査: 必須ファイル全件の存在とignore設定をgitの有無にかかわらず要求する")
    ap.add_argument("--compare-dist", metavar="DIR", help="検査対象と配布ツリーDIRのファイル一覧・SHA-256の一致を確認する（--release を含む）")
    ap.add_argument("--strict-history", action="store_true", help="公開済みの履歴に noreply でないメールがあれば NG にする（--release / --compare-dist で有効）")
    ap.add_argument("--check-ident", action="store_true", help="次のコミットの作者・コミッターのメールが noreply か（git設定・環境変数）も検査する")
    a = ap.parse_args(argv)
    if a.install_hook:
        return install_hook(a.tree)
    if a.compare_dist:
        ng, notes = compare_trees(a.tree, a.compare_dist, worktree=a.worktree, strict_history=a.strict_history)
    else:
        ng, notes = check(a.tree, worktree=a.worktree, release=a.release, strict_history=a.strict_history)
    if a.check_ident:
        ing, inotes = check_ident(a.tree)
        ng, notes = list(ng) + ing, list(notes) + inotes
    for n in notes:
        print("注:", n)
    if ng:
        for x in ng:
            print("NG", x)
        return 1
    print("PASS 公開検査")
    return 0


if __name__ == "__main__":
    sys.exit(main())
