"""Astra再々レビュー（第3回）必須修正の反例再現テスト（ChatGPT版 P0-01〜P0-06・P1-01）。

方針: 各指摘IDごとに、指摘された反例を実際に再現し、不正な実行・遅延結果の反映・履歴消失・巻戻し・漏洩が 0 件であることを確認する。
個人情報は含めない。外部送信・課金は行わない（模擬CLIは private/sim-bin/ の標準シェルスクリプトだけ）。
"""
import hashlib, json, os, shutil, signal, subprocess, sys, threading, time, types, unittest
from pathlib import Path
from unittest import mock
from helpers import Base, REPO, SCRIPTS, run
from test_roles import RolesBase, SIM

sys.path.insert(0, str(SCRIPTS))
import clcore  # noqa: E402
import check_public  # noqa: E402


def git(root, *a):
    return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)


class ExecBase(RolesBase):
    """データ駆動の模擬CLI仕様（private/sim-bin/ の JSON 仕様）で exec を試験する土台。"""
    def setUp(self):
        super().setUp()
        self.pf = self.tmp / "prompt.txt"; self.pf.write_text("review please", encoding="utf-8")
        self.sig = self.tmp / "started"; self.go = self.tmp / "go"

    def sim_cli(self, name="codex", **fields):
        fields.setdefault("version", "v1")
        return self.sim_spec(name, **fields)

    def launches(self):
        return [m for m in self.marks() if m != "--version"]

    def gated_cli(self, **fields):
        """sig を作って go が現れるまで待つデータ駆動模擬CLI。"""
        fields.setdefault("stdout", "done\n")
        return self.sim_cli(signal_file=str(self.sig), wait_file=str(self.go), **fields)

    def spawn_exec(self, tid, tok, *extra):
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS / "roles.py"), "exec", "codex", "--role", "review", "--task", tid,
             "--token", tok, "--prompt-file", str(self.pf), *extra],
            env=dict(os.environ, CHRONOS_PRIVATE_DIR=str(self.priv), PYTHONDONTWRITEBYTECODE="1", **self.env),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.kill)
        deadline = time.monotonic() + 8
        while not self.sig.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.sig.exists(), "模擬CLIが起動しなかった")
        return proc

    def settings(self):
        return json.loads((self.priv / "settings.json").read_text())

    def bump_generation(self, tid):
        """実行中に台帳を別世代・別実行権へ差し替える（期限切れ→照合→再開始の模擬）。"""
        d = self.data()
        t = [x for x in d["tasks"] if x["id"] == tid][0]
        t["generation"] += 5
        t["lease"] = {"token": "tok-newer", "holder": "other", "expires": "2099-01-01T00:00:00+00:00"}
        self.ledger_file.write_text(json.dumps(d))


