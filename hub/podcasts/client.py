"""The Hub's requests as the podcasts' service makes them: the collection `podcasts` alone, on one kept connection to the
service's own socket (access.OwnUser), or to a Hub on 127.0.0.1 for tests."""
import http.client
import json
import socket
from urllib.parse import quote, urlsplit

NAME = "podcasts"
TIMEOUT = 75        # above the 55 s a changes request may wait


class Offline(Exception):
    """The Hub isn't answering (stopped, being updated)."""


class Refused(Exception):
    def __init__(self, status, code):
        super().__init__("%d %s" % (status, code))
        self.status, self.code = status, code


class Conflict(Exception):
    """Someone else wrote or deleted the file first; version is the one there now."""

    def __init__(self, version):
        super().__init__("changed meanwhile")
        self.version = version


class _Unix(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("hub", timeout=timeout)
        self.unix = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.unix)


class Client:
    def __init__(self, where):
        """where: the socket's path, or http://127.0.0.1:PORT."""
        self.where, self.conn = where, None

    def close(self):
        if self.conn:
            self.conn.close()
            self.conn = None

    def request(self, method, url, body=None):
        """(status, headers, body). Any failure of the connection is Offline: the service then reads everything anew, so
        a request isn't tried again here."""
        try:
            if self.conn is None:
                self.conn = (http.client.HTTPConnection(urlsplit(self.where).netloc, timeout=TIMEOUT)
                             if self.where.startswith("http://") else _Unix(self.where, TIMEOUT))
            self.conn.request(method, url, body=body)
            r = self.conn.getresponse()
            return r.status, r.headers, r.read()
        except (OSError, http.client.HTTPException) as e:
            self.close()
            raise Offline(str(e) or type(e).__name__)

    @staticmethod
    def answer(status, data):
        try:
            d = json.loads(data)
        except ValueError:
            d = {}
        if status != 200:
            raise Refused(status, d.get("error", "?") if isinstance(d, dict) else "?")
        return d

    def _file(self, path):
        return "/v1/c/%s/files/%s" % (NAME, quote(path))

    def changes(self, since, wait):
        status, _, data = self.request("GET", "/v1/c/%s/changes?since=%d&wait=%d" % (NAME, since, wait))
        return self.answer(status, data)

    def get(self, path):
        """(version, bytes), the bytes None when it is gone. Refused when the Hub can't read it now (500: its content
        lost, a passing failure), which says nothing of whether it is there."""
        status, headers, data = self.request("GET", self._file(path))
        if status == 200:
            return int(headers["Hub-Version"]), data
        if status in (404, 410):
            return int(headers.get("Hub-Version") or 0), None
        return self.answer(status, data)

    def _write(self, method, path, base, body=None):
        status, headers, data = self.request(method, self._file(path) + "?base=%d" % base, body)
        if status == 409:
            raise Conflict(int(headers.get("Hub-Version") or 0))
        return self.answer(status, data)["version"]

    def put(self, path, data, base):
        return self._write("PUT", path, base, data)

    def delete(self, path, base):
        return self._write("DELETE", path, base)
