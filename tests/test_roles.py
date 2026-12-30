"""T30-T34: 担当選択と外部CLIの段階制。"""
import json, os, stat, unittest
from helpers import Base, run

SIM = "# CHRONOS-SIMULATED-CLI"  # 旧シェルスクリプト模擬の印（第4回修正以降は模擬モードでも拒否される）
SIM_FORMAT = "chronos-sim-cli-1"  # データ駆動模擬CLI仕様の形式


class RolesBase(Base):
    def setUp(self):
        super().setUp()
        # 模擬CLI仕様は private/sim-bin/ に置く（模擬実行器はデータ駆動JSON仕様のみ受け付け、任意シェルは起動しない。Astra P0-01追加）
        self.bin = self.priv / "sim-bin"; self.bin.mkdir(parents=True)
        self.mark = self.tmp / "mark.log"
        self.base_path = os.environ.get("PATH", "")

    def sim_spec(self, name="codex", mark=True, **fields):
        spec = {"format": SIM_FORMAT}
        if mark:
            spec["mark_file"] = str(self.mark)
        spec.update(fields)
        p = self.bin / name
        p.write_text(json.dumps(spec), encoding="utf-8")
        return p

    def fake_cli(self, name="codex", out="fake 1.0"):
        return self.sim_spec(name, version=out, stdout=out + "\n")

    @property
    def env(self):
        # 模擬CLIでの試験のため、本人（テスト）が模擬実行を明示する。実外部CLIの exec は既定で保留（Astra P0-01追加）
        return {"PATH": f"{self.bin}{os.pathsep}{self.base_path}", "FAKE_MARK": str(self.mark), "CHRONOS_EXEC_SIMULATION": "1"}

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

    def led_env(self, *a):
        return run("ledger.py", *a, private=self.priv, env=self.env)

    def running_task(self, role="review", title=None):
        """台帳に作業を追加して --role 付きで start。(id, token)。担当は現在の解決結果（owner）。"""
        self.led_env("init")
        tid = json.loads(self.led_env("add", title or f"exec task {os.urandom(2).hex()}", "--json").stdout)["task"]["id"]
        r = self.led_env("start", tid, "--role", role, "--json")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return tid, json.loads(r.stdout)["task"]["lease"]["token"]

    def exec_cli(self, name, role, tid, tok, pf, *extra):
        return self.roles("exec", name, "--role", role, "--task", tid, "--token", tok, "--prompt-file", str(pf), *extra)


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
        # 段2では exec 不可（exec は台帳の running 作業に連動する: --task/--token が必須）
        pf = self.tmp / "p.txt"; pf.write_text("do it")
        tid, tok = self.running_task("review")
        self.assertEqual(self.exec_cli("codex", "review", tid, tok, pf).returncode, 1)
        self.assertEqual(self.marks(), ["--version"])
        # 段3（許可は固定した実行ファイルへの署名付き記録になる）
        self.allow3("review")
        tid, tok = self.running_task("review")
        self.assertEqual(self.exec_cli("codex", "implement", tid, tok, pf).returncode, 1)
        r = self.exec_cli("codex", "review", tid, tok, pf)
        self.assertEqual(r.returncode, 0, r.stderr)
        # login/auth 系の引数は段3でも呼ばない
        s = json.loads((self.priv / "settings.json").read_text())
        s["cli"]["codex"]["args"] = ["login"]
        (self.priv / "settings.json").write_text(json.dumps(s))
        tid2, tok2 = self.running_task("review")
        n = len(self.marks())
        self.assertEqual(self.exec_cli("codex", "review", tid2, tok2, pf).returncode, 1)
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
        # --version は成功（版確認に失敗するCLIは許可されない）。実行本体は未ログインで失敗する
        self.sim_spec("codex", version="fake 1.0", stderr="Error: not logged in\n", rc=1)
        self.allow3("review")
        pf = self.tmp / "p.txt"; pf.write_text("x")
        tid, tok = self.running_task("review")
        r = self.exec_cli("codex", "review", tid, tok, pf)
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
        memo_rel = t["handoff"]["path"]
        self.assertNotIn(tid, memo_rel)  # 作業IDをファイル名に直接使わない
        memo = self.priv / memo_rel
        self.assertTrue(memo.is_file())
        self.assertIn(tid, memo.read_text())
        self.assertEqual(self.marks(), [])  # 外部への送信（CLI起動）なし
        hid, gen = t["handoff"]["id"], str(t["handoff"]["generation"])
        r = run("ledger.py", "done", tid, "--handoff-id", hid, "--generation", gen,
                "--evidence-text", "result file returned by hand", private=self.priv)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
