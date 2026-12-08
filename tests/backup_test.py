"""A copy of the Hub (hub/backup.py) taken while it holds data, brought up to date, and the Hub made again from it.

    python3 tests/backup_test.py
"""
import io
import json
import os
import shutil
import tempfile
import unittest

import helpers  # noqa: F401  (puts the repo on sys.path)
from hub import backup, doctor, prune, store


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hub-backup-")
        self.data = os.path.join(self.dir, "data")
        self.s = store.Store(self.data)

    def tearDown(self):
        if self.s:
            self.s.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def put(self, path, base, body, coll="tasks"):
        data = body.encode()
        e, _ = self.s.put(coll, path, base, self.s.receive(io.BytesIO(data), len(data)))
        return e

    def live(self, data, coll="tasks"):
        top = os.path.join(data, coll, "files")
        out = {}
        for d, _, files in os.walk(top):
            for n in files:
                with open(os.path.join(d, n)) as f:
                    out[os.path.relpath(os.path.join(d, n), top)] = f.read()
        return out


class BackupTest(Base):
    def test_copy_while_serving_then_restore_has_a_new_id_and_the_same_files(self):
        a1 = self.put("home/a.ics", 0, "one")
        self.put("home/a.ics", a1.version, "two")
        b = self.put("home/b.ics", 0, "b")
        self.s.delete("tasks", "home/b.ics", b.version)
        self.put("x.md", 0, "note", coll="notes")
        dest = os.path.join(self.dir, "copy")
        r = backup.backup(self.data, dest)      # the Hub still holds its lock: a copy doesn't need it
        self.assertEqual((r["files"], r["versions"], r["added"], r["missing"]), (2, 4, 4, []))
        self.assertEqual(r["server"], self.s.server_id)
        new = os.path.join(self.dir, "restored")
        rr = backup.restore(dest, new)
        self.assertNotEqual(rr["server"], self.s.server_id)
        self.assertEqual(rr["restored_from"], self.s.server_id)
        self.assertEqual(self.live(new), {"home/a.ics": "two"})
        self.assertEqual(self.live(new, "notes"), {"x.md": "note"})
        self.assertEqual(doctor.check(new), [])
        s2 = store.Store(new)
        try:
            self.assertEqual(s2.server_id, rr["server"])
            self.assertTrue(s2.get("tasks", "home/b.ics").deleted)      # tombstones come back too
            self.assertEqual([c["version"] for c in s2.collections()], [5, 4])      # the copy's versions
        finally:
            s2.close()

    def test_a_second_copy_adds_only_whats_new_and_drops_whats_pruned(self):
        a = self.put("a.ics", 0, "one")
        dest = os.path.join(self.dir, "copy")
        backup.backup(self.data, dest)
        self.put("a.ics", a.version, "two")
        r = backup.backup(self.data, dest)
        self.assertEqual((r["added"], r["removed"]), (1, 0))
        self.s.db.execute("UPDATE history SET at = 0")       # replaced long ago
        prune.prune(self.data, days=90)
        r = backup.backup(self.data, dest)
        self.assertEqual((r["versions"], r["added"], r["removed"]), (1, 0, 1))
        with open(os.path.join(dest, backup.INFO)) as f:
            self.assertEqual(json.load(f)["versions"], 1)

    def test_a_hand_edit_through_files_doesnt_reach_the_copy(self):
        self.put("a.ics", 0, "one")
        dest = os.path.join(self.dir, "copy")
        backup.backup(self.data, dest)
        with open(os.path.join(self.data, "tasks", "files", "a.ics"), "w") as f:
            f.write("changed in place")        # files/ and the newest history file are one file
        restored = os.path.join(self.dir, "restored")
        backup.restore(dest, restored)
        self.assertEqual(self.live(restored), {"a.ics": "one"})

    def test_restore_only_into_an_empty_folder(self):
        dest = os.path.join(self.dir, "copy")
        self.put("a.ics", 0, "one")
        backup.backup(self.data, dest)
        with self.assertRaises(FileExistsError):
            backup.restore(dest, self.data)
        with self.assertRaises(FileNotFoundError):
            backup.restore(os.path.join(self.dir, "nothing"), os.path.join(self.dir, "new"))

    def test_a_folder_that_isnt_a_copy_is_refused_and_left_whole(self):
        self.put("a.ics", 0, "one")
        docs = os.path.join(self.dir, "Documents")
        mine = os.path.join(docs, "project", "history", "notes.txt")
        os.makedirs(os.path.dirname(mine))
        open(mine, "w").close()
        with self.assertRaises(FileExistsError):
            backup.backup(self.data, docs)      # a mistyped DEST
        self.assertEqual(os.listdir(docs), ["project"])
        self.assertTrue(os.path.exists(mine))

    def test_dest_and_data_inside_one_another_are_refused(self):
        self.put("a.ics", 0, "one")
        for dest in (self.data, os.path.join(self.data, "copy"), self.dir):
            with self.subTest(dest):
                with self.assertRaises(ValueError):
                    backup.backup(self.data, dest)
        self.assertEqual(sorted(os.listdir(self.data)), [".tmp", "hub.db", "hub.db-shm", "hub.db-wal", "hub.lock",
                                                         "tasks"])

    def test_a_copy_removes_only_what_a_copy_makes(self):
        a = self.put("a.ics", 0, "one")
        dest = os.path.join(self.dir, "copy")
        backup.backup(self.data, dest)
        kept = [os.path.join(dest, "tasks", "history", "README"), os.path.join(dest, "My Stuff", "history", "1-x")]
        for f in kept:
            os.makedirs(os.path.dirname(f), exist_ok=True)
            open(f, "w").close()
        self.put("a.ics", a.version, "two")
        self.s.db.execute("UPDATE history SET at = 0")
        prune.prune(self.data, days=90)
        r = backup.backup(self.data, dest)
        self.assertEqual(r["removed"], 1)       # version 1, pruned
        for f in kept:
            self.assertTrue(os.path.exists(f), f)

    def test_the_copy_is_the_users_alone_whatever_the_umask(self):
        self.put("a.ics", 0, "one")
        dest = os.path.join(self.dir, "copy")
        os.makedirs(dest, mode=0o755)
        os.chmod(dest, 0o755)
        old = os.umask(0o022)
        try:
            backup.backup(self.data, dest)
        finally:
            os.umask(old)
        self.assertEqual(os.stat(dest).st_mode & 0o777, 0o700)
        for name in ("hub.db", backup.INFO):
            self.assertEqual(os.stat(os.path.join(dest, name)).st_mode & 0o777, 0o600, name)

    def test_a_first_copy_broken_off_goes_on(self):
        self.put("a.ics", 0, "one")
        dest = os.path.join(self.dir, "copy")
        os.makedirs(dest)
        open(os.path.join(dest, "hub.db.part"), "w").close()
        self.assertEqual(backup.backup(self.data, dest)["added"], 1)

    def test_a_name_of_255_bytes_is_copied_and_restored(self):
        path = "notes/" + "a" * 252 + ".md"      # a name of 255 bytes: its history name is cut to fill all 255
        self.put(path, 0, "long")
        name = os.listdir(os.path.join(self.data, "tasks", "history"))[0]
        self.assertEqual(len(name.encode()), 255)
        dest = os.path.join(self.dir, "copy")
        r = backup.backup(self.data, dest)
        self.assertEqual((r["added"], r["missing"]), (1, []))
        self.assertEqual(os.listdir(os.path.join(dest, "tasks", "history")), [name])     # no .part left
        self.assertTrue(os.path.exists(os.path.join(dest, "hub.db")))
        restored = os.path.join(self.dir, "restored")
        backup.restore(dest, restored)
        self.assertEqual(self.live(restored), {path: "long"})
        self.assertEqual(doctor.check(restored), [])

    def test_a_part_left_by_a_copy_broken_off_is_removed(self):
        self.put("a.ics", 0, "one")
        dest = os.path.join(self.dir, "copy")
        backup.backup(self.data, dest)
        left = os.path.join(dest, "tasks", "history", ".copy-0123456789ab.part")
        open(left, "w").close()
        backup.backup(self.data, dest)
        self.assertFalse(os.path.exists(left))

    def test_one_hub_per_data_folder(self):
        with self.assertRaises(store.Busy):
            store.Store(self.data)