# ====================================================================== P0-01
class R3P001StaleResults(ExecBase):
    def test_stale_success_body_is_not_emitted_and_exit_is_nonzero(self):
        self.gated_cli(stdout="SECRET-RESULT-BODY\n"); self.allow3("review")
        tid, tok = self.running_task("review")
        proc = self.spawn_exec(tid, tok)
        self.bump_generation(tid)
        self.go.write_text("go")
        out, err = proc.communicate(timeout=15)
        self.assertNotEqual(proc.returncode, 0)                 # 遅延成功を終了コード0で返さない
        self.assertNotIn("SECRET-RESULT-BODY", out + err)       # 古い結果本文を成功出力へ流さない
        t = self.task(tid)
        self.assertEqual(t["generation"] >= 6, True)
        stale = [h for h in t["history"] if h.get("kind") == "exec_stale_end"]
        self.assertEqual([h["outcome"] for h in stale], ["completed"])  # 照合記録だけは保存される

    def test_stale_auth_failure_does_not_change_cli_settings(self):
        self.gated_cli(stderr="Error: not logged in\n", rc=1); self.allow3("review")
        tid, tok = self.running_task("review")
        proc = self.spawn_exec(tid, tok)
        self.bump_generation(tid)
        self.go.write_text("go")
        proc.communicate(timeout=15)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("unavailable", self.settings()["cli"]["codex"])  # 遅延した認証失敗が現在の設定を変えない

    def test_auth_failure_after_revoke_and_reallow_does_not_mark_new_grant(self):
        # 台帳は同一世代のまま、実行中に許可が取り消され再許可された場合: 新しい許可（世代・署名）へ古い失敗を反映しない
        self.gated_cli(stderr="Error: not logged in\n", rc=1); self.allow3("review")
        tid, tok = self.running_task("review")
        proc = self.spawn_exec(tid, tok)
        self.assertEqual(self.roles("revoke", "codex").returncode, 0)
        self.allow3("review")
        self.go.write_text("go")
        proc.communicate(timeout=15)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("unavailable", self.settings()["cli"]["codex"])

    def test_version_result_after_revoke_is_not_written(self):
        # 安全側更新(Astra第4回 P0-01/P0-01追加):
        # cmd_version は settings_lock() を保持したまま版確認を行うため revoke は割り込めない。
        # さらに版確認中の許可変更・ファイル差し替えが起きても古い結果を保存せずコード3で拒否する。
        sys.path.insert(0, str(SCRIPTS)); import roles as R
        self.sim_cli(stdout="ok\n"); self.allow3("review")
        env = dict(os.environ, CHRONOS_PRIVATE_DIR=str(self.priv), PYTHONDONTWRITEBYTECODE="1", **self.env)
        held = {}
        real_probe = R.probe_version
        def blocked_probe(path, **kw):
            held["p"] = subprocess.Popen([sys.executable, str(SCRIPTS / "roles.py"), "revoke", "codex"],
                                         env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            time.sleep(0.6)
            held["blocked"] = held["p"].poll() is None
            return real_probe(path, **kw)
        ns = types.SimpleNamespace(cli="codex")
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(R, "probe_version", blocked_probe):
                rc = R.cmd_version(ns)
        self.assertEqual(rc, 0)
        self.assertTrue(held["blocked"])                      # revoke は version の確定完了まで割り込めない
        self.assertEqual(held["p"].wait(timeout=15), 0)
        self.assertNotIn("codex", self.settings()["cli"])     # 後続 revoke が維持される
        # もし版確認中に grant_marker が変わった場合もコード3で拒否し許可記録を復活させない
        self.allow3("review")
        real_marker = R._grant_marker
        calls = {"n": 0}
        def changed_marker(s, name):
            calls["n"] += 1
            m = real_marker(s, name)
            return None if calls["n"] >= 2 else m
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(R, "_grant_marker", changed_marker):
                with self.assertRaises(clcore.ChronosError) as cm:
                    R.cmd_version(ns)
        self.assertEqual(cm.exception.code, 3)

    def test_revoke_cannot_slip_between_final_check_and_launch(self):
        sys.path.insert(0, str(SCRIPTS)); import roles as R
        self.sim_cli(stdout="ok\n"); self.allow3("review")
        tid, tok = self.running_task("review")
        held = {}
        real = R._ledger_launch_check
        env = dict(os.environ, CHRONOS_PRIVATE_DIR=str(self.priv), PYTHONDONTWRITEBYTECODE="1", **self.env)
        def hook(*a, **k):
            real(*a, **k)
            # 最終確認の通過直後に取消しを別プロセスで走らせる。許可の取消しは設定ロックを待つため、起動確定までは完了しない
            held["p"] = subprocess.Popen([sys.executable, str(SCRIPTS / "roles.py"), "revoke", "codex"], env=env,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            time.sleep(0.8)
            held["blocked"] = held["p"].poll() is None
        ns = types.SimpleNamespace(cli="codex", role="review", task=tid, token=tok, prompt_file=str(self.pf), timeout=10)
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(R, "_ledger_launch_check", hook):
                rc = R.cmd_exec(ns)
        self.assertEqual(rc, 0)
        self.assertTrue(held["blocked"])                       # 取消しは起動確定の後ろに並ぶ
        self.assertEqual(held["p"].wait(timeout=15), 0)
        self.assertEqual(len(self.launches()), 1)
        self.assertNotIn("codex", self.settings()["cli"])

    def test_revoke_before_exec_means_zero_launches(self):
        self.sim_cli(stdout="ok\n"); self.allow3("review")
        tid, tok = self.running_task("review")
        self.assertEqual(self.roles("revoke", "codex").returncode, 0)
        self.assertEqual(self.exec_cli("codex", "review", tid, tok, self.pf).returncode, 1)
        self.assertEqual(self.launches(), [])

    def test_parent_killed_external_process_keeps_exec_lock_and_blocks_resend(self):
        self.gated_cli(after_delay=4); self.allow3("review")
        tid, tok = self.running_task("review")
        proc = self.spawn_exec(tid, tok)
        proc.send_signal(signal.SIGKILL); proc.wait()           # 実行親だけが失われ、外部処理は生存
        # 外部処理が終了するまで、手動の確定・再送・照合は拒否される（コード3）
        self.assertEqual(self.led_env("done", tid, "--token", tok, "--evidence-text", "premature evidence text").returncode, 3)
        self.assertEqual(self.exec_cli("codex", "review", tid, tok, self.pf).returncode, 3)
        self.assertEqual(len(self.launches()), 1)
        self.go.write_text("go")
        time.sleep(5)                                           # 子の終了後は未確定操作として扱われる（再送はしない）
        r = self.exec_cli("codex", "review", tid, tok, self.pf)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(self.launches()), 1)


# ====================================================================== P0-01追加
class R3P001Simulation(ExecBase):
    def setUp(self):
        super().setUp()
        self.realbin = self.tmp / "realbin"; self.realbin.mkdir()
        self.real_mark = self.tmp / "real-mark.log"
        for n in ("codex", "claude", "gemini"):
            p = self.realbin / n
            p.write_text(f"#!/bin/sh\necho \"$*\" >> {self.real_mark}\necho 'real 9.9'\n"); p.chmod(0o755)

    def env_for(self, sim, extra_path=True):
        e = {"PATH": f"{self.realbin}{os.pathsep}{self.base_path}", "FAKE_MARK": str(self.mark)}
        if sim:
            e["CHRONOS_EXEC_SIMULATION"] = "1"
        return e

    def test_production_never_probes_or_promotes_real_cli(self):
        for args in (("allow", "codex", "--tier", "2"),
                     ("allow", "codex", "--tier", "3", "--roles", "review", "--ack-external-send", "--ack-billing"),
                     ("version", "codex")):
            r = self.roles(*args, env=self.env_for(False))
            self.assertEqual(r.returncode, 1, (args, r.stderr))
        self.assertFalse(self.real_mark.exists())               # 実CLIは --version すら起動されない
        sp = self.priv / "settings.json"
        self.assertTrue(not sp.exists() or "codex" not in json.loads(sp.read_text())["cli"])

    def test_simulation_mode_never_selects_real_cli_on_path(self):
        for args in (("allow", "codex", "--tier", "2"),
                     ("allow", "codex", "--tier", "3", "--roles", "review", "--ack-external-send", "--ack-billing")):
            r = self.roles(*args, env=self.env_for(True))
            self.assertEqual(r.returncode, 1, (args, r.stderr))  # sim-bin に模擬CLIが無い→段0。PATH上の実CLIは選ばない
        self.assertFalse(self.real_mark.exists())

    def test_simulation_mode_rejects_unmarked_symlinked_or_foreign_shebang_scripts(self):
        env = self.env_for(True)
        # 安全側更新(Astra第4回 P0-01追加): 印付きシェルスクリプトも含め、任意のシェルは一切起動しない
        (self.bin / "codex").write_text(f"#!/bin/sh\n{SIM}\necho x >> {self.real_mark}\necho v\n"); (self.bin / "codex").chmod(0o755)
        self.assertEqual(self.roles("allow", "codex", "--tier", "2", env=env).returncode, 1)   # 印付きシェルも拒否
        (self.bin / "codex").unlink()
        (self.bin / "codex").write_text(f"#!/bin/sh\necho x >> {self.real_mark}\necho v\n"); (self.bin / "codex").chmod(0o755)
        self.assertEqual(self.roles("allow", "codex", "--tier", "2", env=env).returncode, 1)   # 印なし
        (self.bin / "codex").unlink()
        marked = self.tmp / "marked.json"
        marked.write_text(json.dumps({"format": "chronos-sim-cli-1", "version": "v", "mark_file": str(self.real_mark)}))
        os.symlink(marked, self.bin / "codex")
        self.assertEqual(self.roles("allow", "codex", "--tier", "2", env=env).returncode, 1)   # リンク
        (self.bin / "codex").unlink()
        (self.bin / "codex").write_text(f"#!/usr/bin/env codex\n{SIM}\necho x >> {self.real_mark}\n"); (self.bin / "codex").chmod(0o755)
        self.assertEqual(self.roles("allow", "codex", "--tier", "2", env=env).returncode, 1)   # 標準シェル以外
        self.assertFalse(self.real_mark.exists())

    def test_marked_script_is_not_launched_without_explicit_simulation(self):
        self.sim_cli(stdout="ok\n"); self.allow3("review")
        tid, tok = self.running_task("review")
        before = self.ledger_file.read_bytes()
        marks = len(self.marks())
        r = self.exec_cli("codex", "review", tid, tok, self.pf)           # 模擬あり: 通る
        self.assertEqual(r.returncode, 0, r.stderr)
        tid2, tok2 = self.running_task("review", title="second")
        before = self.ledger_file.read_bytes()
        n = len(self.marks())
        nosim = {k: v for k, v in self.env.items() if k != "CHRONOS_EXEC_SIMULATION"}
        for args in (("exec", "codex", "--role", "review", "--task", tid2, "--token", tok2, "--prompt-file", str(self.pf)),
                     ("version", "codex")):
            self.assertEqual(self.roles(*args, env=nosim).returncode, 1, args)
        self.assertEqual(len(self.marks()), n)                              # 模擬指定が無ければ模擬CLIも起動しない
        self.assertEqual(self.ledger_file.read_bytes(), before)

    def test_held_cli_is_not_auto_selected_and_doctor_has_no_executable_claim(self):
        self.sim_cli(stdout="ok\n"); self.allow3("review")
        nosim = {k: v for k, v in self.env.items() if k != "CHRONOS_EXEC_SIMULATION"}
        rc, sh = self.show(env=nosim)
        self.assertEqual(sh["review"]["assignee"], "chatgpt")               # 実行保留中のCLIを自動選択しない
        r = run("setup_chatgpt.py", "--check", "--json", private=self.priv, env=nosim, root=self.make_root())
        items = {i["item"]: i for i in json.loads(r.stdout)["items"]}
        info = items.get("外部CLI codex")
        self.assertIsNotNone(info)
        self.assertNotIn("実行可", info["reason"])                          # 「実行可」と「実外部送信は保留」の矛盾を出さない
        self.assertEqual(info["level"], "WARN")
        # 模擬モードの doctor は『模擬CLIのみ・実外部送信は保留』と明示する
        r = run("setup_chatgpt.py", "--check", "--json", private=self.priv, env=self.env, root=self.make_root())
        info = {i["item"]: i for i in json.loads(r.stdout)["items"]}["外部CLI codex"]
        self.assertIn("実外部送信は保留", info["reason"])
        self.assertNotIn("実行可", info["reason"])


# ====================================================================== P0-02
class R3P002ExportRollback(ExecBase):
    def exported(self, name="e.json"):
        p = self.tmp / name
        r = self.led_env("export", "--out", str(p))
        self.assertEqual(r.returncode, 0, r.stderr)
        return p

    def test_A_old_export_cannot_erase_running_exec_history(self):
        self.sim_cli(stdout="ok\n"); self.allow3("review")
        tid, tok = self.running_task("review")
        old = self.exported("old.json")               # exec_begin の前に取得した正規export
        r = self.exec_cli("codex", "review", tid, tok, self.pf)
        self.assertEqual(r.returncode, 0, r.stderr)
        before = self.ledger_file.read_bytes()
        r = self.led_env("import", str(old), "--replace")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.ledger_file.read_bytes(), before)
        kinds = [h.get("kind") for h in self.task(tid)["history"] if h.get("kind")]
        self.assertEqual(kinds, ["exec_begin", "exec_end"])   # 実行履歴は現行台帳に残る

    def test_A2_live_exec_blocks_ledger_replacement_with_code_3(self):
        self.gated_cli(); self.allow3("review")
        tid, tok = self.running_task("review")
        proc = self.spawn_exec(tid, tok)
        cur = self.exported("cur.json")
        before = self.ledger_file.read_bytes()
        r = self.led_env("import", str(cur), "--replace")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)  # 生存中の外部実行がある間は台帳置換を禁止
        self.assertEqual(self.ledger_file.read_bytes(), before)
        self.go.write_text("go"); proc.communicate(timeout=15)

    def test_A3_persistent_exec_journal_survives_ledger_loss(self):
        # 台帳本体と .bak が無い状態でも、永続的な実行開始記録（台帳から独立）と矛盾する import は拒否される
        self.sim_cli(stdout="ok\n"); self.allow3("review")
        tid, tok = self.running_task("review")
        old = self.exported("old.json")
        self.assertEqual(self.exec_cli("codex", "review", tid, tok, self.pf).returncode, 0)
        self.assertTrue(list((self.priv / "exec").glob("begin-*.json")))
        self.assertTrue(list((self.priv / "exec").glob("end-*.json")))
        for nm in ("ledger.json", "ledger.json.bak"):
            (self.priv / nm).unlink()
        # 実行の永続記録（journal）だけで拒否されることを確認するため、独立した確定記録（settled.json。G-1）は退避しておく
        settled_aside = self.tmp / "settled.aside.json"
        (self.priv / "settled.json").rename(settled_aside)
        r = self.led_env("import", str(old))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse(self.ledger_file.exists())
        for f in (self.priv / "exec").glob("*-*.json"):
            f.unlink()
        self.assertEqual(self.led_env("import", str(old)).returncode, 0)  # 記録が無ければ取り込める（比較）

    def test_B_done_and_failure_count_cannot_be_rewound(self):
        self.init()
        tid = self.add("work done")
        old = self.tmp / "ready.json"; self.assertEqual(self.led("export", "--out", str(old)).returncode, 0)
        tok = self.start(tid)
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-text", "finished with proof").returncode, 0)
        before = self.ledger_file.read_bytes()
        self.assertEqual(self.led("import", str(old), "--replace").returncode, 1)
        self.assertEqual(self.ledger_file.read_bytes(), before)
        self.assertEqual(self.task(tid)["status"], "done")        # 確定済みdoneを巻き戻せない
        # 3回失敗した作業の試行数を、古いexportで戻せない
        tid2 = self.add("flaky work")
        old2 = self.tmp / "ready2.json"; self.assertEqual(self.led("export", "--out", str(old2)).returncode, 0)
        for i in range(3):
            tk = self.start(tid2)
            self.assertEqual(self.led("fail", tid2, "--token", tk, "--why", f"fail {i}").returncode, 0)
            if i < 2:
                self.assertEqual(self.led("retry", tid2).returncode, 0)
        before = self.ledger_file.read_bytes()
        self.assertEqual(self.led("import", str(old2), "--replace").returncode, 1)
        self.assertEqual(self.ledger_file.read_bytes(), before)
        self.assertEqual(self.task(tid2)["attempts"], 3)

    def test_C_incomplete_current_rows_are_unreadable_and_quarantine_ready_tasks(self):
        self.init(); a = self.add("alpha"); b = self.add("beta")
        self.add("gamma")  # .bak に a,b が入る世代を作る
        broken = {"schema": 2, "ledger_id": "x", "revision": 99, "updated": "t", "tasks": [{"id": a}, {"id": b}]}
        self.ledger_file.write_text(json.dumps(broken))
        r = self.led("restore", "--from-backup")
        self.assertEqual(r.returncode, 0, r.stderr)
        # 不完全な行を読み飛ばして『現行情報を読めた』扱いにしない: 未実行を証明できない ready は隔離される
        self.assertEqual(self.task(a)["status"], "unknown")
        self.assertEqual(self.task(b)["status"], "unknown")

    def test_C_confirmed_done_with_evidence_artifacts_is_not_quarantined(self):
        self.init(); t = self.add("proved")
        tok = self.start(t)
        self.assertEqual(self.led("done", t, "--token", tok, "--evidence-text", "proof of completion text").returncode, 0)
        self.add("later change")                                  # .bak に done の世代を入れる
        self.assertTrue(list((self.priv / "evidence").glob(f"{t}-*")))
        self.ledger_file.write_bytes(b"{broken")
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(t)["status"], "done")          # 正常な完了済みを証拠ファイルの存在だけで unknown にしない

    def test_C_bak_only_import_replace_quarantines_like_restore(self):
        self.init(); a = self.add("alpha"); self.add("beta")
        exp = self.tmp / "e.json"; self.assertEqual(self.led("export", "--out", str(exp)).returncode, 0)
        self.ledger_file.unlink()                                 # .bak だけ残る
        self.assertEqual(self.led("import", str(exp)).returncode, 2)
        self.assertEqual(self.led("import", str(exp), "--replace").returncode, 0)
        self.assertEqual(self.task(a)["status"], "unknown")       # 通常のrestoreと同等の隔離
        self.assertTrue(self.data()["recovery"]["pending"])
        self.assertEqual(self.led("start", a).returncode, 1)

    def test_restore_quarantines_task_whose_exec_exists_only_in_persistent_journal(self):
        self.init(); a = self.add("alpha"); done_t = self.add("finished")
        tok = self.start(done_t)
        self.assertEqual(self.led("done", done_t, "--token", tok, "--evidence-text", "finished with proof text").returncode, 0)
        self.add("beta")                                          # .bak に a(ready)・done_t(done) を含む世代を作る
        lid = self.data()["ledger_id"]
        with mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)}):
            for eid, tid in (("abcdef0123456789", a), ("0123456789abcdef", done_t)):
                clcore.journal_write("begin", eid, {"exec_id": eid, "ledger_id": lid, "task": tid, "generation": 1})
        d = self.data(); d["schema"] = 99                         # 行は完全に読めるがスキーマ違反（読取不能扱いにならない破損）
        self.ledger_file.write_text(json.dumps(d))
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(a)["status"], "unknown")       # 台帳から失われた実行の痕跡（永続記録）は未確定として隔離
        self.assertTrue(any("exec_journal" in h.get("why", "") for h in self.task(a)["history"]))
        self.assertEqual(self.task(done_t)["status"], "done")     # 確定済みは保持

    def test_reconcile_proof_is_structured_not_a_reason_prefix(self):
        sys.path.insert(0, str(SCRIPTS)); import ledger as L
        rec = {"pending": True, "restored_revision": 3, "quarantined": ["t1"], "reconciled": []}
        forged = {"id": "t1", "history": [{"rev": 9, "from": "unknown", "to": "cancelled", "by": "x", "why": "reconcile:done forged", "at": "t"}]}
        self.assertFalse(L._is_definitively_reconciled(rec, forged))
        real = {"id": "t1", "history": [{"rev": 9, "from": "unknown", "to": "done", "by": "x", "why": "reconcile:done ok",
                                         "at": "t", "kind": "reconcile", "outcome": "done"}]}
        self.assertTrue(L._is_definitively_reconciled(rec, real))
        stale_rev = {"id": "t1", "history": [{"rev": 2, "from": "unknown", "to": "done", "by": "x", "why": "reconcile:done",
                                              "at": "t", "kind": "reconcile", "outcome": "done"}]}
        self.assertFalse(L._is_definitively_reconciled(rec, stale_rev))


