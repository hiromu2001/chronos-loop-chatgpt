"""事前監査6（Astra第6回レビュー前）の反例回帰テスト。

P0-1: 確定印前（pending）の確定行が、無関係な次の書き込みで確定扱いになる（再現A/B/C）
P1-1: 確定印の書込み失敗が握りつぶされ done が終了コード0で返る
P0-2/P1-2: 確定記録の破損・欠落で waiting 経由の失敗回数上限を迂回できる
P1-3: 証拠 eid の重複すり替えが import を通る
P2: running 復旧時の attempts 二重計上／公開検査に確定記録名
個人情報・外部送信・課金は含まない。
"""
import json, os, sys, unittest
from unittest import mock
from helpers import REPO, SCRIPTS
from test_rereview5 import G5Base, canon_sha

sys.path.insert(0, str(SCRIPTS))
import clcore  # noqa: E402
import ledger as L  # noqa: E402


class Fault(G5Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)})
        p.start(); self.addCleanup(p.stop)

    def fail_ledger_replace(self, argv):
        """確定記録の先行更新後・台帳置換前に I/O エラーにして CLI を同一プロセスで実行する。終了コードを返す。"""
        real = os.replace
        def boom(src, dst, *a, **k):
            if str(dst) == str(self.ledger_file):
                raise OSError("injected EIO")
            return real(src, dst, *a, **k)
        with mock.patch("clcore.os.replace", boom), mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            return L.main(argv)

    def settled(self):
        return json.loads((self.priv / "settled.json").read_text(encoding="utf-8"))


class P01PendingFinalNotPromoted(Fault):
    def test_repro_a_failed_done_then_unrelated_write_does_not_resurrect_done(self):
        self.init(); tid = self.add("repro a")
        tok = self.start(tid)
        rc = self.fail_ledger_replace(["done", tid, "--token", tok, "--evidence-text", "confirmed completion proof"])
        self.assertEqual(rc, 5)
        self.assertEqual(self.task(tid)["status"], "running")          # 台帳は置換されていない
        s = self.settled()
        self.assertIn("pending_rev", s)                                # 確定印前
        self.add("unrelated write")                                    # 無関係な書き込み（成功）
        s = self.settled()
        self.assertNotIn("pending_rev", s)
        self.assertIsNone(s["tasks"][tid].get("final"))                # 台帳が載せなかった確定行は残らない
        self.corrupt()
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertNotEqual(self.task(tid)["status"], "done")          # 証拠の無い done が蘇らない
        self.assertEqual(self.task(tid)["status"], "unknown")
        self.assertEqual(self.led("verify").returncode, 0)             # 証拠欠落(MISSING)の done が存在しない

    def test_repro_b_failed_cancel_does_not_overwrite_later_done(self):
        self.init(); tid = self.add("repro b")
        rc = self.fail_ledger_replace(["cancel", tid, "--why", "cancel that fails to persist"])
        self.assertEqual(rc, 5)
        self.assertEqual(self.task(tid)["status"], "ready")
        self.assertEqual(self.settled()["tasks"][tid]["final"]["status"], "cancelled")  # pending の確定行
        tok = self.start(tid)
        r = self.led("done", tid, "--token", tok, "--evidence-text", "confirmed completion proof")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.settled()["tasks"][tid]["final"]["status"], "done")
        self.corrupt()
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(tid)["status"], "done")             # 成功して返った done が cancelled に消されない

    def test_repro_c_failed_done_then_fail_does_not_become_done(self):
        self.init(); tid = self.add("repro c")
        tok = self.start(tid)
        self.assertEqual(self.fail_ledger_replace(["done", tid, "--token", tok, "--evidence-text", "confirmed completion proof"]), 5)
        r = self.led("fail", tid, "--token", tok, "--why", "really failed")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.task(tid)["status"], "failed")
        self.corrupt()
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertNotEqual(self.task(tid)["status"], "done")
        self.assertGreaterEqual(self.task(tid)["attempts"], 1)

    def test_committed_effect_of_replaced_ledger_is_kept(self):
        """台帳置換は成功したが確定印だけ付かなかった done は、次の書き込みで正しく確定する（取りこぼさない）。"""
        self.init(); tid = self.add("replaced but unstamped")
        tok = self.start(tid)
        with mock.patch("clcore.settled_commit", side_effect=OSError("stamp EIO")), mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            rc = L.main(["done", tid, "--token", tok, "--evidence-text", "confirmed completion proof"])
        self.assertEqual(rc, 5)
        self.assertEqual(self.task(tid)["status"], "done")             # 台帳は done
        self.add("next write")
        self.assertEqual(self.settled()["tasks"][tid]["final"]["status"], "done")
        self.corrupt()
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(tid)["status"], "done")


