"""Astra第5回レビュー（ChatGPT版 G-1〜G-4・小修正）の反例再現テスト。

方針: 各指摘の反例を実際に再現し、確定結果の喪失・失敗回数の迂回・未解決実行の再送・元証拠の上書き・
不正な配布物のPASS が 0 件であることを確認する。個人情報・外部送信・課金は含まない。
"""
import hashlib, json, os, shutil, subprocess, sys, unittest
from pathlib import Path
from unittest import mock
from helpers import Base, REPO, SCRIPTS, run
from test_rereview2 import ExecBase

sys.path.insert(0, str(SCRIPTS))
import clcore  # noqa: E402
import ledger as L  # noqa: E402


def canon_sha(doc):
    return hashlib.sha256(json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class G5Base(Base):
    def corrupt(self, raw=b"{broken"):
        self.ledger_file.write_bytes(raw)

    def settled(self):
        return json.loads((self.priv / "settled.json").read_text(encoding="utf-8"))

    def fail_n(self, tid, n):
        for i in range(n):
            tk = self.start(tid)
            self.assertEqual(self.led("fail", tid, "--token", tk, "--why", f"f{i}").returncode, 0)
            if i < n - 1:
                self.assertEqual(self.led("retry", tid).returncode, 0)

    def third_fail_via_waiting(self, tid, exp=None):
        """2回失敗→3回目をstart→wait→waiting のまま(任意でexport)→fail。"""
        self.fail_n(tid, 2)
        self.assertEqual(self.led("retry", tid).returncode, 0)
        tk = self.start(tid)
        self.assertEqual(self.led("wait", tid, "--token", tk, "--why", "waiting for result").returncode, 0)
        if exp is not None:
            self.assertEqual(self.led("export", "--out", str(exp)).returncode, 0)
        r = self.led("fail", tid, "--token", tk, "--why", "f3")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.task(tid)["attempts"], 3)

    def reconcile_all_unknown(self):
        for t in self.data()["tasks"]:
            if t["status"] == "unknown":
                r = self.led("reconcile", t["id"], "--outcome", "not_done", "--why", "結果物なしを確認した")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


# ====================================================================== G-1 反例A
class G1DoneThenCorruption(G5Base):
    def test_g1_a_done_then_body_corruption_keeps_done_and_original_evidence_protection(self):
        self.init(); tid = self.add("done then corrupt")
        tok = self.start(tid)
        e1 = self.evfile("orig1.txt", "same original body\n"); e2 = self.evfile("orig2.txt", "same original body\n")
        r = self.led("done", tid, "--token", tok, "--evidence-file", str(e1), "--evidence-file", str(e2))
        self.assertEqual(r.returncode, 0, r.stderr)
        # 次の変更の前に本体だけ破損（.bak は running の版）
        self.assertEqual(json.loads(self.led("show", tid, "--json").stdout)["task"]["status"], "done")
        self.corrupt()
        self.assertEqual(json.loads((self.priv / "ledger.json.bak").read_text())["tasks"][0]["status"], "running")
        r = self.led("restore", "--from-backup")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t = self.task(tid)
        self.assertEqual(t["status"], "done")                       # 確定した done を unknown へ戻さない
        self.assertEqual(len(t["evidence"]), 2)                     # 証拠も失わない
        self.assertEqual({e["path"] for e in t["evidence"]}, {str(e1.resolve()), str(e2.resolve())})
        self.assertNotIn(tid, self.data()["recovery"]["quarantined"])
        # 再実行・再開始の余地がない
        self.assertNotEqual(self.led("start", tid).returncode, 0)
        self.assertEqual(self.led("reconcile", tid, "--outcome", "not_done").returncode, 1)
        self.assertEqual(self.led("add", "done then corrupt").returncode, 1)
        # 復旧保留中でも、元証拠をexport先にできない（上書き0件）
        for ev in (e1, e2):
            r = self.led("export", "--out", str(ev))
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertEqual(ev.read_text(), "same original body\n")
        self.assertEqual(self.led("recovery-ack", "--why", "復旧内容を確認した").returncode, 0)
        r = self.led("export", "--out", str(e2))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.led("verify", tid).returncode, 0)

    def test_g1_a_restore_twice_after_done_still_done(self):
        self.init(); tid = self.add("done twice")
        tok = self.start(tid)
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-text", "confirmed completion proof").returncode, 0)
        self.corrupt()
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.corrupt(b"")
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(tid)["status"], "done")

    def test_g1_a_uncommitted_settled_record_is_not_trusted_as_done(self):
        """確定印が付く前（pending）の done は、確定結果として扱わず未確定として隔離する（保守側）。"""
        self.init(); tid = self.add("pending done")
        tok = self.start(tid)
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-text", "confirmed completion proof").returncode, 0)
        s = self.settled()
        s["committed_rev"] = s["tasks"][tid]["final_rev"] - 1
        s["pending_rev"] = s["tasks"][tid]["final_rev"]
        (self.priv / "settled.json").write_text(json.dumps(s))
        self.corrupt()
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(tid)["status"], "unknown")
        self.assertIn(tid, self.data()["recovery"]["quarantined"])
        # 未照合のまま再開始できない
        self.assertEqual(self.led("start", tid).returncode, 1)

    def test_g1_a_missing_or_unreadable_settled_record_quarantines_ready_tasks(self):
        self.init(); tid = self.add("ready task")
        self.add("bak trigger")
        (self.priv / "settled.json").write_text("{not json")
        self.corrupt(b"{x")
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(tid)["status"], "unknown")  # 確定記録を読めない＝未実行を証明できない


