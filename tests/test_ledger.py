"""T10-T24: 証拠・冪等・リース・遷移・移行・export/import。"""
import json, os, unittest
from datetime import datetime, timedelta, timezone
from helpers import Base

FUTURE = {"CHRONOS_TEST": "1", "CHRONOS_NOW": "2099-01-01T00:00:00+00:00"}


class LedgerBase(Base):
    def setUp(self):
        super().setUp()
        self.init()
        self.tid = self.add("task one")
        self.tok = self.start(self.tid)

    def code(self, *args, env=None):
        return self.led(*args, env=env).returncode

    def expire(self):
        """時刻注入で期限切れを起こし、別の書き換えコマンドで unknown へ。"""
        r = self.led("add", "expire trigger " + os.urandom(3).hex(), env=FUTURE)
        self.assertEqual(r.returncode, 0, r.stderr)


class EvidenceTests(LedgerBase):
    def done(self, *ev):
        return self.led("done", self.tid, "--token", self.tok, *ev)

    def test_T10_missing_file(self):
        self.assertEqual(self.done("--evidence-file", "/nope/nothing").returncode, 1)
        self.assertEqual(self.task(self.tid)["status"], "running")

    def test_T11_empty(self):
        empty = self.tmp / "empty.txt"; empty.write_text("")
        for ev in (("--evidence-file", str(empty)), ("--evidence-file", str(self.tmp)), ("--evidence-text", "  "),
                   ("--evidence-text", "short")):
            self.assertEqual(self.done(*ev).returncode, 1, ev)
        self.assertEqual(self.led("done", self.tid, "--token", self.tok).returncode, 1)
        self.assertEqual(self.task(self.tid)["status"], "running")

    def test_T12_fake_values(self):
        for v in ["false", "FALSE", "ｆａｌｓｅ", "None", "なし", "0", " false ", "n/a"]:
            for flag in ("--evidence-text", "--evidence"):
                self.assertEqual(self.done(flag, v).returncode, 1, v)
        self.assertEqual(self.task(self.tid)["status"], "running")

    def test_T13_valid(self):
        f = self.evfile(content="real result")
        r = self.done("--evidence-file", str(f), "--evidence-text", "ran the full check, 12 passed")
        self.assertEqual(r.returncode, 0, r.stderr)
        t = self.task(self.tid)
        self.assertEqual(t["status"], "done")
        e0, e1 = t["evidence"]
        import hashlib
        self.assertEqual(e0["sha256"], hashlib.sha256(b"real result").hexdigest())
        self.assertEqual(e0["size"], 11)
        self.assertTrue(e1["path"].startswith(str(self.priv.resolve() / "evidence")))
        self.assertTrue(os.path.isfile(e1["path"]))
        self.assertEqual(e1["size"], os.path.getsize(e1["path"]))

    def test_T13b_v1_compat_alias(self):
        r = self.done("--evidence", "legacy style evidence text")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_T14_verify(self):
        f = self.evfile(content="aaa")
        self.assertEqual(self.done("--evidence-file", str(f)).returncode, 0)
        self.assertEqual(self.led("verify").returncode, 0)
        before = self.ledger_file.read_bytes()
        f.write_text("bbb")
        r = self.led("verify")
        self.assertEqual(r.returncode, 1); self.assertIn("CHANGED", r.stdout)
        f.unlink()
        r = self.led("verify", self.tid)
        self.assertEqual(r.returncode, 1); self.assertIn("MISSING", r.stdout)
        self.assertEqual(self.ledger_file.read_bytes(), before)
        self.assertEqual(self.task(self.tid)["status"], "done")


class AddTests(Base):
    def test_T15_idempotent_add(self):
        self.init()
        a = self.add("Hello   World")
        for t in ("hello world", "ｈｅｌｌｏ　ＷＯＲＬＤ", "  HELLO WORLD "):
            r = self.led("add", t, "--json")
            self.assertEqual(r.returncode, 0)
            self.assertEqual(json.loads(r.stdout)["task"]["id"], a)
        self.assertEqual(len(self.data()["tasks"]), 1)
        tok = self.start(a)
        self.assertEqual(self.led("done", a, "--token", tok, "--evidence-text", "finished with proof").returncode, 0)
        r = self.led("add", "hello world")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(self.data()["tasks"]), 1)
        b = self.add("hello world", "--again")
        self.assertNotEqual(a, b)
        self.assertEqual(len(self.data()["tasks"]), 2)


