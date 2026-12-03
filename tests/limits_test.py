"""What keeps a stuck client or a full disk from taking the Hub down (hub/limits.py and its use in http.py and
uploads.py): quiet and slow connections closed, connections over the limit answered 503, writes and uploads refused
507 under the disk's floor, a body framed only by one Content-Length of digits, and a failure the Hub doesn't expect
answered 500 without naming anyone's file.

    python3 tests/limits_test.py
"""
import contextlib
import errno
import hashlib
import io
import os
import socket
import sqlite3
import time
import unittest
from unittest import mock

import helpers
from hub import limits, store, uploads


def sha(data):
    return hashlib.sha256(data).hexdigest()


def wait_for(cond, seconds=5):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


class HubCase(unittest.TestCase):
    def setUp(self):
        self.hub = helpers.TempHub()
        self.handler = self.hub.server.RequestHandlerClass

    def tearDown(self):
        self.hub.close()

    def raw(self, head, body=b"", read=True):
        """The Hub's answer to a request written by hand, and whether it closed the connection after it."""
        s = socket.create_connection(("127.0.0.1", self.hub.port), timeout=5)
        s.sendall(head.replace("HOST", "127.0.0.1:%d" % self.hub.port).encode("utf-8") + body)
        if not read:
            return s
        data = b""
        try:
            while True:
                more = s.recv(65536)
                if not more:
                    return data, True
                data += more
                if b"\r\n\r\n" in data:
                    head_, _, rest = data.partition(b"\r\n\r\n")
                    n = [int(line.split(b":")[1]) for line in head_.split(b"\r\n")
                         if line.lower().startswith(b"content-length:")][0]
                    if len(rest) >= n:
                        s.settimeout(0.5)
                        try:
                            return data, s.recv(1) == b""
                        except socket.timeout:
                            return data, False
        finally:
            s.close()

    def tmp_files(self):
        return os.listdir(os.path.join(self.hub.data, ".tmp"))

    def start(self, path, data, status=200):
        got, up = self.hub.json("POST", "/v1/c/recorder/uploads/" + path,
                                headers={"Hub-Hash": sha(data), "Hub-Size": str(len(data))})
        self.assertEqual(got, status, up)
        return up


class FramingTest(HubCase):
    def test_content_length_is_digits_only(self):
        for value in ("+5", "1_0", "05_", "0x5", "5.0", "\u0665"):
            head = "PUT /v1/c/t/files/a?base=0 HTTP/1.1\r\nHost: HOST\r\nContent-Length: %s\r\n\r\n" % value
            data, closed = self.raw(head, b"hello")
            self.assertIn(b" 400 ", data.split(b"\r\n")[0], value)
            self.assertTrue(closed, value)
        self.assertEqual(self.hub.request("GET", "/v1/c/t/files/a")[0], 404)

    def test_two_lengths_and_chunked_are_refused(self):
        data, closed = self.raw("PUT /v1/c/t/files/a?base=0 HTTP/1.1\r\nHost: HOST\r\nContent-Length: 5\r\n"
                                "Content-Length: 6\r\n\r\n", b"hello!")
        self.assertIn(b" 400 ", data)
        self.assertTrue(closed)
        data, closed = self.raw("PUT /v1/c/t/files/a?base=0 HTTP/1.1\r\nHost: HOST\r\nTransfer-Encoding: chunked\r\n"
                                "\r\n", b"5\r\nhello\r\n0\r\n\r\n")
        self.assertIn(b" 400 ", data)
        self.assertTrue(closed)
        self.assertEqual(self.hub.request("GET", "/v1/c/t/files/a")[0], 404)

    def test_hub_server_only_for_who_is_let_in(self):
        status, hdrs, _ = self.hub.request("GET", "/v1/info", headers={"Host": "evil.example:%d" % self.hub.port})
        self.assertEqual(status, 403)
        self.assertNotIn("Hub-Server", hdrs)
        status, hdrs, _ = self.hub.request("GET", "/v1/info")
        self.assertEqual(hdrs["Hub-Server"], self.hub.store.server_id)


class FailureTest(HubCase):
    def test_unexpected_failure_answers_500_without_details(self):
        err = io.StringIO()
        with mock.patch.object(store.Store, "get", side_effect=RuntimeError("/home/someone/secret-diary.md")), \
                contextlib.redirect_stderr(err):
            status, hdrs, body = self.hub.request("GET", "/v1/c/notes/files/secret-diary.md")
        self.assertEqual(status, 500)
        self.assertNotIn(b"secret", body)
        self.assertIn("RuntimeError", err.getvalue())
        self.assertNotIn("secret", err.getvalue())
        self.assertEqual(self.hub.request("GET", "/v1/info")[0], 200)     # the Hub serves on

    def test_disk_full_while_writing_answers_507(self):
        with mock.patch.object(store.Store, "receive", side_effect=OSError(errno.ENOSPC, "No space left")):
            status, d = self.hub.json("PUT", "/v1/c/t/files/a?base=0", b"hello")
        self.assertEqual((status, d["error"]), (507, "full"))
        with mock.patch.object(store.Store, "_put", side_effect=sqlite3.OperationalError("database or disk is full")):
            status, d = self.hub.json("PUT", "/v1/c/t/files/a?base=0", b"hello")
        self.assertEqual((status, d["error"]), (507, "full"))
        self.assertEqual(self.tmp_files(), [])

    def test_a_history_file_pruned_after_known_is_sent_after_all(self):
        with mock.patch.object(store.Store, "known", return_value=os.path.join(self.hub.data, "gone")):
            up = self.start("a.wav", b"abc")
        self.assertEqual(up["received"], 0)

    def test_a_made_up_upload_id_takes_no_lock(self):
        for up in ("zz", "../x", "a" * 33):
            status, _ = self.hub.json("PUT", "/v1/uploads/%s?offset=0" % up, b"x")
            self.assertEqual(status, 404)
            status, _ = self.hub.json("POST", "/v1/uploads/%s/commit?base=0" % up)
            self.assertEqual(status, 404)
        self.assertEqual(self.handler.uploads._locks, {})