# ====================================================================== G-1 反例B / C
class G1WaitingThirdFail(G5Base):
    def test_g1_b_restore_after_waiting_third_fail_keeps_attempt_cap(self):
        self.init(); tid = self.add("waiting third", "--role", "implement")
        self.third_fail_via_waiting(tid)
        bak = json.loads((self.priv / "ledger.json.bak").read_text())
        self.assertEqual((bak["tasks"][0]["status"], bak["tasks"][0]["attempts"]), ("waiting", 2))
        self.corrupt()
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(tid)["attempts"], 3)             # 2回へ戻らない
        self.reconcile_all_unknown()
        self.assertEqual(self.led("recovery-ack", "--why", "結果物を確認して照合済み").returncode, 0)
        r = self.led("start", tid)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)      # 新しい方法なしの再開始は不可
        self.assertIn("新しい方法", r.stdout + r.stderr)

    def test_g1_c_bak_only_import_of_waiting_export_cannot_bypass_cap(self):
        self.init(); tid = self.add("waiting import", "--role", "implement")
        exp = self.tmp / "waiting-export.json"
        self.third_fail_via_waiting(tid, exp)
        # 本体欠落（.bak だけ残る）
        self.ledger_file.unlink()
        r = self.led("import", str(exp), "--replace")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse(self.ledger_file.exists())                 # 何も書かない
        # restore なら回数を保持する
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(tid)["attempts"], 3)

    def test_g1_c_import_with_both_body_and_bak_missing_cannot_bypass_cap(self):
        self.init(); tid = self.add("waiting import 2", "--role", "implement")
        exp = self.tmp / "waiting-export2.json"
        self.third_fail_via_waiting(tid, exp)
        self.ledger_file.unlink(); (self.priv / "ledger.json.bak").unlink()
        r = self.led("import", str(exp))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)

    def test_g1_import_rejects_rewinding_done_even_without_base(self):
        self.init(); tid = self.add("done import")
        exp = self.tmp / "ready-export.json"
        self.assertEqual(self.led("export", "--out", str(exp)).returncode, 0)
        tok = self.start(tid)
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-text", "confirmed completion proof").returncode, 0)
        self.ledger_file.unlink(); (self.priv / "ledger.json.bak").unlink()
        self.assertEqual(self.led("import", str(exp)).returncode, 1)