class LeaseTests(LedgerBase):
    def test_T16_token_required(self):
        for cmd in ("done", "fail", "wait"):
            extra = ["--evidence-text", "long enough evidence"] if cmd == "done" else []
            self.assertEqual(self.code(cmd, self.tid, *extra), 3, cmd)
            self.assertEqual(self.code(cmd, self.tid, "--token", "wrong", *extra), 3, cmd)
        self.assertEqual(self.task(self.tid)["status"], "running")

    def test_T17_stale_writer_rejected(self):
        self.expire()
        t = self.task(self.tid)
        self.assertEqual(t["status"], "unknown")
        self.assertEqual(self.code("reconcile", self.tid, "--outcome", "not_done", "--why", "結果物が無いことを確認した"), 0)
        tok_b = self.start(self.tid)
        self.assertNotEqual(tok_b, self.tok)
        before = self.ledger_file.read_bytes()
        r = self.led("done", self.tid, "--token", self.tok, "--evidence-text", "late stale writer evidence")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(self.ledger_file.read_bytes(), before)
        t = self.task(self.tid)
        self.assertEqual(t["status"], "running")
        self.assertEqual(t["lease"]["token"], tok_b)
        # start(1) + reconcile not_done(+1) + start(+1) = 3（設計書の「2」と矛盾。両方の+1規則を優先）
        self.assertEqual(t["generation"], 3)
        self.assertEqual(self.code("done", self.tid, "--token", tok_b, "--evidence-text", "valid evidence text"), 0)

    def test_T18_expired_becomes_unknown(self):
        self.assertEqual(self.task(self.tid)["status"], "running")
        self.expire()
        t = self.task(self.tid)
        self.assertEqual(t["status"], "unknown")
        self.assertIsNone(t["lease"])
        self.assertEqual(t["history"][-1]["why"], "lease_expired")
        self.assertEqual(self.code("start", self.tid), 1)

    def test_T19_reconcile(self):
        self.expire()
        self.assertEqual(self.code("reconcile", self.tid, "--outcome", "done"), 1)
        self.assertEqual(self.task(self.tid)["status"], "unknown")
        self.assertEqual(self.code("reconcile", self.tid, "--outcome", "unknown", "--why", "まだ不明"), 0)
        t = self.task(self.tid); self.assertEqual(t["status"], "unknown")
        g = t["generation"]
        self.assertEqual(self.code("reconcile", self.tid, "--outcome", "not_done", "--why", "結果物が無いことを確認した"), 0)
        t = self.task(self.tid)
        self.assertEqual((t["status"], t["generation"]), ("ready", g + 1))
        tid2 = self.add("second")
        self.start(tid2, "--lease-min", "1"); self.expire()
        f = self.evfile("r.txt")
        self.assertEqual(self.code("reconcile", tid2, "--outcome", "done", "--evidence-file", str(f)), 0)
        self.assertEqual(self.task(tid2)["status"], "done")

    def test_renew(self):
        self.assertEqual(self.code("renew", self.tid, "--token", "bad"), 3)
        self.assertEqual(self.code("renew", self.tid, "--token", self.tok, "--lease-min", "90"), 0)