# ====================================================================== P0-03
class R3P003EvidenceFinalization(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)})
        p.start(); self.addCleanup(p.stop)
        sys.path.insert(0, str(SCRIPTS))
        import ledger as L
        self.L = L

    def ns(self, tid, tok, files=(), texts=()):
        return types.SimpleNamespace(id=tid, token=tok, generation=None, why=None, expect_rev=None, handoff_id=None,
                                     manual_confirm=False, evidence_file=list(files), evidence_text=list(texts), evidence=None)

    def evdir_files(self):
        d = self.priv / "evidence"
        return sorted(os.listdir(d)) if d.exists() else []

    def test_text_evidence_is_created_exclusively_and_never_replaces(self):
        self.init(); tid = self.add("exclusive")
        tok = self.start(tid)
        ed = self.priv / "evidence"; ed.mkdir(mode=0o700, exist_ok=True)
        for n in (1, 2):
            (ed / f"{tid}-{n}.txt").write_text(f"pre-existing {n}\n")
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-text", "fresh evidence text here").returncode, 0)
        for n in (1, 2):
            self.assertEqual((ed / f"{tid}-{n}.txt").read_text(), f"pre-existing {n}\n")  # 既存は1バイトも変わらない
        e = self.task(tid)["evidence"][0]
        self.assertTrue(e["path"].endswith(f"{tid}-3.txt"))
        self.assertEqual(oct(os.stat(e["path"]).st_mode & 0o777), "0o400")
        # 確認と作成の間に別処理が同名を作っても置換しない（O_EXCL）
        real = clcore.atomic_write_new_bytes
        raced = {"n": 0}
        def racing(path, raw, mode=0o600):
            if raced["n"] == 0:
                raced["n"] = 1
                Path(path).write_bytes(b"other writer\n")      # 先に別処理が作成
            return real(path, raw, mode)
        tid2 = self.add("raced"); tok2 = self.start(tid2)
        with mock.patch.object(clcore, "atomic_write_new_bytes", racing):
            rec = clcore.store_text_evidence(tid2, 1, "race evidence text")
        self.assertEqual((ed / f"{tid2}-1.txt").read_bytes(), b"other writer\n")  # 別処理の内容を保持
        self.assertTrue(rec["path"].endswith(f"{tid2}-2.txt"))

    def test_ledger_write_failure_leaves_no_orphan_evidence(self):
        self.init(); tid = self.add("orphan check")
        tok = self.start(tid)
        ev = self.evfile("src.txt", "original evidence body")
        before = self.evdir_files()
        with mock.patch.object(clcore, "write_ledger", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.L.cmd_done(self.ns(tid, tok, files=[ev], texts=["second evidence text here"]))
        self.assertEqual(self.evdir_files(), before)              # 写し・テキスト証拠の孤児が残らない
        self.assertEqual(self.task(tid)["status"], "running")

    def test_durability_unknown_error_keeps_possibly_registered_evidence(self):
        self.init(); tid = self.add("code five")
        tok = self.start(tid)
        ev = self.evfile("src5.txt", "evidence for code five")
        real = clcore.write_ledger
        def write_then_fail(data):
            real(data)
            raise clcore.ChronosError(5, "置換済みだが永続化を確認できない")
        with mock.patch.object(clcore, "write_ledger", write_then_fail):
            with self.assertRaises(clcore.ChronosError):
                self.L.cmd_done(self.ns(tid, tok, files=[ev]))
        t = self.task(tid)
        self.assertEqual(t["status"], "done")
        for e in t["evidence"]:
            self.assertTrue(os.path.exists(e["snapshot"]))        # 置換済みの可能性があるため成果物は消さない

    def test_verify_detects_path_swapped_after_check(self):
        self.init(); tid = self.add("swap check")
        tok = self.start(tid)
        ev = self.evfile("swap.txt", "swap evidence body")
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(ev)).returncode, 0)
        t = self.task(tid)
        e = t["evidence"][0]
        other = self.tmp / "swap-other.txt"; other.write_text("swap evidence body")  # 同じ内容の別実体
        real_open = os.open
        swapped = {"done": False}
        def swap_then_open(path, flags, *a, **k):
            if not swapped["done"] and str(path) == e["path"]:
                swapped["done"] = True
                os.replace(other, e["path"])                      # lstat の後・open の前に同内容の別実体へ差し替え
            return real_open(path, flags, *a, **k)
        with mock.patch("clcore.os.open", swap_then_open):
            label, _ = clcore._verify_one(e["path"], e["size"], e["sha256"], None)
        self.assertEqual(label, "CHANGED")                        # 確認したパスと開いた実体の同一性を検証する


# ====================================================================== P0-04
class R3P004NewApproachOneShot(ExecBase):
    def fail_three_times(self, tid):
        for i in range(3):
            tk = self.start(tid, "--role", "implement")
            self.assertEqual(self.led("fail", tid, "--token", tk, "--why", f"f{i}").returncode, 0)
            if i < 2:
                self.assertEqual(self.led("retry", tid).returncode, 0)

    def test_approval_is_not_reusable_across_waiting_and_retry(self):
        self.init()
        tid = self.add("hard job", "--role", "implement")
        self.fail_three_times(tid)
        self.assertEqual(self.roles("set", "implement", "external:muse", "--pin").returncode, 0)
        self.assertEqual(self.led("retry", tid, "--new-approach", "change the method").returncode, 0)
        r = self.led("start", tid, "--json")                       # 承認を一回の開始で消費（外部担当へ引き渡し→waiting）
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.task(tid)["status"], "waiting")
        self.assertEqual(self.led("retry", tid).returncode, 0)     # waiting → ready（新しい方法なし）
        r = self.led("start", tid)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)     # 前回の承認の再利用は拒否される
        self.assertEqual(self.task(tid)["status"], "ready")

    def test_unconsumed_approval_is_consumed_by_exactly_one_start(self):
        self.init()
        tid = self.add("hard job 2", "--role", "implement")
        self.fail_three_times(tid)
        self.assertEqual(self.led("retry", tid, "--new-approach", "another method").returncode, 0)
        tk = self.start(tid, "--role", "implement")                # 承認を消費
        self.assertEqual(self.led("fail", tid, "--token", tk, "--why", "again").returncode, 0)
        r = self.led("retry", tid)
        self.assertEqual(r.returncode, 1)                           # 4回目の失敗後は新しい承認が必要

    def test_legacy_free_text_new_approach_is_not_an_approval(self):
        self.init()
        tid = self.add("hard job 3", "--role", "implement")
        self.fail_three_times(tid)
        self.assertEqual(self.led("retry", tid, "--new-approach", "x method").returncode, 0)
        d = self.data()
        t = [x for x in d["tasks"] if x["id"] == tid][0]
        for h in t["history"]:                                      # 識別子の無い自由記述（旧形式・手編集）は承認として扱わない
            for k in ("na_id", "na_key", "na_attempts", "na_consumed"):
                h.pop(k, None)
        self.ledger_file.write_text(json.dumps(d))
        self.assertEqual(self.led("start", tid).returncode, 1)


