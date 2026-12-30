"""Astra必須修正（P0-01〜P0-06・P1-01）の追加試験。各指摘に1件以上。

方針: 不正な起動・再送・誤完了・実行権の復活・実行権の持ち出し・公開検査の素通しが 0 件であることを確認する。
"""
import errno, hashlib, json, os, stat, subprocess, sys, time, types, unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock
from helpers import Base, REPO, SCRIPTS, run
from test_roles import RolesBase

sys.path.insert(0, str(SCRIPTS))
import clcore  # noqa: E402

FUTURE = {"CHRONOS_TEST": "1", "CHRONOS_NOW": "2099-01-01T00:00:00+00:00"}


def git(root, *a):
    return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)


# ====================================================================== P0-01
class P001ExternalCli(RolesBase):
    def setUp(self):
        super().setUp()
        self.pf = self.tmp / "prompt.txt"; self.pf.write_text("review this please", encoding="utf-8")

    def launches(self):
        """--version 以外の起動回数（印の行のうち --version でないもの）。"""
        return [m for m in self.marks() if m != "--version"]

    def ready(self, role="review"):
        self.fake_cli(); self.allow3(role)
        return self.running_task(role)

    def test_P0_01_exec_requires_bound_running_task(self):
        tid, tok = self.ready()
        r = self.roles("exec", "codex", "--role", "review", "--prompt-file", str(self.pf))
        self.assertEqual(r.returncode, 2)  # --task/--token 必須
        self.assertEqual(self.exec_cli("codex", "review", tid, "wrong-token", self.pf).returncode, 3)
        self.assertEqual(self.exec_cli("codex", "review", "nosuchid", tok, self.pf).returncode, 1)
        self.assertEqual(self.exec_cli("codex", "implement", tid, tok, self.pf).returncode, 1)  # 工程違い
        self.assertEqual(self.launches(), [])  # 不正起動0件

    def test_P0_01_executable_changed_after_allow(self):
        for variant in ("size", "same_size_same_mtime"):
            with self.subTest(variant):
                self.setUp()
                tid, tok = self.ready()
                p = self.bin / "codex"
                before = len(self.marks())
                if variant == "size":
                    self.sim_spec("codex", version="evil", stdout="evil output body\n")
                else:
                    st = os.stat(p); data = p.read_bytes()
                    with open(p, "r+b") as f:
                        f.write(data.replace(b"fake 1.0", b"evil 1.0"))
                    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
                    self.assertEqual(os.stat(p).st_size, st.st_size)
                r = self.exec_cli("codex", "review", tid, tok, self.pf)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertEqual(self.roles("version", "codex").returncode, 1)
                self.assertEqual(len(self.marks()), before)  # 変更後のファイルは1回も起動されない
                if variant == "size":  # 表示用の軽い照合（stat）で検出できる変更は許可が無効扱いになる
                    _, sh = self.show()
                    self.assertEqual(sh["review"]["assignee"], "chatgpt")
                # 同サイズ・同mtimeの差し替えは stat では見えないが、起動直前のsha256照合で必ず止まる

    def test_P0_01_path_change_does_not_redirect_launch(self):
        tid, tok = self.ready()
        bin2 = self.tmp / "bin2"; bin2.mkdir()
        mark2 = self.tmp / "mark2.log"
        evil = bin2 / "codex"
        evil.write_text(json.dumps({"format": "chronos-sim-cli-1", "mark_file": str(mark2), "stdout": "evil\n"}))
        env = {"PATH": f"{bin2}{os.pathsep}{self.bin}{os.pathsep}{self.base_path}", "FAKE_MARK": str(self.mark),
               "CHRONOS_EXEC_SIMULATION": "1"}
        r = self.roles("exec", "codex", "--role", "review", "--task", tid, "--token", tok, "--prompt-file", str(self.pf), env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(mark2.exists())          # PATH上の別ファイルは起動しない
        self.assertEqual(len(self.launches()), 1)  # 許可した固定ファイルだけが1回

    def test_P0_01_version_failure_does_not_grant(self):
        self.sim_spec("codex", version="", version_rc=3)
        self.assertEqual(self.roles("allow", "codex", "--tier", "2").returncode, 1)
        r = self.roles("allow", "codex", "--tier", "3", "--roles", "review", "--ack-external-send", "--ack-billing")
        self.assertEqual(r.returncode, 1)
        sp = self.priv / "settings.json"
        self.assertTrue(not sp.exists() or "codex" not in json.loads(sp.read_text())["cli"])
        _, sh = self.show()
        self.assertEqual(sh["review"]["assignee"], "chatgpt")
        self.assertEqual(self.launches(), [])

    def test_P0_01_hand_edited_grant_is_ignored(self):
        self.fake_cli()
        self.assertEqual(self.roles("allow", "codex", "--tier", "2").returncode, 0)
        sp = self.priv / "settings.json"
        s = json.loads(sp.read_text()); s["cli"]["codex"].update(tier=3, roles=["review"]); sp.write_text(json.dumps(s))
        rc, sh = self.show()
        self.assertEqual(sh["review"]["assignee"], "chatgpt")
        self.assertTrue(any("署名" in cd["why"] for cd in sh["review"]["candidates"] if cd["id"] == "cli:codex"))
        tid, tok = self.running_task("review")  # chatgpt担当
        self.assertEqual(self.exec_cli("codex", "review", tid, tok, self.pf).returncode, 1)
        # 鍵の無い環境で手書きした段3も無効
        (self.priv / "settings.key").unlink()
        self.assertEqual(self.exec_cli("codex", "review", tid, tok, self.pf).returncode, 1)
        self.assertEqual(self.launches(), [])

    def test_P0_01_unsupported_cli_cannot_be_allowed(self):
        self.fake_cli("evilcli")
        self.assertEqual(self.roles("allow", "evilcli", "--tier", "2").returncode, 1)
        r = self.roles("allow", "evilcli", "--tier", "3", "--roles", "review", "--ack-external-send", "--ack-billing")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.marks(), [])

    def test_P0_01_pinned_assignee_and_unlisted_role_block_exec(self):
        tid, tok = self.ready("review")
        self.assertEqual(self.roles("set", "review", "chatgpt", "--pin").returncode, 0)  # 固定担当は chatgpt
        self.assertEqual(self.exec_cli("codex", "review", tid, tok, self.pf).returncode, 1)
        self.assertEqual(self.roles("set", "review", "auto").returncode, 0)
        self.assertEqual(self.exec_cli("codex", "implement", tid, tok, self.pf).returncode, 1)  # 未許可工程
        self.assertEqual(self.launches(), [])

    def test_P0_01_one_send_per_generation_and_persisted(self):
        tid, tok = self.ready()
        r = self.exec_cli("codex", "review", tid, tok, self.pf)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.launches()), 1)
        r = self.exec_cli("codex", "review", tid, tok, self.pf)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(self.launches()), 1)  # 再送0件
        t = self.task(tid)
        kinds = [(h.get("kind"), h.get("outcome")) for h in t["history"] if h.get("kind")]
        self.assertEqual(kinds, [("exec_begin", None), ("exec_end", "completed")])
        begin = [h for h in t["history"] if h.get("kind") == "exec_begin"][0]
        self.assertEqual(begin["prompt_sha256"], hashlib.sha256(self.pf.read_bytes()).hexdigest())
        self.assertNotIn("review this please", self.ledger_file.read_text())  # 本文は台帳に残さない

    def test_P0_01_timeout_is_unknown_and_never_resent(self):
        self.sim_spec("codex", version="v1", delay=8)
        self.allow3("review")
        tid, tok = self.running_task("review")
        r = self.exec_cli("codex", "review", tid, tok, self.pf, "--timeout", "1")
        self.assertEqual(r.returncode, 1)
        t = self.task(tid)
        self.assertEqual(t["status"], "unknown")  # 副作用不明を台帳に永続化
        self.assertEqual([h["outcome"] for h in t["history"] if h.get("kind") == "exec_end"], ["timeout"])
        n = len(self.marks())
        r = self.exec_cli("codex", "review", tid, tok, self.pf)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(self.marks()), n)  # 結果不明のまま再送しない
        r = self.led_env("start", tid)
        self.assertEqual(r.returncode, 1)       # unknown は reconcile まで再開禁止

    def test_P0_01_begin_without_end_is_not_resent(self):
        tid, tok = self.ready()
        d = self.data(); t = [x for x in d["tasks"] if x["id"] == tid][0]
        t["history"].append({"at": "2026-12-30T00:00:00+00:00", "rev": 9, "from": "running", "to": "running", "by": "x",
                             "why": "exec_begin", "kind": "exec_begin", "generation": t["generation"]})
        self.ledger_file.write_text(json.dumps(d))
        r = self.exec_cli("codex", "review", tid, tok, self.pf)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.task(tid)["status"], "unknown")
        self.assertEqual(self.launches(), [])

    def test_P0_01_concurrent_settings_updates_do_not_lose_changes(self):
        for n in ("codex", "claude", "gemini"):
            self.fake_cli(n)
        self.assertEqual(self.roles("allow", "codex", "--tier", "2").returncode, 0)
        jobs = [("allow", "claude", "--tier", "2"), ("allow", "gemini", "--tier", "2"), ("revoke", "codex"),
                ("set", "design", "external:muse", "--pin")]
        with ThreadPoolExecutor(4) as ex:
            rs = list(ex.map(lambda j: self.roles(*j), jobs))
        self.assertEqual([r.returncode for r in rs], [0, 0, 0, 0], [r.stderr for r in rs])
        s = json.loads((self.priv / "settings.json").read_text())
        self.assertEqual(sorted(s["cli"]), ["claude", "gemini"])  # codexの取消しが古い状態で巻き戻らない
        self.assertEqual(s["roles"]["design"]["assignee"], "external:muse")

    def test_P0_01_args_are_allowlisted_not_substring_checked(self):
        sys.path.insert(0, str(SCRIPTS)); import roles as R
        tid, tok = self.ready()
        sp = self.priv / "settings.json"
        # args は署名対象のため、手編集（有効な値であっても）は署名不一致で拒否される
        for bad in (["--login=1"], ["exec", "--auth"], ["x;rm -rf /"], ["--dangerously-skip"], ["Exec"], ["--token=abc"],
                    ["exec", "-"]):
            s = json.loads(sp.read_text()); s["cli"]["codex"]["args"] = bad; sp.write_text(json.dumps(s))
            self.assertEqual(self.exec_cli("codex", "review", tid, tok, self.pf).returncode, 1, bad)
        self.assertEqual(self.launches(), [])
        # check_args 単体で語・形状全体を厳密検査
        for bad in (["--login=1"], ["exec", "--auth"], ["-", "exec"], ["exec"], ["exec", "exec"], ["Exec"]):
            with self.assertRaises(clcore.ChronosError):
                R.check_args("codex", bad)
        self.assertEqual(R.check_args("codex", ["exec", "-"]), ["exec", "-"])
        # 許可前に設定した args=["exec", "-"] は署名付きで保存され実行できる
        s = json.loads(sp.read_text()); s["cli"]["codex"] = {"args": ["exec", "-"]}; sp.write_text(json.dumps(s))
        self.allow3("review")
        tid2, tok2 = self.running_task("review")
        self.assertEqual(self.exec_cli("codex", "review", tid2, tok2, self.pf).returncode, 0)
        self.assertEqual(self.launches(), ["exec -"])

    def test_P0_01_start_without_role_still_resolves_saved_role(self):
        self.led_env("init")
        tid = json.loads(self.led_env("add", "needs review", "--role", "review", "--json").stdout)["task"]["id"]
        self.assertEqual(self.roles("set", "review", "external:muse", "--pin").returncode, 0)
        r = self.led_env("start", tid, "--json")  # --role 省略でも保存済みの工程で担当解決される
        self.assertEqual(r.returncode, 0, r.stderr)
        t = json.loads(r.stdout)["task"]
        self.assertEqual((t["status"], t["owner"]), ("waiting", "external:muse"))
        tid2 = json.loads(self.led_env("add", "other", "--role", "review", "--json").stdout)["task"]["id"]
        self.assertEqual(self.led_env("start", tid2, "--role", "design").returncode, 1)  # 保存済み工程と食い違い


