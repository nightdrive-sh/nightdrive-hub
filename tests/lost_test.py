"""A live version whose history file is lost (a disk fault, space freed by hand): the Hub still starts and serves the
other files, a read of that one answers `damaged`, doctor names it, and a copy without it restores the rest (#4681).

    python3 tests/lost_test.py
"""
import http.client
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest import mock

import helpers  # noqa: F401  (puts the repo on sys.path)
from hub import access, backup, doctor, http as hub_http, store


class LostTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hub-lost-")
        self.data = os.path.join(self.dir, "data")
        s = store.Store(self.data)
        try:
            for path, body in (("a.md", b"one"), ("b.md", b"two")):
                s.put("notes", path, 0, s.receive(io.BytesIO(body), len(body)))
            self.a = s.get("notes", "a.md")
        finally:
            s.close()
        self.hist = os.path.join(self.data, "notes", "history", "1-a.md")
        self.shown = os.path.join(self.data, "notes", "files", "a.md")
        self.assertTrue(os.path.samefile(self.hist, self.shown))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def lose(self, shown_too=True):
        os.unlink(self.hist)
        if shown_too:
            os.unlink(self.shown)

    def start(self):
        with mock.patch("sys.stderr") as err:
            s = store.Store(self.data)
        s.close()
        return "".join(c.args[0] for c in err.write.call_args_list)

    def damaged(self):
        return [(p["collection"], p["path"]) for p in doctor.check(self.data) if p["kind"] == "damaged"]

    def test_the_hub_starts_and_serves_the_rest_and_a_read_of_the_lost_one_is_damaged(self):
        self.lose()
        log = self.start()      # FileNotFoundError before
        self.assertIn("1 live files have lost their content", log)
        self.assertNotIn("a.md", log)
        with mock.patch("sys.stderr"):
            s = store.Store(self.data)
        acc = access.Local(0)
        server = hub_http.make_server(s, acc, port=0)
        acc.port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            def get(path):
                c = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
                try:
                    c.request("GET", "/v1/c/notes/files/" + path,
                              headers={"Host": "127.0.0.1:%d" % server.server_address[1]})
                    r = c.getresponse()
                    return r.status, r.read()
                finally:
                    c.close()
            self.assertEqual(get("b.md"), (200, b"two"))
            with mock.patch("sys.stderr") as err:
                status, body = get("a.md")
            self.assertEqual((status, json.loads(body)["error"]), (500, "damaged"))
            self.assertNotIn("a.md", "".join(c.args[0] for c in err.write.call_args_list))
            self.assertEqual(get("b.md"), (200, b"two"))       # and the Hub goes on
        finally:
            server.shutdown()
            server.server_close()
            s.close()
        self.assertEqual(self.damaged(), [("notes", "a.md")])

    def test_a_history_file_files_still_has_is_taken_back(self):
        self.lose(shown_too=False)
        self.assertIn("1 history files were missing", self.start())
        self.assertTrue(os.path.samefile(self.hist, self.shown))
        self.assertEqual(doctor.check(self.data), [])

    def test_other_content_in_files_isnt_taken_back_and_stays(self):
        self.lose(shown_too=False)
        os.unlink(self.shown)
        with open(self.shown, "w") as f:
            f.write("edited by hand")
        self.start()
        self.assertFalse(os.path.exists(self.hist))
        with open(self.shown) as f:
            self.assertEqual(f.read(), "edited by hand")
        self.assertEqual(self.damaged(), [("notes", "a.md")])

    def test_a_link_in_files_isnt_taken_back(self):
        outside = os.path.join(self.dir, "outside")
        with open(outside, "w") as f:
            f.write("one")
        self.lose()
        os.symlink(outside, self.shown)
        self.start()
        self.assertFalse(os.path.exists(self.hist))

    def test_doctor_fix_goes_through_and_leaves_it_damaged(self):
        self.lose()
        found = doctor.check(self.data)
        with mock.patch("sys.stderr"):
            doctor.fix(self.data, found)        # FileNotFoundError before, in its Store()
        self.assertEqual(self.damaged(), [("notes", "a.md")])

    def test_a_copy_missing_a_file_restores_the_rest_and_names_it(self):
        dest = os.path.join(self.dir, "copy")
        self.lose()
        r = backup.backup(self.data, dest)
        self.assertEqual(r["missing"], ["notes/history/1-a.md"])
        restored = os.path.join(self.dir, "restored")
        with mock.patch("sys.stderr"):
            rr = backup.restore(dest, restored)     # FileNotFoundError before, DATA left half made
        self.assertEqual((rr["files"], rr["missing"]), (2, ["notes/a.md (version 1)"]))
        with open(os.path.join(restored, "notes", "files", "b.md")) as f:
            self.assertEqual(f.read(), "two")
        self.assertEqual([(p["kind"], p["path"]) for p in doctor.check(restored)], [("damaged", "a.md")])

    def test_the_same_content_sent_again_gives_it_back(self):
        # A restored Hub's computers agree with it by hash and send nothing: one that sends the file mends it
        self.lose()
        with mock.patch("sys.stderr"):
            s = store.Store(self.data)
        try:
            e, changed = s.put("notes", "a.md", 1, s.receive(io.BytesIO(b"one"), 3))
            self.assertEqual((e.version, changed), (1, False))
        finally:
            s.close()
        self.assertTrue(os.path.samefile(self.hist, self.shown))
        self.assertEqual(doctor.check(self.data), [])

    def test_an_older_version_missing_from_a_copy_isnt_damage(self):
        # Pruned while the copy was made: its hub.db still keeps it, its file is gone
        s = store.Store(self.data)
        try:
            s.put("notes", "a.md", 1, s.receive(io.BytesIO(b"newer"), 5))
        finally:
            s.close()
        dest = os.path.join(self.dir, "copy")
        backup.backup(self.data, dest)
        os.unlink(os.path.join(dest, "notes", "history", "1-a.md"))
        restored = os.path.join(self.dir, "restored")
        rr = backup.restore(dest, restored)
        self.assertEqual((rr["files"], rr["missing"]), (2, []))
        self.assertEqual(doctor.check(restored), [])


if __name__ == "__main__":
    unittest.main()
