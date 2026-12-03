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

    def test_one_hub_per_data_folder(self):
        with self.assertRaises(store.Busy):
            store.Store(self.data)


if __name__ == "__main__":
    unittest.main()
