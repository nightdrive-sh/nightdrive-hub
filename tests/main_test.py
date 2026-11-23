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

    def test_bad_arguments(self):
        for args in (["serve"], ["serve", "--data", "x", "--port", "1", "--socket", "/tmp/s"],
                     ["serve", "--data", "x", "--port", "1", "--owner", "me@example.com"], []):
            with self.subTest(args=args):
                p = self.run_hub(*args)
                p.communicate(timeout=10)
                self.assertEqual(p.returncode, 2)


if __name__ == "__main__":
    unittest.main()