class AnotherHubTest(Base):
    """DEST holds a copy that isn't an earlier state of the Hub now copied into it (#4675)."""

    def restart(self, data=None):
        self.s.close()
        self.s = store.Store(data or self.data)

    def lose_the_hub(self):
        """The data folder gone, and a new, empty Hub in its place (README: When the Hub is lost)."""
        self.s.close()
        shutil.rmtree(self.data)
        self.s = store.Store(self.data)

    def assert_restores(self, copy, live, coll="inbox"):
        new = tempfile.mkdtemp(prefix="restored-", dir=self.dir)
        backup.restore(copy, new)
        self.assertEqual(self.live(new, coll), live)
        self.assertEqual(doctor.check(new), [])

    def test_a_new_hub_in_the_same_dest_sets_the_old_copy_aside_whole(self):
        p = self.put("plan.md", 0, "PLAN ONE")
        self.put("plan.md", p.version, "PLAN TWO")
        self.put("a/message.json", 0, "MESSAGE ONE", coll="inbox")
        dest = os.path.join(self.dir, "copy")
        old_id = backup.backup(self.data, dest)["server"]
        self.lose_the_hub()
        for i, body in enumerate(("MESSAGE ONE", "MESSAGE TWO", "MESSAGE THREE")):
            self.put("%d/message.json" % i, 0, body, coll="inbox")     # versions 1-3 again, 3-message.json too
        r = backup.backup(self.data, dest)
        self.assertEqual((r["added"], r["removed"], r["missing"]), (3, 0, []))
        self.assertIn("isn't the Hub's", r["why"])
        aside = os.path.join(dest, r["set_aside"])
        self.assertEqual(os.path.dirname(r["set_aside"]), backup.EARLIER)
        self.assertTrue(r["set_aside"].endswith(old_id[:8]))
        self.assertEqual(sorted(os.listdir(os.path.join(aside, "tasks", "history"))), ["1-plan.md", "2-plan.md"])
        with open(os.path.join(dest, "inbox", "history", "3-message.json")) as f:
            self.assertEqual(f.read(), "MESSAGE THREE")
        self.assert_restores(dest, {"0/message.json": "MESSAGE ONE", "1/message.json": "MESSAGE TWO",
                                    "2/message.json": "MESSAGE THREE"})
        self.assert_restores(aside, {"a/message.json": "MESSAGE ONE"})
        self.assert_restores(aside, {"plan.md": "PLAN TWO"}, coll="tasks")
        again = backup.backup(self.data, dest)      # the new copy is the Hub's now: it goes on in place
        self.assertEqual((again["set_aside"], again["added"]), (None, 0))
        self.assertEqual(len(os.listdir(os.path.join(dest, backup.EARLIER))), 1)

    def test_a_hub_restored_from_an_older_copy_doesnt_prune_the_newer_one(self):
        a = self.put("a/message.json", 0, "ONE", coll="inbox")
        older = os.path.join(self.dir, "older")
        backup.backup(self.data, older)
        self.put("a/message.json", a.version, "TWO", coll="inbox")
        dest = os.path.join(self.dir, "copy")
        backup.backup(self.data, dest)      # versions 1 and 2
        self.s.close()
        self.s = None
        restored = os.path.join(self.dir, "restored")
        backup.restore(older, restored)     # version 1 only, and a new id
        self.s = store.Store(restored)
        self.put("a/message.json", 1, "OTHER TWO", coll="inbox")     # a version 2 of its own
        r = backup.backup(restored, dest)
        self.assertIsNotNone(r["set_aside"])
        self.assert_restores(os.path.join(dest, r["set_aside"]), {"a/message.json": "TWO"})
        self.assert_restores(dest, {"a/message.json": "OTHER TWO"})

    def test_the_same_hub_rolled_back_is_another_past_too(self):
        a = self.put("message.json", 0, "ONE", coll="inbox")
        self.s.close()
        then = os.path.join(self.dir, "then")
        shutil.copytree(self.data, then)        # the data folder as it was, its id and all
        self.s = store.Store(self.data)
        self.put("message.json", a.version, "TWO", coll="inbox")
        dest = os.path.join(self.dir, "copy")
        backup.backup(self.data, dest)
        self.s.close()
        shutil.rmtree(self.data)
        os.rename(then, self.data)
        os.unlink(os.path.join(self.data, "hub.lock"))
        self.s = store.Store(self.data)
        r = backup.backup(self.data, dest)      # the same id, but its newest is older than the copy's
        self.assertIsNotNone(r["set_aside"])
        self.assert_restores(os.path.join(dest, r["set_aside"]), {"message.json": "TWO"})
        self.assert_restores(dest, {"message.json": "ONE"})

    def test_a_hub_restored_from_the_newest_copy_goes_on_in_it(self):
        self.put("message.json", 0, "ONE", coll="inbox")
        dest = os.path.join(self.dir, "copy")
        backup.backup(self.data, dest)
        self.s.close()
        self.s = None
        restored = os.path.join(self.dir, "restored")
        backup.restore(dest, restored)
        self.s = store.Store(restored)
        r = backup.backup(restored, dest)
        self.assertEqual((r["set_aside"], r["added"], r["removed"]), (None, 0, 0))
        self.assertFalse(os.path.exists(os.path.join(dest, backup.EARLIER)))

    def test_a_file_its_hub_db_doesnt_list_is_kept_only_if_it_is_the_hubs(self):
        self.put("message.json", 0, "MINE", coll="inbox")
        for body, aside in (("MINE", False), ("SOMEONE ELSE'S", True)):
            with self.subTest(body):
                dest = tempfile.mkdtemp(prefix="copy-", dir=self.dir)
                hist = os.path.join(dest, "inbox", "history", "1-message.json")
                os.makedirs(os.path.dirname(hist))
                with open(hist, "w") as f:
                    f.write(body)
                open(os.path.join(dest, "hub.db.part"), "w").close()      # a first copy broken off
                r = backup.backup(self.data, dest)
                self.assertEqual(r["set_aside"] is not None, aside)
                self.assert_restores(dest, {"message.json": "MINE"})
                if aside:
                    with open(os.path.join(dest, r["set_aside"], "inbox", "history", "1-message.json")) as f:
                        self.assertEqual(f.read(), "SOMEONE ELSE'S")

    def test_a_set_aside_broken_off_goes_on_into_the_same_folder(self):
        self.put("message.json", 0, "OLD", coll="inbox")
        dest = os.path.join(self.dir, "copy")
        backup.backup(self.data, dest)
        part = os.path.join(dest, backup.EARLIER, "2000-01-01-0000aaaa")
        os.makedirs(part)
        open(os.path.join(part, backup.MOVING), "w").close()
        os.rename(os.path.join(dest, "inbox"), os.path.join(part, "inbox"))     # stopped after the first move
        self.lose_the_hub()
        self.put("message.json", 0, "NEW", coll="inbox")
        r = backup.backup(self.data, dest)
        self.assertEqual(r["set_aside"], os.path.join(backup.EARLIER, "2000-01-01-0000aaaa"))
        self.assertEqual(os.listdir(os.path.join(dest, backup.EARLIER)), ["2000-01-01-0000aaaa"])
        self.assertFalse(os.path.exists(os.path.join(part, backup.MOVING)))
        self.assert_restores(part, {"message.json": "OLD"})
        self.assert_restores(dest, {"message.json": "NEW"})


if __name__ == "__main__":
    unittest.main()
