"""hub.db's rows checked before anything is made from them (hub/rows.py, #4350): a crafted copy or data folder
can't lead the Hub out of its data folder.

    python3 tests/rows_test.py
"""
import io
import os
import shutil
import sqlite3
import tempfile
import unittest

import helpers  # noqa: F401  (puts the repo on sys.path)
from hub import backup, doctor, prune, rows, store


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hub-rows-")
        self.data = os.path.join(self.dir, "data")
        self.copy = os.path.join(self.dir, "copy")
        self.new = os.path.join(self.dir, "new")
        s = store.Store(self.data)
        try:
            body = b"one"
            s.put("tasks", "a.ics", 0, s.receive(io.BytesIO(body), len(body)))
        finally:
            s.close()
        backup.backup(self.data, self.copy)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def craft(self, folder, *sql):
        db = sqlite3.connect(os.path.join(folder, "hub.db"))
        for q in sql:
            db.execute(q)
        db.commit()
        db.close()

    def outside(self):
        """What is in the test's folder besides the Hub's own folders: nothing, unless a path got out."""
        return sorted(set(os.listdir(self.dir)) - {"data", "copy", "new"})


ESCAPES = [
    ("collection", "UPDATE files SET collection = '../y'", "UPDATE history SET collection = '../y'"),
    ("path", "UPDATE files SET path = '../x'", "UPDATE history SET path = '../x'"),
    ("both", "UPDATE files SET collection = '../y', path = '../x'",
     "UPDATE history SET collection = '../y', path = '../x'"),
    ("absolute", "UPDATE files SET collection = '/tmp/hub-rows-abs'", "UPDATE history SET collection = 'tasks'"),
    ("version", "UPDATE files SET version = 0", "UPDATE history SET version = version"),
    ("text version", "UPDATE files SET version = 'x'", "UPDATE history SET version = version"),
    ("hash", "UPDATE history SET hash = '../../etc'", "UPDATE files SET hash = hash"),
    ("deleted", "UPDATE files SET deleted = 2", "UPDATE files SET deleted = deleted"),
]


class RestoreTest(Base):
    def test_one_bad_row_refuses_the_whole_copy(self):
        for what, *sql in ESCAPES:
            with self.subTest(what):
                shutil.rmtree(self.copy)
                backup.backup(self.data, self.copy)
                self.craft(self.copy, *sql)
                with self.assertRaises(rows.BadRow):
                    backup.restore(self.copy, self.new)
                self.assertFalse(os.path.exists(self.new))      # not even made: nothing of the copy is taken
                self.assertEqual(self.outside(), [])

    def test_a_trigger_in_the_copy_is_refused(self):
        # It would put a bad path in after the rows were checked, on the restore's own insert into meta
        self.craft(self.copy, "CREATE TRIGGER t AFTER INSERT ON meta BEGIN "
                              "UPDATE files SET collection = '../y'; END")
        with self.assertRaises(rows.BadRow):
            backup.restore(self.copy, self.new)

    def test_a_view_in_the_copy_is_refused(self):
        self.craft(self.copy, "CREATE VIEW v AS SELECT 1")
        with self.assertRaises(rows.BadRow):
            backup.restore(self.copy, self.new)

    def test_a_damaged_copy_is_refused(self):
        with open(os.path.join(self.copy, "hub.db"), "r+b") as f:
            f.seek(100)
            f.write(b"\xff" * 2000)
        with self.assertRaises(rows.BadRow):
            backup.restore(self.copy, self.new)

    def test_a_sound_copy_still_restores(self):
        self.assertEqual(backup.restore(self.copy, self.new)["files"], 1)


class DataFolderTest(Base):
    def test_the_hub_doesnt_start_on_a_bad_row(self):
        self.craft(self.data, "UPDATE files SET collection = '../y', path = '../x'")
        with self.assertRaises(rows.BadRow):
            store.Store(self.data)
        self.assertEqual(self.outside(), [])
        store.take(self.data).close()       # and it let go of the folder's lock

    def test_backup_prune_and_doctor_dont_follow_a_bad_row(self):
        self.craft(self.data, "UPDATE history SET collection = '../y'", "UPDATE files SET collection = '../y'")
        with self.assertRaises(rows.BadRow):
            backup.backup(self.data, os.path.join(self.dir, "copy"))
        self.assertFalse(os.path.exists(os.path.join(self.copy, "hub.db.part")))
        with self.assertRaises(rows.BadRow):
            prune.prune(self.data)
        self.assertEqual([p["path"] for p in doctor.check(self.data)], ["hub.db"])
        self.assertEqual(self.outside(), [])

    def test_a_symlink_out_of_the_data_folder_is_refused(self):
        away = os.path.join(self.dir, "away")
        os.makedirs(away)
        files = os.path.join(self.data, "tasks", "files")
        shutil.rmtree(files)
        os.symlink(away, files)
        with self.assertRaises(store.Outside):
            store.Store(self.data)      # settle() would put a.ics through the link
        self.assertEqual(os.listdir(away), [])

    def test_a_link_in_files_is_replaced_not_written_through(self):
        target = os.path.join(self.dir, "victim")
        with open(target, "w") as f:
            f.write("mine")
        shown = os.path.join(self.data, "tasks", "files", "a.ics")
        os.unlink(shown)
        os.symlink(target, shown)
        store.Store(self.data).close()
        self.assertFalse(os.path.islink(shown))
        with open(target) as f:
            self.assertEqual(f.read(), "mine")


if __name__ == "__main__":
    unittest.main()
