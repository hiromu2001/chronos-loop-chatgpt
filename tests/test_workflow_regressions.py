"""Local workflow regressions for revision snapshots, identity and portability."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
import sys
from unittest.mock import patch

from helpers import Base, SCRIPTS, run

sys.path.insert(0, str(SCRIPTS))
import ledger
import clcore as core


class WorkflowRegressionTests(Base):
    def setUp(self):
        super().setUp()
        self.init()
        context = patch.dict(os.environ, {"CHRONOS_PRIVATE_DIR": str(self.priv)})
        context.start()
        self.addCleanup(context.stop)

    def ok(self, *args, private=None):
        r = run("ledger.py", *args, "--json", private=private or self.priv)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return json.loads(r.stdout)

    def test_add_and_duplicate_report_their_own_revision(self):
        for duplicate in (False, True):
            with self.subTest(duplicate=duplicate):
                title = f"Report {duplicate}"
                if duplicate:
                    self.add(title)
                expected = self.data()["revision"] + (0 if duplicate else 1)
                original = ledger._run
                def after_commit(a):
                    response = original(a)
                    shown = self.ok("show", response["task"]["id"])
                    self.assertEqual(shown["revision"], expected)
                    self.ok("cancel", response["task"]["id"], "--why", "finished outside this run")
                    return response
                buf = StringIO()
                with patch.object(ledger, "_run", after_commit), redirect_stdout(buf):
                    self.assertEqual(ledger.main(["add", title, "--json"]), 0)
                out = json.loads(buf.getvalue())
                self.assertEqual(out["task"]["status"], "ready")
                self.assertEqual(out["revision"], expected)
                self.assertEqual(self.data()["revision"], expected + 1)
                rejected = self.led("add", "stale revision", "--expect-rev", str(out["revision"]))
                self.assertEqual(rejected.returncode, 3)

    def test_renew_and_skip_recovery_ack_have_current_revision(self):
        tid = self.add("task")
        lease = self.ok("start", tid)
        renew = self.ok("renew", tid, "--token", lease["task"]["lease"]["token"], "--lease-min", "2")
        self.assertEqual(renew["revision"], lease["revision"] + 1)
        skip = self.ok("recovery-ack")
        self.assertEqual(skip["revision"], renew["revision"])

    def test_nonpositive_or_overflowing_leases_leave_ledger_unchanged(self):
        tid = self.add("not started")
        for minutes in ("0", "-1", "10000000000000000000"):
            before = self.ledger_file.read_bytes()
            r = self.led("start", tid, "--lease-min", minutes, "--json")
            self.assertEqual(r.returncode, 1, r.stderr + r.stdout)
            self.assertEqual(self.ledger_file.read_bytes(), before)
        start = self.ok("start", tid, "--lease-min", "1")
        for minutes in ("0", "-1", "10000000000000000000"):
            before = self.ledger_file.read_bytes()
            r = self.led("renew", tid, "--token", start["task"]["lease"]["token"],
                         "--lease-min", minutes, "--json")
            self.assertEqual(r.returncode, 1, r.stderr + r.stdout)
            self.assertEqual(self.ledger_file.read_bytes(), before)

    def test_norm_and_pair_encoding_differ_only_when_pairs_differ(self):
        for title, domain in (("weekly|east", "sales"), ("weekly", "east|sales"),
                              (r"weekly\u007ceast", "sales")):
            row = self.add(title, "--domain", domain)
            self.assertEqual(self.add(title.upper(), "--domain", domain.upper()), row)
        self.assertEqual(len(self.data()["tasks"]), 3)

    def test_legacy_pair_and_attempt_history_remain_usable(self):
        a = self.add("weekly|east", "--domain", "sales")
        token = self.start(a)
        self.ok("fail", a, "--token", token)
        # A real v2 legacy layout used a plain delimiter both on the row and
        # in the persisted attempt-key floor. Preserve it across new writes.
        data = self.data()
        row = data["tasks"][0]
        old_key = core.legacy_key(row["title"], row["domain"])
        row["key"] = old_key
        self.ledger_file.write_text(json.dumps(data), encoding="utf-8")
        settled = core.settled_path()
        doc = json.loads(settled.read_text())
        doc["tasks"][a]["key"] = old_key
        doc["keys"] = {old_key: 1}
        settled.write_text(json.dumps(doc), encoding="utf-8")
        b = self.add("weekly", "--domain", "east|sales")
        self.assertNotEqual(a, b)
        self.assertEqual(self.task(a)["key"], old_key)
        self.assertEqual(self.task(b)["attempts"], 0)
        self.assertEqual(self.led("add", "WEEKLY|EAST", "--domain", "SALES").returncode, 1)
        self.ok("retry", a)
        self.assertEqual(self.add("WEEKLY|EAST", "--domain", "SALES"), a)
        exported = self.tmp / "export.json"
        self.ok("export", "--out", exported)
        fresh = self.tmp / "fresh"
        imported = self.ok("import", exported, private=fresh)
        self.assertGreater(imported["revision"], data["revision"])
        rows = {t["id"]: t for t in self.ok("list", private=fresh)["tasks"]}
        self.assertEqual(rows[a]["key"], old_key)
        self.assertEqual((rows[a]["attempts"], rows[b]["attempts"]), (1, 0))
        self.assertNotEqual(core.task_key(rows[a]), core.task_key(rows[b]))

    def test_redacted_groups_roundtrip_without_identity_loss(self):
        one = self.add("Check /home/user/report.csv")
        two = self.add("Check /home/example/report.csv")
        public = self.add("Check /home/<user>/report.csv")
        self.ok("cancel", one, "--why", "use new comparison")
        again = self.add("Check /home/user/report.csv", "--again")
        exported = self.tmp / "export.json"
        self.ok("export", "--out", exported)
        raw = exported.read_text(encoding="utf-8")
        self.assertNotIn("/home/user/", raw)
        self.assertNotIn("/home/example/", raw)
        rows = {t["id"]: t for t in json.loads(raw)["ledger"]["tasks"]}
        self.assertEqual(core.task_key(rows[one]), core.task_key(rows[again]))
        self.assertEqual(len({core.task_key(rows[x]) for x in (again, two, public)}), 3)
        fresh = self.tmp / "fresh"
        self.ok("import", exported, private=fresh)
        next_ = self.tmp / "again.json"
        self.ok("export", "--out", next_, private=fresh)
        twice = {t["id"]: t for t in json.loads(next_.read_text())["ledger"]["tasks"]}
        self.assertEqual({k: v["key"] for k, v in rows.items()}, {k: v["key"] for k, v in twice.items()})
        for tid in (again, two, public):
            row = twice[tid]
            self.assertEqual(self.ok("add", row["title"], private=fresh)["task"]["id"], tid)


    def test_later_collision_does_not_rename_singleton_export(self):
        a = self.add("Check /home/user/report.csv")
        out1 = self.tmp / "first-export.json"
        self.ok("export", "--out", out1)
        fresh = self.tmp / "fresh"
        self.ok("import", out1, private=fresh)
        old = self.ok("show", a, private=fresh)["task"]
        b = self.add("Check /home/example/report.csv")
        path = self.tmp / "second-export.json"
        self.ok("export", "--out", path)
        self.ok("import", path, "--replace", private=fresh)
        rows = {t["id"]: t for t in self.ok("list", private=fresh)["tasks"]}
        self.assertEqual(rows[a]["title"], old["title"])
        self.assertEqual(rows[a]["key"], old["key"])
        self.assertNotEqual(rows[a]["key"], rows[b]["key"])
        repeat = self.tmp / "repeated.json"
        self.ok("export", "--out", repeat, private=fresh)
        self.ok("import", repeat, "--replace", private=fresh)

    def test_again_with_smaller_generated_id_keeps_first_label(self):
        def add_fixed(title, tid, *flags):
            with patch.object(core, "new_id", return_value=tid), redirect_stdout(StringIO()) as buf:
                self.assertEqual(ledger.main(["add", title, "--json", *flags]), 0)
            return json.loads(buf.getvalue())["task"]["id"]
        old = add_fixed("Check /home/user/report.csv", "ffffffff")
        first = self.tmp / "first.json"
        fresh = self.tmp / "fresh"
        self.ok("export", "--out", first)
        self.ok("import", first, private=fresh)
        label = self.ok("show", old, private=fresh)["task"]["title"]
        self.ok("cancel", old, "--why", "revised work")
        new = add_fixed("CHECK /HOME/USER/REPORT.CSV", "00000001", "--again")
        second = self.tmp / "second.json"
        self.ok("export", "--out", second)
        self.assertNotIn("/home/user/", second.read_text().casefold())
        self.ok("import", second, "--replace", private=fresh)
        rows = {t["id"]: t for t in self.ok("list", private=fresh)["tasks"]}
        self.assertEqual(rows[old]["title"], label)
        self.assertEqual(rows[new]["title"], label)
        self.assertEqual(rows[old]["key"], rows[new]["key"])

    def test_preexisting_unadorned_portable_label_remains_compatible(self):
        # An older exporter could emit the already anonymized label unadorned.
        # Recreate that ordinary data shape and preserve it on future exports.
        a = self.add("Check /home/user/report.csv")
        first = self.tmp / "old.json"
        raw_key = core.task_key(self.task(a))
        with patch.object(ledger, "_portable_task_labels", return_value={
                raw_key: ("Check /home/<user>/report.csv", None)
        }), redirect_stdout(StringIO()):
            self.assertEqual(ledger.main(["export", "--out", str(first), "--json"]), 0)
        fresh = self.tmp / "fresh"
        self.ok("import", first, private=fresh)
        old = self.ok("show", a, private=fresh)["task"]
        b = self.ok("add", "Check /home/example/report.csv", private=fresh)["task"]["id"]
        second = self.tmp / "second.json"
        self.ok("export", "--out", second, private=fresh)
        exported = {t["id"]: t for t in json.loads(second.read_text())["ledger"]["tasks"]}
        self.assertEqual(exported[a]["title"], old["title"])
        self.assertEqual(exported[a]["key"], old["key"])
        self.assertNotEqual(exported[a]["key"], exported[b]["key"])
        another = self.tmp / "another"
        self.ok("import", second, private=another)
        third = self.tmp / "third.json"
        self.ok("export", "--out", third, private=another)
        self.ok("import", third, "--replace", private=another)
