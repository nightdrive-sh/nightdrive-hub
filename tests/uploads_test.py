"""Big files (hub/uploads.py and its requests) beyond the shared cases: a piece that breaks off half way, uploads kept
over a restart and dropped after a week, pieces bigger than `chunk`, reads from a byte on of a file bigger than one
read, and the rest of the Hub (doctor, backup) leaving unfinished uploads alone.

    python3 tests/uploads_test.py
"""
import hashlib
import json
import os
import socket
import time
import unittest
from unittest import mock

import helpers
from hub import backup, doctor, store, uploads


def sha(data):
    return hashlib.sha256(data).hexdigest()


def blob(n, seed=b"x"):
    out = b""
    while len(out) < n:
        out += hashlib.sha256(seed + str(len(out)).encode()).digest()
    return out[:n]


class UploadsHttpTest(unittest.TestCase):
    def setUp(self):
        self.hub = helpers.TempHub()

    def tearDown(self):
        self.hub.close()

    def start(self, path, data):
        status, up = self.hub.json("POST", "/v1/c/recorder/uploads/" + path,
                                   headers={"Hub-Hash": sha(data), "Hub-Size": str(len(data))})
        self.assertEqual(status, 200, up)
        return up

    def piece(self, up, offset, data):
        return self.hub.json("PUT", "/v1/uploads/%s?offset=%d" % (up, offset), data)

    def test_a_file_in_many_pieces(self):
        data = blob(300000)
        up = self.start("big.wav", data)
        for off in range(0, len(data), 70000):
            status, d = self.piece(up["upload"], off, data[off:off + 70000])
            self.assertEqual((status, d["received"]), (200, min(off + 70000, len(data))))
        status, d = self.hub.json("POST", "/v1/uploads/%s/commit?base=0" % up["upload"])
        self.assertEqual((status, d["size"], d["hash"]), (200, len(data), sha(data)))
        status, hdrs, body = self.hub.request("GET", "/v1/c/recorder/files/big.wav")
        self.assertEqual(body, data)
        self.assertEqual(os.listdir(os.path.join(self.hub.data, ".uploads")), [])
        self.assertEqual(os.listdir(os.path.join(self.hub.data, ".tmp")), [])

    def test_a_piece_that_breaks_off_keeps_what_came(self):
        data = blob(50000)
        up = self.start("a.wav", data)
        s = socket.create_connection(("127.0.0.1", self.hub.port))
        s.sendall(("PUT /v1/uploads/%s?offset=0 HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Length: %d\r\n\r\n"
                   % (up["upload"], self.hub.port, len(data))).encode() + data[:20000])
        s.shutdown(socket.SHUT_WR)      # the lid closes: the rest never comes
        s.recv(4096)
        s.close()
        for _ in range(50):
            again = self.start("a.wav", data)
            if again["received"] == 20000:
                break
            time.sleep(0.05)
        self.assertEqual((again["upload"], again["received"]), (up["upload"], 20000))
        self.assertEqual(self.piece(up["upload"], 20000, data[20000:])[1]["received"], len(data))
        status, d = self.hub.json("POST", "/v1/uploads/%s/commit?base=0" % up["upload"])
        self.assertEqual((status, d["hash"]), (200, sha(data)))

    def test_a_piece_over_chunk_is_refused_unread(self):
        up = self.start("a.wav", b"abcdef")
        with mock.patch.object(uploads, "CHUNK", 4):
            status, hdrs, body = self.hub.request("PUT", "/v1/uploads/%s?offset=0" % up["upload"], b"abcdef")
            self.assertEqual((status, json.loads(body)["error"]), (413, "too_large"))
            self.assertEqual(hdrs.get("Connection"), "close")
            self.assertEqual(self.hub.json("GET", "/v1/info")[1]["uploads"]["chunk"], 4)
        self.assertEqual(self.hub.json("GET", "/v1/uploads/" + up["upload"])[1]["received"], 0)

    def test_a_read_from_a_byte_on_bigger_than_one_read(self):
        data = blob(3 * store.CHUNK + 17)
        self.assertEqual(self.hub.request("PUT", "/v1/c/recorder/files/a.wav?base=0", data)[0], 200)
        status, hdrs, body = self.hub.request("GET", "/v1/c/recorder/files/a.wav",
                                              headers={"Range": "bytes=%d-" % (store.CHUNK + 5)})
        self.assertEqual((status, body), (206, data[store.CHUNK + 5:]))
        self.assertEqual(hdrs["Content-Range"], "bytes %d-%d/%d" % (store.CHUNK + 5, len(data) - 1, len(data)))
        self.assertEqual(hdrs["Hub-Hash"], sha(data))
        for other in ("bytes=0-99", "bytes=-5", "bytes=5-,8-", "items=5-", "bytes=x-"):
            status, hdrs, body = self.hub.request("GET", "/v1/c/recorder/files/a.wav", headers={"Range": other})
            self.assertEqual((status, len(body)), (200, len(data)), other)

    def test_an_empty_file_from_byte_0_is_the_whole_file(self):
        self.hub.request("PUT", "/v1/c/recorder/files/e.txt?base=0", b"")
        status, hdrs, body = self.hub.request("GET", "/v1/c/recorder/files/e.txt", headers={"Range": "bytes=0-"})
        self.assertEqual((status, body), (200, b""))