# ====================================================================== G-2
class G2UnresolvedRecovery(G5Base):
    def test_g2_lost_task_without_row_is_recovered_as_unknown_and_must_be_reconciled(self):
        self.init(); a = self.add("keep a"); b = self.add("lost b")       # .bak には b が無い
        self.corrupt()
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(b)["status"], "unknown")               # 台帳に無かった作業を確定記録から取り戻す
        self.assertIn(b, self.data()["recovery"]["quarantined"])
        self.assertEqual(self.led("recovery-ack", "--why", "全部確認済みです").returncode, 1)
        self.assertEqual(self.led("cancel", b, "--why", "放棄して取消し").returncode, 1)  # 取消しだけでは解除不可
        self.reconcile_all_unknown()
        self.assertEqual(self.led("recovery-ack", "--why", "結果物を確認して照合済み").returncode, 0)

    def test_g2_lost_task_unrecoverable_requires_explicit_per_task_confirmation(self):
        self.init(); a = self.add("keep a"); b = self.add("lost b")
        (self.priv / "settled.json").unlink()                              # 確定記録も無い（行は壊れている）
        d = self.data(); d["schema"] = 99
        for t in d["tasks"]:
            if t["id"] == b:
                t.pop("history")
        self.corrupt(json.dumps(d).encode())
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        rec = self.data()["recovery"]
        self.assertEqual(rec["lost_tasks"], [b])
        r = self.led("recovery-ack", "--why", "確認したつもりです")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.led("recovery-ack", "--why", "確認した", "--confirm-lost-task", b).returncode, 1)  # why が短い
        r = self.led("recovery-ack", "--why", "消失作業を個別に確認した", "--confirm-lost-task", "zzzzzzzz")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)             # 別IDの確認では解除できない
        # 確定記録が無いと ready だった作業も未実行を証明できず隔離される（P0-2）。先に照合する
        self.assertEqual(self.task(a)["status"], "unknown")
        r = self.led("recovery-ack", "--why", "消失作業を個別に確認した", "--confirm-lost-task", b)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)             # 隔離中の a が未照合のままでは解除できない
        self.reconcile_all_unknown()
        r = self.led("recovery-ack", "--why", "消失作業を個別に確認した", "--confirm-lost-task", b)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_g2_second_restore_keeps_unresolved_recovery_info(self):
        self.init(); a = self.add("keep a"); b = self.add("lost b")
        self.corrupt()
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        rec1 = self.data()["recovery"]
        self.assertIn(b, rec1["quarantined"])
        self.corrupt(b"{again")                                            # 解除前にもう一度破損
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        rec2 = self.data()["recovery"]
        self.assertTrue(rec2["pending"])
        self.assertTrue(set(rec1["quarantined"]) <= set(rec2["quarantined"]), (rec1, rec2))
        self.assertEqual(self.task(b)["status"], "unknown")
        self.assertEqual(self.led("recovery-ack", "--why", "照合なしで解除したい").returncode, 1)

    def test_g2_lost_exec_without_end_proof_needs_explicit_confirmation_even_for_final_task(self):
        self.init(); tid = self.add("final with open exec")
        tok = self.start(tid)
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-text", "confirmed completion proof").returncode, 0)
        lid = self.data()["ledger_id"]
        eid = "e0e0e0e0e0e0e0e0"
        ed = self.priv / "exec"; ed.mkdir(exist_ok=True)
        (ed / f"begin-{eid}.json").write_text(json.dumps({"exec_id": eid, "ledger_id": lid, "epoch": 0, "task": tid,
                                                          "generation": 1, "cli": "codex", "role": "review", "at": "2026-01-01T00:00:00+00:00"}))
        self.corrupt()
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)  # ロック欠落(missing)は置換を止めない
        self.assertIn(eid, self.data()["recovery"]["lost_execs"])
        r = self.led("recovery-ack", "--why", "実行の終了を確認した")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)             # 終了証明なし＝明示確認が必要
        r = self.led("recovery-ack", "--why", "実行の終了を確認した", "--confirm-lost-exec", eid)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_g2_unconfirmed_end_record_is_not_end_proof_when_lock_is_lost(self):
        hist = [{"kind": "exec_begin", "exec_id": "e1e1e1e1", "generation": 1},
                {"kind": "exec_end", "exec_id": "e1e1e1e1", "generation": 1, "outcome": "unconfirmed_alive", "liveness": "alive"}]
        with mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)}), \
                mock.patch.object(clcore, "exec_liveness", return_value="missing"), \
                mock.patch.object(clcore, "journal_begin_ids_for_task", return_value={}), \
                mock.patch.object(clcore, "journal_records", return_value=({}, {}, 0)):
            t = {"id": "t1", "history": list(hist)}
            with self.assertRaises(clcore.ChronosError) as cm:
                L.check_no_live_exec(t, strict=True)
            self.assertEqual(cm.exception.code, 3)
            ok = list(hist); ok[1] = dict(ok[1], outcome="timeout", liveness="dead")
            L.check_no_live_exec({"id": "t1", "history": ok}, strict=True)       # 終了確認済みのタイムアウトは通る
            ok2 = list(hist); ok2[1] = dict(ok2[1], exec_ended_confirmed=True)
            L.check_no_live_exec({"id": "t1", "history": ok2}, strict=True)      # 本人の終了確認済みは通る