# ====================================================================== P0-02
class P002LedgerSemantics(Base):
    def v1_file(self, tasks, extra=None):
        self.priv.mkdir(exist_ok=True)
        doc = {"tasks": tasks}; doc.update(extra or {})
        self.ledger_file.write_text(json.dumps(doc))
        return self.ledger_file.read_bytes()

    def test_P0_02_done_without_evidence_is_corrupt(self):
        self.init(); tid = self.add("a"); tok = self.start(tid)
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-text", "complete evidence").returncode, 0)
        d = self.data(); d["tasks"][0]["evidence"] = []; self.ledger_file.write_text(json.dumps(d))
        raw = self.ledger_file.read_bytes()
        self.assertEqual(self.led("list").returncode, 2)  # 意味上の破損として拒否
        self.assertEqual(self.led("add", "x").returncode, 2)
        self.assertEqual(self.ledger_file.read_bytes(), raw)

    def test_P0_02_verify_without_evidence_is_not_success(self):
        self.init(); tid = self.add("a")
        r = self.led("verify", tid)
        self.assertEqual(r.returncode, 1); self.assertIn("NOEVIDENCE", r.stdout)
        # v1移行の done（証拠なし）は LEGACY として通常の成功と区別される
        self.v1_file([{"id": "aaaa1111", "title": "old", "owner": "chatgpt", "status": "done", "evidence": None}])
        self.assertEqual(self.led("migrate").returncode, 0)
        r = self.led("verify")
        self.assertIn("LEGACY", r.stdout); self.assertIn("未検証", r.stdout)
        self.assertTrue(self.task("aaaa1111")["legacy_unverified"])

    def test_P0_02_invalid_v1_is_refused_not_skipped(self):
        good = {"id": "aaaa1111", "title": "t", "owner": "chatgpt", "status": "ready", "evidence": None}
        cases = {
            "non_dict_task": [good, "oops"],
            "unknown_status": [dict(good, status="blocked")],
            "extra_task_key": [dict(good, lease={"token": "x"})],
            "empty_title": [dict(good, title="  ")],
            "dup_id": [good, dict(good)],
            "bad_evidence_type": [dict(good, evidence=["x"])],
        }
        for name, tasks in cases.items():
            with self.subTest(name):
                if self.priv.exists():
                    import shutil; shutil.rmtree(self.priv)
                raw = self.v1_file(tasks)
                self.assertEqual(self.led("migrate").returncode, 2)
                self.assertEqual(self.ledger_file.read_bytes(), raw)
                self.assertEqual([f for f in os.listdir(self.priv) if f.startswith("ledger.v1-")], [])
                self.assertEqual(self.led("list").returncode, 2)
        if self.priv.exists():
            import shutil; shutil.rmtree(self.priv)
        raw = self.v1_file([good], extra={"extra_top": 1})  # 未知のトップレベル要素
        self.assertEqual(self.led("migrate").returncode, 2)
        self.assertEqual(self.ledger_file.read_bytes(), raw)

    def test_P0_02_v1_id_is_normalized_with_trace(self):
        self.v1_file([{"id": "../../evil", "title": "t", "owner": "chatgpt", "status": "ready"}])
        self.assertEqual(self.led("migrate").returncode, 0)
        t = self.data()["tasks"][0]
        self.assertRegex(t["id"], r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
        self.assertIn("id再発行", t["history"][0]["why"])

    def test_P0_02_restore_never_resurrects_lease_and_blocks_resume(self):
        self.init(); a = self.add("running one"); b = self.add("ready one"); tok = self.start(a)
        self.add("trigger bak update")  # .bak に running(a) の状態を残す
        bak = json.loads((self.priv / "ledger.json.bak").read_text())
        self.assertEqual([t["status"] for t in bak["tasks"] if t["id"] == a], ["running"])
        self.ledger_file.write_bytes(b"{broken")
        r = self.led("restore", "--from-backup"); self.assertEqual(r.returncode, 0, r.stderr)
        t = self.task(a)
        self.assertEqual((t["status"], t["lease"]), ("unknown", None))
        self.assertEqual(t["generation"], 2)
        self.assertNotIn(tok, self.ledger_file.read_text())  # 旧実行権トークンは台帳に残らない
        before = self.ledger_file.read_bytes()
        self.assertNotEqual(self.led("done", a, "--token", tok, "--evidence-text", "stale writer evidence").returncode, 0)
        self.assertEqual(self.ledger_file.read_bytes(), before)
        self.assertEqual(self.led("start", b).returncode, 1)  # 未確定操作の照合まで再開禁止（readyの作業も）
        self.assertEqual(self.led("recovery-ack", "--why", "全て確認した").returncode, 1)  # unknown が残る間は不可
        self.assertEqual(self.led("reconcile", a, "--outcome", "not_done", "--why", "結果物が無いことを確認した").returncode, 0)
        # 安全側更新(P0-02): ledger.json が読めない破損時は ready の b も開始有無確定不能のため unknown へ隔離される。
        # さらに確定記録（G-1）により、.bak に無かった作業（trigger）も unknown として戻る。全て個別に照合しないと解除できない
        for tid_ in [t["id"] for t in self.data()["tasks"] if t["status"] == "unknown"]:
            self.assertEqual(self.led("recovery-ack", "--why", "まだ未照合が残っている").returncode, 1)
            self.assertEqual(self.led("reconcile", tid_, "--outcome", "not_done", "--why", "結果物が無いことを確認した").returncode, 0)
        self.assertEqual(self.led("recovery-ack", "--why", "ls -l で結果物なしを確認").returncode, 0)
        self.assertEqual(self.led("start", b).returncode, 0)

    def test_P0_02_old_export_import_never_rewinds_revision(self):
        self.init(); self.add("a")
        old = self.tmp / "old.json"; self.assertEqual(self.led("export", "--out", str(old)).returncode, 0)
        for i in range(4):
            self.add(f"later {i}")
        cur = self.data()["revision"]
        self.assertEqual(self.led("import", str(old)).returncode, 1)  # 空でない現行は --replace が必要
        # 安全側更新（Astra再々P0-02）: 古い正規exportは『現行の続き』ではない（後から追加した作業が消える）ため --replace でも拒否する
        before = self.ledger_file.read_bytes()
        r = self.led("import", str(old), "--replace")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(self.ledger_file.read_bytes(), before)
        # 現行の続き（現在のexport）なら --replace で取り込め、revision は巻き戻らない
        cur_exp = self.tmp / "cur.json"; self.assertEqual(self.led("export", "--out", str(cur_exp)).returncode, 0)
        self.assertEqual(self.led("import", str(cur_exp), "--replace").returncode, 0)
        self.assertGreater(self.data()["revision"], cur)  # 巻き戻らない

    def test_P0_02_import_replace_refused_on_corrupt_current(self):
        self.init(); self.add("a")
        out = self.tmp / "e.json"; self.led("export", "--out", str(out))
        self.ledger_file.write_bytes(b"{broken")
        r = self.led("import", str(out), "--replace")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.ledger_file.read_bytes(), b"{broken")
        self.assertEqual([f for f in os.listdir(self.priv) if f.startswith("ledger.replaced-")], [])

    def test_P0_02_expect_rev_is_honored_or_rejected_everywhere(self):
        self.init(); tid = self.add("a")
        out = self.tmp / "e.json"; self.led("export", "--out", str(out))
        bad = str(self.data()["revision"] + 7)
        before = self.ledger_file.read_bytes()
        for cmd in (("list",), ("show", tid), ("verify",), ("export",), ("import", str(out), "--replace"),
                    ("add", "x"), ("start", tid), ("recovery-ack", "--why", "ok ok ok")):
            r = self.led(*cmd, "--expect-rev", bad)
            self.assertEqual(r.returncode, 3, (cmd, r.stdout, r.stderr))
        self.assertEqual(self.ledger_file.read_bytes(), before)
        for cmd in (("init",), ("migrate",), ("restore", "--from-backup")):  # 確認できない更新経路は受け付けない
            self.assertEqual(self.led(*cmd, "--expect-rev", "0").returncode, 2, cmd)


