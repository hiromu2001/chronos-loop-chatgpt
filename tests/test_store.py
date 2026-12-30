"""T01-T09: 台帳の保存・ロック・破損対応。"""
import json, os, subprocess, sys, time, unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock
from helpers import Base, SCRIPTS, REPO, run

sys.path.insert(0, str(SCRIPTS))
import clcore  # noqa: E402


class StoreTests(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)})
        p.start(); self.addCleanup(p.stop)

    def leftovers(self):
        ok = {"ledger.json", "ledger.json.bak", "ledger.lock", "settled.json"}  # settled.json: 台帳と独立した確定記録（G-1）
        return [f for f in os.listdir(self.priv) if f not in ok]

    def test_T01_atomic_save(self):
        clcore.init_ledger()
        before = self.ledger_file.read_bytes()
        real = os.replace
        def boom(src, dst, *a, **k):
            if str(dst) == str(self.ledger_file):
                raise OSError("injected")
            return real(src, dst, *a, **k)
        with mock.patch("clcore.os.replace", boom):
            with self.assertRaises(OSError):
                with clcore.ledger_tx() as tx:
                    tx.data["tasks"].append({})  # 検証で落ちるのでなく置換直前で落とす
                    tx.data["tasks"].pop()
        self.assertEqual(self.ledger_file.read_bytes(), before)
        self.assertEqual(self.leftovers(), [])
        json.loads(self.ledger_file.read_text())

    def test_T02_bak_matches_previous_revision(self):
        clcore.init_ledger()
        for i in range(4):
            prev = json.loads(self.ledger_file.read_text())
            r = self.led("add", f"task {i}")
            self.assertEqual(r.returncode, 0, r.stderr)
            bak = json.loads((self.priv / "ledger.json.bak").read_text())
            self.assertEqual(bak, prev)
            self.assertEqual(self.data()["revision"], prev["revision"] + 1)

    def test_T03_concurrent_add(self):
        self.init()
        def worker(w):
            for i in range(10):
                r = self.led("add", f"w{w}-t{i}")
                assert r.returncode == 0, r.stderr
        with ThreadPoolExecutor(8) as ex:
            list(ex.map(worker, range(8)))
        d = self.data()
        self.assertEqual(len(d["tasks"]), 80)
        self.assertEqual(d["revision"], 80)

    def test_T04_concurrent_start(self):
        self.init()
        tid = self.add("race")
        with ThreadPoolExecutor(4) as ex:
            rs = list(ex.map(lambda _: self.led("start", tid), range(4)))
        codes = sorted(r.returncode for r in rs)
        self.assertEqual(codes, [0, 3, 3, 3])

    def test_T05_lock_timeout(self):
        self.init()
        before = self.ledger_file.read_bytes()
        holder = subprocess.Popen([sys.executable, "-c",
            "import fcntl,sys,time;f=open(sys.argv[1],'a+');fcntl.flock(f,fcntl.LOCK_EX);print('L',flush=True);time.sleep(30)",
            str(self.priv / "ledger.lock")], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "L")
        t0 = time.monotonic()
        r = self.led("add", "blocked")
        self.assertEqual(r.returncode, 4)
        dt = time.monotonic() - t0
        self.assertGreaterEqual(dt, 9.5)  # 設計どおり約10秒は待つ
        self.assertLess(dt, 12.0)         # 10秒+起動時間の範囲（14秒未満の緩い条件にしない）
        holder.kill(); holder.wait()
        self.assertEqual(self.ledger_file.read_bytes(), before)

    def test_T06_revision_conflict(self):
        self.init()
        self.add("a")
        before = self.ledger_file.read_bytes()
        r = self.led("add", "b", "--expect-rev", "0")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(self.ledger_file.read_bytes(), before)
        r = self.led("add", "b", "--expect-rev", str(self.data()["revision"]))
        self.assertEqual(r.returncode, 0)

    def corrupt_cases(self):
        good = json.dumps({"schema": 2, "ledger_id": "x", "revision": 0, "updated": "t", "tasks": []})
        return {"empty": b"", "badjson": b"{not json", "badschema": json.dumps(
            {"schema": 2, "ledger_id": "x", "revision": "NaN", "updated": "t", "tasks": []}).encode(),
            "badstatus": good.replace('"tasks": []', '"tasks": [{"id":"a"}]').encode()}

    def test_T07_corrupt_not_overwritten(self):
        for name, raw in self.corrupt_cases().items():
            with self.subTest(name):
                self.priv.mkdir(exist_ok=True)
                self.ledger_file.write_bytes(raw)
                for cmd in (("add", "x"), ("init",), ("list",)):
                    r = self.led(*cmd)
                    self.assertEqual(r.returncode, 2, (cmd, r.stdout, r.stderr))
                    self.assertEqual(self.ledger_file.read_bytes(), raw)
                root = self.make_root()
                r = run("setup_chatgpt.py", "--skip-selftest", private=self.priv, root=root)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("NG", r.stdout)
                self.assertEqual(self.ledger_file.read_bytes(), raw)

    def test_T08_missing_with_bak(self):
        self.init(); self.add("a")
        self.ledger_file.unlink()
        self.assertTrue((self.priv / "ledger.json.bak").exists())
        for cmd in (("add", "x"), ("init",), ("list",)):
            r = self.led(*cmd)
            self.assertEqual(r.returncode, 2, cmd)
        self.assertFalse(self.ledger_file.exists())

    def test_T09_restore(self):
        self.init(); self.add("a"); self.add("b")
        bak = (self.priv / "ledger.json.bak").read_bytes()
        self.ledger_file.write_bytes(b"{broken")
        r = self.led("restore", "--from-backup")
        self.assertEqual(r.returncode, 0, r.stderr)
        # 安全側: 本体は「実行再開を禁止した新しい世代」（revision+1, epoch+1, recovery pending）。
        # バックアップの原文は別名 ledger.restored-raw-* に1バイトも変えず保全する。
        raw = [f for f in os.listdir(self.priv) if f.startswith("ledger.restored-raw-")]
        self.assertEqual(len(raw), 1)
        self.assertEqual((self.priv / raw[0]).read_bytes(), bak)
        old, now_ = json.loads(bak), self.data()
        # 確定記録（台帳より先行して更新される）の世代を下回らない: 失われた本体の revision(=2) の次（3）になる（G-1）
        self.assertEqual(now_["revision"], max(old["revision"], 2) + 1)
        self.assertEqual(now_["epoch"], old.get("epoch", 0) + 1)
        # .bak 後に追加された作業 b は、確定記録から unknown として取り戻される（消失させない。G-1/G-2）
        self.assertEqual([t["title"] for t in now_["tasks"]], [t["title"] for t in old["tasks"]] + ["b"])
        self.assertEqual([t["status"] for t in now_["tasks"] if t["title"] == "b"], ["unknown"])
        self.assertTrue(now_["recovery"]["pending"])
        saved = [f for f in os.listdir(self.priv) if f.startswith("ledger.corrupt-")]
        self.assertEqual(len(saved), 1)
        self.assertEqual((self.priv / saved[0]).read_bytes(), b"{broken")
        # bak も壊れていれば何も変わらない
        self.ledger_file.write_bytes(b"{broken2")
        (self.priv / "ledger.json.bak").write_bytes(b"also broken")
        r = self.led("restore", "--from-backup")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.ledger_file.read_bytes(), b"{broken2")
        self.assertEqual((self.priv / "ledger.json.bak").read_bytes(), b"also broken")
        self.assertEqual(len([f for f in os.listdir(self.priv) if f.startswith("ledger.corrupt-")]), 1)


if __name__ == "__main__":
    unittest.main()