class TransitionTests(Base):
    CMDS = ["start", "wait", "done", "fail", "reconcile", "cancel", "retry"]
    OK = {"ready": {"start", "cancel"}, "running": {"wait", "done", "fail"},
          "waiting": {"done", "fail", "cancel", "retry"}, "unknown": {"reconcile", "cancel"},
          "failed": {"cancel", "retry"}, "done": set(), "cancelled": set()}

    def make(self, status):
        self.init()
        tid = self.add(f"t-{status}-{os.urandom(2).hex()}")
        tok = None
        if status == "cancelled":
            self.assertEqual(self.led("cancel", tid).returncode, 0)
        elif status != "ready":
            tok = self.start(tid, "--lease-min", "1" if status == "unknown" else "30")
            if status == "waiting":
                self.assertEqual(self.led("wait", tid, "--token", tok).returncode, 0)
            elif status == "failed":
                self.assertEqual(self.led("fail", tid, "--token", tok).returncode, 0)
            elif status == "done":
                self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-text", "complete evidence").returncode, 0)
            elif status == "unknown":
                self.assertEqual(self.led("add", "x" + os.urandom(3).hex(), env=FUTURE).returncode, 0)
        self.assertEqual(self.task(tid)["status"], status)
        return tid, tok

    def args(self, cmd, tid, tok):
        a = [cmd, tid]
        if cmd in ("wait", "fail") and tok: a += ["--token", tok]
        if cmd == "done": a += (["--token", tok] if tok else []) + ["--evidence-text", "complete evidence"]
        if cmd == "reconcile": a += ["--outcome", "not_done", "--why", "結果物が無いことを確認した"]
        if cmd == "cancel": a += ["--why", "no longer needed"]
        return a

    def test_T20_full_matrix(self):
        for status, allowed in self.OK.items():
            for cmd in self.CMDS:
                with self.subTest(status=status, cmd=cmd):
                    tid, tok = self.make(status)
                    before = self.task(tid)["status"]
                    r = self.led(*self.args(cmd, tid, tok))
                    if cmd in allowed:
                        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                    else:
                        self.assertIn(r.returncode, (1, 3), (status, cmd, r.stderr))
                        self.assertEqual(self.task(tid)["status"], before)
                    self.tmp_reset()

    def tmp_reset(self):
        import shutil
        shutil.rmtree(self.priv, ignore_errors=True)

    def test_T21_done_terminal(self):
        tid, tok = self.make("done")
        for cmd in self.CMDS:
            r = self.led(*self.args(cmd, tid, tok))
            self.assertIn(r.returncode, (1, 3), cmd)
        self.assertEqual(self.led("add", "x", "--again").returncode, 0)
        self.assertEqual(self.task(tid)["status"], "done")

    def test_T22_retry_limit(self):
        self.init()
        tid = self.add("flaky")
        for n in range(3):
            tok = self.start(tid)
            self.assertEqual(self.led("fail", tid, "--token", tok, "--why", f"boom{n}").returncode, 0)
            if n < 2:
                self.assertEqual(self.led("retry", tid).returncode, 0)
        self.assertEqual(self.task(tid)["attempts"], 3)
        self.assertEqual(self.led("retry", tid).returncode, 1)
        self.assertEqual(self.task(tid)["status"], "failed")
        self.assertEqual(self.led("retry", tid, "--new-approach", "別の入力形式で試す").returncode, 0)
        self.assertEqual(self.task(tid)["status"], "ready")

    def test_waiting_done_needs_evidence_no_token(self):
        self.init(); tid = self.add("w"); tok = self.start(tid)
        self.led("wait", tid, "--token", tok)
        self.assertEqual(self.led("done", tid).returncode, 3)  # 識別子も明示確認も無しは拒否
        self.assertEqual(self.led("done", tid, "--manual-confirm", "--why", "本人が結果を手動受領確認").returncode, 1)  # 証拠なし
        self.assertEqual(self.led("done", tid, "--manual-confirm", "--why", "本人が結果を手動受領確認",
                                  "--evidence-text", "handed back result file").returncode, 0)


