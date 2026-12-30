"""事前監査6 残件 G1〜G6 の反例再現テスト。

G1: 異常終了した書込みの証拠・実行IDが確定記録に残り、正常な台帳の往復 import が恒久的に拒否される
G2: 確定印前の確定行が import の forward 判定で『確定済み』扱いされる
G3: 壊れた確定記録を作り直す前に退避コピーを残し、読める部分の証拠パスを保護に使う
G4: export の sha が鍵なし自己チェックサムである範囲の文書化
G5: 証拠ID重複で開けない台帳の移行手順の文書化
個人情報・外部送信・課金は含まない。
"""
import json, os, re, sys, unittest
from unittest import mock
from helpers import REPO, SCRIPTS
from test_rereview5 import G5Base, canon_sha
from test_rereview6 import Fault

sys.path.insert(0, str(SCRIPTS))
import clcore  # noqa: E402
import ledger as L  # noqa: E402


class G1AbortedWriteResidue(Fault):
    def test_g1_failed_done_then_retry_done_roundtrips_via_export_import(self):
        self.init(); tid = self.add("g1 repro")
        tok = self.start(tid)
        ev = self.evfile("g1ev.txt", "g1 original body\n")
        self.assertEqual(self.fail_ledger_replace(["done", tid, "--token", tok, "--evidence-file", str(ev)]), 5)
        self.assertEqual(self.task(tid)["status"], "running")
        r = self.led("done", tid, "--token", tok, "--evidence-file", str(ev))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = self.tmp / "g1.export.json"
        self.assertEqual(self.led("export", "--out", str(out)).returncode, 0)
        r = self.led("import", str(out), "--replace")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.task(tid)["status"], "done")
        self.assertEqual(len(self.task(tid)["evidence"]), 1)

    def test_g1_failed_done_residue_is_dropped_but_settled_done_stays_protected(self):
        """失敗書込み由来の証拠は掃除されるが、確定済み done の証拠消失は引き続き拒否される。"""
        self.init(); tid = self.add("g1 keep floor")
        tok = self.start(tid)
        ev = self.evfile("g1b.txt", "g1b body\n")
        self.assertEqual(self.fail_ledger_replace(["done", tid, "--token", tok, "--evidence-file", str(ev)]), 5)
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(ev)).returncode, 0)
        self.assertEqual(len(self.settled()["tasks"][tid]["evidence"]), 1)  # 失敗した書込み由来の証拠は、成功した書き直しで取り除かれる
        self.assertNotIn("base", self.settled())                            # 確定印で基準も外れる
        self.add("later write")
        self.assertEqual(len(self.settled()["tasks"][tid]["evidence"]), 1)
        out = self.tmp / "g1b.export.json"
        self.assertEqual(self.led("export", "--out", str(out)).returncode, 0)
        doc = json.loads(out.read_text()); doc.pop("sha256")
        # 証拠を別内容にすり替えた台帳は（確定済みの証拠が消えるので）拒否される
        e0 = dict(doc["ledger"]["tasks"][0]["evidence"][0])
        e0.update(eid="deadbeef", op="deadbeef", sha256="0" * 64)    # 確定済みの証拠と対応しない別の証拠にすり替える
        doc["ledger"]["tasks"][0]["evidence"] = [e0]
        doc["sha256"] = canon_sha(doc)
        bad = self.tmp / "g1b.bad.json"; bad.write_text(json.dumps(doc))
        r = self.led("import", str(bad), "--replace")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("証拠", r.stdout + r.stderr)

    def test_g1_failed_exec_ids_do_not_block_import(self):
        """未確定書込み由来の実行IDも、台帳が載せていなければ forward 判定の対象外。"""
        self.init(); tid = self.add("g1 exec")
        s = self.settled()
        s["base"] = {"tasks": json.loads(json.dumps(s["tasks"])), "keys": dict(s["keys"])}
        s["tasks"][tid]["execs"] = ["x" + "0" * 15]            # 置換されなかった書込みが残した実行ID
        s["pending_rev"] = self.data()["revision"] + 1
        (self.priv / "settled.json").write_text(json.dumps(s))
        out = self.tmp / "g1c.export.json"
        self.assertEqual(self.led("export", "--out", str(out)).returncode, 0)
        r = self.led("import", str(out), "--replace")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class G2PendingFinalNotSettled(Fault):
    def test_g2_failed_cancel_then_export_import_is_accepted(self):
        self.init(); tid = self.add("g2 repro")
        self.assertEqual(self.fail_ledger_replace(["cancel", tid, "--why", "cancel that fails to persist"]), 5)
        self.assertEqual(self.task(tid)["status"], "ready")
        out = self.tmp / "g2.export.json"
        self.assertEqual(self.led("export", "--out", str(out)).returncode, 0)
        r = self.led("import", str(out), "--replace")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.task(tid)["status"], "ready")

    def test_g2_failed_cancel_then_unrelated_write_then_roundtrip(self):
        """失敗した cancel が残した世代・確定行は、次の成功書込みで取り除かれ、往復 import を妨げない。"""
        self.init(); tid = self.add("g2 later")
        self.assertEqual(self.fail_ledger_replace(["cancel", tid, "--why", "cancel that fails to persist"]), 5)
        self.add("unrelated write")
        self.assertIsNone(self.settled()["tasks"][tid].get("final"))
        out = self.tmp / "g2d.export.json"
        self.assertEqual(self.led("export", "--out", str(out)).returncode, 0)
        r = self.led("import", str(out), "--replace")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_g2_committed_cancel_rollback_still_rejected(self):
        self.init(); tid = self.add("g2 floor")
        out = self.tmp / "g2b.export.json"
        self.assertEqual(self.led("export", "--out", str(out)).returncode, 0)   # ready の版
        self.assertEqual(self.led("cancel", tid, "--why", "cancel for real").returncode, 0)
        r = self.led("import", str(out), "--replace")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("巻戻し", r.stdout + r.stderr)

    def test_g2_replaced_but_unstamped_done_rollback_still_rejected(self):
        """台帳は置換済みで確定印だけ未付与の done は、現行台帳が載せているので巻戻し import を拒否する。"""
        self.init(); tid = self.add("g2 unstamped")
        tok = self.start(tid)
        out = self.tmp / "g2c.export.json"
        self.assertEqual(self.led("export", "--out", str(out)).returncode, 0)   # running の版
        with mock.patch("clcore.settled_commit", side_effect=OSError("stamp EIO")), mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            self.assertEqual(L.main(["done", tid, "--token", tok, "--evidence-text", "confirmed completion proof"]), 5)
        self.assertEqual(self.task(tid)["status"], "done")
        r = self.led("import", str(out), "--replace")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)