class ExecG2(ExecBase):
    def test_g2_exec_lock_loss_survives_second_restore(self):
        self.gated_cli(after_delay=0); self.allow3("review")
        tid, tok = self.running_task("review")
        proc = self.spawn_exec(tid, tok)
        proc.kill(); proc.wait()
        for lf in (self.priv / "exec").glob("*.lock"):
            lf.unlink()
        self.ledger_file.write_bytes(b"{c1")
        self.assertEqual(self.led_env("restore", "--from-backup").returncode, 0)
        rec1 = self.data()["recovery"]
        self.assertTrue(rec1["lost_execs"])
        self.ledger_file.write_bytes(b"{c2")                               # 解除前の再破損
        self.assertEqual(self.led_env("restore", "--from-backup").returncode, 0)
        rec2 = self.data()["recovery"]
        self.assertTrue(set(rec1["lost_execs"]) <= set(rec2["lost_execs"]), (rec1, rec2))
        self.assertEqual(self.task(tid)["status"], "unknown")
        # 照合前の再送・解除は0件
        self.assertEqual(self.led_env("recovery-ack", "--why", "照合前に解除したい").returncode, 1)
        self.assertEqual(self.led_env("reconcile", tid, "--outcome", "not_done", "--why", "確認なしで進める").returncode, 3)
        self.assertEqual(self.led_env("start", tid).returncode, 1)
        self.assertEqual(len(self.launches()), 1)
        # 本人が終了を個別確認して照合した後は解除できる
        r = self.led_env("reconcile", tid, "--outcome", "not_done", "--confirm-exec-ended", "--why", "外部処理の終了を確認した")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)  # GP-05: 終了確認だけでは操作未成立の証明にならない
        r = self.led_env("reconcile", tid, "--outcome", "not_done", "--confirm-exec-ended", "--why", "外部処理の終了を確認した",
                         "--confirmed-by", "reviewer-1", "--evidence-text", "provider console shows no request")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.led_env("recovery-ack", "--why", "照合と終了確認が済んだ")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_g2_exec_end_record_carries_end_confirmation(self):
        self.sim_cli(stdout="ok\n"); self.allow3("review")
        tid, tok = self.running_task("review")
        self.assertEqual(self.exec_cli("codex", "review", tid, tok, self.pf).returncode, 0)
        ends = [json.loads(p.read_text()) for p in (self.priv / "exec").glob("end-*.json")]
        self.assertEqual(len(ends), 1)
        self.assertIs(ends[0].get("ended_confirmed"), True)


# ====================================================================== G-3
class G3MultiEvidence(G5Base):
    def test_g3_duplicate_content_evidence_gets_distinct_ids(self):
        self.init(); tid = self.add("dup evidence")
        tok = self.start(tid)
        a = self.evfile("d1.txt", "same\n"); b = self.evfile("d2.txt", "same\n")
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(a), "--evidence-file", str(b)).returncode, 0)
        evs = self.task(tid)["evidence"]
        self.assertEqual(len(evs), 2)
        self.assertEqual(evs[0]["sha256"], evs[1]["sha256"])
        self.assertEqual(evs[0]["op"], evs[1]["op"])
        self.assertTrue(evs[0].get("eid") and evs[1].get("eid"))
        self.assertNotEqual(evs[0]["eid"], evs[1]["eid"])

    def test_g3_import_missing_one_of_duplicate_evidence_is_rejected(self):
        self.init(); tid = self.add("dup evidence import")
        tok = self.start(tid)
        a = self.evfile("d1.txt", "same\n"); b = self.evfile("d2.txt", "same\n")
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(a), "--evidence-file", str(b)).returncode, 0)
        exp = self.tmp / "dup.json"
        self.assertEqual(self.led("export", "--out", str(exp)).returncode, 0)
        doc = json.loads(exp.read_text()); doc.pop("sha256")
        doc["ledger"]["tasks"][0]["evidence"].pop()                       # 片方を欠落（チェックサムは正しく付け直す）
        doc["evidence_meta"].pop()
        doc["sha256"] = canon_sha(doc)
        bad = self.tmp / "dup-bad.json"; bad.write_text(json.dumps(doc))
        r = self.led("import", str(bad), "--replace")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("証拠", r.stdout + r.stderr)
        self.assertEqual(len(self.task(tid)["evidence"]), 2)              # 現行は変わらない

    def test_g3_reimport_keeps_both_original_paths_protected(self):
        self.init(); tid = self.add("dup evidence reimport")
        tok = self.start(tid)
        a = self.evfile("d1.txt", "same\n"); b = self.evfile("d2.txt", "same\n")
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(a), "--evidence-file", str(b)).returncode, 0)
        exp = self.tmp / "dup-ok.json"
        self.assertEqual(self.led("export", "--out", str(exp)).returncode, 0)
        self.assertEqual(self.led("import", str(exp), "--replace").returncode, 0)
        self.assertEqual({e["path"] for e in self.task(tid)["evidence"]}, {str(a.resolve()), str(b.resolve())})
        for ev in (a, b):
            self.assertEqual(self.led("export", "--out", str(ev)).returncode, 1)
            self.assertEqual(ev.read_text(), "same\n")

    def test_g3_restore_import_protect_original_even_when_ledger_lost_the_row(self):
        """台帳（本体も .bak も）が証拠の登録を知らなくても、ローカルの保護記録で元証拠を export 先として拒否する。"""
        self.init(); tid = self.add("protect after loss")
        tok = self.start(tid)
        ext = self.evfile("protect.txt", "protect me\n")
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(ext)).returncode, 0)
        self.corrupt()
        (self.priv / "ledger.json.bak").write_text(json.dumps(  # 古い .bak（登録前）しか無い状況
            {"schema": 2, "ledger_id": self.settled()["ledger_id"], "revision": 1, "epoch": 0,
             "updated": "2026-01-01T00:00:00+00:00", "tasks": []}))
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.led("export", "--out", str(ext)).returncode, 1)
        self.assertEqual(ext.read_text(), "protect me\n")