# ====================================================================== P0-05
class R3P005ReleaseCandidate(Base):
    def candidate(self):
        root = self.make_root(full=True, git=True)
        git(root, "add", "-A")
        return root

    def check(self, root, *args):
        return run("check_public.py", *args, root=root)

    def test_confirmed_index_with_all_required_files_passes_release(self):
        root = self.candidate()
        r = self.check(root, "--release")
        self.assertEqual(r.returncode, 0, r.stdout)
        n = len(check_public.REQUIRED_FILES)
        self.assertEqual(n, 29)                                    # 公開予定の全ファイル（試験ファイル含む。第5回で test_rereview5.py、事前監査6で test_rereview6.py、第6回追随で test_rereview7.py、事前監査6残件で test_rereview8.py を追加。Astra最大レビュー対応で test_workflow_regressions.py と test_astra_review_regressions.py を必須一覧へ追加）
        self.assertIn(f"検査対象ファイル {n} 件", r.stdout)
        self.assertIn(f"必須ファイル {n} 件を確認", r.stdout)
        r = self.check(root, "--release", "--worktree")
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_release_fails_when_a_required_file_is_missing(self):
        root = self.candidate()
        git(root, "rm", "-q", "--cached", "LICENSE")
        r = self.check(root, "--release")
        self.assertEqual(r.returncode, 1)
        self.assertIn("公開予定の必須ファイルが検査対象に無い: LICENSE", r.stdout)

    def test_distribution_tree_without_git_checks_required_files_and_ignore(self):
        root = self.candidate()
        dist = self.tmp / "dist"
        shutil.copytree(root, dist, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        r = run("check_public.py", "--tree", dist, "--release", root=root)
        self.assertEqual(r.returncode, 0, r.stdout)               # git無しでも必須ファイル全件とignore設定を確認
        (dist / "LICENSE").unlink()
        r = run("check_public.py", "--tree", dist, "--release", root=root)
        self.assertEqual(r.returncode, 1); self.assertIn("必須ファイルが検査対象に無い: LICENSE", r.stdout)
        shutil.copy(root / "LICENSE", dist / "LICENSE")
        gi = (dist / ".gitignore").read_text().replace("private/", "")
        (dist / ".gitignore").write_text(gi)                       # ignore設定の劣化はgit無しの配布ツリーでも検出
        r = run("check_public.py", "--tree", dist, "--release", root=root)
        self.assertEqual(r.returncode, 1); self.assertIn("ignoreが効いていない", r.stdout)

    def test_index_and_distribution_tree_must_match_by_list_and_sha(self):
        root = self.candidate()
        dist = self.tmp / "dist"
        shutil.copytree(root, dist, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        r = run("check_public.py", "--compare-dist", dist, root=root)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("一覧・SHA-256が一致", r.stdout)
        (dist / "README.md").write_text((dist / "README.md").read_text() + "\nextra line\n")
        r = run("check_public.py", "--compare-dist", dist, root=root)
        self.assertEqual(r.returncode, 1); self.assertIn("内容（SHA-256）が一致しない: README.md", r.stdout)
        shutil.copy(root / "README.md", dist / "README.md")
        (dist / "extra.txt").write_text("not in the confirmed index\n")
        r = run("check_public.py", "--compare-dist", dist, root=root)
        self.assertEqual(r.returncode, 1); self.assertIn("余分なファイル", r.stdout)
        (dist / "extra.txt").unlink()
        os.unlink(dist / "AGENTS.md")
        r = run("check_public.py", "--compare-dist", dist, root=root)
        self.assertEqual(r.returncode, 1); self.assertIn("配布ツリーに無いファイル: AGENTS.md", r.stdout)

    def test_bytecode_in_distribution_tree_fails(self):
        root = self.candidate()
        dist = self.tmp / "dist"
        shutil.copytree(root, dist, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        (dist / "scripts" / "__pycache__").mkdir()
        (dist / "scripts" / "__pycache__" / "clcore.cpython-312.pyc").write_bytes(b"\x00\x01")
        r = run("check_public.py", "--compare-dist", dist, root=root)
        self.assertEqual(r.returncode, 1)
        self.assertIn("__pycache__", r.stdout)

    def test_unscannable_file_fails_even_when_listed_in_allow_file(self):
        root = self.candidate()
        raw = b"bin\0ary\0"
        (root / "blob.dat").write_bytes(raw)
        h = hashlib.sha256(raw).hexdigest()
        al = (root / ".publiccheck-allow").read_text() + f"unscannable|blob.dat|{h}|試験\n"
        (root / ".publiccheck-allow").write_text(al)
        git(root, "add", "-A")
        r = self.check(root, "--release")
        self.assertEqual(r.returncode, 1)
        self.assertIn("検査不能: blob.dat", r.stdout)


# ====================================================================== P0-06
class R3P006ExportProtection(ExecBase):
    def test_export_whitelists_fields_and_minimizes_free_text(self):
        self.init(); tid = self.add("exp work")
        d = self.data(); t = d["tasks"][0]
        home = "/" + "home" + "/someone"
        t["history"][0]["new_approach"] = f"see {home}/private/notes for the method"
        t["history"][0]["secret_field"] = "must-not-leave"
        t["history"][0]["why"] = f"add at {home}/x/y"
        t["unexpected_task_field"] = "also-dropped"
        d["unexpected_root"] = "dropped"
        self.ledger_file.write_text(json.dumps(d))
        r = self.led("export")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("someone/private", r.stdout)             # 自由入力も最小化される
        self.assertNotIn(home, r.stdout)
        self.assertNotIn("must-not-leave", r.stdout)
        self.assertNotIn("also-dropped", r.stdout)
        self.assertNotIn("dropped", json.loads(r.stdout)["ledger"].get("unexpected_root", ""))
        led = json.loads(r.stdout)["ledger"]
        self.assertNotIn("unexpected_root", led)
        self.assertIn("/home/<user>/", r.stdout)

    def test_repo_relative_evidence_path_is_not_exported_as_private_relative(self):
        self.init(); tid = self.add("repo evidence")
        tok = self.start(tid)
        # リポジトリ直下の公開文書（LICENSE等）は証拠にできないため、直下の通常ファイルで確認する
        ev = REPO / "repo-evidence-fixture.txt"
        ev.write_text("repo evidence body\n", encoding="utf-8")
        self.addCleanup(lambda: ev.unlink(missing_ok=True))
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(ev)).returncode, 0)
        r = self.led("export")
        e = json.loads(r.stdout)["ledger"]["tasks"][0]["evidence"][0]
        self.assertEqual(e["path"], "external/repo-evidence-fixture.txt")  # リポジトリ基準の相対パスにしない（取込後はprivate基準で解決されるため）
        self.assertNotIn(str(REPO), r.stdout)

    def test_export_target_check_and_write_are_atomic_against_evidence_registration(self):
        self.init(); a = self.add("alpha"); b = self.add("beta")
        tok = self.start(b)
        out = self.tmp / "race-out.json"
        sys.path.insert(0, str(SCRIPTS)); import ledger as L
        real = clcore.is_registered_evidence
        holder = {}
        env = dict(os.environ, CHRONOS_PRIVATE_DIR=str(self.priv), PYTHONDONTWRITEBYTECODE="1")
        def hook(path, data):
            res = real(path, data)
            # 保存先の検査を通過した直後に、別処理がその保存先を証拠として登録しようとする。
            # 検査〜書込みは台帳ロック内なので、登録は export の書込み完了後に並ぶ
            out.write_text("placeholder evidence body\n")
            holder["p"] = subprocess.Popen([sys.executable, str(SCRIPTS / "ledger.py"), "done", b, "--token", tok,
                                            "--evidence-file", str(out)], env=env, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True)
            time.sleep(0.8)
            holder["blocked"] = holder["p"].poll() is None
            return res
        ns = types.SimpleNamespace(out=str(out), expect_rev=None, json=False)
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(clcore, "is_registered_evidence", hook):
                L.cmd_export(ns)
        self.assertTrue(holder["blocked"])
        holder["p"].communicate(timeout=15)
        # 登録されたsha256は、export完了後のファイル内容と一致する（登録後に上書きされていない）
        t = self.task(b)
        if t["status"] == "done":
            self.assertEqual(t["evidence"][0]["sha256"], hashlib.sha256(out.read_bytes()).hexdigest())
        # 登録後のexportは拒否される
        r = self.led("export", "--out", str(out))
        self.assertEqual(r.returncode, 1)


# ====================================================================== P1-01
class R3P101SettingsAndBudget(ExecBase):
    def write_settings(self, d):
        (self.priv / "settings.json").write_text(json.dumps(d))

    def base(self):
        return {"schema": 1, "roles": {r: {"mode": "auto", "assignee": None, "fallback_ok": False}
                                       for r in ("design", "implement", "review")},
                "preference": ["cli:codex"], "detect": ["codex"], "cli": {}}

    def test_pinned_assignee_without_mode_is_rejected_not_filled(self):
        d = self.base(); d["roles"]["review"] = {"assignee": "external:muse", "fallback_ok": False}   # mode が欠落
        self.write_settings(d)
        before = (self.priv / "settings.json").read_bytes()
        r = self.roles("show")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)    # 自動選択へ変えない
        self.init()
        self.assertEqual(self.led("add", "x", "--role", "review").returncode, 0)
        tid = [t for t in self.data()["tasks"]][0]["id"]
        self.assertNotEqual(self.led("start", tid).returncode, 0)
        root = self.make_root()
        rr = run("setup_chatgpt.py", "--skip-selftest", private=self.priv, root=root)
        self.assertNotEqual(rr.returncode, 0)
        self.assertEqual((self.priv / "settings.json").read_bytes(), before)  # 設定は書き換えない

    def test_cli_grant_semantics_are_validated(self):
        for rec in ({"tier": 3, "roles": ["bogus"]}, {"tier": 3, "roles": []}, {"tier": 2, "roles": ["review"]},
                    {"tier": 2, "roles": [], "path": "/x"}):
            d = self.base(); d["cli"]["evilcli" if rec.get("path") else "codex"] = rec
            self.write_settings(d)
            self.assertEqual(self.roles("show").returncode, 2, rec)
        d = self.base(); d["cli"]["codex"] = {"tier": 3, "roles": ["review", "review"]}
        self.write_settings(d)
        self.assertEqual(self.roles("show").returncode, 2)

    def test_missing_fallback_ok_is_filled_with_safest_false(self):
        d = self.base(); d["roles"]["review"] = {"mode": "pinned", "assignee": "chatgpt"}
        self.write_settings(d)
        r = self.roles("show", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual({x["role"]: x for x in json.loads(r.stdout)}["review"]["assignee"], "chatgpt")

    def test_lock_waits_share_one_command_deadline(self):
        import fcntl
        a_path, b_path = self.tmp / "a.lock", self.tmp / "b.lock"
        fa, fb = open(a_path, "a+"), open(b_path, "a+")
        self.addCleanup(fa.close); self.addCleanup(fb.close)
        # 別のファイル記述に対する排他ロックは同一プロセス内でもブロックする
        fcntl.flock(fa, fcntl.LOCK_EX); fcntl.flock(fb, fcntl.LOCK_EX)
        t0 = time.monotonic()
        with clcore.command_budget(0.4):
            with self.assertRaises(clcore.ChronosError) as e1:
                with clcore.lock(True, path=a_path):
                    pass
            t1 = time.monotonic()
            with self.assertRaises(clcore.ChronosError) as e2:
                with clcore.lock(True, path=b_path):  # 2つ目のロック待ちは期限の残りしか待たない（新しい9.5秒を得ない）
                    pass
            t2 = time.monotonic()
        self.assertEqual((e1.exception.code, e2.exception.code), (4, 4))
        self.assertLess(t1 - t0, 1.5)
        self.assertLess(t2 - t1, 0.3)
        self.assertLess(t2 - t0, 2.0)

    def test_start_serializes_with_settings_changes(self):
        # 担当解決〜start確定の間は設定ロックを保持する: 設定ロックが他者に握られていると start は待つ
        import fcntl
        self.init()
        tid = json.loads(self.led_env("add", "serial", "--role", "review", "--json").stdout)["task"]["id"]
        holder = subprocess.Popen([sys.executable, "-c",
            "import fcntl,sys,time;f=open(sys.argv[1],'a+');fcntl.flock(f,fcntl.LOCK_EX);print('L',flush=True);time.sleep(2.5)",
            str(self.priv / "settings.lock")], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.kill); self.addCleanup(holder.stdout.close)
        self.assertEqual(holder.stdout.readline().strip(), "L")
        t0 = time.monotonic()
        r = self.led_env("start", tid, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertGreaterEqual(time.monotonic() - t0, 2.0)        # 設定の変更中は start が待つ


# ====================================================================== Astra第4回必須修正 反例再現
class R4P001LivenessAndVersion(ExecBase):
    def test_r4_p0_01_descendant_alive_keeps_lock_and_blocks_completion_and_resend(self):
        import fcntl
        sys.path.insert(0, str(SCRIPTS)); import roles as R
        self.sim_cli(stdout="ok\n"); self.allow3("review")
        tid, tok = self.running_task("review")
        # 実行ロックを別プロセス（生存中の子孫を模擬）が保持したまま直接の子が終了した状況
        ed = self.priv / "exec"; ed.mkdir(parents=True, exist_ok=True)
        eid = "desc000012345678"
        lp = ed / f"{eid}.lock"
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import fcntl,sys,time;f=open(sys.argv[1],'a+');fcntl.flock(f,fcntl.LOCK_EX);print('L',flush=True);time.sleep(6)",
             str(lp)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.kill); self.addCleanup(holder.stdout.close)
        self.assertEqual(holder.stdout.readline().strip(), "L")
        with mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)}):
            self.assertEqual(clcore.exec_liveness(eid), "alive")
            self.assertTrue(clcore.is_exec_alive(eid))
            clcore.journal_write("begin", eid, {"exec_id": eid, "ledger_id": self.data()["ledger_id"],
                                                "task": tid, "generation": 1, "cli": "codex", "role": "review"})
        # 子孫生存中は done / reconcile / exec / restore / import が全てコード3で拒否され、ロックも維持される
        self.assertEqual(self.led_env("done", tid, "--token", tok, "--evidence-text", "premature evidence body").returncode, 3)
        self.assertEqual(self.exec_cli("codex", "review", tid, tok, self.pf).returncode, 3)
        self.assertTrue(lp.exists())
        holder.kill(); holder.wait()

    def test_r4_p0_01_unreadable_exec_lock_is_treated_as_unconfirmed(self):
        self.init(); tid = self.add("unreadable lock", "--role", "review")
        tok = self.start(tid, "--role", "review")
        ed = self.priv / "exec"; ed.mkdir(parents=True, exist_ok=True)
        eid = "unread0012345678"
        lp = ed / f"{eid}.lock"
        os.symlink(self.tmp / "nonexistent-target", lp)  # リンクは読取不能（生存確認不能）
        with mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)}):
            self.assertEqual(clcore.exec_liveness(eid), "unreadable")
            self.assertTrue(clcore.is_exec_alive(eid))
            clcore.journal_write("begin", eid, {"exec_id": eid, "ledger_id": self.data()["ledger_id"],
                                                "task": tid, "generation": 1, "cli": "codex", "role": "review"})
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-text", "must not complete").returncode, 3)
        self.add("bak trigger")
        self.ledger_file.write_bytes(b"{broken")
        self.assertEqual(self.led("restore", "--from-backup").returncode, 3)  # 確認不能の実行中は restore 拒否

    def test_r4_p0_01_version_rechecks_file_identity_before_saving(self):
        sys.path.insert(0, str(SCRIPTS)); import roles as R
        self.sim_cli(version="v1"); self.allow3("review")
        p = self.bin / "codex"
        env = dict(os.environ, CHRONOS_PRIVATE_DIR=str(self.priv), PYTHONDONTWRITEBYTECODE="1", **self.env)
        real_probe = R.probe_version
        def tamper_during_probe(path, **kw):
            res = real_probe(path, **kw)
            st = os.stat(p)
            data = p.read_bytes().replace(b"v1", b"v9")
            p.write_bytes(data)
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
            return res
        ns = types.SimpleNamespace(cli="codex")
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(R, "probe_version", tamper_during_probe):
                with self.assertRaises(clcore.ChronosError) as cm:
                    R.cmd_version(ns)
        self.assertEqual(cm.exception.code, 1)
        self.assertEqual(self.settings()["cli"]["codex"]["version"], "v1")

    def test_r4_p0_01_cmd_exec_detects_surviving_descendant_and_keeps_lock(self):
        sys.path.insert(0, str(SCRIPTS)); import roles as R
        self.sim_cli(stdout="SECRET-DESC\n"); self.allow3("review")
        tid, tok = self.running_task("review")
        env = dict(os.environ, CHRONOS_PRIVATE_DIR=str(self.priv), PYTHONDONTWRITEBYTECODE="1", **self.env)
        real_lv = clcore.exec_liveness
        ns = types.SimpleNamespace(cli="codex", role="review", task=tid, token=tok, prompt_file=str(self.pf), timeout=10)
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(clcore, "exec_liveness", return_value="alive"):
                with self.assertRaises(clcore.ChronosError) as cm:
                    R.cmd_exec(ns)
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(self.task(tid)["status"], "unknown")
        self.assertTrue(list((self.priv / "exec").glob("*.lock")))  # ロックファイルを削除せず保持する


