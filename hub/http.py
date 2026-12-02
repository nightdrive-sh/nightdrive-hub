"""The Hub's HTTP requests (protocol.md › Requests): routes, answers and the two kinds of server (access.py).

HTTP/1.1 with keep-alive, because a sync is many small requests in a row. Every answer has a Content-Length, and an
answer given before the body was read closes the connection, so the unread body can't be taken for the next request.
"""
import json
import os
import socket
import socketserver
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from . import names, store as store_mod

MAX_BODY = 64 * 1024 * 1024     # protocol.md › Write; Recorder's big files go in pieces later (Hub 7)
DEFAULT_LIMIT = 1000
MAX_LIMIT = 5000
# protocol.md › Changes: a changes request may wait this long at most. Under a minute, so no proxy on the way
# (tailscale serve, a phone's network) takes the quiet connection for a dead one first.
MAX_WAIT = 55
FILE_PREFIX = "/v1/c/"


class Fail(Exception):
    """An answer {"error": code, "message": ...} with this status."""

    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _int(query, key, default=None, low=0, high=None):
    vals = query.get(key)
    if not vals:
        if default is None:
            raise Fail(400, "bad_request", "'%s' is needed" % key)
        return default
    try:
        n = int(vals[0])
    except ValueError:
        raise Fail(400, "bad_request", "'%s' is a number" % key)
    if n < low or (high is not None and n > high):
        raise Fail(400, "bad_request", "'%s' is out of range" % key)
    return n


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "NightdriveHub/1"
    store = None        # store.Store, set by make_server
    access = None       # access.Tailnet or access.Local

    def log_message(self, fmt, *args):
        pass        # paths are people's file names: they stay out of the journal

    # Answers

    def _head(self, status, length, ctype, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Hub-Server", self.store.server_id)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        if not self._body_read and self.headers.get("Content-Length", "0").strip() not in ("", "0"):
            self.send_header("Connection", "close")     # a body left unread would be taken for the next request
        self.end_headers()

    def _json(self, status, body):
        data = json.dumps(body).encode()
        self._head(status, len(data), "application/json")
        self.wfile.write(data)

    def _state(self, status, coll, entry):
        """A file's state as a read gives it: content and its version, a tombstone, or nothing (version 0)."""
        if entry is None:
            return self._head(status, 0, "application/octet-stream", {"Hub-Version": "0"})
        if entry.deleted:
            return self._head(status, 0, "application/octet-stream",
                              {"Hub-Version": str(entry.version), "Hub-Deleted": "1"})
        with open(self.store.content_path(coll, entry), "rb") as f:
            self._head(status, entry.size, "application/octet-stream",
                       {"Hub-Version": str(entry.version), "Hub-Hash": entry.hash})
            while True:
                chunk = f.read(store_mod.CHUNK)
                if not chunk:
                    break
                self.wfile.write(chunk)

    # Requests

    def do_GET(self):
        self._handle("GET")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")

    # Without these, http.server answers other methods with its own 501 page instead of the protocol's 405
    def do_POST(self):
        self._handle("POST")

    def do_PATCH(self):
        self._handle("PATCH")

    def _handle(self, method):
        self._body_read = False     # one handler serves every request on a kept-alive connection
        try:
            if not self.access.allowed(self.headers):
                raise Fail(403, "forbidden", "Only the Hub's own user")
            self._route(method)
        except Fail as e:
            self._json(e.status, {"error": e.code, "message": e.message})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _route(self, method):
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if url.path == "/v1/info":
            self._only(method, "GET")
            return self._json(200, {"name": "Nightdrive Hub", "protocol": 1, "server": self.store.server_id})
        if url.path == "/v1/collections":
            self._only(method, "GET")
            return self._json(200, {"collections": self.store.collections()})
        if url.path.startswith(FILE_PREFIX):
            coll, _, rest = url.path[len(FILE_PREFIX):].partition("/")
            try:
                names.check_collection(coll)
            except names.BadName as e:
                raise Fail(400, "bad_name", str(e))
            if rest == "changes":
                self._only(method, "GET")
                return self._changes(coll, query)
            if rest.startswith("files/"):
                return self._file(method, coll, rest[len("files/"):], query)
        raise Fail(404, "not_found", "No such request")

    def _only(self, method, allowed):
        if method != allowed:
            raise Fail(405, "method", "Only %s here" % allowed)

    def _changes(self, coll, query):
        since = _int(query, "since", default=0)
        limit = _int(query, "limit", default=DEFAULT_LIMIT, low=1, high=MAX_LIMIT)
        wait = _int(query, "wait", default=0, high=MAX_WAIT)
        if wait:
            entries, cursor, more = self.store.wait_changes(coll, since, limit, wait)
        else:
            entries, cursor, more = self.store.changes(coll, since, limit)
        self._json(200, {"changes": [{"path": e.path, "version": e.version, "hash": e.hash, "size": e.size,
                                      "deleted": e.deleted} for e in entries],
                         "cursor": cursor, "more": more})

    def _file(self, method, coll, raw, query):
        try:
            path = names.check_path(unquote(raw, errors="strict"))
        except UnicodeDecodeError:
            raise Fail(400, "bad_name", "A path is UTF-8")
        except names.BadName as e:
            raise Fail(400, "bad_name", str(e))
        if method not in ("GET", "PUT", "DELETE"):
            raise Fail(405, "method", "Only GET, PUT and DELETE here")
        if method == "GET":
            entry = self.store.get(coll, path)
            if entry is None:
                raise Fail(404, "not_found", "No such file")
            return self._state(410 if entry.deleted else 200, coll, entry)
        base = _int(query, "base")
        if method == "PUT":
            return self._put(coll, path, base)
        try:
            entry, changed = self.store.delete(coll, path, base)
        except KeyError:
            raise Fail(404, "not_found", "No such file")
        except store_mod.Conflict as c:
            return self._state(409, coll, c.entry)
        self._json(200, {"version": entry.version, "changed": changed})

    def _put(self, coll, path, base):
        if "Content-Length" not in self.headers:
            raise Fail(411, "length_required", "Content-Length is needed")
        try:
            length = int(self.headers["Content-Length"])
        except ValueError:
            raise Fail(400, "bad_request", "Content-Length is a number")
        if length < 0:
            raise Fail(400, "bad_request", "Content-Length is a number")
        if length > MAX_BODY:
            raise Fail(413, "too_large", "A file is at most %d bytes" % MAX_BODY)
        try:
            upload = self.store.receive(self.rfile, length, self.headers.get("Hub-Hash"))
        except store_mod.BadUpload as e:
            raise Fail(400, "bad_request", str(e))
        finally:
            self._body_read = True
        try:
            entry, changed = self.store.put(coll, path, base, upload)
        except store_mod.Conflict as c:
            return self._state(409, coll, c.entry)
        except store_mod.Clash as e:
            raise Fail(400, "path_clash", str(e))
        self._json(200, {"version": entry.version, "hash": entry.hash, "size": entry.size, "changed": changed})


class LocalHandler(Handler):
    # An answer is written in two pieces (headers, then body). On TCP, Nagle holds the second back until the first is
    # ACKed, and the client delays that ACK: 40 ms on every request of a kept-alive connection. Only for TCP: a Unix
    # socket has no Nagle, and setting TCP_NODELAY on one fails.
    disable_nagle_algorithm = True


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True


class SocketServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """HTTP on a Unix socket, for tailscaled alone (access.py)."""
    daemon_threads = True
    request_queue_size = socket.SOMAXCONN   # tailscaled answers 502 rather than wait on a full backlog

    def verify_request(self, request, client_address):
        return self.access.verify(request)


def make_server(store, access, port=None, sock=None):
    """A server on 127.0.0.1:port (access.Local) or on the Unix socket `sock` (access.Tailnet)."""
    base = Handler if sock else LocalHandler
    handler = type("HubHandler", (base,), {"store": store, "access": access})
    if sock is None:
        return LocalServer(("127.0.0.1", port), handler)
    old = os.umask(0o177)       # the socket rw for its user alone; root (tailscaled) gets in regardless
    try:
        server = SocketServer(sock, handler)
    finally:
        os.umask(old)
    server.access = access
    return server
