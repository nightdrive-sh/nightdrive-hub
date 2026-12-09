"""hub doctor (hub/doctor.py) and hub prune (hub/prune.py): what each finds, fixes and lets go of.

    python3 tests/doctor_test.py
"""
import os
import time
import unittest

from backup_test import Base
from hub import doctor, prune, store


class DoctorTest(Base):
    def kinds(self):
        return sorted((p["kind"], p["path"]) for p in doctor.check(self.data))

    def test_a_whole_hub_is_well(self):
        a = self.put("home/a.ics", 0, "one")
        self.put("home/a.ics", a.version, "two")
        self.assertEqual(doctor.check(self.data), [])

    def test_finds_damage_hand_edits_strays_and_leftovers(self):
        a = self.put("a.ics", 0, "one")
        self.put("b.ics", 0, "bee")
        self.put("c.ics", 0, "sea")
        files = os.path.join(self.data, "tasks", "files")
        with open(self.s.history_path("tasks", a), "w") as f:
            f.write("rot")                  # in place: files/a.ics is the same file, so it changes too
        os.unlink(os.path.join(files, "b.ics"))
        with open(os.path.join(files, "b.ics"), "w") as f:
            f.write("edited by hand")      # a new file: history is whole, the view isn't
        os.unlink(os.path.join(files, "c.ics"))
        with open(os.path.join(files, "mine.txt"), "w") as f:
            f.write("someone's")
        open(os.path.join(self.data, "tasks", "history", "99-z.ics"), "w").close()
        self.assertEqual(self.kinds(), [("damaged", "a.ics"), ("leftover", "99-z.ics"), ("stray", "mine.txt"),
                                        ("view", "b.ics"), ("view", "c.ics")])

    def test_a_write_while_it_hashes_isnt_a_leftover(self):
        # The versions are read first and the history listed last: a write between them is the Hub's, not a stop's
        # leftover (#4685). An upload's file may be older than the check, so its row is what tells.
        self.put("a.ics", 0, "one")
        hash_ = doctor._hash
        wrote = []

        def hash_and_write(path):
            if not wrote:
                wrote.append(self.put("b.ics", 0, "bee"))
                hist = self.s.history_path("tasks", wrote[0])
                os.utime(hist, (time.time() - 3600,) * 2)
            return hash_(path)
        doctor._hash = hash_and_write
        try:
            self.assertEqual(self.kinds(), [])
        finally:
            doctor._hash = hash_

    def test_fix_needs_the_hub_stopped_and_moves_hand_edits_aside(self):
        self.put("b.ics", 0, "bee")
        files = os.path.join(self.data, "tasks", "files")
        os.unlink(os.path.join(files, "b.ics"))
        with open(os.path.join(files, "b.ics"), "w") as f:
            f.write("edited by hand")
        found = doctor.check(self.data)
        with self.assertRaises(store.Busy):
            doctor.fix(self.data, found)
        self.s.close()
        self.s = None
        aside = doctor.fix(self.data, found)
        self.assertEqual(doctor.check(self.data), [])
        with open(os.path.join(files, "b.ics")) as f:
            self.assertEqual(f.read(), "bee")
        with open(os.path.join(aside, "tasks", "b.ics")) as f:
            self.assertEqual(f.read(), "edited by hand")       # nothing a person wrote is lost


class PruneTest(Base):
    def age(self, version, days):
        self.s.db.execute("UPDATE history SET at = ? WHERE version = ?", (time.time() - days * 86400, version))

    def test_lets_go_of_versions_replaced_long_ago_and_keeps_the_rest(self):
        a1 = self.put("a.ics", 0, "one")
        a2 = self.put("a.ics", a1.version, "two")         # replaced a1 100 days ago
        a3 = self.put("a.ics", a2.version, "three")       # replaced a2 10 days ago; live
        b1 = self.put("b.ics", 0, "bee")
        gone = self.s.delete("tasks", "b.ics", b1.version)[0]     # deleted 100 days ago
        c1 = self.put("c.ics", 0, "sea")
        gone_c = self.s.delete("tasks", "c.ics", c1.version)[0]   # deleted yesterday: still in the Hub's trash
        for v, days in ((a1.version, 200), (a2.version, 100), (a3.version, 10), (b1.version, 300),
                        (gone.version, 100), (c1.version, 50), (gone_c.version, 1)):
            self.age(v, days)
        self.assertEqual(prune.prune(self.data, days=90, dry_run=True)["versions"], 2)
        r = prune.prune(self.data, days=90)
        self.assertEqual((r["versions"], r["bytes"]), (2, len("one") + len("bee")))
        for e, kept in ((a1, False), (a2, True), (a3, True), (b1, False), (c1, True)):
            self.assertEqual(os.path.exists(self.s.history_path("tasks", e)), kept, e)
        self.assertEqual(doctor.check(self.data), [])     # pruned rows are no damage
        self.assertTrue(self.s.get("tasks", "b.ics").deleted)     # the tombstone stays
        self.assertEqual(prune.prune(self.data, days=90)["versions"], 0)

    def test_days_at_least_one(self):
        with self.assertRaises(ValueError):
            prune.prune(self.data, days=0)


if __name__ == "__main__":
    unittest.main()