class UploadsStoreTest(unittest.TestCase):
    def setUp(self):
        self.hub = helpers.TempHub()
        self.up = self.hub.server.RequestHandlerClass.uploads

    def tearDown(self):
        self.hub.close()

    def test_kept_over_a_restart(self):
        u = self.up.start("recorder", "a.wav", sha(b"abcdef"), 6)
        self.up.piece(u["upload"], 0, _Stream(b"abc"), 3)
        again = uploads.Uploads(self.hub.store).start("recorder", "a.wav", sha(b"abcdef"), 6)
        self.assertEqual((again["upload"], again["received"]), (u["upload"], 3))

    def test_dropped_a_week_after_its_last_piece(self):
        old = self.up.start("recorder", "old.wav", sha(b"abc"), 3)
        new = self.up.start("recorder", "new.wav", sha(b"abc"), 3)
        week = time.time() - 7 * 86400 - 60
        os.utime(self.up._meta(old["upload"]), (week, week))
        half = os.path.join(self.up.dir, "0" * 32)      # bytes without meta: a stop in the middle of a start
        open(half, "wb").close()
        os.utime(half, (week, week))
        fresh = os.path.join(self.up.dir, "1" * 32)     # ... or a start being made right now
        open(fresh, "wb").close()
        self.up.sweep()
        self.assertRaises(uploads.Gone, self.up.state, old["upload"])
        self.assertEqual(self.up.state(new["upload"])["received"], 0)
        self.assertFalse(os.path.exists(half))
        self.assertTrue(os.path.exists(fresh))

    def test_known_content_is_a_link_and_survives_its_version_pruned(self):
        self.hub.request("PUT", "/v1/c/recorder/files/old.wav?base=0", b"recording")
        u = self.up.start("recorder", "new.wav", sha(b"recording"), 9)
        self.assertEqual(u["received"], 9)
        hist = os.path.join(self.hub.data, "recorder", "history", "1-old.wav")
        self.assertTrue(os.path.samefile(self.up._data(u["upload"]), hist))
        os.unlink(hist)         # pruned meanwhile: the upload still has its bytes
        entry, changed = self.up.commit(u["upload"], 0)
        self.assertEqual((entry.version, changed), (2, True))
        self.assertRaises(uploads.Refused, self.up.piece, self.up.start("recorder", "x.wav", sha(b"recording"),
                                                                       9)["upload"], 9, _Stream(b"!"), 1)

    def test_damaged_known_content_is_sent_again(self):
        # A history file of the same content that rotted: the upload takes the bytes, not the rot (#4685)
        self.hub.request("PUT", "/v1/c/recorder/files/old.wav?base=0", b"recording")
        hist = os.path.join(self.hub.data, "recorder", "history", "1-old.wav")
        with open(hist, "r+b") as f:
            f.write(b"R")
        u = self.up.start("recorder", "new.wav", sha(b"recording"), 9)
        self.assertEqual(u["received"], 0)
        self.assertEqual(self.up.piece(u["upload"], 0, _Stream(b"recording"), 9), 9)
        entry, changed = self.up.commit(u["upload"], 0)
        self.assertEqual((entry.version, entry.hash), (2, sha(b"recording")))

    def test_doctor_and_backup_leave_unfinished_uploads_alone(self):
        self.hub.request("PUT", "/v1/c/recorder/files/a.wav?base=0", b"a")
        self.up.start("recorder", "b.wav", sha(b"bb"), 2)
        self.assertEqual(doctor.check(self.hub.data), [])
        dest = os.path.join(self.hub.dir, "copy")
        backup.backup(self.hub.data, dest)
        self.assertFalse(os.path.exists(os.path.join(dest, ".uploads")))


class _Stream:
    def __init__(self, data):
        self.data = data

    def read(self, n):
        out, self.data = self.data[:n], self.data[n:]
        return out


if __name__ == "__main__":
    unittest.main()