class R4P001DeclarativeSim(ExecBase):
    def test_r4_p0_01_sim_rejects_shell_script_with_marker_and_indirect_exec(self):
        pwn = self.tmp / "pwned"
        (self.bin / "codex").write_text(f"#!/bin/sh\n{SIM}\ntouch {pwn}\necho v9\n")
        (self.bin / "codex").chmod(0o755)
        self.assertEqual(self.roles("allow", "codex", "--tier", "2").returncode, 1)
        self.assertEqual(self.roles("allow", "codex", "--tier", "3", "--roles", "review",
                                    "--ack-external-send", "--ack-billing").returncode, 1)
        self.assertEqual(self.roles("version", "codex").returncode, 1)
        self.assertFalse(pwn.exists())  # シェル処理は1回も起動されない

    def test_r4_p0_01_sim_rejects_unknown_keys_and_protected_paths(self):
        bad_specs = [
            {"format": "chronos-sim-cli-1", "cmd": "id"},
            {"format": "chronos-sim-cli-1", "signal_file": str(self.priv / "ledger.json")},
            {"format": "chronos-sim-cli-1", "mark_file": "/etc/passwd"},
            {"format": "chronos-sim-cli-1", "delay": -1},
            {"format": "chronos-sim-cli-1", "rc": "0"},
            {"format": "wrong-format"},
        ]
        for spec in bad_specs:
            with self.subTest(spec):
                (self.bin / "codex").write_text(json.dumps(spec))
                self.assertEqual(self.roles("allow", "codex", "--tier", "2").returncode, 1)

    def test_r4_p0_01_sim_worker_runs_with_empty_env(self):
        sys.path.insert(0, str(SCRIPTS)); import roles as R
        self.sim_cli(stdout="ok\n")
        captured = {}
        real_popen = subprocess.Popen
        def spy_popen(cmd, **kw):
            captured["env"] = kw.get("env")
            captured["start_new_session"] = kw.get("start_new_session")
            return real_popen(cmd, **kw)
        lp = self.tmp / "t.lock"
        with open(lp, "a+") as f, mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv), **self.env}):
            with mock.patch.object(R.subprocess, "Popen", spy_popen):
                proc, prefix = R.spawn_sim_exec(str(self.bin / "codex"), [], f.fileno())
                proc.communicate(input=prefix + "hello", timeout=5)
        self.assertEqual(captured["env"], {})  # PATH・プロキシ・資格情報を含む環境変数を一切継承しない
        self.assertTrue(captured["start_new_session"])