class G3CorruptSettledSalvage(Fault):
    def corrupt_settled_with_path(self, ev, parsable):
        if parsable:   # JSONとしては読めるが形式不正（読める部分に元証拠パスが残る）
            body = json.dumps({"format": "broken", "tasks": {"abcd1234": {"evidence": [{"kind": "file", "path": str(ev)}]}}})
        else:          # 途中で切れた記録
            body = '{"format": "chronos-settled-1", "tasks": {"abcd1234": {"evidence": [{"kind": "file", "path": ' + json.dumps(str(ev)) + ', "sha'
        (self.priv / "settled.json").write_text(body)

    def test_g3_parsable_corrupt_settled_still_protects_original_evidence_path(self):
        self.init(); self.add("g3 a")
        ev = self.evfile("g3-orig.txt", "only the broken record knew this path\n")
        self.corrupt_settled_with_path(ev, True)
        self.add("write after corruption")                              # 壊れた記録は退避され、作り直される
        self.assertTrue(list(self.priv.glob("settled.corrupt-*.json")))
        r = self.led("export", "--out", str(ev))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)          # 退避した記録に残る元証拠パスは上書きさせない
        self.assertEqual(ev.read_text(), "only the broken record knew this path\n")
        self.assertNotIn(None, clcore.settled_evidence_paths())         # 退避済みの記録は export を恒久的に止めない（P2-1 を維持）
        out = self.tmp / "unrelated-g3.json"
        self.assertEqual(self.led("export", "--out", str(out)).returncode, 0)

    def test_g3_truncated_corrupt_settled_protects_path_by_text_scan(self):
        self.init(); self.add("g3 b")
        ev = self.evfile("g3-orig2.txt", "truncated record path\n")
        self.corrupt_settled_with_path(ev, False)
        self.add("write after corruption")
        r = self.led("export", "--out", str(ev))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(ev.read_text(), "truncated record path\n")

    def test_g3_corrupt_settled_is_preserved_not_overwritten_when_it_cannot_be_set_aside(self):
        self.init(); self.add("g3 c")
        (self.priv / "settled.json").write_text("{broken")
        real = os.replace
        def deny_aside(src, dst, *a, **k):
            if os.path.basename(str(src)) == "settled.json":
                raise OSError("injected EIO")
            return real(src, dst, *a, **k)
        n = len(self.data()["tasks"])
        with mock.patch("clcore.os.replace", deny_aside), mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            rc = L.main(["add", "g3 d", "--json"])
        self.assertEqual(rc, 5)
        self.assertEqual((self.priv / "settled.json").read_text(), "{broken")   # 壊れた記録をそのまま残す（上書きしない）
        self.assertEqual(len(self.data()["tasks"]), n)                           # 台帳にも触れていない


