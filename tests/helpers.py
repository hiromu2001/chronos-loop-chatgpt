"""テスト共通: 隔離された台帳ディレクトリと CLI 実行。"""
import json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"


def run(script, *args, private=None, env=None, cwd=None, timeout=60, root=None, bytecode=False):
    """bytecode=True: 通常起動と同じ条件（PYTHONDONTWRITEBYTECODE を設定しない）で実行する。"""
    e = dict(os.environ)
    if bytecode:
        e.pop("PYTHONDONTWRITEBYTECODE", None)
    else:
        e["PYTHONDONTWRITEBYTECODE"] = "1"
    for k in ("CHRONOS_TEST", "CHRONOS_NOW", "CHRONOS_IN_SELFTEST"):
        e.pop(k, None)
    if private is not None:
        e["CHRONOS_PRIVATE_DIR"] = str(private)
    e.update(env or {})
    base = Path(root) / "scripts" if root else SCRIPTS
    return subprocess.run([sys.executable, str(base / script), *map(str, args)],
                          capture_output=True, text=True, env=e, cwd=cwd, timeout=timeout)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.priv = self.tmp / "private"
        self.ledger_file = self.priv / "ledger.json"

    # --- ヘルパ ---
    def led(self, *args, env=None, **kw):
        return run("ledger.py", *args, private=self.priv, env=env, **kw)

    def init(self):
        r = self.led("init")
        self.assertEqual(r.returncode, 0, r.stderr)

    def data(self):
        return json.loads(self.ledger_file.read_text(encoding="utf-8"))

    def add(self, title, *extra):
        r = self.led("add", title, "--json", *extra)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return json.loads(r.stdout)["task"]["id"]

    def start(self, tid, *extra, env=None):
        r = self.led("start", tid, "--json", *extra, env=env)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return json.loads(r.stdout)["task"]["lease"]["token"]

    def task(self, tid):
        for t in self.data()["tasks"]:
            if t["id"] == tid:
                return t
        raise KeyError(tid)

    def evfile(self, name="ev.txt", content="evidence body"):
        p = self.tmp / name
        p.write_text(content, encoding="utf-8")
        return p

    def tree_snapshot(self, root):
        out = {}
        for dp, dn, fn in os.walk(root):
            for f in fn:
                p = os.path.join(dp, f)
                out[p] = (os.stat(p).st_mtime_ns, Path(p).read_bytes())
        return out

    def make_root(self, with_tests=False, git=False, full=False):
        """公開予定ファイルを全件コピーした作業ルートを作る（P0-05: 部分候補で配布候補を代用しない）。
        full=True は tests/ も含めた公開予定の全ファイル。"""
        root = self.tmp / "root"
        shutil.rmtree(root, ignore_errors=True)
        root.mkdir()
        shutil.copytree(REPO / "scripts", root / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(REPO / "templates", root / "templates")
        shutil.copytree(REPO / "examples", root / "examples")
        for name in (".gitignore", ".publiccheck-allow", "AGENTS.md", "DESIGN_V2.md", "INSTALL_FOR_CHATGPT.md", "LICENSE", "README.md"):
            shutil.copy(REPO / name, root / name)
        if with_tests or full:
            shutil.copytree(REPO / "tests", root / "tests", ignore=shutil.ignore_patterns("__pycache__"))
        if git:
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            # 公開検査は「ステージ済みの .gitignore」だけでignoreを検証する（P0-05）。配布予定内容として最初からステージしておく
            subprocess.run(["git", "-C", str(root), "add", ".gitignore"], check=True)
        return root