class P11SettledCommitFailureNotSwallowed(Fault):
    def test_done_returns_code_5_when_stamp_cannot_be_written(self):
        self.init(); tid = self.add("stamp failure")
        tok = self.start(tid)
        with mock.patch("clcore.settled_commit", side_effect=OSError("stamp EIO")), mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            rc = L.main(["done", tid, "--token", tok, "--evidence-text", "confirmed completion proof"])
        self.assertEqual(rc, 5)                                        # 成功(0)として返さない
        # 確定印が付いていないので、復旧は done を確定扱いにせず unknown へ隔離する（再実行を許さない）
        self.corrupt()
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(tid)["status"], "unknown")
        self.assertEqual(self.led("start", tid).returncode, 1)

    def test_write_ledger_raises_code_5_when_settled_unavailable_at_commit(self):
        clcore.init_ledger()
        d = json.loads(self.ledger_file.read_text()); d["revision"] += 1
        real = clcore._settled_read
        calls = {"n": 0}
        def unreadable_second(p):
            calls["n"] += 1
            return real(p) if calls["n"] == 1 else ("unreadable", "injected")
        with mock.patch("clcore._settled_read", unreadable_second):
            with self.assertRaises(clcore.ChronosError) as cm:
                clcore.write_ledger(d)
        self.assertEqual(cm.exception.code, 5)


class P02SettledMissingOrCorrupt(Fault):
    def _check_cap_kept(self):
        tid = self.task_id
        self.corrupt()
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(tid)["status"], "unknown")
        self.assertGreaterEqual(self.task(tid)["attempts"], 3)         # 3回目の失敗を失わない
        self.reconcile_all_unknown()
        self.assertEqual(self.led("recovery-ack", "--why", "結果物を確認して照合済み").returncode, 0)
        r = self.led("start", tid)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)         # 新しい方法なしの再開始は不可
        self.assertIn("新しい方法", r.stdout + r.stderr)

    def test_corrupt_settled_and_ledger_cannot_bypass_waiting_attempt_cap(self):
        self.init(); self.task_id = self.add("cap corrupt", "--role", "implement")
        self.third_fail_via_waiting(self.task_id)
        (self.priv / "settled.json").write_text("{broken")
        self._check_cap_kept()

    def test_missing_settled_and_corrupt_ledger_cannot_bypass_waiting_attempt_cap(self):
        self.init(); self.task_id = self.add("cap missing", "--role", "implement")
        self.third_fail_via_waiting(self.task_id)
        (self.priv / "settled.json").unlink()
        self._check_cap_kept()

    def test_bak_only_import_of_waiting_export_without_settled_is_rejected(self):
        self.init(); tid = self.add("cap import", "--role", "implement")
        exp = self.tmp / "waiting-export.json"
        self.third_fail_via_waiting(tid, exp)
        self.ledger_file.unlink()
        (self.priv / "settled.json").unlink()
        r = self.led("import", str(exp), "--replace")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse(self.ledger_file.exists())                    # 何も書かない
        self.assertFalse((self.priv / "settled.json").exists())
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertGreaterEqual(self.task(tid)["attempts"], 3)

    def test_import_over_healthy_ledger_without_settled_bootstraps_floor_from_ledger(self):
        """旧版からの移行直後（台帳は正常・確定記録なし）。現行台帳から床を作り、その続きでない import は拒否する。"""
        self.init(); tid = self.add("legacy import", "--role", "implement")
        old = self.tmp / "old-export.json"
        self.assertEqual(self.led("export", "--out", str(old)).returncode, 0)
        tok = self.start(tid)
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-text", "confirmed completion proof").returncode, 0)
        (self.priv / "settled.json").unlink()
        r = self.led("import", str(old), "--replace")                  # done を ready へ巻き戻す古い export
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.task(tid)["status"], "done")


class P22AttemptsNotDoubleCounted(Fault):
    def test_restore_after_running_third_fail_counts_exactly_three(self):
        self.init(); tid = self.add("double count")
        self.fail_n(tid, 2)
        self.assertEqual(self.led("retry", tid).returncode, 0)
        tk = self.start(tid)
        self.assertEqual(self.led("fail", tid, "--token", tk, "--why", "f3").returncode, 0)
        self.assertEqual(self.task(tid)["attempts"], 3)
        self.corrupt()
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(tid)["attempts"], 3)                # 4 にならない