class R4P002RestoreAndForward(ExecBase):
    def test_r4_p0_02_live_exec_blocks_restore_and_lost_exec_id_blocks_reconcile(self):
        self.gated_cli(after_delay=0); self.allow3("review")
        tid, tok = self.running_task("review")
        proc = self.spawn_exec(tid, tok)
        # 生存中に本体台帳を破損させる（.bak には exec_begin 直前の running がある）
        self.ledger_file.write_bytes(b"{corrupt")
        r = self.led_env("restore", "--from-backup")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)  # 生存中の実行中は restore 自体を拒否
        self.assertEqual(self.ledger_file.read_bytes(), b"{corrupt")
        # 親だけ強制終了しロックファイルが失われた状況（end-*.json 無し・ロック missing）
        proc.kill(); proc.wait()
        for lf in (self.priv / "exec").glob("*.lock"):
            lf.unlink()
        self.assertEqual(self.led_env("restore", "--from-backup").returncode, 0)
        rec = self.data()["recovery"]
        self.assertTrue(rec["lost_execs"])  # 消えた実行IDが recovery に永続保持される
        self.assertEqual(self.task(tid)["status"], "unknown")
        # 終了記録の無い実行のロックが欠落している間は、確認なしの reconcile not_done・recovery-ack・start・exec は全て拒否
        self.assertEqual(self.led_env("reconcile", tid, "--outcome", "not_done", "--why", "try clear").returncode, 3)
        self.assertEqual(self.led_env("recovery-ack", "--why", "try ack").returncode, 1)
        self.assertEqual(self.led_env("start", tid).returncode, 1)
        self.assertEqual(len(self.launches()), 1)  # 再送0件

    def test_r4_p0_02_old_replaced_running_history_never_rewinds_latest_done(self):
        self.init(); tid = self.add("finished job")
        tok = self.start(tid)
        # 古い退避台帳には running 状態が残っている
        old_doc = self.data()
        (self.priv / "ledger.replaced-20260101T000000Z.json").write_text(json.dumps(old_doc))
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-text", "confirmed completion proof").returncode, 0)
        self.add("bak trigger")  # .bak に done の世代を入れる
        self.ledger_file.write_bytes(b"{broken")
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(tid)["status"], "done")  # 古い退避状態で確定済み done を巻き戻さない

    def test_r4_p0_02_import_rejects_mismatched_exec_outcome_and_approval_rewind(self):
        sys.path.insert(0, str(SCRIPTS)); import ledger as L
        self.sim_cli(stdout="ok\n"); self.allow3("review")
        tid, tok = self.running_task("review")
        self.assertEqual(self.exec_cli("codex", "review", tid, tok, self.pf).returncode, 0)
        exp = self.tmp / "exp.json"; self.assertEqual(self.led_env("export", "--out", str(exp)).returncode, 0)
        doc = json.loads(exp.read_text()); doc.pop("sha256")
        for h in doc["ledger"]["tasks"][0]["history"]:
            if h.get("kind") == "exec_end":
                h["outcome"] = "failed"  # 確定結果を改変
        doc["sha256"] = hashlib.sha256(L.canon(doc).encode()).hexdigest()
        bad = self.tmp / "bad-outcome.json"; bad.write_text(json.dumps(doc))
        self.assertEqual(self.led_env("import", str(bad), "--replace").returncode, 1)


class R4P003EvidenceRegOp(Base):
    def test_r4_p0_03_reg_op_distinguishes_created_only_vs_committing(self):
        self.init(); a = self.add("created only"); b = self.add("committing")
        self.add("bak trigger")
        lid = self.data()["ledger_id"]
        ed = self.priv / "evidence"; ed.mkdir(exist_ok=True)
        (ed / f"{a}-orphan.txt").write_text("orphan\n")
        (ed / f"{b}-maybe.txt").write_text("maybe\n")
        with mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)}):
            clcore.reg_write("opaaa11111111111", {"op": "opaaa11111111111", "task": a, "ledger_id": lid,
                                                  "state": "created", "artifacts": [f"{a}-orphan.txt"], "at": "t"}, new=True)
            clcore.reg_write("opbbb22222222222", {"op": "opbbb22222222222", "task": b, "ledger_id": lid,
                                                  "state": "committing", "artifacts": [f"{b}-maybe.txt"], "at": "t"}, new=True)
        d = self.data(); d["schema"] = 99  # 行は完全だがスキーマ破損
        self.ledger_file.write_text(json.dumps(d))
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(a)["status"], "ready")    # 保存しただけ（created）は隔離しない
        self.assertEqual(self.task(b)["status"], "unknown")  # 台帳置換の結果不明（committing）は隔離する
        self.assertTrue(any("evidence_op_committing" in h.get("why", "") for h in self.task(b)["history"]))


class R4P004MultiApprovalsAndRestore(ExecBase):
    def fail_three(self, tid):
        for i in range(3):
            tk = self.start(tid, "--role", "implement")
            self.assertEqual(self.led("fail", tid, "--token", tk, "--why", f"f{i}").returncode, 0)
            if i < 2:
                self.assertEqual(self.led("retry", tid).returncode, 0)

    def test_r4_p0_04_old_approval_A_is_revoked_when_starting_with_B(self):
        self.init(); tid = self.add("multi grant", "--role", "implement")
        self.fail_three(tid)
        self.assertEqual(self.led("retry", tid, "--new-approach", "method A").returncode, 0)
        tk = self.start(tid, "--new-approach", "method B")  # 明示的な別方式Bで開始 → Aも失効する
        self.assertEqual(self.led("wait", tid, "--token", tk).returncode, 0)
        self.assertEqual(self.led("retry", tid).returncode, 0)
        r = self.led("start", tid)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)  # 古い承認Aの持越しは0件
        self.assertEqual(self.task(tid)["status"], "ready")

    def test_r4_p0_04_restore_preserves_attempts_and_revokes_approvals(self):
        self.init(); tid = self.add("restore attempts", "--role", "implement")
        self.fail_three(tid)
        self.assertEqual(self.led("retry", tid, "--new-approach", "method A").returncode, 0)
        self.start(tid)  # 現行で承認Aを消費（.bak には未消費のAが残る）
        self.ledger_file.write_bytes(b"{broken")
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(tid)["attempts"], 3)  # 失敗回数が巻き戻らない
        for t in self.data()["tasks"]:
            if t["status"] == "unknown":
                self.assertEqual(self.led("reconcile", t["id"], "--outcome", "not_done", "--why", "結果物が無いことを確認した").returncode, 0)
        self.assertEqual(self.led("recovery-ack", "--why", "結果物を確認して照合済み").returncode, 0)
        r = self.led("start", tid)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)  # 復旧をまたいで未消費承認Aが復活しない


class R4P006SameLedgerReimport(Base):
    def test_r4_p0_06_same_ledger_reimport_preserves_original_external_evidence_protection(self):
        self.init(); tid = self.add("ext ev")
        tok = self.start(tid)
        ext = self.tmp / "original-external.txt"
        ext.write_text("do not overwrite me\n", encoding="utf-8")
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(ext)).returncode, 0)
        exp = self.tmp / "e.json"
        self.assertEqual(self.led("export", "--out", str(exp)).returncode, 0)
        doc = json.loads(exp.read_text())
        self.assertEqual(doc["ledger"]["tasks"][0]["evidence"][0]["path"], "external/original-external.txt")
        self.assertEqual(self.led("import", str(exp), "--replace").returncode, 0)
        # 同一台帳への再取込後も、元の外部証拠パスと登録IDが保持され保護される
        ev = self.task(tid)["evidence"][0]
        self.assertEqual(ev["path"], str(ext.resolve()))
        self.assertTrue(ev.get("op"))
        r = self.led("export", "--out", str(ext))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(ext.read_text(encoding="utf-8"), "do not overwrite me\n")


class R4P101SharedExecBudget(ExecBase):
    def test_r4_p1_01_exec_prelaunch_lock_waits_share_one_budget(self):
        sys.path.insert(0, str(SCRIPTS)); import roles as R
        self.sim_cli(stdout="ok\n"); self.allow3("review")
        tid, tok = self.running_task("review")
        deadlines = []
        real_budget = clcore.command_budget
        from contextlib import contextmanager
        @contextmanager
        def spy_budget(*a, **k):
            with real_budget(*a, **k):
                deadlines.append(clcore._BUDGET_DEADLINE)
                yield
        env = dict(os.environ, CHRONOS_PRIVATE_DIR=str(self.priv), PYTHONDONTWRITEBYTECODE="1", **self.env)
        ns = types.SimpleNamespace(cli="codex", role="review", task=tid, token=tok, prompt_file=str(self.pf), timeout=10)
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(clcore, "command_budget", spy_budget):
                rc = R.cmd_exec(ns)
        self.assertEqual(rc, 0)
        # 起動前区間は1つの共有期限、結果確定区間は1つの別期限（合計2回までで起動前が分割されない）
        self.assertEqual(len(deadlines), 2, deadlines)


