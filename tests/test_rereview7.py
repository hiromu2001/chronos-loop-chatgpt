"""Astra第6回追随必須（G-2 部分破損時の開始済み作業の隔離）の反例回帰テスト。

反例: 作業登録(ready) → ローカル作業開始(running) の後に本体が部分破損（JSONは読めるがスキーマ不正・当該行欠落）。
.bak は ready、確定記録は running。復元で ready に戻ると、一般の recovery-ack だけで復旧保留を解除できる恐れがあった。
個人情報・外部送信・課金は含まない。
"""
import copy, json, sys, unittest
from helpers import SCRIPTS
from test_rereview5 import G5Base

sys.path.insert(0, str(SCRIPTS))
import clcore  # noqa: E402


class G2PartialCorruptionStartedTask(G5Base):
    def bak(self):
        return json.loads((self.priv / "ledger.json.bak").read_text(encoding="utf-8"))

    def started_scenario(self):
        """done 済み・開始済み・未開始の3作業。.bak は開始前（ready）の世代にする。"""
        self.init()
        d = self.add("finished work")
        tk = self.start(d)
        self.assertEqual(self.led("done", d, "--token", tk, "--evidence-text", "confirmed completion proof").returncode, 0)
        s = self.add("started work")
        o = self.add("never started")
        self.start(s)                                   # この書込みで .bak は s が ready の世代になる
        self.assertEqual(self.bak()["tasks"][1]["status"], "ready")
        self.assertEqual(self.settled()["tasks"][s]["status"], "running")
        return d, s, o

    # --- 項目1・2: settled_apply が世代更新の前に開始済みを検出して uncertain に渡す（行は全て揃った本体＝inspect_doc では検出されない形）
    def test_settled_running_with_full_rows_body_is_quarantined(self):
        d, s, o = self.started_scenario()
        gen_before = self.settled()["tasks"][s]["generation"]
        body = self.bak(); body["schema"] = 99          # JSONは読め、全作業行も完全。スキーマだけ不正
        self.corrupt(json.dumps(body).encode())
        r = self.led("restore", "--from-backup")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.task(s)["status"], "unknown")             # ready に戻らない
        self.assertIn(s, self.data()["recovery"]["quarantined"])
        self.assertEqual(self.task(o)["status"], "ready")               # 開始の痕跡が無い作業は巻き込まない
        self.assertEqual(self.task(d)["status"], "done")                # 確定済みは維持
        self.assertEqual(self.task(s)["generation"], gen_before + 1)   # 床の世代を保ったうえで隔離の世代を進める

    # --- 項目3: 本体の部分破損で作業行そのものが欠けた場合
    def test_missing_task_row_in_parsable_body_is_not_a_fully_read_current_ledger(self):
        d, s, o = self.started_scenario()
        body = self.data(); body["schema"] = 99
        body["tasks"] = [t for t in body["tasks"] if t["id"] == d]      # s, o の行が欠落（残る行は完全）
        self.corrupt(json.dumps(body).encode())
        r = self.led("restore", "--from-backup")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.task(s)["status"], "unknown")
        self.assertEqual(self.task(o)["status"], "unknown")             # 未実行を証明できない ready も隔離
        self.assertEqual(self.task(d)["status"], "done")
        self.assertEqual({s, o} - set(self.data()["recovery"]["quarantined"]), set())

    def test_missing_row_alone_without_settled_floor_marks_unreadable(self):
        self.init(); a = self.add("alpha"); b = self.add("beta"); self.add("gamma")
        body = self.data(); body["schema"] = 99
        body["tasks"] = [t for t in body["tasks"] if t["id"] == a]      # b の行が欠落、a は完全
        self.corrupt(json.dumps(body).encode())
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(a)["status"], "unknown")
        self.assertEqual(self.task(b)["status"], "unknown")

    # --- 項目4: 再restore後も reconcile 前に復旧解除できない
    def test_second_restore_still_requires_reconcile_before_ack(self):
        d, s, o = self.started_scenario()
        body = self.data(); body["schema"] = 99
        body["tasks"] = [t for t in body["tasks"] if t["id"] == d]
        self.corrupt(json.dumps(body).encode())
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.led("recovery-ack", "--why", "確認したつもりです").returncode, 1)
        self.assertNotEqual(self.led("start", s).returncode, 0)
        body = self.data(); body["schema"] = 99
        body["tasks"] = [t for t in body["tasks"] if t["id"] == d]      # 解除前に再び部分破損
        self.corrupt(json.dumps(body).encode())
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        self.assertEqual(self.task(s)["status"], "unknown")
        self.assertTrue(self.data()["recovery"]["pending"])
        r = self.led("recovery-ack", "--why", "照合なしで解除したい")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotEqual(self.led("start", s).returncode, 0)
        self.assertEqual(self.led("cancel", s, "--why", "取消しで解除したい").returncode, 1)
        self.assertEqual(self.task(d)["status"], "done")                # 確定済みの維持は継続
        self.reconcile_all_unknown()
        r = self.led("recovery-ack", "--why", "結果物を確認して照合済み")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.task(d)["status"], "done")


class SettledApplyUncertainUnit(G5Base):
    def setUp(self):
        super().setUp()
        import os
        from unittest import mock
        p = mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)})
        p.start(); self.addCleanup(p.stop)

    def pair(self):
        self.init(); a = self.add("unit")
        obj = json.loads((self.priv / "ledger.json").read_text(encoding="utf-8"))
        return a, obj, copy.deepcopy(self.settled())

    def apply(self, obj, doc):
        return clcore.settled_apply(obj, doc, "2026-12-30T00:00:00Z")[1]

    def test_each_active_status_in_settled_is_uncertain(self):
        a, obj, doc = self.pair()
        for st in ("running", "waiting", "unknown"):
            o, dd = copy.deepcopy(obj), copy.deepcopy(doc)
            dd["tasks"][a]["status"] = st
            self.assertEqual(self.apply(o, dd), {a: f"settled_status:{st}"})

    def test_generation_or_attempts_advance_over_backup_is_uncertain(self):
        a, obj, doc = self.pair()
        o, dd = copy.deepcopy(obj), copy.deepcopy(doc); dd["tasks"][a]["generation"] += 1
        self.assertEqual(self.apply(o, dd), {a: "settled_gen_advanced"})
        o, dd = copy.deepcopy(obj), copy.deepcopy(doc); dd["tasks"][a]["attempts"] += 1
        self.assertEqual(self.apply(o, dd), {a: "settled_attempts_advanced"})

    def test_untouched_ready_and_final_rows_are_not_uncertain(self):
        a, obj, doc = self.pair()
        self.assertEqual(self.apply(copy.deepcopy(obj), copy.deepcopy(doc)), {})
        o, dd = copy.deepcopy(obj), copy.deepcopy(doc)
        o["tasks"][0]["status"] = "done"; dd["tasks"][a]["status"] = "running"   # 確定済み行は巻き戻さない
        self.assertEqual(self.apply(o, dd), {})
        self.assertEqual(o["tasks"][0]["status"], "done")


if __name__ == "__main__":
    unittest.main()