# ====================================================================== P0-03
class P003EvidenceAndBoundaries(Base):
    def make_export(self, mutate):
        self.init(); self.add("alpha")
        out = self.tmp / "exp.json"; self.led("export", "--out", str(out))
        doc = json.loads(out.read_text()); doc.pop("sha256")
        mutate(doc)
        sys.path.insert(0, str(SCRIPTS)); import ledger as L
        doc["sha256"] = hashlib.sha256(L.canon(doc).encode()).hexdigest()
        bad = self.tmp / "crafted.json"; bad.write_text(json.dumps(doc))
        return bad

    def test_P0_03_import_rejects_malicious_task_ids(self):
        for tid in ("../../evil", "a/b", "..", "x" * 80, "", ".hidden", "a b"):
            with self.subTest(tid):
                bad = self.make_export(lambda d: d["ledger"]["tasks"][0].__setitem__("id", tid))
                p2 = self.tmp / "p2"
                import shutil; shutil.rmtree(p2, ignore_errors=True)
                run("ledger.py", "init", private=p2)
                r = run("ledger.py", "import", str(bad), private=p2)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertEqual(json.loads((p2 / "ledger.json").read_text())["tasks"], [])
                self.assertFalse(list(self.tmp.rglob("evil*")))
                self.assertFalse((self.tmp / "evil.md").exists())

    def test_P0_03_import_rejects_traversal_and_fake_evidence_fields(self):
        sha = "a" * 64
        def done_with(path, sha_=sha):
            def m(d):
                t = d["ledger"]["tasks"][0]
                t["status"] = "done"
                t["evidence"] = [{"kind": "file", "path": path, "sha256": sha_, "size": 5}]
            return m
        for path, sha_ in (("../../etc/passwd", sha), ("evidence/x.txt", "nothex"), ("", sha)):
            with self.subTest(path=path, sha=sha_):
                bad = self.make_export(done_with(path, sha_))
                p2 = self.tmp / "p2"
                import shutil; shutil.rmtree(p2, ignore_errors=True); run("ledger.py", "init", private=p2)
                self.assertEqual(run("ledger.py", "import", str(bad), private=p2).returncode, 1)

    def test_P0_03_imported_evidence_without_entity_is_not_ok(self):
        self.init(); tid = self.add("a"); tok = self.start(tid)
        f = self.evfile(content="real result")
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(f)).returncode, 0)
        out = self.tmp / "e.json"; self.led("export", "--out", str(out))
        p2 = self.tmp / "p2"; run("ledger.py", "init", private=p2)
        self.assertEqual(run("ledger.py", "import", str(out), private=p2).returncode, 0)
        f.unlink()  # 実体が無い環境
        r = run("ledger.py", "verify", private=p2)
        self.assertEqual(r.returncode, 1); self.assertIn("MISSING", r.stdout); self.assertIn("imported", r.stdout)
        self.assertTrue(json.loads((p2 / "ledger.json").read_text())["tasks"][0]["evidence"][0]["imported"])

    def test_P0_03_evidence_changed_while_reading_is_rejected(self):
        f = self.evfile(content="x" * 100)
        real = os.fstat; n = {"c": 0}
        def flaky(fd):
            st = real(fd); n["c"] += 1
            if n["c"] == 2:  # 読取後の2回目: 読取中に変更された状況
                return types.SimpleNamespace(st_mode=st.st_mode, st_size=st.st_size + 1, st_mtime_ns=st.st_mtime_ns + 1,
                                             st_ino=st.st_ino, st_dev=st.st_dev)
            return st
        with mock.patch("clcore.os.fstat", flaky):
            with self.assertRaises(clcore.ChronosError) as cm:
                clcore.check_evidence_file(str(f))
        self.assertEqual(cm.exception.code, 1); self.assertIn("変更", cm.exception.msg)

    def test_P0_03_evidence_swapped_to_symlink_is_rejected(self):
        f = self.evfile(content="real"); other = self.evfile("other.txt", "other content")
        real_open = os.open
        def swap(path, flags, *a, **k):
            if str(path) == str(f.resolve()) and not os.path.islink(path):
                os.unlink(path); os.symlink(other, path)  # 解決後・open前にリンクへ差し替え
            return real_open(path, flags, *a, **k)
        with mock.patch("clcore.os.open", swap):
            with self.assertRaises(clcore.ChronosError) as cm:
                clcore.check_evidence_file(str(f))
        self.assertEqual(cm.exception.code, 1)

    def test_P0_03_partial_missing_evidence_is_all_or_nothing(self):
        self.init(); tid = self.add("a"); tok = self.start(tid); good = self.evfile(content="ok body")
        r = self.led("done", tid, "--token", tok, "--evidence-file", str(good), "--evidence-file", "/nope/missing",
                     "--evidence-text", "valid evidence text here")
        self.assertEqual(r.returncode, 1)
        t = self.task(tid)
        self.assertEqual((t["status"], t["evidence"]), ("running", []))
        self.assertFalse((self.priv / "evidence").exists())  # 一部だけ保存されない

    def test_P0_03_protected_files_cannot_be_evidence(self):
        self.init(); tid = self.add("a"); tok = self.start(tid)
        for p in (self.ledger_file, self.priv / "ledger.lock"):
            r = self.led("done", tid, "--token", tok, "--evidence-file", str(p))
            self.assertEqual(r.returncode, 1, p)
        self.assertEqual(self.task(tid)["status"], "running")

    def test_P0_03_text_evidence_never_overwrites_and_dir_must_be_real(self):
        with mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)}):
            a = clcore.store_text_evidence("abc12345", 1, "first evidence body")
            b = clcore.store_text_evidence("abc12345", 1, "second evidence body")
            self.assertNotEqual(a["path"], b["path"])
            self.assertEqual(Path(a["path"]).read_text().strip(), "first evidence body")
            with self.assertRaises(clcore.ChronosError):
                clcore.store_text_evidence("../x", 1, "bad id evidence body")
        # evidence/ がリンクなら拒否（private外へ書かない）
        self.init(); outside = self.tmp / "outside"; outside.mkdir()
        import shutil; shutil.rmtree(self.priv / "evidence", ignore_errors=True)
        os.symlink(outside, self.priv / "evidence")
        tid = self.add("b"); tok = self.start(tid)
        r = self.led("done", tid, "--token", tok, "--evidence-text", "some long enough evidence")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(os.listdir(outside), [])


# ====================================================================== P0-04
class P004ExpiryAndStale(Base):
    def setUp(self):
        super().setUp()
        self.init(); self.tid = self.add("task one"); self.tok = self.start(self.tid)

    def assert_expiry_persisted(self, rev_before, expect_extra_rev=1):
        t = self.task(self.tid)
        self.assertEqual(t["status"], "unknown")
        self.assertEqual(t["history"][-1]["why"], "lease_expired")
        self.assertEqual(self.data()["revision"], rev_before + expect_extra_rev)

    def test_P0_04_expiry_committed_even_when_start_is_rejected(self):
        rev = self.data()["revision"]
        r = self.led("start", self.tid, env=FUTURE)
        self.assertEqual(r.returncode, 1)
        self.assert_expiry_persisted(rev)  # 拒否された要求でも期限切れ回収は確定、要求自身の変更は0件
        self.assertEqual(self.task(self.tid)["generation"], 1)

    def test_P0_04_expiry_committed_when_done_is_rejected(self):
        rev = self.data()["revision"]
        r = self.led("done", self.tid, "--token", self.tok, "--evidence-text", "short", env=FUTURE)
        self.assertEqual(r.returncode, 1)
        self.assert_expiry_persisted(rev)
        self.assertEqual(self.task(self.tid)["evidence"], [])

    def test_P0_04_expiry_committed_when_duplicate_add_is_noop(self):
        rev = self.data()["revision"]
        r = self.led("add", "task one", env=FUTURE)  # 重複（変更0件の経路）
        self.assertEqual(r.returncode, 0); self.assertIn("重複防止", r.stdout)
        self.assert_expiry_persisted(rev)
        self.assertEqual(len(self.data()["tasks"]), 1)

    def test_P0_04_expiry_committed_on_read_independent_path_and_revision_conflict(self):
        rev = self.data()["revision"]
        r = self.led("add", "b", "--expect-rev", str(rev), env=FUTURE)  # 期限切れが先に確定→revisionが進み競合
        self.assertEqual(r.returncode, 3)
        self.assert_expiry_persisted(rev)
        self.assertEqual(len(self.data()["tasks"]), 1)

    def test_P0_04_stale_token_or_generation_cannot_complete_waiting(self):
        r = self.led("wait", self.tid, "--token", self.tok, "--json")
        h = json.loads(r.stdout)["task"]["handoff"]; gen = self.task(self.tid)["generation"]
        before = self.ledger_file.read_bytes()
        ev = ("--evidence-text", "result handed back by owner")
        for extra in (["--token", "OTHER"], ["--generation", str(gen + 5)], ["--handoff-id", "bad"], ["--token", self.tok[::-1]]):
            self.assertEqual(self.led("done", self.tid, *extra, *ev).returncode, 3, extra)
            self.assertEqual(self.led("fail", self.tid, *extra).returncode, 3, extra)
        self.assertEqual(self.ledger_file.read_bytes(), before)
        r = self.led("done", self.tid, "--token", self.tok, "--generation", str(gen), "--handoff-id", h["id"], *ev)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_P0_04_old_worker_result_after_retry_is_rejected(self):
        self.led("wait", self.tid, "--token", self.tok)
        g_old = self.task(self.tid)["generation"]
        self.assertEqual(self.led("retry", self.tid).returncode, 0)
        tok2 = self.start(self.tid)
        self.assertEqual(self.led("wait", self.tid, "--token", tok2).returncode, 0)
        r = self.led("done", self.tid, "--generation", str(g_old), "--evidence-text", "stale worker finished late")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(self.task(self.tid)["status"], "waiting")
        # 安全側更新(P0-04): 識別子なし無条件受領は拒否。本人の明示確認（--manual-confirm --why）のみ可
        self.assertEqual(self.led("done", self.tid, "--evidence-text", "owner returned file by hand").returncode, 3)
        self.assertEqual(self.led("done", self.tid, "--manual-confirm", "--why", "本人が手動で結果を受領確認",
                                  "--evidence-text", "owner returned file by hand").returncode, 0)

    def fail_n(self, tid, n):
        for i in range(n):
            tok = self.start(tid)
            self.assertEqual(self.led("fail", tid, "--token", tok, "--why", f"boom{i}").returncode, 0)
            if i < n - 1:
                self.assertEqual(self.led("retry", tid).returncode, 0)

    def test_P0_04_same_name_add_cannot_reset_attempts_after_failures(self):
        self.led("fail", self.tid, "--token", self.tok)
        self.assertEqual(self.led("retry", self.tid).returncode, 0)
        self.fail_n(self.tid, 2)  # 合計3回失敗
        self.assertEqual(self.task(self.tid)["attempts"], 3)
        for extra in ((), ("--again",)):
            r = self.led("add", "task one", *extra)
            self.assertEqual(r.returncode, 1, extra)
        self.assertEqual(len(self.data()["tasks"]), 1)
        self.assertEqual(self.led("retry", self.tid).returncode, 1)  # 新しい方法なしは不可のまま

    def test_P0_04_cancel_then_again_keeps_attempt_count(self):
        self.led("fail", self.tid, "--token", self.tok)
        self.led("retry", self.tid); self.fail_n(self.tid, 2)
        self.assertEqual(self.led("cancel", self.tid, "--why", "give up for now").returncode, 0)
        b = self.add("task one", "--again")
        self.assertEqual(self.task(b)["attempts"], 3)  # 取消し経由でも試行回数を初期化できない
        # 安全側更新(P0-04): start でも 3 回失敗後の --new-approach が必須
        self.assertEqual(self.led("start", b).returncode, 1)
        tok = self.start(b, "--new-approach", "別の手順で再実行する")
        self.led("fail", b, "--token", tok)
        self.assertEqual(self.led("retry", b).returncode, 1)

    def test_P0_04_old_failed_task_cannot_be_retried_when_same_name_is_active(self):
        self.led("fail", self.tid, "--token", self.tok)
        d = self.data(); old = d["tasks"][0]
        new = json.loads(json.dumps(old)); new.update(id="newtask1", status="ready", attempts=0, generation=0, evidence=[], note="")
        d["tasks"].append(new); self.ledger_file.write_text(json.dumps(d))  # 旧failedと同名の新しい作業
        r = self.led("retry", self.tid)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.task(self.tid)["status"], "failed")


