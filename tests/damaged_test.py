"""A live version whose content is lost: its 409 is the headers alone with Hub-Damaged, so a device on an older version
can still write or delete it, and the changes answer lists it, so a device that has the content sends it again
(#4916).

    python3 tests/damaged_test.py
"""
import hashlib
import io
import os
import unittest
from unittest import mock

import helpers

NEWER = b"newer"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class DamagedTest(unittest.TestCase):
    def setUp(self):
        self.hub = helpers.TempHub()
        s = self.hub.store
        for path, base, body in (("a.md", 0, b"one"), ("b.md", 0, b"two"), ("a.md", 1, NEWER)):
            s.put("notes", path, base, s.receive(io.BytesIO(body), len(body)))
        self.hist = os.path.join(self.hub.data, "notes", "history", "3-a.md")

    def tearDown(self):
        self.hub.close()

    def restart(self):
        """The Hub started again with a.md's newest content lost: settle() finds it."""
        self.hub.stop()
        os.unlink(self.hist)
        os.unlink(os.path.join(self.hub.data, "notes", "files", "a.md"))
        with mock.patch("sys.stderr"):
            self.hub = helpers.TempHub(self.hub.dir)

    def damaged(self, since=0):
        status, d = self.hub.json("GET", "/v1/c/notes/changes?since=%d" % since)
        self.assertEqual(status, 200)
        return d["damaged"]

    def put(self, body, base):
        return self.hub.request("PUT", "/v1/c/notes/files/a.md?base=%d" % base, body,
                                {"Content-Length": str(len(body))})

    def test_a_lost_one_found_at_start_is_listed_whatever_since(self):
        self.assertEqual(self.damaged(), [])
        self.restart()
        want = [{"path": "a.md", "version": 3, "hash": sha(NEWER), "size": len(NEWER)}]
        self.assertEqual(self.damaged(0), want)
        self.assertEqual(self.damaged(3), want)        # a device past it hears of it too

    def test_a_write_on_an_older_version_gets_a_409_without_content(self):
        self.restart()
        with mock.patch("sys.stderr"):
            status, hdrs, body = self.put(b"mine", 1)       # 500 damaged before
        self.assertEqual((status, body), (409, b""))
        self.assertEqual((hdrs["Hub-Version"], hdrs["Hub-Hash"], hdrs["Hub-Damaged"]), ("3", sha(NEWER), "1"))
        status, hdrs, body = self.hub.request("DELETE", "/v1/c/notes/files/a.md?base=1")
        self.assertEqual((status, body, hdrs.get("Hub-Damaged")), (409, b"", "1"))
        # Written on the damaged version: the new content is the file's, and nothing is damaged any more
        status, hdrs, body = self.put(b"mine", 3)
        self.assertEqual(status, 200)
        self.assertEqual(self.damaged(), [])
        self.assertEqual(self.hub.request("GET", "/v1/c/notes/files/a.md")[2], b"mine")

    def changes(self):
        return {c["path"]: c for c in self.hub.json("GET", "/v1/c/notes/changes")[1]["changes"]}

    def test_a_version_made_on_a_lost_one_names_its_hash(self):
        # The device that still has the lost content keeps it as a conflict rather than take this over it
        self.assertNotIn("replaced_lost", self.changes()["a.md"])
        self.restart()
        self.assertEqual(self.put(b"mine", 3)[0], 200)
        self.assertEqual(self.changes()["a.md"]["replaced_lost"], sha(NEWER))
        self.assertEqual(self.put(b"again", 4)[0], 200)         # on an intact version: not any more
        self.assertNotIn("replaced_lost", self.changes()["a.md"])

    def test_a_deletion_on_a_lost_one_names_its_hash(self):
        self.restart()
        self.assertEqual(self.hub.request("DELETE", "/v1/c/notes/files/a.md?base=3")[0], 200)
        self.assertEqual(self.changes()["a.md"]["replaced_lost"], sha(NEWER))

    def test_a_409_of_an_intact_version_still_has_its_content(self):
        status, hdrs, body = self.put(b"mine", 1)
        self.assertEqual((status, body, hdrs.get("Hub-Damaged")), (409, NEWER, None))

    def test_the_same_content_sent_again_drops_it_from_the_list(self):
        self.restart()
        status, _, _ = self.put(NEWER, 3)
        self.assertEqual(status, 200)
        self.assertEqual(self.damaged(), [])
        self.assertEqual(self.hub.request("GET", "/v1/c/notes/files/a.md")[:3:2], (200, NEWER))

    def test_a_deletion_on_it_drops_it_from_the_list(self):
        self.restart()
        status, _, _ = self.hub.request("DELETE", "/v1/c/notes/files/a.md?base=3")
        self.assertEqual(status, 200)
        self.assertEqual(self.damaged(), [])

    def test_one_lost_while_the_hub_runs_is_listed_once_a_read_or_409_finds_it(self):
        os.unlink(self.hist)
        self.assertEqual(self.damaged(), [])        # nobody looked yet
        with mock.patch("sys.stderr"):
            self.assertEqual(self.hub.request("GET", "/v1/c/notes/files/a.md")[0], 500)
        self.assertEqual([d["path"] for d in self.damaged()], ["a.md"])

    def test_an_upload_commit_on_an_older_version_says_damaged(self):
        self.restart()
        body = b"big one"
        status, up = self.hub.json("POST", "/v1/c/notes/uploads/a.md", b"",
                                   {"Hub-Hash": sha(body), "Hub-Size": str(len(body))})
        self.assertEqual(status, 200)
        status, _, _ = self.hub.request("PUT", "/v1/uploads/%s?offset=0" % up["upload"], body,
                                        {"Content-Length": str(len(body))})
        self.assertEqual(status, 200)
        status, hdrs, _ = self.hub.request("POST", "/v1/uploads/%s/commit?base=1" % up["upload"], b"")
        self.assertEqual((status, hdrs.get("Hub-Damaged"), hdrs["Hub-Version"]), (409, "1", "3"))


if __name__ == "__main__":
    unittest.main()
