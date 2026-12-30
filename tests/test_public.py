"""T35-T38: 公開除外・記載と実装の一致。"""
import hashlib, re, subprocess, unittest
from helpers import Base, REPO, run


def git(root, *a):
    return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)


class PublicTests(Base):
    def test_T35_gitignore_effective(self):
        for p in ["private/x", "ledger.json", "a.sqlite-wal", "config/domains.local.json"]:
            r = git(REPO, "check-ignore", "-q", p)
            self.assertEqual(r.returncode, 0, p)

    def test_T36_check_public_detects(self):
        root = self.make_root(git=True)
        r = run("check_public.py", "--tree", root, root=root)
        self.assertEqual(r.returncode, 0, r.stdout)
        # private ファイルを強制追跡
        (root / "private").mkdir()
        (root / "private" / "ledger.json").write_text("{}")
        git(root, "add", "-f", "private/ledger.json")
        r = run("check_public.py", "--tree", root, root=root)
        self.assertEqual(r.returncode, 1)
        self.assertIn("private/ledger.json", r.stdout)
        git(root, "rm", "-q", "--cached", "-f", "private/ledger.json")
        # 偽トークン（実行時に組み立て、このソースには載せない）
        (root / "notes.txt").write_text("key=" + "ghp_" + "a" * 30 + "\n")
        git(root, "add", "notes.txt")
        r = run("check_public.py", "--tree", root, root=root)
        self.assertEqual(r.returncode, 1)
        self.assertIn("token:ghp_", r.stdout)
        # 例外は「ルール・パス・行のsha256・理由」を束縛した行だけ（旧形式 path:行番号 は無効）
        line = "key=" + "ghp_" + "a" * 30
        h = hashlib.sha256(line.encode()).hexdigest()
        (root / ".publiccheck-allow").write_text("notes.txt:1:test fixture\n")
        git(root, "add", ".publiccheck-allow")
        r = run("check_public.py", "--tree", root, root=root)
        self.assertEqual(r.returncode, 1)
        (root / ".publiccheck-allow").write_text(f"token:ghp_|notes.txt|{h}|test fixture\n")
        git(root, "add", ".publiccheck-allow")
        r = run("check_public.py", "--tree", root, root=root)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_T36_tree_without_git(self):
        d = self.tmp / "plain"
        d.mkdir()
        (d / "a.txt").write_text("hello\n")
        r = run("check_public.py", "--tree", d)
        self.assertEqual(r.returncode, 0, r.stdout)
        (d / "mail.txt").write_text("contact " + "someone" + "@" + "corp.test\n")
        (d / "ledger.json").write_text("{}")
        r = run("check_public.py", "--tree", d)
        self.assertEqual(r.returncode, 1)
        self.assertIn("email", r.stdout)
        self.assertIn("ledger.json", r.stdout)

    def test_T36_staged_detected(self):
        root = self.make_root(git=True)
        (root / "x.pem").write_text("k")
        git(root, "add", "-f", "x.pem")
        r = run("check_public.py", "--tree", root, root=root)
        self.assertEqual(r.returncode, 1)
        self.assertIn("x.pem", r.stdout)

    def test_T37_repo_clean(self):
        r = run("check_public.py")
        self.assertEqual(r.returncode, 0, r.stdout)


def extract_commands(md_text):
    """コードブロックから `python3 scripts/X.py sub --flag` を抽出する。"""
    out = []
    for block in re.findall(r"```[a-z]*\n(.*?)```", md_text, re.S):
        for line in block.splitlines():
            m = re.match(r"\s*(?:\w+=\S+\s+)*python3 scripts/(\w+)\.py\s*(.*)", line)
            if m:
                out.append((m.group(1) + ".py", m.group(2).split("#")[0]))
    return out


class DocTests(Base):
    def test_T38_docs_match_help(self):
        docs = [(REPO / n).read_text(encoding="utf-8") for n in ("README.md", "INSTALL_FOR_CHATGPT.md")]
        cmds = [c for d in docs for c in extract_commands(d)]
        self.assertGreater(len(cmds), 10)
        helps = {}
        for script, rest in cmds:
            self.assertTrue((REPO / "scripts" / script).exists(), script)
            words = re.findall(r"""(?:"[^"]*"|'[^']*'|\S+)""", rest)
            sub = None
            if script in ("ledger.py", "roles.py"):
                for w in words:
                    if re.fullmatch(r"[a-z][a-z-]*", w):
                        sub = w
                        break
                if sub:
                    top = helps.setdefault((script, None), run(script, "--help").stdout)
                    self.assertRegex(top, r"\b" + re.escape(sub) + r"\b", f"{script} {sub}")
            key = (script, sub)
            if key not in helps:
                helps[key] = run(script, *([sub] if sub else []), "--help").stdout
            for f in re.findall(r"(?<!\S)(--[a-z][a-z0-9-]*)", rest):
                self.assertIn(f, helps[key], f"{script} {sub} {f}")


if __name__ == "__main__":
    unittest.main()