class P13EvidenceEidExactMatch(Fault):
    def _done_two(self, a_body, b_body):
        self.init(); tid = self.add("eid swap")
        tok = self.start(tid)
        a = self.evfile("e1.txt", a_body); b = self.evfile("e2.txt", b_body)
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(a), "--evidence-file", str(b)).returncode, 0)
        exp = self.tmp / "swap.json"
        self.assertEqual(self.led("export", "--out", str(exp)).returncode, 0)
        return tid, a, b, exp

    def _swapped(self, exp):
        doc = json.loads(exp.read_text()); doc.pop("sha256")
        evs = doc["ledger"]["tasks"][0]["evidence"]
        evs[1]["eid"] = evs[0]["eid"]                                  # 個数を保ったまま eid2 を eid1 の複製に
        doc["sha256"] = canon_sha(doc)
        bad = self.tmp / "swap-bad.json"; bad.write_text(json.dumps(doc))
        return bad

    def test_duplicate_eid_with_same_content_is_rejected(self):
        tid, a, b, exp = self._done_two("same\n", "same\n")
        before = self.ledger_file.read_bytes()
        r = self.led("import", str(self._swapped(exp)), "--replace")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual({e["path"] for e in self.task(tid)["evidence"]}, {str(a.resolve()), str(b.resolve())})
        self.assertEqual(self.ledger_file.read_bytes(), before)

    def test_duplicate_eid_with_different_content_is_rejected(self):
        tid, a, b, exp = self._done_two("content A\n", "content B\n")
        r = self.led("import", str(self._swapped(exp)), "--replace")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.led("verify", tid).returncode, 0)
        eids = [e["eid"] for e in self.task(tid)["evidence"]]
        self.assertEqual(len(eids), len(set(eids)))

    def test_validate_requires_unique_eid_within_task(self):
        clcore.init_ledger()
        d = json.loads(self.ledger_file.read_text())
        ev = lambda: {"kind": "file", "path": "/x/a", "sha256": "0" * 64, "size": 1, "eid": "abcd1234"}
        t = {"id": "11111111", "key": clcore.make_key("t", None), "title": "t", "domain": None, "role": None, "owner": "chatgpt",
             "status": "ready", "generation": 0, "lease": None, "attempts": 0, "evidence": [ev(), ev()], "note": "", "history": []}
        d["tasks"] = [t]
        with self.assertRaises(ValueError):
            clcore.validate(d)
        t["evidence"][1]["eid"] = "abcd1235"
        clcore.validate(d)

    def test_pop_matching_never_pairs_different_eids_even_if_op_matches(self):
        e = {"eid": "aaaaaaaa", "op": "oooooooo", "sha256": "1" * 64, "size": 3}
        other = {"eid": "bbbbbbbb", "op": "oooooooo", "sha256": "1" * 64, "size": 3}
        self.assertIsNone(clcore.pop_matching_evidence(e, [dict(other)]))
        legacy = {"op": "oooooooo", "sha256": "1" * 64, "size": 3}      # eid の無い旧証拠とは op/内容で対応づく
        self.assertIsNotNone(clcore.pop_matching_evidence(e, [dict(legacy)]))
        self.assertEqual(clcore.pop_matching_evidence(e, [dict(other), dict(e)])["eid"], "aaaaaaaa")


class P25PublicCheckSettledName(Fault):
    def test_settled_json_is_a_denied_file_pattern(self):
        sys.path.insert(0, str(SCRIPTS))
        import check_public
        self.assertIn("settled*.json", check_public.DENY_FILES)


class P21CorruptSettledAsideDoesNotBlockExport(Fault):
    def test_export_works_after_corrupt_settled_was_set_aside(self):
        self.init(); self.add("aside")
        (self.priv / "settled.json").write_text("{broken")
        self.add("write after corruption")                             # 壊れた記録は settled.corrupt-*.json へ退避される
        self.assertTrue(list(self.priv.glob("settled.corrupt-*.json")))
        out = self.tmp / "unrelated-export.json"
        r = self.led("export", "--out", str(out))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)         # 無関係な宛先への export は止まらない
        self.assertTrue(out.exists())
        self.assertNotIn(None, clcore.settled_evidence_paths())


class P24DistEmptyDirectory(unittest.TestCase):
    def test_empty_directory_in_dist_is_ng(self):
        import tempfile
        from pathlib import Path
        sys.path.insert(0, str(SCRIPTS))
        import check_public
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "a").mkdir(); (root / "a" / "f.txt").write_text("x")
            (root / ".git").mkdir()
            self.assertEqual(check_public.find_empty_dirs(root), [])
            (root / "private").mkdir()
            self.assertEqual(check_public.find_empty_dirs(root), ["private"])


if __name__ == "__main__":
    unittest.main()
