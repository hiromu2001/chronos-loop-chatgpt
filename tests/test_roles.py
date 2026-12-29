"""T30-T34: 担当選択と外部CLIの段階制。"""
import json, os, stat, unittest
from helpers import Base, run


class RolesBase(Base):
    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "bin"; self.bin.mkdir()
        self.mark = self.tmp / "mark.log"
        self.base_path = os.environ.get("PATH", "")

    def fake_cli(self, name="codex", out="fake 1.0"):
        p = self.bin / name
        p.write_text(f"#!/bin/sh\necho \"$*\" >> \"$FAKE_MARK\"\necho '{out}'\n")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)

    @property
    def env(self):
        return {"PATH": f"{self.bin}{os.pathsep}{self.base_path}", "FAKE_MARK": str(self.mark)}

    def roles(self, *a, env=None):
        return run("roles.py", *a, private=self.priv, env=env or self.env)

    def show(self, env=None):
        r = self.roles("show", "--json", env=env)
        return r.returncode, {x["role"]: x for x in json.loads(r.stdout)}

    def marks(self):
        return self.mark.read_text().splitlines() if self.mark.exists() else []

    def allow3(self, role="review", name="codex"):
        r = self.roles("allow", name, "--tier", "3", "--roles", role, "--ack-external-send", "--ack-billing")
        self.assertEqual(r.returncode, 0, r.stderr)


class CliTierTests(RolesBase):
    def test_T30_tier1_never_launched(self):
        self.fake_cli()
        self.assertEqual(self.roles("show").returncode, 0)
        self.assertIn("codex", self.roles("show").stdout)
        root = self.make_root()
        r = run("setup_chatgpt.py", "--check", private=self.priv, env=self.env, root=root)
        self.assertIn("外部CLI codex", r.stdout)
        run("setup_chatgpt.py", "--skip-selftest", private=self.priv, env=self.env, root=root)
        self.assertEqual(self.marks(), [])

    def test_T31_tier_promotion(self):
        self.fake_cli()
        for extra in ([], ["--ack-external-send"], ["--ack-billing"]):
            r = self.roles("allow", "codex", "--tier", "3", "--roles", "review", *extra)
            self.assertEqual(r.returncode, 1, extra)
        r = self.roles("allow", "codex", "--tier", "3", "--ack-external-send", "--ack-billing")
        self.assertEqual(r.returncode, 1)  # roles なし
        self.assertEqual(self.marks(), [])
        self.assertFalse((self.priv / "settings.json").exists() and "codex" in json.loads((self.priv / "settings.json").read_text())["cli"])
        # 段2: --version のみ
        self.assertEqual(self.roles("allow", "codex", "--tier", "2").returncode, 0)
        self.assertEqual(self.marks(), ["--version"])
        # 段2では exec 不可
        pf = self.tmp / "p.txt"; pf.write_text("do it")
        self.assertEqual(self.roles("exec", "codex", "--role", "review", "--prompt-file", str(pf)).returncode, 1)
        self.assertEqual(self.marks(), ["--version"])
        # 段3
        self.allow3("review")
        self.assertEqual(self.roles("exec", "codex", "--role", "implement", "--prompt-file", str(pf)).returncode, 1)
        r = self.roles("exec", "codex", "--role", "review", "--prompt-file", str(pf))
        self.assertEqual(r.returncode, 0, r.stderr)
        # login/auth 系の引数は段3でも呼ばない
        s = json.loads((self.priv / "settings.json").read_text())
        s["cli"]["codex"]["args"] = ["login"]
        (self.priv / "settings.json").write_text(json.dumps(s))
        n = len(self.marks())
        self.assertEqual(self.roles("exec", "codex", "--role", "review", "--prompt-file", str(pf)).returncode, 1)
        self.assertEqual(len(self.marks()), n)
        for m in self.marks():
            self.assertNotIn("login", m); self.assertNotIn("auth", m)
        # setup 再実行で許可は消えず増えない
        before = (self.priv / "settings.json").read_bytes()
        root = self.make_root()
        run("setup_chatgpt.py", "--skip-selftest", private=self.priv, env=self.env, root=root)
        self.assertEqual((self.priv / "settings.json").read_bytes(), before)
        # revoke
        self.assertEqual(self.roles("revoke", "codex").returncode, 0)
        _, sh = self.show()
        self.assertEqual(sh["review"]["assignee"], "chatgpt")

    def test_auth_failure_marks_unavailable(self):
        p = self.bin / "codex"
        p.write_text("#!/bin/sh\necho 'Error: not logged in' >&2\nexit 1\n"); p.chmod(0o755)
        self.allow3("review")
        pf = self.tmp / "p.txt"; pf.write_text("x")
        r = self.roles("exec", "codex", "--role", "review", "--prompt-file", str(pf))
        self.assertEqual(r.returncode, 1); self.assertIn("unavailable", r.stderr)
        _, sh = self.show()
        self.assertEqual(sh["review"]["assignee"], "chatgpt")


