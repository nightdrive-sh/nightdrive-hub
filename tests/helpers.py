"""A Hub on 127.0.0.1 in a throwaway folder, for the tests that speak HTTP to it."""
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
CASES = os.path.join(ROOT, "tests", "cases")

from hub import access, http as hub_http, store  # noqa: E402


class TempHub:
    """A running Hub: `request()` speaks to it, `close()` stops it and removes its data."""

    def __init__(self, folder=None):
        """`folder`: an earlier TempHub's dir, its Hub started again on the same data (stop() first)."""
        self.dir = folder or tempfile.mkdtemp(prefix="hub-test-")
        self.data = os.path.join(self.dir, "data")
        self.store = store.Store(self.data)
        self.access = access.Local(0)
        self.server = hub_http.make_server(self.store, self.access, port=0)
        self.port = self.access.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)
        self.thread.start()

    def request(self, method, url, body=None, headers=None):
        """(status, headers as a dict, body bytes). Host is the Hub's own unless `headers` says otherwise."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            hdrs = {"Host": "127.0.0.1:%d" % self.port}
            hdrs.update(headers or {})
            data = body.encode() if isinstance(body, str) else body
            conn.request(method, url, body=data, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def json(self, method, url, body=None, headers=None):
        status, hdrs, data = self.request(method, url, body, headers)
        return status, json.loads(data) if data else None

    def stop(self):
        """Stops it and leaves its data, for a TempHub(folder) to start again."""
        self.server.shutdown()
        self.server.server_close()
        self.store.close()

    def close(self):
        self.stop()
        shutil.rmtree(self.dir, ignore_errors=True)


def load_case(name):
    with open(os.path.join(CASES, name)) as f:
        return json.load(f)
