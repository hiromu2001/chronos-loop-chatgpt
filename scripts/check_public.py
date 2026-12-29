#!/usr/bin/env python3
"""公開除外検査: 追跡/ステージ済みファイルに個人データ・秘密が混ざっていないか調べる。"""
import argparse, fnmatch, os, re, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DENY_DIRS = {"private", "evidence", "handoff"}
DENY_FILES = ["*.local.json", "ledger*.json", "*.bak", "*.lock", "*.corrupt-*", "*.sqlite", "*.sqlite3",
              "*.db", "*-wal", "*-shm", "*-journal", ".env", ".env.*", "*.pem", "*.key"]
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


def denied_path(rel):
    parts = rel.replace("\\", "/").split("/")
    base = parts[-1]
    if any(fnmatch.fnmatch(base, p) for p in ALLOW_FILES) and parts[0] == "templates":
        return None
    for d in parts[:-1]:
        if d in DENY_DIRS:
            return f"禁止ディレクトリ {d}/"
    for pat in DENY_FILES:
        if fnmatch.fnmatch(base, pat):
            return f"禁止パターン {pat}"
    return None


def git(tree, *args):
    return subprocess.run(["git", "-C", str(tree), *args], capture_output=True, text=True)


def is_git_tree(tree):
    try:
        r = git(tree, "rev-parse", "--show-toplevel")
    except OSError:
        return False
    if r.returncode != 0:
        return False
    return Path(r.stdout.strip()).resolve() == Path(tree).resolve()


def tracked_files(tree, use_git):
    if use_git:
        r = git(tree, "ls-files", "-z")
        return [p for p in r.stdout.split("\0") if p]
    out = []
    for dp, dn, fn in os.walk(tree):
        dn[:] = [d for d in dn if d != ".git"]
        for f in fn:
            out.append(os.path.relpath(os.path.join(dp, f), tree))
    return sorted(out)


def load_allow(tree):
    allow = set()
    p = Path(tree) / ".publiccheck-allow"
    if p.is_file():
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            bits = line.split(":", 2)
            if len(bits) >= 2 and bits[1].isdigit():
                allow.add((bits[0], int(bits[1])))
    return allow


def scan_text(rel, text, allow):
    out = []
    for no, line in enumerate(text.splitlines(), 1):
        if (rel, no) in allow:
            continue
        for kind, rx in CONTENT_RULES:
            if rx.search(line):
                out.append(f"{rel}:{no}: {kind}")
        for m in EMAIL.finditer(line):
            dom = m.group(1).lower()
            if m.group(0).lower().startswith("noreply@") or dom == "example.com" or dom.endswith(".example.com"):
                continue
            out.append(f"{rel}:{no}: email")
            break
        for m in HOMEPATH.finditer(line):
            if m.group(1).lower() not in HOME_PLACEHOLDERS:
                out.append(f"{rel}:{no}: home-path")
                break
    return out


def check(tree):
    """returns (ng_list, notes)"""
    tree = Path(tree).resolve()
    ng, notes = [], []
    use_git = is_git_tree(tree)
    files = tracked_files(tree, use_git)
    for rel in files:
        why = denied_path(rel)
        if why:
            ng.append(f"追跡ファイル: {rel} ({why})")
    if use_git:
        r = git(tree, "diff", "--cached", "--name-only", "-z")
        for rel in [p for p in r.stdout.split("\0") if p]:
            why = denied_path(rel)
            if why:
                ng.append(f"ステージ済み: {rel} ({why})")
    else:
        notes.append("git無し: ステージ検査とignore確認は省略")
    allow = load_allow(tree)
    for rel in files:
        p = tree / rel
        try:
            if p.is_symlink() or not p.is_file() or p.stat().st_size > MAX_SCAN:
                continue
            raw = p.read_bytes()
        except OSError:
            continue
        if b"\0" in raw:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        ng.extend("内容: " + x for x in scan_text(rel, text, allow))
    if use_git:
        for probe in ["private/x", "ledger.json", "a.sqlite-wal", "config/domains.local.json"]:
            r = git(tree, "check-ignore", "-q", probe)
            if r.returncode != 0:
                ng.append(f"ignoreが効いていない: {probe}")
    return ng, notes


HOOK = "#!/bin/sh\npython3 scripts/check_public.py || exit 1\n"


def install_hook(tree):
    tree = Path(tree).resolve()
    if not is_git_tree(tree):
        print("git管理下ではありません", file=sys.stderr); return 1
    hook = tree / ".git" / "hooks" / "pre-commit"
    if hook.exists() and hook.read_text(encoding="utf-8", errors="replace") != HOOK:
        print("既存の pre-commit があるため上書きしません", file=sys.stderr); return 1
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(HOOK, encoding="utf-8"); hook.chmod(0o755)
    print("pre-commit フックを入れました:", hook); return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="公開除外検査（追跡・ステージ・内容・ignore）")
    ap.add_argument("--tree", default=str(ROOT), help="検査するディレクトリ（既定: リポジトリ）")
    ap.add_argument("--install-hook", action="store_true", help="pre-commitフックを入れる（本人が選んだときだけ）")
    a = ap.parse_args(argv)
    if a.install_hook:
        return install_hook(a.tree)
    ng, notes = check(a.tree)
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