class MigrationTests(Base):
    def test_T23_v1_migration(self):
        self.priv.mkdir()
        v1 = {"tasks": [
            {"id": "aaaa1111", "title": "ready one", "owner": "chatgpt", "status": "ready", "created": "2026-01-01T00:00:00+00:00", "evidence": None},
            {"id": "bbbb2222", "title": "run one", "owner": "chatgpt", "status": "running", "created": "x", "started": "y", "evidence": None},
            {"id": "cccc3333", "title": "done one", "owner": "chatgpt", "status": "done", "created": "x", "evidence": "old text proof"}]}
        raw = json.dumps(v1)
        self.ledger_file.write_text(raw)
        self.assertEqual(self.led("list").returncode, 2)  # 移行前は拒否
        self.assertEqual(self.led("migrate").returncode, 0)
        backups = [f for f in os.listdir(self.priv) if f.startswith("ledger.v1-")]
        self.assertEqual(len(backups), 1)
        self.assertEqual((self.priv / backups[0]).read_text(), raw)
        d = self.data()
        st = {t["id"]: t for t in d["tasks"]}
        self.assertEqual(st["aaaa1111"]["status"], "ready")
        self.assertEqual(st["bbbb2222"]["status"], "unknown")
        self.assertEqual(st["cccc3333"]["status"], "done")
        self.assertEqual(st["cccc3333"]["evidence"], [{"kind": "legacy", "text": "old text proof", "verified": False}])
        self.assertIn("LEGACY", self.led("verify").stdout)
        before = self.ledger_file.read_bytes()
        self.assertEqual(self.led("migrate").returncode, 0)
        self.assertEqual(self.ledger_file.read_bytes(), before)
        self.assertEqual(len([f for f in os.listdir(self.priv) if f.startswith("ledger.v1-")]), 1)


class ExportImportTests(Base):
    def test_T24_export_import(self):
        self.init()
        a = self.add("alpha"); b = self.add("beta"); self.start(b)
        out = self.tmp / "exp.json"
        self.assertEqual(self.led("export", "--out", str(out)).returncode, 0)
        orig = self.data()
        # 空台帳へ
        self.priv2 = self.tmp / "private2"
        from helpers import run
        run("ledger.py", "init", private=self.priv2)
        r = run("ledger.py", "import", str(out), private=self.priv2)
        self.assertEqual(r.returncode, 0, r.stderr)
        new = json.loads((self.priv2 / "ledger.json").read_text())
        self.assertEqual(new["ledger_id"], orig["ledger_id"])
        by = {t["id"]: t for t in new["tasks"]}
        self.assertEqual(by[a]["status"], "ready")
        self.assertEqual(by[b]["status"], "unknown")
        self.assertEqual(by[b]["generation"], 2)
        self.assertEqual([t["title"] for t in new["tasks"]], [t["title"] for t in orig["tasks"]])
        # 改ざん
        doc = json.loads(out.read_text()); doc["ledger"]["tasks"][0]["title"] = "tampered"
        bad = self.tmp / "bad.json"; bad.write_text(json.dumps(doc))
        priv3 = self.tmp / "private3"; run("ledger.py", "init", private=priv3)
        r = run("ledger.py", "import", str(bad), private=priv3)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads((priv3 / "ledger.json").read_text())["tasks"], [])
        # 別 ledger_id の非空台帳へは --replace 必須
        run("ledger.py", "add", "other work", private=priv3)
        before = (priv3 / "ledger.json").read_bytes()
        r = run("ledger.py", "import", str(out), private=priv3)
        self.assertEqual(r.returncode, 1)
        self.assertEqual((priv3 / "ledger.json").read_bytes(), before)
        # 安全側更新（Astra再々P0-02）: 別台帳IDの非空台帳は --replace でも置換しない（現行の作業履歴が消えるため）。
        # 本人が現行の ledger.json / .bak を手で退避した後に取り込む
        r = run("ledger.py", "import", str(out), "--replace", private=priv3)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual((priv3 / "ledger.json").read_bytes(), before)
        moved = self.tmp / "moved-away"; moved.mkdir()
        for nm in ("ledger.json", "ledger.json.bak"):
            if (priv3 / nm).exists():
                (priv3 / nm).rename(moved / nm)
        r = run("ledger.py", "import", str(out), private=priv3)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads((priv3 / "ledger.json").read_text())["ledger_id"], orig["ledger_id"])


if __name__ == "__main__":
    unittest.main()