def _doc(name):
    return (REPO / name).read_text(encoding="utf-8")


class G4ExportIdentityScopeDocumented(G5Base):
    def test_g4_install_doc_states_checksum_is_not_authenticity_and_ledger_id_limit(self):
        t = _doc("INSTALL_FOR_CHATGPT.md")
        self.assertIn("## export/import の同一性の保証範囲", t)
        for phrase in ("鍵を持たない自己チェックサム", "改ざん防止・作成者の証明ではありません", "ledger_id", "数え直し", "鍵付き署名は実装していません"):
            self.assertIn(phrase, t)
        self.assertIn("同一性の保証範囲", _doc("README.md"))
        self.assertIn("G4", _doc("DESIGN_V2.md"))

    def test_g4_rewritten_ledger_id_is_a_different_ledger_requiring_replace(self):
        """文書どおり: sha を計算し直した ledger_id 書換えの export は別台帳扱いで、現行台帳が空でなければ --replace が必要。"""
        self.init(); self.add("g4 current")
        out = self.tmp / "g4.export.json"
        self.assertEqual(self.led("export", "--out", str(out)).returncode, 0)
        doc = json.loads(out.read_text()); doc.pop("sha256")
        doc["ledger"]["ledger_id"] = "00000000-0000-4000-8000-000000000000"
        doc["sha256"] = canon_sha(doc)
        forged = self.tmp / "g4.forged.json"; forged.write_text(json.dumps(doc))
        r = self.led("import", str(forged))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("--replace", r.stdout + r.stderr)


