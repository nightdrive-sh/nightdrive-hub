"""offsite.py with the real restic on a repository in a throwaway folder: the copy goes, comes back as a Hub, and the
state (which Info shows) says when it didn't."""
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import helpers
from hub import backup, offsite


@unittest.skipUnless(shutil.which("restic"), "needs restic")
class Offsite(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hub-offsite-")
        self.addCleanup(shutil.rmtree, self.dir)
        env = mock.patch.dict(os.environ, HOME=self.dir, XDG_CACHE_HOME=self.path("cache"))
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
        self.assertIsNone(self.info())      # not set up
        r = offsite.setup(self.repo, self.password)
        self.assertTrue(r["created"] and r["password_made"])
        self.assertEqual(os.stat(self.password).st_mode & 0o777, 0o600)
        info = self.info()
        self.assertTrue(info["since"])
        self.assertEqual((info["last_ok"], info["failed"]), (None, False))
        again = offsite.setup(self.repo, self.password)
        self.assertFalse(again["created"] or again["password_made"])
        taken = backup.backup(self.hub.data, self.copy)["at"]
        first = self.run_it()
        self.assertEqual(first["last_ok"], taken)
        self.assertIsNone(first["error"])
        self.assertEqual(first["last_prune"], first["last_try"])
        self.assertEqual(first["last_check"], first["last_try"])
        self.assertEqual(self.info(), {"since": info["since"], "last_ok": taken, "last_try": first["last_try"],
                                       "failed": False})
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

    def test_an_old_copy_sent_again_is_no_new_one(self):
        """The nightly run starts this after a night it made no copy too."""
        offsite.setup(self.repo, self.password)
        backup.backup(self.hub.data, self.copy)
        with open(os.path.join(self.copy, backup.INFO), "r+") as f:
            info = dict(json.load(f), at="2026-01-02T03:30:00+0200")
            f.seek(0), f.truncate(), json.dump(info, f)
        with self.assertRaisesRegex(RuntimeError, "no longer makes it"):
            self.run_it()
        self.assertEqual((self.info()["last_ok"], self.info()["failed"]), (info["at"], True))

    def test_a_check_cut_off_doesnt_stop_the_next_run(self):
        offsite.setup(self.repo, self.password)
        backup.backup(self.hub.data, self.copy)
        # A lock of a restic that is gone, as SIGKILL leaves it: one stopped while it holds its own, then killed
        r = offsite.Restic(self.repo, self.password)
        p = subprocess.Popen([r.binary, *r.args, "check", "--read-data"], env=r.env, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        locks = os.path.join(self.repo, "locks")
        while p.poll() is None and not os.listdir(locks):
            time.sleep(0.002)
        p.kill()
        p.wait()
        self.assertTrue(os.listdir(locks))
        self.assertIsNone(self.run_it()["error"])

    def test_stopped_says_so(self):
        offsite.setup(self.repo, self.password)
        backup.backup(self.hub.data, self.copy)
        with mock.patch.object(offsite.Restic, "run", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_it()
        self.assertTrue(self.info()["failed"])

    def test_another_repository_starts_over(self):
        offsite.setup(self.repo, self.password)
        backup.backup(self.hub.data, self.copy)
        self.run_it()
        offsite.setup(self.path("repo2"), self.password)
        self.assertIsNone(self.info()["last_ok"])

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