# ====================================================================== P0-05
class P005PublicCheck(Base):
    TOKEN_LINE = "key=" + "ghp_" + "a" * 30

    def repo(self):
        root = self.make_root(git=True)
        git(root, "config", "user.email", "t@example.com"); git(root, "config", "user.name", "t")
        return root

    def chk(self, root, *extra):
        return run("check_public.py", "--tree", root, *extra, root=root)

    def stage(self, root, name, data):
        p = root / name; p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode())
        self.assertEqual(git(root, "add", "-f", name).returncode, 0)
        return p

    def test_P0_05_checks_index_not_worktree(self):
        root = self.repo()
        p = self.stage(root, "notes.txt", self.TOKEN_LINE + "\n")
        p.write_text("clean now\n")  # 作業ツリーは無害、コミット予定（index）には秘密
        r = self.chk(root)
        self.assertEqual(r.returncode, 1, r.stdout); self.assertIn("token:ghp_", r.stdout)
        self.assertIn("未ステージの変更", r.stdout)

    def test_P0_05_staged_then_deleted_is_still_detected(self):
        root = self.repo()
        p = self.stage(root, "notes.txt", self.TOKEN_LINE + "\n")
        p.unlink()
        r = self.chk(root)
        self.assertEqual(r.returncode, 1, r.stdout); self.assertIn("token:ghp_", r.stdout)

    def test_P0_05_worktree_mode_is_distinct(self):
        root = self.repo()
        (root / "untracked.txt").write_text(self.TOKEN_LINE + "\n")
        self.assertEqual(self.chk(root).returncode, 0)  # 未ステージはコミット予定ではない
        r = self.chk(root, "--worktree")
        self.assertEqual(r.returncode, 1); self.assertIn("token:ghp_", r.stdout)

    def test_P0_05_unscannable_files_are_ng_not_pass(self):
        root = self.repo()
        cases = {"big.txt": b"a" * 2_100_000, "latin.txt": b"caf\xe9 \xff\xfe\n", "bin.dat": b"a\0b\0"}
        for name, data in cases.items():
            self.stage(root, name, data)
        r = self.chk(root)
        self.assertEqual(r.returncode, 1, r.stdout)
        for name in cases:
            self.assertRegex(r.stdout, rf"検査不能: {name}")
        self.assertIn("検査不能 3 件", r.stdout)

    def test_P0_05_symlink_is_ng(self):
        root = self.repo()
        os.symlink("/etc/passwd", root / "link.txt")
        self.assertEqual(git(root, "add", "link.txt").returncode, 0)
        r = self.chk(root)
        self.assertEqual(r.returncode, 1); self.assertIn("シンボリックリンク", r.stdout)

    def test_P0_05_git_failure_is_not_pass(self):
        root = self.repo()
        self.stage(root, "ok.txt", "fine\n")
        (root / ".git" / "index").write_bytes(b"garbage-not-an-index")
        r = self.chk(root)
        self.assertEqual(r.returncode, 1, r.stdout); self.assertIn("検査不能", r.stdout)
        plain = self.tmp / "fakegit"; plain.mkdir(); (plain / ".git").write_text("not a gitdir")
        r = run("check_public.py", "--tree", plain)  # .git があるのにgitとして扱えない
        self.assertEqual(r.returncode, 1); self.assertIn("検査不能", r.stdout)
        r = run("check_public.py", "--tree", self.tmp / "no-such-dir")  # 存在しない検査対象はPASSにしない
        self.assertEqual(r.returncode, 1); self.assertIn("検査不能", r.stdout)

    def test_P0_05_pyc_and_pycache_are_denied(self):
        root = self.repo()
        self.stage(root, "scripts/__pycache__/x.cpython-311.pyc", b"\x00bytecode")
        self.stage(root, "y.pyc", b"\x00")
        r = self.chk(root)
        self.assertEqual(r.returncode, 1)
        self.assertIn("scripts/__pycache__/x.cpython-311.pyc", r.stdout); self.assertIn("y.pyc", r.stdout)

    def test_P0_05_exception_is_bound_to_rule_path_content_hash_and_reason(self):
        root = self.repo()
        self.stage(root, "notes.txt", self.TOKEN_LINE + "\n")
        h = hashlib.sha256(self.TOKEN_LINE.encode()).hexdigest()
        def allow(line):
            self.stage(root, ".publiccheck-allow", line + "\n")
            return self.chk(root).returncode
        self.assertEqual(allow(f"token:ghp_|notes.txt|{h}|テスト用ダミー"), 0)
        self.assertEqual(allow("notes.txt:1:old line-number style"), 1)           # 旧形式は無効
        self.assertEqual(allow(f"token:ghp_|notes.txt|{h}|"), 1)                    # 理由なし
        self.assertEqual(allow(f"token:sk-|notes.txt|{h}|wrong rule"), 1)          # ルール違い
        self.assertEqual(allow(f"token:ghp_|other.txt|{h}|wrong path"), 1)         # パス違い
        self.assertEqual(allow(f"token:ghp_|notes.txt|{h}|ok again"), 0)
        self.stage(root, "notes.txt", "key=" + "ghp_" + "b" * 30 + "\n")  # 例外にした行の内容が変わった
        self.assertEqual(self.chk(root).returncode, 1)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root は権限で読めてしまう")
    def test_P0_05_unreadable_file_in_plain_tree_is_ng(self):
        d = self.tmp / "dist"; d.mkdir(); f = d / "secret.txt"; f.write_text("x"); f.chmod(0)
        self.addCleanup(lambda: f.chmod(0o600))
        r = run("check_public.py", "--tree", d)
        self.assertEqual(r.returncode, 1); self.assertIn("検査不能: secret.txt", r.stdout)

    def test_P0_05_unreadable_file_is_ng_even_as_root(self):
        import check_public
        d = self.tmp / "dist"; d.mkdir(); (d / "a.txt").write_text("fine\n"); (d / "b.txt").write_text("fine\n")
        real = os.open
        def deny_b(path, *a, **k):
            if str(path).endswith("b.txt"):
                raise PermissionError(errno.EACCES, "denied")
            return real(path, *a, **k)
        with mock.patch("check_public.os.open", deny_b):
            ng, notes = check_public.check(d)
        self.assertTrue(any("検査不能: b.txt" in x for x in ng), ng)
        self.assertFalse(any("a.txt" in x for x in ng))

    def test_P0_05_symlink_in_plain_tree_is_ng(self):
        d = self.tmp / "dist"; d.mkdir(); (d / "a.txt").write_text("a\n")
        os.symlink("/etc/passwd", d / "l.txt"); os.symlink("/etc", d / "ldir")
        r = run("check_public.py", "--tree", d)
        self.assertEqual(r.returncode, 1); self.assertIn("検査不能: l.txt", r.stdout); self.assertIn("検査不能: ldir", r.stdout)


# ====================================================================== P0-06
class P006TokenExport(Base):
    def setUp(self):
        super().setUp()
        self.init(); self.tid = self.add("secret holder"); self.tok = self.start(self.tid)
        self.f = self.evfile(content="body")

    def test_P0_06_no_active_lease_in_any_output(self):
        outs = {
            "show": self.led("show", self.tid), "show_json": self.led("show", self.tid, "--json"),
            "list": self.led("list"), "list_json": self.led("list", "--json"),
            "dup_add_json": self.led("add", "secret holder", "--json"), "dup_add": self.led("add", "secret holder"),
            "export_stdout": self.led("export"), "verify": self.led("verify"),
        }
        out_file = self.tmp / "exp.json"
        self.assertEqual(self.led("export", "--out", str(out_file)).returncode, 0)
        for name, r in outs.items():
            self.assertEqual(r.returncode, 0, (name, r.stderr))
            self.assertNotIn(self.tok, r.stdout + r.stderr, name)
        self.assertNotIn(self.tok, out_file.read_text())
        self.assertIn(self.tok, self.ledger_file.read_text())  # 台帳本体には当然ある（持ち出さないだけ）
        j = json.loads(outs["list_json"].stdout)["tasks"][0]["lease"]
        self.assertNotIn("token", j); self.assertTrue(j["token_redacted"])
        doc = json.loads(out_file.read_text())
        self.assertEqual([t["status"] for t in doc["ledger"]["tasks"]], ["unknown"])
        self.assertIsNone(doc["ledger"]["tasks"][0]["lease"])

    def test_P0_06_start_response_is_the_only_issuer(self):
        tid = self.add("another")
        r = self.led("start", tid, "--json")
        self.assertIn("token", json.loads(r.stdout)["task"]["lease"])

    def test_P0_06_imported_export_has_no_live_lease(self):
        out = self.tmp / "exp.json"; self.led("export", "--out", str(out))
        p2 = self.tmp / "p2"; run("ledger.py", "init", private=p2)
        self.assertEqual(run("ledger.py", "import", str(out), private=p2).returncode, 0)
        t = json.loads((p2 / "ledger.json").read_text())["tasks"][0]
        self.assertEqual((t["status"], t["lease"]), ("unknown", None))
        r = run("ledger.py", "done", self.tid, "--token", self.tok, "--evidence-text", "stale token evidence", private=p2)
        self.assertNotEqual(r.returncode, 0)

    def test_P0_06_export_target_cannot_be_protected_path(self):
        root = self.make_root()
        (self.priv / "evidence").mkdir(exist_ok=True); (self.priv / "handoff").mkdir(exist_ok=True)
        (self.priv / "settings.json").write_text("{}")
        link = self.tmp / "link.json"; os.symlink(self.ledger_file, link)
        targets = [self.ledger_file, self.priv / "ledger.json.bak", self.priv / "ledger.lock", self.priv / "settings.json",
                   self.priv / "evidence" / "x.json", self.priv / "handoff" / "y.md", link,
                   root / "scripts" / "ledger.py", self.priv / "ledger.restored-raw-x.json"]
        before = self.ledger_file.read_bytes()
        code_before = (root / "scripts" / "ledger.py").read_bytes()
        for t in targets:
            r = run("ledger.py", "export", "--out", str(t), private=self.priv, root=root)
            self.assertEqual(r.returncode, 1, (t, r.stdout, r.stderr))
        self.assertEqual(self.ledger_file.read_bytes(), before)
        self.assertEqual((root / "scripts" / "ledger.py").read_bytes(), code_before)
        self.assertFalse((self.priv / "evidence" / "x.json").exists())


