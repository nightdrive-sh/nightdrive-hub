"""Who gets into the Hub (hub/access.py): on the socket only tailscaled and only the owner's login through it; on
127.0.0.1 only a Host of its own.

    python3 tests/access_test.py
"""
import http.client
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

import helpers  # noqa: F401
from hub import access, http as hub_http, store

OWNER = "me@example.com"


class LocalTest(unittest.TestCase):
    def test_own_host_only(self):
        a = access.Local(8123)
        self.assertTrue(a.allowed({"Host": "127.0.0.1:8123"}))
        self.assertTrue(a.allowed({"Host": "localhost:8123"}))
        self.assertFalse(a.allowed({"Host": "evil.example:8123"}))     # a rebound name
        self.assertFalse(a.allowed({"Host": "127.0.0.1:9999"}))
        self.assertFalse(a.allowed({}))


class TailnetTest(unittest.TestCase):
    def tailnet(self, login):
        return access.Tailnet(access.Owner(ask=lambda: login))

    def test_owner_gets_in(self):
        self.assertTrue(self.tailnet(OWNER).allowed({"Tailscale-User-Login": OWNER}))

    def test_no_login_is_refused_not_taken_as_local(self):
        self.assertFalse(self.tailnet(OWNER).allowed({}))
        self.assertFalse(self.tailnet(OWNER).allowed({"Tailscale-User-Login": ""}))

    def test_another_user_is_refused(self):
        self.assertFalse(self.tailnet(OWNER).allowed({"Tailscale-User-Login": "friend@example.com"}))

    def test_no_owner_known_lets_no_one_in(self):
        self.assertFalse(self.tailnet(None).allowed({"Tailscale-User-Login": OWNER}))

    def test_owner_given_is_used_without_asking(self):
        o = access.Owner(fixed=OWNER, ask=lambda: self.fail("asked Tailscale"))
        self.assertTrue(access.Tailnet(o).allowed({"Tailscale-User-Login": OWNER}))

    def test_owner_is_asked_again_only_after_a_while(self):
        asked = []
        o = access.Owner(ask=lambda: asked.append(1) or OWNER)
        o.get()
        o.get()
        self.assertEqual(len(asked), 1)
        o.at -= access.OWNER_KEEP + 1
        o.get()
        self.assertEqual(len(asked), 2)

    def test_tailscale_status(self):
        def run(status):
            out = mock.Mock(stdout=json.dumps(status).encode())
            with mock.patch.object(subprocess, "run", return_value=out):
                return access.tailscale_owner()
        user = {"BackendState": "Running", "Self": {"UserID": 7}, "User": {"7": {"LoginName": OWNER}}}
        self.assertEqual(run(user), OWNER)
        self.assertIsNone(run(dict(user, Self={"UserID": 7, "Tags": ["tag:server"]})))
        self.assertIsNone(run(dict(user, BackendState="Stopped")))
        with mock.patch.object(subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(access.tailscale_owner())


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("hub", timeout=5)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(self.path)


class SocketTest(unittest.TestCase):
    """The real wiring: the socket's peer check and the login check together."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hub-access-")
        self.sock = os.path.join(self.dir, "run", "hub.sock")
        self.store = store.Store(os.path.join(self.dir, "data"))
        access.make_socket_dir(self.sock)
        self.server = hub_http.make_server(self.store, access.Tailnet(access.Owner(fixed=OWNER)), sock=self.sock)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.store.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def get(self, headers):
        conn = UnixConnection(self.sock)
        try:
            conn.request("GET", "/v1/info", headers=headers)
            return conn.getresponse().status
        finally:
            conn.close()

    def test_socket_is_its_users_alone(self):
        self.assertEqual(os.stat(self.sock).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.dirname(self.sock)).st_mode & 0o777, 0o700)

    def test_only_tailscaled_may_connect(self):
        # The test runs as a user, not as root, so it is "anyone but tailscaled": dropped without an answer
        if os.getuid() == access.TAILSCALED_UID:
            self.skipTest("runs as root")
        with self.assertRaises((http.client.RemoteDisconnected, ConnectionResetError)):
            self.get({"Tailscale-User-Login": OWNER})

    def test_through_tailscaled_only_the_owner(self):
        with mock.patch.object(access, "TAILSCALED_UID", os.getuid()):
            self.assertEqual(self.get({"Tailscale-User-Login": OWNER}), 200)
            self.assertEqual(self.get({"Tailscale-User-Login": "friend@example.com"}), 403)
            self.assertEqual(self.get({}), 403)


class SocketDirTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hub-sock-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_a_socket_left_behind_is_removed(self):
        path = os.path.join(self.dir, "hub.sock")
        s = socket.socket(socket.AF_UNIX)
        s.bind(path)
        s.close()
        access.make_socket_dir(path)
        self.assertFalse(os.path.exists(path))

    def test_anything_else_there_is_kept(self):
        path = os.path.join(self.dir, ".bashrc")       # a mistyped --socket
        with open(path, "w") as f:
            f.write("mine")
        with self.assertRaises(FileExistsError):
            access.make_socket_dir(path)
        with open(path) as f:
            self.assertEqual(f.read(), "mine")


class LocalServerTest(unittest.TestCase):
    def test_other_host_is_refused(self):
        hub = helpers.TempHub()
        try:
            self.assertEqual(hub.request("GET", "/v1/info")[0], 200)
            status, _, body = hub.request("GET", "/v1/info", headers={"Host": "evil.example:%d" % hub.port})
            self.assertEqual((status, json.loads(body)["error"]), (403, "forbidden"))
        finally:
            hub.close()


if __name__ == "__main__":
    unittest.main()
