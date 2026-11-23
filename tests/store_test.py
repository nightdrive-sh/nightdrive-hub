"""The Hub's files and versions on disk (hub/store.py): history, the files/ view, conflicts, and recovery from a stop
in the middle of a write.

    python3 tests/store_test.py
"""
import io
import os
import shutil
import tempfile
import threading
import unittest

import helpers  # noqa: F401  (puts the repo on sys.path)
from hub import store


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hub-store-")
        self.data = os.path.join(self.dir, "data")
        self.s = store.Store(self.data)

    def tearDown(self):
        self.s.db.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def put(self, path, base, body, coll="tasks"):
        data = body.encode()
        return self.s.put(coll, path, base, self.s.receive(io.BytesIO(data), len(data)))

    def read(self, coll, entry):
        with open(self.s.content_path(coll, entry), "rb") as f:
            return f.read().decode()

    def test_live_file_is_a_plain_file_and_its_history_the_same_file(self):
        e, changed = self.put("list/a.ics", 0, "one")
        self.assertTrue(changed)
        live = os.path.join(self.data, "tasks", "files", "list", "a.ics")
        with open(live) as f:
            self.assertEqual(f.read(), "one")
        self.assertTrue(os.path.samefile(live, self.s.history_path("tasks", e)))

    def test_every_version_stays_in_history(self):
        e1, _ = self.put("a.ics", 0, "one")
        e2, _ = self.put("a.ics", 1, "two")
        e3, _ = self.s.delete("tasks", "a.ics", 2)
        self.assertEqual((e1.version, e2.version, e3.version), (1, 2, 3))
        self.assertEqual(self.read("tasks", e1), "one")
        self.assertEqual(self.read("tasks", e2), "two")
        self.assertFalse(os.path.exists(os.path.join(self.data, "tasks", "files", "a.ics")))
        rows = self.s.db.execute("SELECT version, deleted FROM history ORDER BY version").fetchall()
        self.assertEqual(rows, [(1, 0), (2, 0), (3, 1)])

    def test_stale_base_is_a_conflict_with_the_current_state(self):
        self.put("a.ics", 0, "one")
        self.put("a.ics", 1, "laptop")
        with self.assertRaises(store.Conflict) as c:
            self.put("a.ics", 1, "phone")
        self.assertEqual(c.exception.entry.version, 2)
        self.assertEqual(self.read("tasks", c.exception.entry), "laptop")
        self.assertEqual(os.listdir(self.s.tmp), [])        # the refused body doesn't stay behind

    def test_same_content_is_no_change(self):
        e, _ = self.put("a.ics", 0, "one")
        again, changed = self.put("a.ics", 99, "one")
        self.assertFalse(changed)
        self.assertEqual(again, e)

    def test_versions_are_one_counter_across_collections(self):
        a, _ = self.put("a.ics", 0, "a", coll="tasks")
        b, _ = self.put("a.md", 0, "b", coll="notes")
        self.assertEqual((a.version, b.version), (1, 2))
        entries, cursor, more = self.s.changes("notes", 0, 10)
        self.assertEqual(([e.path for e in entries], cursor, more), (["a.md"], 2, False))
        self.assertEqual(self.s.collections(), [{"name": "notes", "version": 2, "files": 1},
                                                {"name": "tasks", "version": 1, "files": 1}])

    def test_deleting_prunes_empty_folders_so_the_name_can_be_a_file(self):
        self.put("list/a.ics", 0, "a")
        with self.assertRaises(store.Clash):
            self.put("list", 0, "x")
        self.s.delete("tasks", "list/a.ics", 1)
        self.assertFalse(os.path.exists(os.path.join(self.data, "tasks", "files", "list")))
        e, _ = self.put("list", 0, "x")
        self.assertEqual(e.version, 3)

    def test_server_id_stays_across_restarts(self):
        sid = self.s.server_id
        self.s.db.close()
        self.s = store.Store(self.data)
        self.assertEqual(self.s.server_id, sid)

    def test_short_body_and_wrong_hash_are_refused(self):
        with self.assertRaises(store.BadUpload):
            self.s.receive(io.BytesIO(b"abc"), 10)
        with self.assertRaises(store.BadUpload):
            self.s.receive(io.BytesIO(b"abc"), 3, expect_hash="0" * 64)
        self.assertEqual(os.listdir(self.s.tmp), [])

    def test_settle_puts_files_right_after_a_stop_between_commit_and_rename(self):
        e1, _ = self.put("a.ics", 0, "one")
        e2, _ = self.put("a.ics", 1, "two")
        gone, _ = self.put("b.ics", 0, "b")
        self.s.delete("tasks", "b.ics", gone.version)
        live = os.path.join(self.data, "tasks", "files")
        # As if the Hub stopped right after the commits: files/ still has the old version and the deleted file
        os.unlink(os.path.join(live, "a.ics"))
        os.link(self.s.history_path("tasks", e1), os.path.join(live, "a.ics"))
        os.link(self.s.history_path("tasks", gone), os.path.join(live, "b.ics"))
        with open(os.path.join(live, "by-hand.txt"), "w") as f:
            f.write("not the Hub's")
        open(os.path.join(self.s.tmp, "body-leftover"), "w").close()
        self.s.db.close()
        self.s = store.Store(self.data)
        self.assertTrue(os.path.samefile(os.path.join(live, "a.ics"), self.s.history_path("tasks", e2)))
        self.assertFalse(os.path.exists(os.path.join(live, "b.ics")))
        self.assertTrue(os.path.exists(os.path.join(live, "by-hand.txt")))     # not the Hub's to remove
        self.assertEqual(os.listdir(self.s.tmp), [])

    def test_a_stray_history_file_from_an_uncommitted_write_doesnt_block_the_next(self):
        stray = os.path.join(self.data, "tasks", "history", "1-a.ics")
        os.makedirs(os.path.dirname(stray))
        with open(stray, "w") as f:
            f.write("never committed")
        e, _ = self.put("a.ics", 0, "real")
        self.assertEqual(self.read("tasks", e), "real")

    def test_parallel_writers_from_one_base_one_wins(self):
        self.put("a.ics", 0, "base")
        results = []

        def write(i):
            try:
                results.append(self.put("a.ics", 1, "writer %d" % i)[0].version)
            except store.Conflict:
                results.append("conflict")
        threads = [threading.Thread(target=write, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results, key=str), [2] + ["conflict"] * 7)


if __name__ == "__main__":
    unittest.main()