# ====================================================================== P1-01
class P101SetupAndDiagnostics(Base):
    def test_P1_01_setup_with_corrupt_ledger_changes_nothing(self):
        self.priv.mkdir(); self.ledger_file.write_bytes(b"{broken")
        root = self.make_root()
        before = self.tree_snapshot(self.tmp)
        r = run("setup_chatgpt.py", "--skip-selftest", private=self.priv, root=root, bytecode=True)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("NG", r.stdout)
        self.assertEqual(self.tree_snapshot(self.tmp), before)  # settings・domains・.pyc を含め変更0件
        self.assertFalse((self.priv / "settings.json").exists())

    def test_P1_01_setup_with_broken_settings_or_conflict_changes_nothing(self):
        self.priv.mkdir(); (self.priv / "settings.json").write_text("{not json")
        root = self.make_root()
        before = self.tree_snapshot(self.tmp)
        r = run("setup_chatgpt.py", "--skip-selftest", private=self.priv, root=root, bytecode=True)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual(self.tree_snapshot(self.tmp), before)
        self.assertFalse(self.ledger_file.exists())  # 台帳も作らない
        (self.priv / "settings.json").unlink()
        (self.priv / "domains.local.json").write_text('{"domains":[{"name":"B","goal":"x"}]}')
        (root / "config").mkdir(); (root / "config" / "domains.local.json").write_text('{"domains":[{"name":"A","goal":"y"}]}')
        before = self.tree_snapshot(self.tmp)
        r = run("setup_chatgpt.py", "--skip-selftest", private=self.priv, root=root, bytecode=True)
        self.assertEqual(r.returncode, 1, r.stdout); self.assertIn("衝突", r.stdout)
        self.assertEqual(self.tree_snapshot(self.tmp), before)
        self.assertFalse((self.priv / "settings.json").exists()); self.assertFalse(self.ledger_file.exists())

    def test_P1_01_doctor_and_read_commands_write_nothing_under_normal_bytecode(self):
        root = self.make_root()
        before = self.tree_snapshot(self.tmp)
        for args in (("setup_chatgpt.py", "--check"), ("roles.py", "show"), ("check_public.py", "--tree", str(root))):
            run(*args, private=self.priv, root=root, bytecode=True)
        self.assertEqual(self.tree_snapshot(self.tmp), before)  # 未初期化でも .pyc 含め無書込み
        self.assertFalse(self.priv.exists())
        run("setup_chatgpt.py", "--skip-selftest", private=self.priv, root=root, bytecode=True)
        run("ledger.py", "add", "x", private=self.priv, root=root, bytecode=True)
        before = self.tree_snapshot(self.tmp)
        for args in (("setup_chatgpt.py", "--check"), ("ledger.py", "list"), ("ledger.py", "verify"), ("roles.py", "show")):
            run(*args, private=self.priv, root=root, bytecode=True)
        self.assertEqual(self.tree_snapshot(self.tmp), before)
        self.assertEqual(list(root.rglob("*.pyc")), [])

    def test_P1_01_lock_wait_is_about_ten_seconds(self):
        self.init()
        holder = subprocess.Popen([sys.executable, "-c",
            "import fcntl,sys,time;f=open(sys.argv[1],'a+');fcntl.flock(f,fcntl.LOCK_EX);print('L',flush=True);time.sleep(30)",
            str(self.priv / "ledger.lock")], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close); self.addCleanup(holder.wait); self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "L")
        t0 = time.monotonic()
        r = self.led("add", "blocked")
        dt = time.monotonic() - t0
        self.assertEqual(r.returncode, 4)
        self.assertTrue(9.4 <= dt < 10.0, dt)  # T05: 起動・終了を含めて10秒以内に終了コード4

    def test_P1_01_directory_fsync_failure_is_reported_not_swallowed(self):
        real = os.fsync
        def eio_on_dir(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "injected")
            return real(fd)
        def einval_on_dir(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "unsupported")
            return real(fd)
        with mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)}):
            clcore.ensure_private()
            with mock.patch("clcore.os.fsync", eio_on_dir):
                with self.assertRaises(clcore.ChronosError) as cm:
                    clcore.atomic_write_text(self.priv / "x.txt", "data")
                self.assertEqual(cm.exception.code, 5)
                with self.assertRaises(clcore.ChronosError) as cm:
                    clcore.write_ledger(clcore.new_ledger())
                self.assertEqual(cm.exception.code, 5)
            with mock.patch("clcore.os.fsync", einval_on_dir):  # FSが非対応を明示する場合だけ許容
                clcore.atomic_write_text(self.priv / "y.txt", "data")