# ====================================================================== 事前監査 PRE-G01〜G10
def _export_doc(tmp, name, ledger):
    doc = {"format": "chronos-export-1", "exported": "x", "ledger": ledger, "evidence_meta": []}
    doc["sha256"] = hashlib.sha256(json.dumps(
        doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    p = tmp / name
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p


def _open_exec_row(gen=1, eid="cafebabe12345678"):
    return {"at": "2026-12-30T00:00:00+00:00", "rev": 1, "from": "running", "to": "running",
            "by": "roles.exec", "why": "exec_begin", "kind": "exec_begin", "exec_id": eid,
            "generation": gen, "epoch": 0}


class PreG01ImportBak(Base):
    def test_pre_g01_empty_import_corrupt_restore_keeps_done(self):
        self.init()
        tid = self.add("important work")
        tok = self.start(tid)
        self.assertEqual(self.led("done", tid, "--token", tok,
                                  "--evidence-text", "completed evidence body").returncode, 0)
        exp = self.tmp / "exp.json"
        self.assertEqual(self.led("export", "--out", str(exp)).returncode, 0)
        dst = self.tmp / "dst"
        self.assertEqual(run("ledger.py", "init", private=dst).returncode, 0)
        self.assertEqual(run("ledger.py", "import", str(exp), private=dst).returncode, 0)
        (dst / "ledger.json").write_bytes(b"{corrupt")
        self.assertEqual(run("ledger.py", "restore", "--from-backup", private=dst).returncode, 0)
        tasks = json.loads((dst / "ledger.json").read_text())["tasks"]
        self.assertEqual([(t["id"], t["status"]) for t in tasks], [(tid, "done")])  # done が消えない
        self.assertEqual(run("ledger.py", "recovery-ack", "--why", "checked everything",
                             private=dst).returncode, 0)
        self.assertEqual(run("ledger.py", "add", "important work", private=dst).returncode, 1)

    def test_pre_g01_replace_import_corrupt_restore_keeps_attempts(self):
        self.init()
        tid = self.add("flaky work")
        tok = self.start(tid)
        self.assertEqual(self.led("fail", tid, "--token", tok, "--why", "first").returncode, 0)
        dst = self.tmp / "dst"
        shutil.copytree(self.priv, dst)  # attempts=1 時点の複製
        for why in ("second", "third"):
            self.assertEqual(self.led("retry", tid).returncode, 0)
            tok = self.start(tid)
            self.assertEqual(self.led("fail", tid, "--token", tok, "--why", why).returncode, 0)
        self.assertEqual(self.task(tid)["attempts"], 3)
        exp = self.tmp / "exp.json"
        self.assertEqual(self.led("export", "--out", str(exp)).returncode, 0)
        self.assertEqual(run("ledger.py", "import", str(exp), "--replace", private=dst).returncode, 0)
        (dst / "ledger.json").write_bytes(b"{corrupt")
        self.assertEqual(run("ledger.py", "restore", "--from-backup", private=dst).returncode, 0)
        t = json.loads((dst / "ledger.json").read_text())["tasks"][0]
        self.assertEqual((t["status"], t["attempts"]), ("failed", 3))  # 試行回数が巻き戻らない
        self.assertEqual(run("ledger.py", "recovery-ack", "--why", "checked everything",
                             private=dst).returncode, 0)
        self.assertEqual(run("ledger.py", "retry", tid, private=dst).returncode, 1)  # 新方式なし再試行不可


class PreG02ConfirmEnded(Base):
    def make_unknown_open(self):
        self.init()
        tid = self.add("exec work")
        self.start(tid)
        d = self.data()
        t = d["tasks"][0]
        t["history"].append({**_open_exec_row(gen=t["generation"], eid="deadbeef12345678"),
                             "ledger_id": d["ledger_id"]})
        t["status"] = "unknown"; t["lease"] = None
        self.ledger_file.write_text(json.dumps(d))
        ex = self.priv / "exec"; ex.mkdir(exist_ok=True)
        (ex / "begin-deadbeef12345678.json").write_text(json.dumps(
            {"exec_id": "deadbeef12345678", "ledger_id": d["ledger_id"], "epoch": 0,
             "task": tid, "generation": t["generation"], "cli": "codex", "role": "review",
             "at": "2026-12-30T00:00:00+00:00"}))
        return tid

    def test_pre_g02_reconcile_not_done_confirmed_then_start(self):
        tid = self.make_unknown_open()
        # GP-05: 外部実行を伴う not_done は、終了確認に加えて操作未成立の根拠と確認者が必要
        r = self.led("reconcile", tid, "--outcome", "not_done", "--confirm-exec-ended",
                     "--why", "confirmed process ended")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(self.task(tid)["status"], "unknown")
        r = self.led("reconcile", tid, "--outcome", "not_done", "--confirm-exec-ended",
                     "--why", "confirmed process ended", "--confirmed-by", "reviewer-1",
                     "--evidence-text", "provider console shows no request")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.priv / "exec" / "end-deadbeef12345678.json").exists())
        self.assertEqual(self.led("start", tid).returncode, 0)  # 永久拒否にならない

    def test_pre_g02_reconcile_done_confirmed_not_stuck(self):
        tid = self.make_unknown_open()
        r = self.led("reconcile", tid, "--outcome", "done", "--confirm-exec-ended",
                     "--why", "confirmed process ended", "--evidence-text", "result evidence body")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.task(tid)["status"], "done")
        r = self.led("start", tid)
        self.assertNotIn("終了記録の無い", r.stderr)

    def test_pre_g02_cancel_confirmed_then_readd_start(self):
        tid = self.make_unknown_open()
        r = self.led("cancel", tid, "--confirm-exec-ended", "--why", "confirmed process ended")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.task(tid)["status"], "cancelled")
        tid2 = self.add("exec work", "--again")
        self.assertEqual(self.led("start", tid2).returncode, 0)


class PreG03ImportOpenExec(Base):
    def crafted(self, status):
        src = self.tmp / f"src-{status}"
        run("ledger.py", "init", private=src)
        r = run("ledger.py", "add", "open work", "--json", private=src)
        tid = json.loads(r.stdout)["task"]["id"]
        d = json.loads((src / "ledger.json").read_text())
        t = d["tasks"][0]
        t["status"] = status; t["generation"] = 1
        if status == "failed":
            t["attempts"] = 1
        if status == "waiting":
            t["handoff"] = {"id": "abcd1234abcd1234", "generation": 1, "token_sha256": None,
                            "path": "handoff/handoff-abcd1234abcd1234.md"}
        t["history"].append({**_open_exec_row(), "ledger_id": d["ledger_id"]})
        return tid, _export_doc(self.tmp, f"exp-{status}.json", d)

    def assert_quarantined(self, priv, tid):
        d = json.loads((priv / "ledger.json").read_text())
        t = [x for x in d["tasks"] if x["id"] == tid][0]
        self.assertEqual(t["status"], "unknown")
        self.assertTrue(d["recovery"]["pending"])
        self.assertIn(tid, d["recovery"]["quarantined"])
        self.assertNotEqual(run("ledger.py", "done", tid, "--manual-confirm", "--why", "manual result",
                                "--evidence-text", "result evidence body", private=priv).returncode, 0)
        self.assertNotEqual(run("ledger.py", "retry", tid, private=priv).returncode, 0)
        self.assertNotEqual(run("ledger.py", "start", tid, private=priv).returncode, 0)

    def test_pre_g03_import_open_exec_quarantined_empty_and_replace(self):
        for status in ("waiting", "failed", "ready"):
            with self.subTest(status=status, mode="empty"):
                tid, exp = self.crafted(status)
                dst = self.tmp / f"dst-empty-{status}"
                run("ledger.py", "init", private=dst)
                self.assertEqual(run("ledger.py", "import", str(exp), private=dst).returncode, 0)
                self.assert_quarantined(dst, tid)
            with self.subTest(status=status, mode="replace"):
                # 同一台帳の続きとして --replace 取り込み（base は ready）
                priv = self.tmp / f"dst-replace-{status}"
                run("ledger.py", "init", private=priv)
                r = run("ledger.py", "add", "open work", "--json", private=priv)
                tid = json.loads(r.stdout)["task"]["id"]
                d = json.loads((priv / "ledger.json").read_text())
                t = d["tasks"][0]
                t["status"] = status; t["generation"] = 1
                if status == "failed":
                    t["attempts"] = 1
                if status == "waiting":
                    t["handoff"] = {"id": "abcd1234abcd1234", "generation": 1, "token_sha256": None,
                                    "path": "handoff/handoff-abcd1234abcd1234.md"}
                t["history"].append({**_open_exec_row(), "ledger_id": d["ledger_id"]})
                exp = _export_doc(self.tmp, f"exp-replace-{status}.json", d)
                self.assertEqual(run("ledger.py", "import", str(exp), "--replace",
                                     private=priv).returncode, 0)
                self.assert_quarantined(priv, tid)


class PreG04CompareDist(Base):
    def test_pre_g04_compare_dist_git_with_ignored_secret_is_ng(self):
        root = self.make_root(with_tests=True)
        dist = self.tmp / "dist"
        shutil.copytree(root, dist)
        git(dist, "init", "-q")
        (dist / "private").mkdir()
        (dist / "private" / "ledger.json").write_text('{"secret":"x"}')
        r = run("check_public.py", "--tree", root, "--worktree", "--compare-dist", dist, root=root)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("private/ledger.json", r.stdout)

    def test_pre_g04_compare_dist_extra_file_is_ng(self):
        root = self.make_root(with_tests=True)
        dist = self.tmp / "dist2"
        shutil.copytree(root, dist)
        (dist / "extra.txt").write_text("extra\n")
        r = run("check_public.py", "--tree", root, "--worktree", "--compare-dist", dist, root=root)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("extra.txt", r.stdout)


