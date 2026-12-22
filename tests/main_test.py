"""The Hub's command (hub/main.py), started as a process the way a service would: it says where it serves, answers,
and stops cleanly on SIGTERM.

    python3 tests/main_test.py
"""
import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest

import helpers


class MainTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hub-main-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def run_hub(self, *args):
        return subprocess.Popen([sys.executable, "-m", "hub", *args], cwd=helpers.ROOT, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def test_serve_on_a_free_port_then_stop(self):
        data = os.path.join(self.dir, "data")
        p = self.run_hub("serve", "--data", data, "--port", "0")
        try:
            line = p.stdout.readline()
            port = int(re.search(r"127\.0\.0\.1:(\d+)", line).group(1))
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", "/v1/info")
            info = json.loads(c.getresponse().read())
            c.close()
            self.assertIn(info["server"], line)
            self.assertTrue(os.path.exists(os.path.join(data, "hub.db")))
        finally:
            p.send_signal(signal.SIGTERM)
            self.assertEqual(p.wait(timeout=5), 0)
            p.stdout.close()
            p.stderr.close()

    def test_a_stop_while_a_connection_is_taken(self):
        """The signal comes as the main thread has started a connection's thread and that has already ended: the stop
        was swallowed there, and the Hub served on until systemd killed it (Nightdrive #5766)."""
        code = ("import os, signal, sys, threading\n"
                "from hub import main\n"
                "start = threading.Thread.start\n"
                "def started(self):\n"
                "    start(self)\n"
                "    self.join()\n"
                "    os.kill(os.getpid(), signal.%s)\n"
                "threading.Thread.start = started\n"
                "sys.exit(main.main(sys.argv[1:]))\n")
        for name in ("SIGTERM", "SIGINT"):
            with self.subTest(signal=name):
                p = subprocess.Popen([sys.executable, "-c", code % name, "serve", "--data",
                                      os.path.join(self.dir, name), "--port", "0"], cwd=helpers.ROOT,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    port = int(re.search(r"127\.0\.0\.1:(\d+)", p.stdout.readline()).group(1))
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    c.request("GET", "/v1/info", headers={"Connection": "close"})
                    self.assertEqual(c.getresponse().status, 200)
                    c.close()
                    self.assertEqual(p.wait(timeout=5), 0)
                    self.assertEqual(p.stderr.read(), "")
                finally:
                    p.kill()
                    p.wait()
                    p.stdout.close()
                    p.stderr.close()

    def test_bad_arguments(self):
        for args in (["serve"], ["serve", "--data", "x", "--port", "1", "--socket", "/tmp/s"],
                     ["serve", "--data", "x", "--port", "1", "--owner", "me@example.com"], []):
            with self.subTest(args=args):
                p = self.run_hub(*args)
                p.communicate(timeout=10)
                self.assertEqual(p.returncode, 2)

    def hub_json(self, *args, code=0):
        p = subprocess.run([sys.executable, "-m", "hub", *args, "--json"], cwd=helpers.ROOT, capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(p.returncode, code, p.stderr)
        return json.loads(p.stdout)

    def test_backup_restore_doctor_prune_with_json(self):
        data, copy, new = (os.path.join(self.dir, n) for n in ("data", "copy", "new"))
        p = self.run_hub("serve", "--data", data, "--port", "0")
        try:
            p.stdout.readline()
            self.assertEqual(self.hub_json("doctor", "--data", data), {"problems": [], "fixed": 0, "moved_to": None})
            self.assertEqual(self.hub_json("backup", "--data", data, copy)["files"], 0)
            self.assertEqual(self.hub_json("prune", "--data", data, "--dry-run")["versions"], 0)
            busy = self.hub_json("restore", copy, "--data", data, code=1)
            self.assertIn("isn't empty", busy["error"])
        finally:
            p.send_signal(signal.SIGTERM)
            p.wait(timeout=5)
            p.stdout.close()
            p.stderr.close()
        r = self.hub_json("restore", copy, "--data", new)
        self.assertEqual(r["files"], 0)
        self.assertNotEqual(r["server"], r["restored_from"])
        self.assertEqual(self.hub_json("doctor", "--data", os.path.join(self.dir, "none"), code=1)["error"][:9],
                         "No Hub in")


if __name__ == "__main__":
    unittest.main()