class G5DuplicateEidMigration(G5Base):
    def repair_script(self):
        t = _doc("INSTALL_FOR_CHATGPT.md")
        m = re.search(r"```python eid-repair\n(.*?)```", t, re.S)
        self.assertIsNotNone(m, "移行スクリプトが文書に無い")
        path = self.tmp / "eid-repair.py"; path.write_text(m.group(1), encoding="utf-8")
        return path

    def test_g5_documented_procedure_reopens_ledger_without_relaxing_validation(self):
        self.init(); tid = self.add("g5 dup eid")
        tok = self.start(tid)
        e1 = self.evfile("g5a.txt", "same body\n"); e2 = self.evfile("g5b.txt", "same body\n")
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(e1), "--evidence-file", str(e2)).returncode, 0)
        self.add("g5 trigger bak")
        for f in (self.ledger_file, self.priv / "ledger.json.bak"):
            d = json.loads(f.read_text()); evs = d["tasks"][0]["evidence"]
            evs[1]["eid"] = evs[0]["eid"]                               # 旧版の import が作った重複ID
            f.write_text(json.dumps(d, indent=2))
        r = self.led("verify")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("eid", r.stdout + r.stderr)                       # 本体は検証に落ちる（検証は緩めていない）
        self.assertEqual(self.led("restore", "--from-backup").returncode, 1)  # .bak も同じ理由で使えない
        script = self.repair_script()
        before = self.ledger_file.read_bytes()
        rep = self.priv / "ledger.repaired.json"
        import subprocess
        r = subprocess.run([sys.executable, "-I", str(script), str(self.ledger_file), str(rep)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.ledger_file.read_bytes(), before)         # 元は変更しない
        r2 = subprocess.run([sys.executable, "-I", str(script), str(self.ledger_file), str(rep)], capture_output=True, text=True)
        self.assertNotEqual(r2.returncode, 0)                           # 出力先があれば何もしない
        os.replace(str(rep), str(self.ledger_file))
        self.assertEqual(self.led("verify").returncode, 0)
        self.assertEqual(self.led("list").returncode, 0)
        evs = self.task(tid)["evidence"]
        self.assertEqual(len(evs), 2)
        self.assertEqual({e["path"] for e in evs}, {str(e1.resolve()), str(e2.resolve())})   # パス・内容は変わらない
        self.add("after repair")
        self.assertEqual(self.led("restore", "--from-backup").returncode, 1)   # 本体は正常（.bak 世代も作り直し済み）
        self.assertEqual(self.led("verify").returncode, 0)

    def test_g5_validation_still_rejects_duplicate_eids(self):
        self.init(); tid = self.add("g5 still strict")
        tok = self.start(tid)
        e1 = self.evfile("g5c.txt", "body c\n"); e2 = self.evfile("g5d.txt", "body d\n")
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-file", str(e1), "--evidence-file", str(e2)).returncode, 0)
        d = self.data(); d["tasks"][0]["evidence"][1]["eid"] = d["tasks"][0]["evidence"][0]["eid"]
        with self.assertRaises(ValueError):
            clcore.validate(d)

    def test_g5_repair_script_does_nothing_without_duplicates(self):
        self.init(); self.add("g5 clean")
        import subprocess
        out = self.tmp / "none.json"
        r = subprocess.run([sys.executable, "-I", str(self.repair_script()), str(self.ledger_file), str(out)], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(out.exists())


class G6MarkFileToctou(G5Base):
    """P2-3: 模擬専用 mark_file の検査と追記の間の差替え（TOCTOU）で別ファイルを汚染しない。"""
    def setUp(self):
        super().setUp()
        import roles
        self.R = roles
        self.mark = self.tmp / "mark.txt"
        self.victim = self.tmp / "victim.txt"
        self.victim.write_text("important content\n")

    def swap_victim_over_mark(self):
        os.replace(str(self.victim), str(self.mark))

    def test_g6_host_swap_after_check_does_not_pollute_other_file(self):
        self.mark.write_text("--version\n")
        real_check = self.R._check_mark_file
        def check_then_swap(path):
            real_check(path)
            self.swap_victim_over_mark()          # 旧実装は検査後にパスを開き直すため、差し替えた別ファイルへ追記してしまう
        with mock.patch.object(self.R, "_check_mark_file", check_then_swap):
            try:
                self.R._sim_append_mark(str(self.mark), "exec -")
            except clcore.ChronosError:
                pass
        # 追記は検査したファイルへ行われ、別ファイルへ差し替える余地（パスの開き直し）が無い。旧実装は差し替え後の別ファイルへ追記した
        self.assertEqual(self.mark.read_text(), "--version\nexec -\n")
        self.assertEqual(self.victim.read_text(), "important content\n")

    def test_g6_host_swap_between_read_and_append_goes_to_checked_inode(self):
        self.mark.write_text("--version\n")
        real_pread = os.pread
        def pread_then_swap(fd, n, off):
            out = real_pread(fd, n, off)
            if not getattr(pread_then_swap, "done", False):
                pread_then_swap.done = True
                self.swap_victim_over_mark()
            return out
        with mock.patch.object(self.R.os, "pread", pread_then_swap):
            self.R._sim_append_mark(str(self.mark), "exec -")
        self.assertEqual(self.mark.read_text(), "important content\n")  # 追記は検査した fd（旧ファイル）へ。差し替え後のパスは無傷

    def test_g6_host_new_file_is_created_exclusively_and_existing_marks_append(self):
        self.R._sim_append_mark(str(self.mark), "--version")
        self.R._sim_append_mark(str(self.mark), "exec -")
        self.assertEqual(self.mark.read_text(), "--version\nexec -\n")
        self.assertEqual(oct(os.stat(self.mark).st_mode & 0o777), "0o600")

    def test_g6_host_foreign_or_symlinked_mark_file_is_refused(self):
        with self.assertRaises(clcore.ChronosError):
            self.R._sim_append_mark(str(self.victim), "exec -")
        self.assertEqual(self.victim.read_text(), "important content\n")
        link = self.tmp / "link.txt"; os.symlink(str(self.victim), str(link))
        with self.assertRaises(clcore.ChronosError):
            self.R._sim_append_mark(str(link), "exec -")
        self.assertEqual(self.victim.read_text(), "important content\n")

    def run_worker(self, mark):
        import subprocess
        spec = {"argv": ["exec", "-"], "mark_file": str(mark), "stdout": "", "rc": 0}
        return subprocess.run([sys.executable, "-I", "-B", "-S", "-c", self.R.SIM_WORKER_CODE], input=json.dumps(spec) + "\n",
                              capture_output=True, text=True, env={}, timeout=30)

    def test_g6_worker_appends_to_mark_only_file_and_creates_new(self):
        self.mark.write_text("--version\n")
        r = self.run_worker(self.mark)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mark.read_text(), "--version\nexec -\n")
        fresh = self.tmp / "fresh.txt"
        self.assertEqual(self.run_worker(fresh).returncode, 0)
        self.assertEqual(fresh.read_text(), "exec -\n")

    def test_g6_worker_refuses_foreign_symlink_and_mixed_files(self):
        r = self.run_worker(self.victim)
        self.assertEqual(r.returncode, 126)
        self.assertEqual(self.victim.read_text(), "important content\n")
        link = self.tmp / "link2.txt"; os.symlink(str(self.victim), str(link))
        self.assertEqual(self.run_worker(link).returncode, 126)
        self.assertEqual(self.victim.read_text(), "important content\n")
        mixed = self.tmp / "mixed.txt"; mixed.write_text("--version\nsomething else\n")
        self.assertEqual(self.run_worker(mixed).returncode, 126)
        self.assertEqual(mixed.read_text(), "--version\nsomething else\n")


if __name__ == "__main__":
    unittest.main()
