"""offsite.py with the real restic on a repository in a throwaway folder: the copy goes, comes back as a Hub, and the
state (which Info shows) says when it didn't."""
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import helpers
from hub import backup, offsite


@unittest.skipUnless(shutil.which("restic"), "needs restic")
class Offsite(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hub-offsite-")
        self.addCleanup(shutil.rmtree, self.dir)
        env = mock.patch.dict(os.environ, HOME=self.dir, XDG_STATE_HOME=self.path("state"),
                              XDG_CACHE_HOME=self.path("cache"))
        env.start()
        self.addCleanup(env.stop)
        self.hub = helpers.TempHub()
        self.addCleanup(self.hub.close)
        self.hub.request("PUT", "/v1/c/notes/files/a.md?base=0", "one")
        self.hub.request("PUT", "/v1/c/notes/files/a.md?base=1", "two")
        self.copy, self.repo, self.password = self.path("copy"), self.path("repo"), self.path("conf/password")

    def path(self, *parts):
        return os.path.join(self.dir, *parts)

    def info(self):
        return self.hub.json("GET", "/v1/info")[1].get("offsite")

    def run_it(self):
        return offsite.run(self.copy, self.repo, self.password)

    def test_goes_and_comes_back(self):
        self.assertIsNone(self.info())
        r = offsite.setup(self.repo, self.password)
        self.assertTrue(r["created"] and r["password_made"])
        self.assertEqual(os.stat(self.password).st_mode & 0o777, 0o600)
        again = offsite.setup(self.repo, self.password)
        self.assertFalse(again["created"] or again["password_made"])
        backup.backup(self.hub.data, self.copy)
        first = self.run_it()
        self.assertIsNone(first["error"])
        self.assertEqual(first["last_prune"], first["last_ok"])
        self.assertEqual(first["last_check"], first["last_ok"])
        self.assertEqual(self.info(), {"last_ok": first["last_ok"], "last_try": first["last_try"], "failed": False})
        restic = offsite.Restic(self.repo, self.password)
        restic.run("restore", "latest", "--tag", offsite.TAG, "--target", self.path("back"))
        made = backup.restore(self.path("back") + self.copy, self.path("new"))
        self.assertEqual((made["files"], made["missing"]), (1, []))
        with open(self.path("new/notes/files/a.md")) as f:
            self.assertEqual(f.read(), "two")

    def test_failure_is_kept_and_said_without_its_reason(self):
        offsite.setup(self.repo, self.password)
        backup.backup(self.hub.data, self.copy)
        ok = self.run_it()["last_ok"]
        os.rename(self.repo, self.repo + ".away")
        with self.assertRaises(RuntimeError):
            self.run_it()
        self.assertIn("restic backup", offsite.read_state()["error"])
        info = self.info()
        self.assertEqual((info["last_ok"], info["failed"]), (ok, True))
        self.assertNotIn(self.repo, json.dumps(info))
        os.rename(self.repo + ".away", self.repo)
        self.run_it()
        self.assertFalse(self.info()["failed"])

    def test_no_copy_yet_is_a_failure(self):
        offsite.setup(self.repo, self.password)
        with self.assertRaises(FileNotFoundError):
            self.run_it()
        self.assertEqual((self.info()["last_ok"], self.info()["failed"]), (None, True))

    def test_wrong_password_never_makes_or_replaces_anything(self):
        offsite.setup(self.repo, self.password)
        other = self.path("conf/other")
        with self.assertRaises(RuntimeError):
            offsite.setup(self.repo, other)
        self.assertFalse(os.path.exists(other))
        with open(other, "w") as f:
            f.write("not it\n")
        with self.assertRaises(RuntimeError):
            offsite.setup(self.repo, other)
        with open(other) as f:
            self.assertEqual(f.read(), "not it\n")

    def test_only_its_own_snapshots_are_let_go(self):
        offsite.setup(self.repo, self.password)
        backup.backup(self.hub.data, self.copy)
        restic = offsite.Restic(self.repo, self.password)
        for _ in range(2):
            restic.run("backup", "--tag", "other", self.copy)
        self.run_it()
        self.run_it()       # no prune: the last was just now
        state = offsite.read_state()
        state["last_prune"] = "2020-01-01T00:00:00+0000"
        offsite.write_state(state)
        self.run_it()
        # Of its own three of today, the newest, and the oldest, which restic keeps while the years aren't full
        tags = [s["tags"] for s in json.loads(restic.run("snapshots", "--json").stdout)]
        self.assertEqual(sorted(tags), [["nightdrive-hub"], ["nightdrive-hub"], ["other"], ["other"]])


if __name__ == "__main__":
    unittest.main()