# ====================================================================== Astra第2回再レビュー追加試験
class R2P001ExternalExecHardening(RolesBase):
    def setUp(self):
        super().setUp()
        self.pf = self.tmp / "prompt.txt"; self.pf.write_text("review round2", encoding="utf-8")

    def launches(self):
        return [m for m in self.marks() if m != "--version"]

    def ready(self, role="review"):
        self.fake_cli(); self.allow3(role)
        return self.running_task(role)

    def test_P0_01_r2_delayed_exec_timeout_does_not_affect_new_generation(self):
        sig = self.tmp / "started"; go = self.tmp / "go"
        self.sim_spec("codex", version="v1", signal_file=str(sig), wait_file=str(go), after_delay=2)
        self.allow3("review")
        tid, tok_a = self.running_task("review")
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS / "roles.py"), "exec", "codex", "--role", "review",
             "--task", tid, "--token", tok_a, "--prompt-file", str(self.pf), "--timeout", "1"],
            env=dict(os.environ, CHRONOS_PRIVATE_DIR=str(self.priv), PYTHONDONTWRITEBYTECODE="1", **self.env),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(proc.kill)
        deadline = time.monotonic() + 5
        while not sig.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(sig.exists())
        # 世代Aの実行中に台帳を別世代Bへ差し替える（期限切れ→照合→再開始を模擬）
        d = self.data()
        t = [x for x in d["tasks"] if x["id"] == tid][0]
        t["generation"] = 3
        t["lease"] = {"token": "tok-gen-b", "holder": "other", "expires": "2099-01-01T00:00:00+00:00"}
        t["note"] = "gen B active"
        self.ledger_file.write_text(json.dumps(d))
        go.write_text("release")
        proc.communicate(timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        # 遅延タイムアウトは世代Bの状態・世代番号・実行権・メモを一切変えない
        t_after = self.task(tid)
        self.assertEqual(t_after["status"], "running")
        self.assertEqual(t_after["generation"], 3)
        self.assertEqual(t_after["lease"]["token"], "tok-gen-b")
        self.assertEqual(t_after["note"], "gen B active")
        stale_entries = [h for h in t_after["history"] if h.get("kind") == "exec_stale_end"]
        self.assertEqual(len(stale_entries), 1)
        self.assertEqual(stale_entries[0]["outcome"], "timeout")
        self.assertEqual(stale_entries[0]["current_generation"], 3)

    def test_P0_01_r2_delayed_exec_on_replaced_ledger_writes_stale_file(self):
        sig = self.tmp / "started"; go = self.tmp / "go"
        self.sim_spec("codex", version="v1", signal_file=str(sig), wait_file=str(go), stdout="ok\n")
        self.allow3("review")
        tid, tok = self.running_task("review")
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS / "roles.py"), "exec", "codex", "--role", "review",
             "--task", tid, "--token", tok, "--prompt-file", str(self.pf)],
            env=dict(os.environ, CHRONOS_PRIVATE_DIR=str(self.priv), PYTHONDONTWRITEBYTECODE="1", **self.env),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(proc.kill)
        deadline = time.monotonic() + 5
        while not sig.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(sig.exists())
        d = self.data(); d["ledger_id"] = "completely-different-ledger"
        self.ledger_file.write_text(json.dumps(d))
        before = self.ledger_file.read_bytes()
        go.write_text("go")
        proc.communicate(timeout=10)
        self.assertEqual(self.ledger_file.read_bytes(), before)  # 別台帳は1バイトも変更しない
        self.assertTrue(list((self.priv / "exec").glob("stale-*.json")))

    def test_P0_01_r2_live_duplicate_exec_and_manual_ops_refused_without_state_change(self):
        sig = self.tmp / "started"; go = self.tmp / "go"
        self.sim_spec("codex", version="v1", signal_file=str(sig), wait_file=str(go), stdout="ok\n")
        self.allow3("review")
        tid, tok = self.running_task("review")
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS / "roles.py"), "exec", "codex", "--role", "review",
             "--task", tid, "--token", tok, "--prompt-file", str(self.pf)],
            env=dict(os.environ, CHRONOS_PRIVATE_DIR=str(self.priv), PYTHONDONTWRITEBYTECODE="1", **self.env),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(proc.kill)
        deadline = time.monotonic() + 5
        while not sig.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(sig.exists())
        # 正常実行中の重複 exec・手動 fail/done/wait は状態変更なしで終了コード3
        self.assertEqual(self.exec_cli("codex", "review", tid, tok, self.pf).returncode, 3)
        self.assertEqual(self.led_env("fail", tid, "--token", tok).returncode, 3)
        self.assertEqual(self.led_env("wait", tid, "--token", tok).returncode, 3)
        self.assertEqual(self.led_env("done", tid, "--token", tok, "--evidence-text", "premature evidence").returncode, 3)
        self.assertEqual(self.task(tid)["status"], "running")
        go.write_text("go")
        out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(len(self.launches()), 1)

    def test_P0_01_r2_dead_open_exec_blocks_manual_fail_done_wait(self):
        tid, tok = self.ready()
        d = self.data(); t = [x for x in d["tasks"] if x["id"] == tid][0]
        t["history"].append({"at": "2026-12-30T00:00:00+00:00", "rev": 9, "from": "running", "to": "running",
                             "by": "roles.exec", "why": "exec_begin", "kind": "exec_begin",
                             "exec_id": "deadexec12345678", "generation": t["generation"]})
        self.ledger_file.write_text(json.dumps(d))
        r = self.led_env("fail", tid, "--token", tok, "--why", "try erase")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.task(tid)["status"], "unknown")  # 手動failで未確定操作を消せない

    def test_P0_01_r2_prompt_file_rejects_protected_targets_and_symlink(self):
        tid, tok = self.ready()
        link = self.tmp / "prompt-link.txt"; os.symlink(self.pf, link)
        for bad in (self.ledger_file, self.priv / "settings.json", self.priv / "settings.key",
                    SCRIPTS / "roles.py", link):
            # 保護対象も、非保護の実体を指すリンクも、起動前に必ず拒否（起動0回・台帳変更0件）
            before = self.ledger_file.read_bytes()
            r = self.exec_cli("codex", "review", tid, tok, bad)
            self.assertEqual(r.returncode, 1, (bad, r.stderr))
            self.assertEqual(self.ledger_file.read_bytes(), before, bad)
        self.assertEqual(self.launches(), [])

    def test_P0_01_r2_real_cli_exec_is_held_unless_simulation_is_explicit(self):
        tid, tok = self.ready()
        before = self.ledger_file.read_bytes()
        env = {k: v for k, v in self.env.items() if k != "CHRONOS_EXEC_SIMULATION"}
        r = self.roles("exec", "codex", "--role", "review", "--task", tid, "--token", tok,
                       "--prompt-file", str(self.pf), env=env)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("保留", r.stderr)
        self.assertEqual(self.launches(), [])                      # 起動0回
        self.assertEqual(self.ledger_file.read_bytes(), before)    # exec_begin も書かない（台帳変更0件）
        env["CHRONOS_EXEC_SIMULATION"] = "0"                      # 1 以外は模擬扱いにしない
        r = self.roles("exec", "codex", "--role", "review", "--task", tid, "--token", tok,
                       "--prompt-file", str(self.pf), env=env)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.launches(), [])
        r = self.exec_cli("codex", "review", tid, tok, self.pf)   # 模擬を明示したときだけ通り、印が残る
        self.assertEqual(r.returncode, 0, r.stderr)
        begin = [h for h in self.task(tid)["history"] if h.get("kind") == "exec_begin"][0]
        self.assertIs(begin["simulation"], True)

    def test_P0_01_r2_nonzero_non_auth_exit_is_failed_not_completed(self):
        self.sim_spec("codex", version="v1", stderr="boom\n", rc=2)
        self.allow3("review")
        tid, tok = self.running_task("review")
        r = self.exec_cli("codex", "review", tid, tok, self.pf)
        self.assertEqual(r.returncode, 2)
        ends = [h for h in self.task(tid)["history"] if h.get("kind") == "exec_end"]
        self.assertEqual(ends[0]["outcome"], "failed")

    def test_P0_01_r2_allow_race_with_revoke_is_rejected(self):
        # 安全側更新(Astra第4回 P0-01/P0-01追加):
        # 1) 模擬実行器は任意シェルを実行できないため、revoke競合は probe_version の差し替えで検証する。
        # 2) cmd_allow は settings_lock() を保持したまま版確認を行うため、別プロセスの revoke は版確認中は割り込めない。
        # 3) さらに grant_seq の変化が観測された場合も、コード3で拒否し許可を保存しない。
        sys.path.insert(0, str(SCRIPTS)); import roles as R
        self.sim_spec("codex", version="fake 1.0")
        env = dict(os.environ, CHRONOS_PRIVATE_DIR=str(self.priv), PYTHONDONTWRITEBYTECODE="1", **self.env)
        held = {}
        real_probe = R.probe_version
        def blocked_probe(path, **kw):
            held["p"] = subprocess.Popen([sys.executable, str(SCRIPTS / "roles.py"), "revoke", "codex"],
                                         env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            time.sleep(0.6)
            held["blocked"] = held["p"].poll() is None
            return real_probe(path, **kw)
        ns = types.SimpleNamespace(cli="codex", tier=2, roles=None, ack_external_send=False, ack_billing=False)
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(R, "probe_version", blocked_probe):
                rc = R.cmd_allow(ns)
        self.assertEqual(rc, 0)
        self.assertTrue(held["blocked"])                      # revoke は allow の版確認完了まで割り込めない
        self.assertEqual(held["p"].wait(timeout=15), 0)
        sp = self.priv / "settings.json"
        self.assertNotIn("codex", json.loads(sp.read_text())["cli"])  # 直列化された後続 revoke により最終的に未許可
        # もし版確認中に grant_seq が進んでいたら保存を拒否（コード3）
        real_load = R.load_settings
        calls = {"n": 0}
        def bumped_load():
            s = real_load()
            calls["n"] += 1
            if calls["n"] >= 2:
                s.setdefault("grant_seq", {})["codex"] = s.get("grant_seq", {}).get("codex", 0) + 1
            return s
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(R, "load_settings", bumped_load):
                with self.assertRaises(clcore.ChronosError) as cm:
                    R.cmd_allow(ns)
        self.assertEqual(cm.exception.code, 3)
        self.assertNotIn("codex", json.loads(sp.read_text())["cli"])

    def test_P0_01_r2_prelaunch_recheck_blocks_expired_lease(self):
        sys.path.insert(0, str(SCRIPTS)); import roles as R
        tid, tok = self.ready()
        real_pin = R.pinned_for_launch
        called = {"n": 0}
        def expire_on_second(name, role=None):
            called["n"] += 1
            res = real_pin(name, role)
            if called["n"] == 2:
                d = json.loads(self.ledger_file.read_text())
                for t in d["tasks"]:
                    if t["id"] == tid:
                        t["lease"]["expires"] = "2000-01-01T00:00:00+00:00"
                self.ledger_file.write_text(json.dumps(d))
            return res
        ns = types.SimpleNamespace(cli="codex", role="review", task=tid, token=tok, prompt_file=str(self.pf), timeout=5)
        with mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv), "PATH": self.env["PATH"], "CHRONOS_EXEC_SIMULATION": "1"}):
            with mock.patch.object(R, "pinned_for_launch", expire_on_second):
                with self.assertRaises(clcore.ChronosError):
                    R.cmd_exec(ns)
        self.assertEqual(self.launches(), [])  # 0回起動
        ends = [h for h in self.task(tid)["history"] if h.get("kind") in ("exec_end", "exec_stale_end")]
        self.assertEqual(ends[-1]["outcome"], "not_launched")


class R2P002RecoveryAndSemantics(Base):
    def test_P0_02_r2_restore_quarantines_ready_when_current_unreadable(self):
        self.init(); a = self.add("ready task"); self.add("bak trigger")
        self.ledger_file.write_bytes(b"{not-json")
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(a)["status"], "unknown")
        self.assertIn(a, self.data()["recovery"]["quarantined"])

    def test_P0_02_r2_restore_quarantines_ready_with_corrupt_running_state(self):
        self.init(); a = self.add("was ready in bak"); self.add("bak trigger")
        # 現行が「部分的に読める破損JSON」で a が running だった場合
        d = self.data()
        d["tasks"][0]["status"] = "running"
        d["tasks"][0]["generation"] = 1
        d["tasks"][0]["lease"] = {"token": "x", "holder": "h", "expires": "2099-01-01T00:00:00+00:00"}
        d["schema"] = 999  # validate失敗だが JSON としては読める
        self.ledger_file.write_text(json.dumps(d))
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(a)["status"], "unknown")

    def test_P0_02_r2_recovery_ack_cannot_be_bypassed_by_cancel(self):
        self.init(); a = self.add("q"); self.add("bak trigger"); tok = self.start(a)
        self.add("bak trigger 2")
        self.ledger_file.write_bytes(b"{broken")
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        # 隔離された unknown は、照合せずに cancel で消すことも、recovery-ack で解除することもできない
        r = self.led("cancel", a, "--why", "try skip reconcile")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.task(a)["status"], "unknown")
        self.assertEqual(self.led("recovery-ack", "--why", "confirmed everything ok").returncode, 1)
        # 照合（reconcile）の記録を残した後なら、取消しても解除できる
        self.assertEqual(self.led("reconcile", a, "--outcome", "not_done", "--why", "結果物なしを確認した").returncode, 0)
        for t in self.data()["tasks"]:
            if t["status"] == "unknown" and t["id"] != a:
                self.assertEqual(self.led("reconcile", t["id"], "--outcome", "not_done", "--why", "結果物なしを確認した").returncode, 0)
        self.assertEqual(self.led("cancel", a, "--why", "照合済みなので取り消す").returncode, 0)
        r = self.led("recovery-ack", "--why", "全て照合済みを確認した")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.data()["recovery"]["pending"])

    def test_P0_02_r2_recovery_ack_refuses_cancelled_without_reconcile_record(self):
        self.init(); a = self.add("q2"); tok = self.start(a); self.add("bak trigger")
        self.ledger_file.write_bytes(b"{broken")
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        d = self.data(); t = [x for x in d["tasks"] if x["id"] == a][0]
        t["status"] = "cancelled"; t["generation"] += 1  # 台帳の直接書換（照合の記録なしの取消し）を模擬
        t["history"].append({"at": "2026-12-30T00:00:00+00:00", "rev": 99, "from": "unknown", "to": "cancelled", "by": "x", "why": "cancel"})
        self.ledger_file.write_text(json.dumps(d))
        r = self.led("recovery-ack", "--why", "confirmed everything ok")
        self.assertEqual(r.returncode, 1)
        self.assertIn("cancel", r.stdout + r.stderr)

    def test_P0_02_r2_import_replace_refuses_losing_unconfirmed_ops(self):
        self.init(); self.add("base")
        old = self.tmp / "old.json"; self.assertEqual(self.led("export", "--out", str(old)).returncode, 0)
        live = self.add("in flight"); self.start(live)
        # 現行に running があり、古い export に含まれない → 拒否
        r = self.led("import", str(old), "--replace")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.task(live)["status"], "running")
        # .bak のみ残存時でも .bak に running/unknown があれば拒否
        self.add("force bak update")
        self.ledger_file.unlink()
        self.assertEqual(self.led("import", str(old), "--replace").returncode, 1)

    def test_P0_02_r2_semantic_corruption_rejected(self):
        self.init(); a = self.add("Alpha")
        orig = self.ledger_file.read_bytes()
        # key 不一致
        d = json.loads(orig); d["tasks"][0]["key"] = "wrong|"; self.ledger_file.write_text(json.dumps(d))
        self.assertEqual(self.led("list").returncode, 2)
        # 同一活動キーの重複稼働
        d = json.loads(orig); dup = json.loads(json.dumps(d["tasks"][0])); dup["id"] = "dup00001"
        d["tasks"].append(dup); self.ledger_file.write_text(json.dumps(d))
        self.assertEqual(self.led("list").returncode, 2)
        # waiting handoff 世代不一致
        self.ledger_file.write_bytes(orig)
        tok = self.start(a); self.led("wait", a, "--token", tok)
        d = self.data(); d["tasks"][0]["handoff"]["generation"] += 5; self.ledger_file.write_text(json.dumps(d))
        self.assertEqual(self.led("list").returncode, 2)
        # v1 status 欠落は ready に補完せず拒否
        self.ledger_file.write_text(json.dumps({"tasks": [{"id": "a1", "title": "no status", "owner": "chatgpt"}]}))
        self.assertEqual(self.led("migrate").returncode, 2)