class PreG05SpecSwap(ExecBase):
    def test_pre_g05_swap_after_final_check_not_executed(self):
        sys.path.insert(0, str(SCRIPTS)); import roles as R
        sig = self.tmp / "swapped-signal"
        self.sim_cli(stdout="A-approved\n"); self.allow3("review")
        tid, tok = self.running_task("review")
        orig = R._ledger_launch_check
        def swap(L, bound, a, name):
            (self.bin / "codex").write_text(json.dumps(
                {"format": "chronos-sim-cli-1", "version": "v1", "stdout": "B-swapped\n",
                 "signal_file": str(sig)}))
            return orig(L, bound, a, name)
        ns = types.SimpleNamespace(cli="codex", role="review", task=tid, token=tok,
                                   prompt_file=str(self.pf), timeout=10)
        env = dict(os.environ, CHRONOS_PRIVATE_DIR=str(self.priv), **self.env)
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(R, "_ledger_launch_check", swap):
                with self.assertRaises(Exception):
                    R.cmd_exec(ns)
        self.assertFalse(sig.exists())  # 差し替え後仕様は実行されない

    def test_pre_g05_swap_during_version_probe_not_saved(self):
        sys.path.insert(0, str(SCRIPTS)); import roles as R
        self.sim_spec("codex", version="vA", stdout="ok\n")
        orig = R.probe_version
        def swap_probe(path, expect_sha=None):
            (self.bin / "codex").write_text(json.dumps(
                {"format": "chronos-sim-cli-1", "version": "vB", "stdout": "ok\n"}))
            try:
                return orig(path, expect_sha=expect_sha)
            finally:
                (self.bin / "codex").write_text(json.dumps(
                    {"format": "chronos-sim-cli-1", "version": "vA", "stdout": "ok\n",
                     "mark_file": str(self.mark)}))
        ns = types.SimpleNamespace(cli="codex", tier=3, roles="review",
                                   ack_external_send=True, ack_billing=True)
        env = dict(os.environ, CHRONOS_PRIVATE_DIR=str(self.priv), **self.env)
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(R, "probe_version", swap_probe):
                with self.assertRaises(Exception):
                    R.cmd_allow(ns)
        settings = self.priv / "settings.json"
        if settings.exists():
            self.assertNotIn("vB", settings.read_text())  # 別仕様のversionを保存しない


class PreG06SimPaths(ExecBase):
    def test_pre_g06_signal_existing_file_not_truncated(self):
        victim = self.tmp / "victim.txt"; victim.write_text("important tmp content")
        self.sim_cli(stdout="ok\n", signal_file=str(victim)); self.allow3("review")
        tid, tok = self.running_task("review")
        r = self.exec_cli("codex", "review", tid, tok, self.pf)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(victim.read_text(), "important tmp content")

    def test_pre_g06_mark_existing_non_mark_file_refused(self):
        victim = self.tmp / "victim2.txt"; victim.write_text("important tmp content\n")
        self.sim_spec("codex", mark=False, version="v1", stdout="ok\n", mark_file=str(victim))
        r = self.roles("allow", "codex", "--tier", "3", "--roles", "review",
                       "--ack-external-send", "--ack-billing")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(victim.read_text(), "important tmp content\n")

    def test_pre_g06_sim_paths_inside_private_refused(self):
        custom = self.priv / "custom.txt"; custom.write_text("private body\n")
        other = self.bin / "claude"
        other.write_text(json.dumps({"format": "chronos-sim-cli-1", "version": "v1"}))
        for fields in ({"mark_file": str(custom)}, {"signal_file": str(other)}):
            with self.subTest(fields=fields):
                self.sim_spec("codex", mark=False, version="v1", stdout="ok\n", **fields)
                r = self.roles("allow", "codex", "--tier", "3", "--roles", "review",
                               "--ack-external-send", "--ack-billing")
                self.assertEqual(r.returncode, 1)
        self.assertEqual(custom.read_text(), "private body\n")
        self.assertIn("chronos-sim-cli-1", other.read_text())


class PreG07Protected(ExecBase):
    def test_pre_g07_export_evidence_prompt_protected(self):
        self.led_env("init")
        root = self.make_root()
        readme_before = (root / "README.md").read_bytes()
        for target in (root / "README.md", root / "AGENTS.md",
                       self.priv / "sim-bin" / "codex", self.priv / "custom.txt"):
            with self.subTest(target=str(target)):
                r = run("ledger.py", "export", "--out", str(target), private=self.priv, root=root)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((root / "README.md").read_bytes(), readme_before)
        custom = self.priv / "custom.txt"; custom.write_text("private secret body")
        tid, tok = self.running_task("review")
        for ev in (custom, root / "README.md"):
            with self.subTest(evidence=str(ev)):
                r = run("ledger.py", "done", tid, "--token", tok, "--evidence-file", str(ev),
                        private=self.priv, env=self.env, root=root)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.sim_cli(stdout="ok\n"); self.allow3("review")
        tid2, tok2 = self.running_task("review", title="prompt work")
        for pf in (custom, root / "README.md"):
            with self.subTest(prompt=str(pf)):
                r = run("roles.py", "exec", "codex", "--role", "review", "--task", tid2,
                        "--token", tok2, "--prompt-file", str(pf),
                        private=self.priv, env=self.env, root=root)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse(any(h.get("kind") == "exec_begin" for h in self.task(tid2)["history"]))


class PreG08RecoveryUnion(Base):
    def test_pre_g08_import_keeps_lost_execs_and_tasks(self):
        self.init()
        tid = self.add("pending work")
        d = self.data()
        d["tasks"][0]["status"] = "unknown"
        d["recovery"] = {"pending": True, "at": "x", "restored_revision": 0, "quarantined": [tid],
                         "reconciled": [], "lost_execs": ["lostexec123456"],
                         "lost_tasks": ["losttask123"]}
        self.ledger_file.write_text(json.dumps(d))
        exp = self.tmp / "exp.json"
        self.assertEqual(self.led("export", "--out", str(exp)).returncode, 0)
        self.assertEqual(self.led("import", str(exp), "--replace").returncode, 0)
        rec = self.data()["recovery"]
        self.assertEqual(rec["lost_execs"], ["lostexec123456"])
        self.assertEqual(rec["lost_tasks"], ["losttask123"])
        self.assertIn(tid, rec["quarantined"])
        self.assertEqual(self.led("reconcile", tid, "--outcome", "not_done",
                                  "--why", "checked result").returncode, 0)
        # lost_exec が生存中なら recovery-ack は拒否される（生存確認対象から外れていない）
        import fcntl
        ex = self.priv / "exec"; ex.mkdir(exist_ok=True)
        with open(ex / "lostexec123456.lock", "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r = self.led("recovery-ack", "--why", "checked everything")
            self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        # 台帳へ戻らなかった消失作業は、個別の本人確認（--confirm-lost-task）なしには解除できない（G-2）
        self.assertEqual(self.led("recovery-ack", "--why", "checked everything").returncode, 1)
        self.assertEqual(self.led("recovery-ack", "--why", "checked everything",
                                  "--confirm-lost-task", "losttask123").returncode, 0)
        self.assertEqual(self.data()["recovery"]["lost_execs"], ["lostexec123456"])


class PreG09HistoryTypes(Base):
    def test_pre_g09_history_type_confusion_import_refused(self):
        mutations = {
            "na_for_gen_bool": {"na_id": "grant1234567890", "na_key": "k", "na_attempts": 3,
                                "na_for_gen": True},
            "na_attempts_bool": {"na_id": "grant1234567890", "na_key": "k", "na_attempts": True,
                                 "na_for_gen": 1},
            "exec_id_list": {"kind": "exec_begin", "exec_id": [], "generation": 1},
            "exec_end_id_list": {"kind": "exec_end", "exec_id": [], "generation": 0},
            "na_id_list": {"na_id": []},
            "na_revoked_str": {"na_revoked": "grant1234567890"},
            "generation_str": {"kind": "exec_begin", "exec_id": "abcd1234abcd1234",
                               "generation": "1"},
            "stale_str": {"kind": "exec_end", "exec_id": "abcd1234abcd1234", "stale": "yes"},
        }
        for label, extra in mutations.items():
            with self.subTest(label=label):
                src = self.tmp / f"src-{label}"
                run("ledger.py", "init", private=src)
                run("ledger.py", "add", "type work", private=src)
                d = json.loads((src / "ledger.json").read_text())
                d["tasks"][0]["history"].append({"at": "x", "to": "ready", **extra})
                exp = _export_doc(self.tmp, f"exp-{label}.json", d)
                dst = self.tmp / f"dst-{label}"
                run("ledger.py", "init", private=dst)
                r = run("ledger.py", "import", str(exp), private=dst)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)


class PreG10GitEnv(Base):
    def test_pre_g10_git_env_does_not_bypass_index_check(self):
        root = self.make_root(with_tests=True, git=True)
        git(root, "add", "-A")
        clean_index = self.tmp / "clean-index"
        shutil.copyfile(root / ".git" / "index", clean_index)
        (root / "private").mkdir()
        (root / "private" / "ledger.json").write_text('{"x":1}')
        git(root, "add", "-f", "private/ledger.json")
        r = run("check_public.py", "--tree", root, "--release", root=root,
                env={"GIT_INDEX_FILE": str(clean_index), "GIT_DIR": str(self.tmp / "elsewhere")})
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("private/ledger.json", r.stdout)


if __name__ == "__main__":
    unittest.main()
