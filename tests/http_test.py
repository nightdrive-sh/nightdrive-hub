"""The Hub's HTTP side (hub/http.py) beyond the shared cases: connections kept alive between requests, bodies that are
refused before they are read, and a file bigger than one read.

    python3 tests/http_test.py
"""
import hashlib
import http.client
import json
import os
import socket
import threading
import time
import unittest
from unittest import mock

import helpers
from hub import http as hub_http


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.hub = helpers.TempHub()
        self.host = {"Host": "127.0.0.1:%d" % self.hub.port}

    def tearDown(self):
        self.hub.close()

    def conn(self):
        return http.client.HTTPConnection("127.0.0.1", self.hub.port, timeout=5)

    def test_many_requests_on_one_connection(self):
        c = self.conn()
        try:
            for i in range(5):
                c.request("PUT", "/v1/c/tasks/files/%d.ics?base=0" % i, body=b"x%d" % i, headers=self.host)
                self.assertEqual(c.getresponse().read() and 200, 200)
            c.request("GET", "/v1/c/tasks/changes", headers=self.host)
            r = c.getresponse()
            self.assertEqual(json.loads(r.read())["cursor"], 5)
        finally:
            c.close()

    def test_kept_alive_requests_dont_wait_for_delayed_acks(self):
        # With Nagle on, each answer's body waited ~40 ms for the client's delayed ACK: 20 requests took 0.8 s
        self.assertTrue(self.hub.server.RequestHandlerClass.disable_nagle_algorithm)
        c = self.conn()
        try:
            start = time.monotonic()
            for i in range(20):
                c.request("PUT", "/v1/c/tasks/files/%d.ics?base=0" % i, body=b"x", headers=self.host)
                c.getresponse().read()
            self.assertLess(time.monotonic() - start, 0.5)
        finally:
            c.close()

    def test_refused_body_closes_the_connection(self):
        # A conflict reads the body first, so the connection goes on; a missing base doesn't, so it must close
        c = self.conn()
        try:
            c.request("PUT", "/v1/c/tasks/files/a.ics", body=b"no base", headers=self.host)
            r = c.getresponse()
            r.read()
            self.assertEqual((r.status, r.getheader("Connection")), (400, "close"))
        finally:
            c.close()

    def test_no_length_and_too_large(self):
        s = socket.create_connection(("127.0.0.1", self.hub.port), timeout=5)
        try:
            s.sendall(b"PUT /v1/c/tasks/files/a.ics?base=0 HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n" % self.hub.port)
            self.assertIn(b" 411 ", s.recv(1000).split(b"\r\n")[0])
        finally:
            s.close()
        status, _, body = self.hub.request("PUT", "/v1/c/tasks/files/a.ics?base=0", headers={
            "Content-Length": str(hub_http.MAX_BODY + 1)}, body=b"")
        self.assertEqual((status, json.loads(body)["error"]), (413, "too_large"))

    def test_big_file_round_trip(self):
        data = os.urandom(3 * 1024 * 1024 + 7)
        status, reply = self.hub.json("PUT", "/v1/c/recorder/files/talk.wav?base=0", data)
        self.assertEqual((status, reply["hash"], reply["size"]), (200, hashlib.sha256(data).hexdigest(), len(data)))
        status, headers, body = self.hub.request("GET", "/v1/c/recorder/files/talk.wav")
        self.assertEqual((status, body), (200, data))
        self.assertEqual(headers["Content-Type"], "application/octet-stream")

    def test_bad_utf8_in_path_and_bad_numbers(self):
        self.assertEqual(self.hub.json("GET", "/v1/c/tasks/files/%FF.ics")[1]["error"], "bad_name")
        self.assertEqual(self.hub.json("GET", "/v1/c/tasks/changes?limit=0")[0], 400)
        self.assertEqual(self.hub.json("GET", "/v1/c/tasks/changes?limit=5001")[0], 400)
        self.assertEqual(self.hub.json("GET", "/v1/c/tasks/changes?since=-1")[0], 400)

    def test_waiting_changes_answer_when_a_write_comes(self):
        # Another device's write reaches a waiting request at once, not at the end of its wait
        self.hub.json("PUT", "/v1/c/tasks/files/a.ics?base=0", "a")
        got = {}

        def wait():
            start = time.monotonic()
            got["reply"] = self.hub.json("GET", "/v1/c/tasks/changes?since=1&wait=8")[1]
            got["took"] = time.monotonic() - start
        t = threading.Thread(target=wait)
        t.start()
        time.sleep(0.3)
        self.hub.json("PUT", "/v1/c/notes/files/n.md?base=0", "elsewhere")     # wakes it, but isn't its news
        time.sleep(0.3)
        self.assertTrue(t.is_alive())
        self.hub.json("PUT", "/v1/c/tasks/files/b.ics?base=0", "b")
        t.join(5)
        self.assertEqual([c["path"] for c in got["reply"]["changes"]], ["b.ics"])
        self.assertEqual(got["reply"]["cursor"], 3)
        self.assertLess(got["took"], 3)

    def test_waiting_changes_wake_on_a_deletion(self):
        self.hub.json("PUT", "/v1/c/tasks/files/a.ics?base=0", "a")
        got = {}
        t = threading.Thread(target=lambda: got.update(r=self.hub.json("GET", "/v1/c/tasks/changes?since=1&wait=8")))
        t.start()
        time.sleep(0.3)
        self.hub.json("DELETE", "/v1/c/tasks/files/a.ics?base=1")
        t.join(5)
        self.assertEqual(got["r"][1]["changes"][0]["deleted"], True)

    def test_waiting_changes_answer_empty_when_the_store_closes(self):
        got = {}
        t = threading.Thread(target=lambda: got.update(r=self.hub.json("GET", "/v1/c/tasks/changes?since=0&wait=30")))
        t.start()
        time.sleep(0.3)
        self.hub.store._announce(closing=True)
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(got["r"], (200, {"changes": [], "cursor": 0, "more": False, "damaged": []}))

    def test_file_names_stay_out_of_the_log(self):
        with mock.patch("sys.stderr") as err:
            self.hub.request("GET", "/v1/c/notes/files/Secret%20plans.md")
        self.assertFalse(err.write.called)


if __name__ == "__main__":
    unittest.main()