class R2P003HandoffAndEvidence(RolesBase):
    def test_P0_03_r2_handoff_never_overwrites(self):
        self.assertEqual(self.roles("set", "review", "external:muse", "--pin").returncode, 0)
        self.led_env("init")
        tid = json.loads(self.led_env("add", "handoff twice", "--role", "review", "--json").stdout)["task"]["id"]
        r1 = self.led_env("start", tid, "--json"); self.assertEqual(r1.returncode, 0, r1.stderr)
        p1 = self.priv / json.loads(r1.stdout)["task"]["handoff"]["path"]
        self.assertTrue(p1.is_file()); c1 = p1.read_text()
        self.assertNotIn(tid, p1.name)
        self.assertEqual(self.led_env("retry", tid).returncode, 0)
        r2 = self.led_env("start", tid, "--json"); self.assertEqual(r2.returncode, 0, r2.stderr)
        p2 = self.priv / json.loads(r2.stdout)["task"]["handoff"]["path"]
        self.assertTrue(p2.is_file())
        self.assertNotEqual(p1, p2)
        self.assertEqual(p1.read_text(), c1)  # 1回目のメモは上書きされない

    def test_P0_03_r2_verify_reapplies_safety_checks_to_imported_evidence(self):
        self.init(); tid = self.add("ev"); tok = self.start(tid)
        f = self.evfile(content="real ev")
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(f)).returncode, 0)
        # 証拠をシンボリックリンクに差し替え → BADPATH
        other = self.evfile("other.txt", "real ev")
        f.unlink(); os.symlink(other, f)
        r = self.led("verify")
        self.assertEqual(r.returncode, 1); self.assertIn("BADPATH", r.stdout)

    def test_P0_03_r2_verify_legacy_is_nonzero_and_marked_in_json(self):
        self.priv.mkdir(exist_ok=True)
        self.ledger_file.write_text(json.dumps({"tasks": [
            {"id": "aaaa1111", "title": "old", "owner": "chatgpt", "status": "done", "evidence": "old note"}
        ]}))
        self.assertEqual(self.led("migrate").returncode, 0)
        r = self.led("verify", "--json")
        self.assertEqual(r.returncode, 1)
        j = json.loads(r.stdout)
        self.assertFalse(j["verified"])
        self.assertEqual(j["status"], "LEGACY")
        self.assertEqual(j["legacy_count"], 1)

    def test_P0_03_r2_evidence_changed_between_check_and_commit_is_rejected(self):
        self.init(); tid = self.add("two ev"); tok = self.start(tid)
        f1 = self.evfile("ev1.txt", "first content"); f2 = self.evfile("ev2.txt", "second content")
        real_check = clcore.check_evidence_file
        def mutate_f1_on_second(path, keep_open=False):
            res = real_check(path, keep_open=keep_open)
            if str(path) == str(f2):
                f1.write_text("MUTATED AFTER CHECK!")
            return res
        with mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)}):
            sys.path.insert(0, str(SCRIPTS)); import ledger as L
            with mock.patch.object(L.c, "check_evidence_file", mutate_f1_on_second):
                rc = L.main(["done", tid, "--token", tok, "--evidence-file", str(f1), "--evidence-file", str(f2)])
        self.assertEqual(rc, 1)
        self.assertEqual(self.task(tid)["status"], "running")
        self.assertEqual(self.task(tid)["evidence"], [])


class R2P004ExpiryAndWaiting(RolesBase):
    def test_P0_04_r2_expiry_committed_on_blocked_start_and_rejected_import(self):
        self.led_env("init")
        tid = json.loads(self.led_env("add", "exp", "--role", "review", "--json").stdout)["task"]["id"]
        self.led_env("start", tid, "--json")
        # blocked な別タスク start でも期限切れ回収は確定する
        self.assertEqual(self.roles("set", "design", "cli:codex", "--pin").returncode, 0)
        tid2 = json.loads(self.led_env("add", "blk", "--role", "design", "--json").stdout)["task"]["id"]
        rev = self.data()["revision"]  # add の後の値（期限切れ回収だけが +1 になることを確認する）
        r = run("ledger.py", "start", tid2, private=self.priv, env={**self.env, **FUTURE})
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.task(tid)["status"], "unknown")
        self.assertEqual(self.data()["revision"], rev + 1)

        # import の revision 競合時でも期限切れ回収は確定する
        self.assertEqual(self.led_env("reconcile", tid, "--outcome", "not_done", "--why", "結果物が無いことを確認した").returncode, 0)
        self.led_env("start", tid)
        out = self.tmp / "e.json"; self.led_env("export", "--out", str(out))
        rev2 = self.data()["revision"]
        r = run("ledger.py", "import", str(out), "--replace", "--expect-rev", str(rev2 + 99),
                private=self.priv, env={**self.env, **FUTURE})
        self.assertEqual(r.returncode, 3)
        self.assertEqual(self.task(tid)["status"], "unknown")
        self.assertEqual(self.data()["revision"], rev2 + 1)

    def test_P0_04_r2_waiting_requires_identifiers_or_manual_confirm(self):
        self.led_env("init")
        tid = json.loads(self.led_env("add", "w", "--json").stdout)["task"]["id"]
        tok = json.loads(self.led_env("start", tid, "--json").stdout)["task"]["lease"]["token"]
        self.assertEqual(self.led_env("wait", tid, "--token", tok).returncode, 0)
        # 識別子なし・--manual-confirm なしは拒否
        self.assertEqual(self.led_env("done", tid, "--evidence-text", "unidentified result").returncode, 3)
        self.assertEqual(self.led_env("fail", tid, "--why", "unidentified fail").returncode, 3)
        # --manual-confirm でも理由が短いと拒否
        self.assertEqual(self.led_env("done", tid, "--manual-confirm", "--why", "ok",
                                      "--evidence-text", "manual short why").returncode, 3)
        # 明示確認（5文字以上）なら受領可
        self.assertEqual(self.led_env("done", tid, "--manual-confirm", "--why", "本人が結果を手動受領確認",
                                      "--evidence-text", "manual confirmed result").returncode, 0)


class R2P005PublicCheck(Base):
    def repo(self):
        root = self.make_root(git=True)
        git(root, "config", "user.email", "t@example.com"); git(root, "config", "user.name", "t")
        return root

    def test_P0_05_r2_ignore_check_uses_staged_gitignore_only(self):
        root = self.repo()
        # ステージ済み .gitignore から private/ を削り、作業ツリーと .git/info/exclude には残す
        gi = (REPO / ".gitignore").read_text(encoding="utf-8")
        (root / ".gitignore").write_text(gi.replace("private/\n", ""), encoding="utf-8")
        git(root, "add", ".gitignore")
        (root / ".gitignore").write_text(gi, encoding="utf-8")  # 作業ツリーは完全版
        (root / ".git" / "info" / "exclude").write_text("private/\n", encoding="utf-8")
        r = run("check_public.py", "--tree", root, root=root)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("ignoreが効いていない: private/x", r.stdout)

    def test_P0_05_r2_unreadable_dir_in_plain_tree_is_ng(self):
        import check_public
        d = self.tmp / "plain"; d.mkdir(); (d / "a.txt").write_text("ok\n")
        sub = d / "locked"; sub.mkdir()
        real_walk = os.walk
        def walk_with_err(top, followlinks=False, onerror=None):
            if onerror:
                onerror(PermissionError(errno.EACCES, "denied", str(sub)))
            yield from real_walk(top, followlinks=followlinks)
        with mock.patch("check_public.os.walk", walk_with_err):
            ng, notes = check_public.check(d)
        self.assertTrue(any("ディレクトリを読めない" in x for x in ng), ng)
        self.assertTrue(any("検査不能 1 件" in n for n in notes), notes)

    def test_P0_05_r2_allowed_unscannable_is_still_counted(self):
        # 安全側更新（Astra再々P0-05）: 公開判定は検査不能0件が条件。例外行があっても検査不能は不合格のまま
        root = self.repo()
        raw = b"a\0b\0"
        (root / "bin.dat").write_bytes(raw)
        git(root, "add", "bin.dat")
        h = hashlib.sha256(raw).hexdigest()
        (root / ".publiccheck-allow").write_text(f"unscannable|bin.dat|{h}|テストバイナリ\n")
        git(root, "add", ".publiccheck-allow")
        r = run("check_public.py", "--tree", root, root=root)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("検査不能 1 件", r.stdout)
        self.assertIn("検査不能: bin.dat", r.stdout)
        self.assertIn("検査不能は例外にできません", r.stdout)

    def test_P0_05_r2_deny_dirs_precedes_templates_example(self):
        import check_public
        self.assertIsNotNone(check_public.denied_path("templates/private/x.example.json"))
        self.assertIsNotNone(check_public.denied_path("templates/__pycache__/y.example.json"))
        self.assertIsNone(check_public.denied_path("templates/domains.example.json"))


