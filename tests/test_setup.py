"""T25-T29: setup の冪等・保持・旧パス移行・隔離・doctor。"""
import hashlib, json, os, unittest
from pathlib import Path
from helpers import Base, run


def digest_tree(root):
    out = {}
    for dp, dn, fn in os.walk(root):
        for f in fn:
            p = os.path.join(dp, f)
            out[os.path.relpath(p, root)] = hashlib.sha256(Path(p).read_bytes()).hexdigest()
    return out


class SetupTests(Base):
    def setup_run(self, root, *a, env=None):
        return run("setup_chatgpt.py", "--skip-selftest", *a, private=self.priv, root=root, env=env)

    def test_T25_idempotent(self):
        root = self.make_root()
        r = self.setup_run(root); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        before = digest_tree(self.priv)
        r = self.setup_run(root); self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(digest_tree(self.priv), before)
        self.assertEqual(self.data()["revision"], 0)

    def test_T26_preserve_user_edits(self):
        root = self.make_root()
        self.setup_run(root)
        dom = {"domains": [{"name": "X", "goal": "my goal"}]}
        (self.priv / "domains.local.json").write_text(json.dumps(dom))
        s = json.loads((self.priv / "settings.json").read_text())
        s["roles"]["review"] = {"mode": "pinned", "assignee": "external:muse", "fallback_ok": False}
        s["cli"]["codex"] = {"tier": 3, "roles": ["review"], "granted_at": "t", "granted_by": "user"}
        (self.priv / "settings.json").write_text(json.dumps(s))
        before = digest_tree(self.priv)
        self.assertEqual(self.setup_run(root).returncode, 0)
        self.assertEqual(digest_tree(self.priv), before)
        # 欠けたキーだけ補う
        s2 = {"roles": {"review": {"mode": "pinned", "assignee": "chatgpt"}}}
        (self.priv / "settings.json").write_text(json.dumps(s2))
        self.assertEqual(self.setup_run(root).returncode, 0)
        got = json.loads((self.priv / "settings.json").read_text())
        self.assertEqual(got["roles"]["review"]["mode"], "pinned")
        self.assertEqual(got["roles"]["review"]["assignee"], "chatgpt")
        self.assertIn("fallback_ok", got["roles"]["review"])
        self.assertIn("design", got["roles"])

    def test_T27_legacy_path(self):
        root = self.make_root()
        (root / "config").mkdir()
        legacy = root / "config" / "domains.local.json"
        legacy.write_text('{"domains":[{"name":"A","goal":"legacy goal"}]}')
        lb = legacy.read_bytes()
        r = self.setup_run(root); self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(legacy.read_bytes(), lb)  # 元は残す
        self.assertEqual((self.priv / "domains.local.json").read_bytes(), lb)
        self.assertIn("WARN", r.stdout)
        r = self.setup_run(root); self.assertEqual(r.returncode, 0)  # 同内容は警告だけ
        self.assertIn("WARN", r.stdout)
        (self.priv / "domains.local.json").write_text('{"domains":[{"name":"B","goal":"new"}]}')
        pb = (self.priv / "domains.local.json").read_bytes()
        r = self.setup_run(root)
        self.assertEqual(r.returncode, 1); self.assertIn("NG", r.stdout)
        self.assertEqual(legacy.read_bytes(), lb)
        self.assertEqual((self.priv / "domains.local.json").read_bytes(), pb)
        r = run("setup_chatgpt.py", "--check", private=self.priv, root=root)
        self.assertRegex(r.stdout, r"NG\s+旧パス")

    def test_T27b_no_config_dir_created(self):
        root = self.make_root()
        self.setup_run(root)
        self.assertFalse((root / "config").exists())

    def test_T28_selftest_isolated(self):
        root = self.make_root(with_tests=True)
        self.setup_run(root)
        run("ledger.py", "add", "prod task", private=self.priv, root=root)
        before = (self.priv / "ledger.json").read_bytes(); rev = self.data()["revision"]
        r = run("setup_chatgpt.py", "--selftest-pattern", "test_roles.py", private=self.priv, root=root, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("自己テスト合格", r.stdout)
        self.assertEqual(self.data()["revision"], rev)
        self.assertEqual((self.priv / "ledger.json").read_bytes(), before)

    def test_T29_doctor_writes_nothing(self):
        root = self.make_root()
        # 未初期化でも書かない
        before = self.tree_snapshot(self.tmp)
        r = run("setup_chatgpt.py", "--check", private=self.priv, root=root)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.tree_snapshot(self.tmp), before)
        self.assertFalse(self.priv.exists())
        self.setup_run(root)
        before = self.tree_snapshot(self.tmp)
        r = run("setup_chatgpt.py", "--check", "--json", private=self.priv, root=root)
        self.assertEqual(self.tree_snapshot(self.tmp), before)
        items = json.loads(r.stdout)["items"]
        self.assertGreater(len(items), 10)
        for i in items:
            self.assertIn(i["level"], ("OK", "WARN", "NG", "UNKNOWN"))
            self.assertTrue(i["reason"].strip())
        names = {i["item"]: i for i in items}
        self.assertEqual(names["ファイル永続性"]["level"], "UNKNOWN")
        self.assertEqual(names["分野設定"]["level"], "WARN")
        self.assertEqual(names["台帳"]["level"], "OK")


if __name__ == "__main__":
    unittest.main()