class DiskTest(HubCase):
    def test_writes_and_uploads_refused_under_the_floor(self):
        up = self.start("a.wav", b"abcdef")
        with mock.patch.object(limits, "free", return_value=limits.floor(self.hub.data) + 3):
            status, d = self.hub.json("PUT", "/v1/c/t/files/a?base=0", b"hello")
            self.assertEqual((status, d["error"]), (507, "full"))
            self.assertEqual(self.hub.request("PUT", "/v1/c/t/files/b?base=0", b"hi")[0], 200)     # 2 bytes fit
            self.start("b.wav", b"abcd", status=507)
            status, d = self.hub.json("PUT", "/v1/uploads/%s?offset=0" % up["upload"], b"abcd")
            self.assertEqual((status, d["error"]), (507, "full"))
            self.assertEqual(self.hub.json("PUT", "/v1/uploads/%s?offset=0" % up["upload"], b"abc")[0], 200)
        self.assertEqual(self.tmp_files(), [])

    def test_unfinished_uploads_count_against_the_floor(self):
        self.start("a.wav", b"x" * 100)
        with mock.patch.object(limits, "free", return_value=limits.floor(self.hub.data) + 150):
            self.start("b.wav", b"y" * 60, status=507)      # 100 + 60 over 150
            self.start("b.wav", b"y" * 50)

    def test_too_many_unfinished_uploads(self):
        with mock.patch.object(uploads, "MAX_OPEN", 2):
            self.start("a.wav", b"a")
            self.start("b.wav", b"b")
            self.start("c.wav", b"c", status=507)
            self.start("a.wav", b"a")       # one of them found again is no more

    def test_hub_size_too_big_or_not_digits(self):
        for size, status in ((str(uploads.MAX_SIZE + 1), 413), ("+5", 400), ("1_0", 400), ("", 400)):
            got, _ = self.hub.json("POST", "/v1/c/r/uploads/a.wav", headers={"Hub-Hash": "0" * 64, "Hub-Size": size})
            self.assertEqual(got, status, size)


class SlowClientTest(HubCase):
    def test_a_quiet_body_is_dropped_and_its_upload_freed(self):
        self.handler.timeout = 0.3
        data = b"0123456789" * 1000
        up = self.start("a.wav", data)
        s = self.raw("PUT /v1/uploads/%s?offset=0 HTTP/1.1\r\nHost: HOST\r\nContent-Length: %d\r\n\r\n"
                     % (up["upload"], len(data)), data[:4000], read=False)
        s2 = self.raw("PUT /v1/c/t/files/a?base=0 HTTP/1.1\r\nHost: HOST\r\nContent-Length: 10\r\n\r\n", b"abc",
                      read=False)
        try:
            self.assertTrue(wait_for(lambda: s.recv(10) == b""))       # closed by the Hub, unanswered
            self.assertTrue(wait_for(lambda: self.tmp_files() == []))
            again = self.start("a.wav", data)
            self.assertEqual(again["received"], 4000)
            self.assertEqual(self.hub.json("PUT", "/v1/uploads/%s?offset=4000" % up["upload"], data[4000:])[0], 200)
        finally:
            s.close()
            s2.close()

    def test_a_trickling_body_has_a_deadline(self):
        now = [0.0]
        stream = io.BufferedReader(io.BytesIO(b"x" * 100))
        with mock.patch.object(limits, "TIMEOUT", 10), mock.patch.object(limits, "MIN_RATE", 10):
            body = limits.Body(stream, None, 100, clock=lambda: now[0])     # 10 s + 100 bytes at 10 a second
        self.assertEqual(body.read(5), b"xxxxx")
        now[0] = 19.9
        self.assertEqual(body.read(5), b"xxxxx")
        now[0] = 20.0
        with self.assertRaises(TimeoutError):
            body.read(5)


class ConnectionsTest(HubCase):
    def test_connections_over_the_limit_are_answered_503(self):
        self.hub.server.connections = 2
        held = [self.raw("GET /v1/info HTTP/1.1\r\nHost: HOST\r\n\r\n", read=False) for _ in range(2)]
        try:
            for s in held:
                self.assertIn(b" 200 ", s.recv(4096))      # served, and kept alive
            data, closed = self.raw("GET /v1/info HTTP/1.1\r\nHost: HOST\r\n\r\n")
            self.assertIn(b" 503 ", data)
            self.assertIn(b"Retry-After: 5", data)
            self.assertNotIn(b"Hub-Server", data)
            self.assertTrue(closed)
        finally:
            for s in held:
                s.close()
        self.assertTrue(wait_for(lambda: self.hub.request("GET", "/v1/info")[0] == 200))


class FullTest(unittest.TestCase):
    def test_what_counts_as_a_full_disk(self):
        self.assertTrue(limits.is_full(OSError(errno.ENOSPC, "x")))
        self.assertTrue(limits.is_full(OSError(errno.EDQUOT, "x")))
        self.assertTrue(limits.is_full(sqlite3.OperationalError("database or disk is full")))
        self.assertFalse(limits.is_full(OSError(errno.EACCES, "x")))
        self.assertFalse(limits.is_full(sqlite3.OperationalError("database is locked")))


if __name__ == "__main__":
    unittest.main()