# ====================================================================== G-4
def git(root, *a):
    return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)


class G4NestedGit(Base):
    def _dist(self, name):
        root = self.make_root(with_tests=True)
        dist = self.tmp / name
        shutil.copytree(root, dist)
        return root, dist

    def test_g4_nested_git_directory_in_dist_is_ng(self):
        root, dist = self._dist("dist-nested")
        (dist / "scripts" / "vendor" / ".git").mkdir(parents=True)
        (dist / "scripts" / "vendor" / ".git" / "extra-secret.txt").write_text("hidden extra\n")
        r = run("check_public.py", "--tree", root, "--worktree", "--compare-dist", dist, root=root)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("scripts/vendor/.git", r.stdout)

    def test_g4_nested_git_file_and_symlink_in_dist_are_ng(self):
        root, dist = self._dist("dist-gitfile")
        (dist / "templates" / ".git").write_text("gitdir: /elsewhere\n")
        (dist / "examples" / "sub").mkdir()
        os.symlink("/nonexistent", dist / "examples" / "sub" / ".git")
        r = run("check_public.py", "--tree", root, "--worktree", "--compare-dist", dist, root=root)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("templates/.git", r.stdout)
        self.assertIn("examples/sub/.git", r.stdout)

    def test_g4_clean_dist_still_passes(self):
        root, dist = self._dist("dist-clean")
        r = run("check_public.py", "--tree", root, "--worktree", "--compare-dist", dist, root=root)
        self.assertEqual(r.returncode, 0, r.stdout)


# ====================================================================== 小修正（模擬signal・説明）
class SimSignalAndDocs(ExecBase):
    def test_existing_empty_signal_file_is_not_reopened(self):
        sig = self.tmp / "empty-signal"; sig.write_text("")
        self.sim_cli(stdout="ok\n", signal_file=str(sig)); self.allow3("review")
        tid, tok = self.running_task("review")
        r = self.exec_cli("codex", "review", tid, tok, self.pf)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(sig.read_text(), "")
        self.assertEqual(self.launches(), [])

    def test_worker_refuses_existing_signal_file_even_if_empty_at_spawn(self):
        sys.path.insert(0, str(SCRIPTS)); import roles as R
        sig = self.tmp / "race-signal"; sig.write_text("")
        spec = {"format": "chronos-sim-cli-1", "signal_file": str(sig), "stdout": "x\n"}
        p = subprocess.run([sys.executable, "-I", "-c", R.SIM_WORKER_CODE], input=json.dumps(spec) + "\n",
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 126, p.stderr)
        self.assertEqual(sig.read_text(), "")

    def test_docs_describe_json_simulation_not_shell_scripts(self):
        for name in ("INSTALL_FOR_CHATGPT.md", "DESIGN_V2.md"):
            text = (REPO / name).read_text(encoding="utf-8")
            self.assertNotIn("標準シェルスクリプト", text, name)
            self.assertIn("chronos-sim-cli-1", text, name)
            self.assertIn("signal_file", text, name)


if __name__ == "__main__":
    unittest.main()