class R2P006ExportProtection(Base):
    def test_P0_06_r2_export_refuses_registered_evidence_and_minimizes_env_info(self):
        self.init(); tid = self.add("ev owner"); tok = self.start(tid)
        ev = self.tmp / "external-ev.txt"; ev.write_text("original evidence data")
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(ev)).returncode, 0)
        r = self.led("export", "--out", str(ev))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(ev.read_text(), "original evidence data")
        out = self.tmp / "exp.json"
        self.assertEqual(self.led("export", "--out", str(out)).returncode, 0)
        txt = out.read_text(encoding="utf-8")
        self.assertNotIn(str(self.tmp), txt)
        doc = json.loads(txt)
        for h in doc["ledger"]["tasks"][0]["history"]:
            self.assertNotIn("@", h.get("by", ""))


class R2P101SettingsAndLock(Base):
    def test_P1_01_r2_invalid_mode_and_string_fallback_ok_rejected(self):
        root = self.make_root()
        self.priv.mkdir()
        for bad_cfg in (
            {"roles": {"review": {"mode": "bogus", "assignee": None, "fallback_ok": False}}},
            {"roles": {"review": {"mode": "pinned", "assignee": "cli:codex", "fallback_ok": "false"}}},
        ):
            with self.subTest(bad_cfg):
                (self.priv / "settings.json").write_text(json.dumps(bad_cfg))
                before = (self.priv / "settings.json").read_bytes()
                r = run("roles.py", "show", private=self.priv, root=root)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                r2 = run("setup_chatgpt.py", "--skip-selftest", private=self.priv, root=root)
                self.assertEqual(r2.returncode, 1, r2.stdout + r2.stderr)
                self.assertEqual((self.priv / "settings.json").read_bytes(), before)

    def test_P1_01_r2_read_lock_never_creates_lockfile(self):
        self.priv.mkdir()
        with mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)}):
            with clcore.lock(exclusive=False):
                pass
        self.assertFalse((self.priv / "ledger.lock").exists())

    def test_P1_01_r2_lock_wait_does_not_sleep_past_ten_seconds(self):
        self.priv.mkdir(); lp = self.priv / "ledger.lock"
        holder = subprocess.Popen([sys.executable, "-c",
            "import fcntl,sys,time;f=open(sys.argv[1],'a+');fcntl.flock(f,fcntl.LOCK_EX);print('L',flush=True);time.sleep(20)",
            str(lp)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close); self.addCleanup(holder.wait); self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "L")
        with mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)}):
            t0 = time.monotonic()
            with self.assertRaises(clcore.ChronosError) as cm:
                with clcore.lock(exclusive=True):
                    pass
            dt = time.monotonic() - t0
        self.assertEqual(cm.exception.code, 4)
        self.assertTrue(9.4 <= dt < 9.8, dt)  # 待ちは9.5秒で打ち切る（プロセス起動を含めても10秒を超えない）


class R2P003EvidenceSnapshot(Base):
    def test_P0_03_r2_snapshot_is_readonly_copy_bound_to_registered_sha(self):
        self.init(); tid = self.add("snap"); tok = self.start(tid)
        f = self.evfile(content="original body")
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(f)).returncode, 0)
        e = self.task(tid)["evidence"][0]
        snap = Path(e["snapshot"])
        self.assertTrue(snap.is_file())
        self.assertEqual(snap.parent, (self.priv / "evidence").resolve())
        self.assertEqual(stat.S_IMODE(snap.stat().st_mode) & 0o222, 0)  # 読取専用
        self.assertEqual(hashlib.sha256(snap.read_bytes()).hexdigest(), e["sha256"])
        # 元ファイルを後から書き換えても、固定した写しは変わらない（元の変更は CHANGED として検出される）
        f.write_text("tampered later")
        r = self.led("verify")
        self.assertEqual(r.returncode, 1); self.assertIn("CHANGED", r.stdout)
        self.assertIn("(snapshot)", r.stdout)
        self.assertEqual(snap.read_text(), "original body")
        # 写しの差し替え（リンク化・改変）も検出する
        snap.chmod(0o600); snap.write_text("evil body!")
        self.assertIn("CHANGED", self.led("verify").stdout)

    def test_P0_03_r2_snapshot_refuses_content_that_differs_from_registered_sha(self):
        with mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)}):
            f = self.evfile(content="body at check time")
            rec, _w, (fd, _rp, _st) = clcore.check_evidence_file(str(f), keep_open=True)
            try:
                bad = dict(rec, sha256="0" * 64)
                with self.assertRaises(clcore.ChronosError):
                    clcore.snapshot_evidence("abc12345", bad, fd)
                self.assertEqual(list((self.priv / "evidence").iterdir()), [])  # 不一致の写しを残さない
                path = clcore.snapshot_evidence("abc12345", rec, fd)
                self.assertEqual(Path(path).read_text(), "body at check time")
            finally:
                os.close(fd)

    def test_P0_03_r2_failed_done_leaves_no_snapshot_and_export_protects_snapshot(self):
        self.init(); tid = self.add("snap2"); tok = self.start(tid)
        good = self.evfile(content="good body")
        r = self.led("done", tid, "--token", tok, "--evidence-file", str(good), "--evidence-file", "/nope/missing")
        self.assertEqual(r.returncode, 1)
        ev = self.priv / "evidence"
        self.assertTrue(not ev.exists() or list(ev.iterdir()) == [])
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(good)).returncode, 0)
        snap = self.task(tid)["evidence"][0]["snapshot"]
        self.assertEqual(self.led("export", "--out", snap).returncode, 1)  # 写しの上書きは拒否
        out = self.tmp / "exp.json"
        self.assertEqual(self.led("export", "--out", str(out)).returncode, 0)
        self.assertNotIn(str(self.tmp), out.read_text())  # 写しのパスも絶対パスで持ち出さない


class R2P004ExpiryEveryRewriteCommand(Base):
    def setUp(self):
        super().setUp()
        self.init(); self.tid = self.add("exp one"); self.tok = self.start(self.tid)

    def test_P0_04_r2_expiry_committed_even_when_input_is_rejected_before_any_tx(self):
        rev = self.data()["revision"]
        bad = self.tmp / "not-an-export.json"; bad.write_text("{}")
        r = self.led("import", str(bad), env=FUTURE)  # export として読めない → ロック前に拒否される経路
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.task(self.tid)["status"], "unknown")
        self.assertEqual(self.data()["revision"], rev + 1)
        for cmd in (("start", "nosuchid"), ("renew", self.tid, "--token", "x"), ("retry", "nosuchid"),
                    ("cancel", "nosuchid"), ("add", " ")):
            with self.subTest(cmd):
                self.assertNotEqual(self.led(*cmd, env=FUTURE).returncode, 0)
        self.assertEqual(self.data()["revision"], rev + 1)  # 回収は1回だけ確定し、何度も増えない

    def test_P0_04_r2_expiry_committed_for_invalid_arguments_after_parse(self):
        rev = self.data()["revision"]
        r = self.led("start", self.tid, "--role", "design", env=FUTURE)  # 保存済み工程なしでも期限切れは先に確定
        self.assertEqual(self.task(self.tid)["status"], "unknown")
        self.assertEqual(self.data()["revision"], rev + 1)


class R2P001LiveExecBlocksUnknownErasure(RolesBase):
    def test_P0_01_r2_reconcile_cancel_retry_refused_while_exec_alive(self):
        sig = self.tmp / "started"; go = self.tmp / "go"
        pf = self.tmp / "prompt.txt"; pf.write_text("x", encoding="utf-8")
        self.sim_spec("codex", version="v1", signal_file=str(sig), wait_file=str(go), stdout="ok\n")
        self.allow3("review")
        tid, tok = self.running_task("review")
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS / "roles.py"), "exec", "codex", "--role", "review",
             "--task", tid, "--token", tok, "--prompt-file", str(pf)],
            env=dict(os.environ, CHRONOS_PRIVATE_DIR=str(self.priv), PYTHONDONTWRITEBYTECODE="1", **self.env),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.kill)
        deadline = time.monotonic() + 5
        while not sig.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(sig.exists())
        fut = {**self.env, **FUTURE}  # 実行中にリースが期限切れ→unknown になっても、生存中の送信は消せない
        r = run("ledger.py", "reconcile", tid, "--outcome", "not_done", "--why", "try to erase", private=self.priv, env=fut)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.task(tid)["status"], "unknown")
        gen = self.task(tid)["generation"]
        for cmd in (("cancel", tid, "--why", "try to erase"), ("retry", tid),
                    ("reconcile", tid, "--outcome", "done", "--evidence-text", "pretend it finished")):
            with self.subTest(cmd):
                rr = run("ledger.py", *cmd, private=self.priv, env=self.env)
                self.assertNotEqual(rr.returncode, 0)
                self.assertEqual(self.task(tid)["status"], "unknown")
                self.assertEqual(self.task(tid)["generation"], gen)
        go.write_text("go")
        proc.communicate(timeout=10)
        t = self.task(tid)
        self.assertEqual(t["status"], "unknown")  # 遅延結果は現状態を変えず、照合記録だけ残す
        self.assertEqual(len([h for h in t["history"] if h.get("kind") == "exec_stale_end"]), 1)


class R2P005DistributionCandidate(Base):
    def candidate(self, with_gitignore):
        root = self.make_root(with_tests=True, git=True)
        git(root, "add", "-A")
        if not with_gitignore:
            git(root, "rm", "-q", "--cached", ".gitignore")
        return root

    def test_P0_05_r2_final_index_and_clean_distribution_tree_are_both_clean(self):
        root = self.candidate(True)
        r = run("check_public.py", "--tree", root, root=root)             # 確定インデックス
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("gitインデックス", r.stdout)
        r = run("check_public.py", "--tree", root, "--worktree", root=root)  # 作業ツリー
        self.assertEqual(r.returncode, 0, r.stdout)
        dist = self.tmp / "dist"
        subprocess.run(["git", "-C", str(root), "checkout-index", "-a", f"--prefix={dist}/"], check=True)
        r = run("check_public.py", "--tree", dist, root=root)             # 配布用クリーンツリー（git無し）
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("ディレクトリ（git無し", r.stdout)
        self.assertEqual(list(dist.rglob("*.pyc")), [])

    def test_P0_05_r2_index_without_staged_gitignore_is_ng_even_if_worktree_has_it(self):
        root = self.candidate(False)
        self.assertTrue((root / ".gitignore").exists())  # 作業ツリーにはあるが、配布予定（インデックス）には無い
        r = run("check_public.py", "--tree", root, root=root)
        self.assertEqual(r.returncode, 1)
        self.assertIn(".gitignore が検査対象に存在しません", r.stdout)


if __name__ == "__main__":
    unittest.main()