class ResolveTests(RolesBase):
    def test_T32_auto(self):
        rc, sh = self.show()
        self.assertEqual(rc, 0)
        for r in ("design", "implement", "review"):
            self.assertEqual(sh[r]["assignee"], "chatgpt")
            self.assertEqual(sh[r]["mode"], "auto")
        self.assertTrue(sh["review"]["self_review"])
        self.assertFalse(sh["implement"]["self_review"])
        for r in sh.values():
            self.assertFalse(r["assignee"].startswith("external:"))
        # 段3のCLIがあれば review はそちら（別担当）
        self.fake_cli(); self.allow3("review")
        _, sh = self.show()
        self.assertEqual(sh["review"]["assignee"], "cli:codex")
        self.assertFalse(sh["review"]["self_review"])
        self.assertEqual(sh["implement"]["assignee"], "chatgpt")

    def test_T33_pin_protected(self):
        self.assertEqual(self.roles("set", "review", "cli:codex", "--pin").returncode, 0)
        rc, sh = self.show()
        self.assertEqual(rc, 1)
        self.assertTrue(sh["review"]["blocked"])
        self.assertEqual(sh["review"]["assignee"], "cli:codex")
        # setup 再実行でも書き換わらない
        root = self.make_root()
        before = (self.priv / "settings.json").read_bytes()
        run("setup_chatgpt.py", "--skip-selftest", private=self.priv, env=self.env, root=root)
        self.assertEqual((self.priv / "settings.json").read_bytes(), before)
        r = run("setup_chatgpt.py", "--check", private=self.priv, env=self.env, root=root)
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"NG\s+担当 review")
        # start --role は blocked で拒否
        run("ledger.py", "init", private=self.priv)
        tid = run("ledger.py", "add", "needs review", "--json", private=self.priv).stdout
        tid = json.loads(tid)["task"]["id"]
        r = run("ledger.py", "start", tid, "--role", "review", private=self.priv, env=self.env)
        self.assertEqual(r.returncode, 1)
        # fallback-ok のときだけ代替
        self.assertEqual(self.roles("set", "review", "cli:codex", "--pin", "--fallback-ok").returncode, 0)
        rc, sh = self.show()
        self.assertEqual(rc, 0)
        self.assertFalse(sh["review"]["blocked"])
        self.assertTrue(sh["review"]["substitute"])
        self.assertIn("代替", sh["review"]["reason"])
        self.assertIn("代替", self.roles("show").stdout)
        # auto へ戻す
        self.assertEqual(self.roles("set", "review", "auto").returncode, 0)
        self.assertEqual(self.show()[1]["review"]["mode"], "auto")

    def test_T34_external_handoff(self):
        self.fake_cli()
        self.assertEqual(self.roles("set", "review", "external:muse", "--pin").returncode, 0)
        run("ledger.py", "init", private=self.priv)
        tid = json.loads(run("ledger.py", "add", "write review", "--json", private=self.priv).stdout)["task"]["id"]
        r = run("ledger.py", "start", tid, "--role", "review", "--json", private=self.priv, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        t = json.loads(r.stdout)["task"]
        self.assertEqual(t["status"], "waiting")
        self.assertEqual(t["owner"], "external:muse")
        self.assertIsNone(t["lease"])
        memo = self.priv / "handoff" / f"{tid}.md"
        self.assertTrue(memo.is_file())
        self.assertIn(tid, memo.read_text())
        self.assertEqual(self.marks(), [])  # 外部への送信（CLI起動）なし
        r = run("ledger.py", "done", tid, "--evidence-text", "result file returned by hand", private=self.priv)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
