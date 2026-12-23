"""The Hub's HTTP requests (protocol.md › Requests): routes, answers and the two kinds of server (access.py).
Big files' uploads are in uploads.py, their requests here too.

HTTP/1.1 with keep-alive, because a sync is many small requests in a row. Every answer has a Content-Length, and an
answer given before the body was read closes the connection, so the unread body can't be taken for the next request.
A body comes with a Content-Length of digits only, never chunked: anything else is refused and the connection closed,
as a proxy in front might read the body's end differently. Timeouts, the connections served at once and the disk's
floor are in limits.py. A failure the Hub doesn't expect answers 500 with no details (they would name people's files)
and leaves one line in the journal.
"""
import json
import os
import sqlite3
import re
import socket
import socketserver
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from . import limits, names, offsite, store as store_mod, uploads as uploads_mod

MAX_BODY = 64 * 1024 * 1024     # protocol.md › Write; a bigger file goes in pieces (Big files)
DEFAULT_LIMIT = 1000
MAX_LIMIT = 5000
# protocol.md › Changes: a changes request may wait this long at most. Under a minute, so no proxy on the way
# (tailscale serve, a phone's network) takes the quiet connection for a dead one first.
MAX_WAIT = 55
FILE_PREFIX = "/v1/c/"
UPLOAD_PREFIX = "/v1/uploads/"
RANGE = re.compile(r"bytes=([0-9]{1,18})-")
DIGITS = re.compile(r"[0-9]{1,18}")
GONE = (ConnectionError, TimeoutError, socket.timeout)     # socket.timeout is TimeoutError from Python 3.10 on


class Fail(Exception):
    """An answer {"error": code, "message": ...} with this status."""

    def __init__(self, status, code, message, **extra):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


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
    timeout = limits.TIMEOUT    # StreamRequestHandler sets it on the socket: a quiet connection is closed
    store = None        # store.Store, set by make_server
    uploads = None      # uploads.Uploads of the same store
    access = None       # access.Tailnet or access.Local

    def log_message(self, fmt, *args):
        pass        # paths are people's file names: they stay out of the journal

    # Answers

    def _head(self, status, length, ctype, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        if self._allowed:
            self.send_header("Hub-Server", self.store.server_id)   # not told to whoever isn't let in
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        if self.close_connection or (not self._body_read and self.headers.get("Content-Length", "0") != "0"):
            self.close_connection = True
            self.send_header("Connection", "close")     # a body left unread would be taken for the next request
        self._answered = True
        self.end_headers()

    def _json(self, status, body, extra=None):
        data = json.dumps(body).encode()
        self._head(status, len(data), "application/json", extra)
        self.wfile.write(data)

    def _state(self, status, coll, entry, start=None, body=True):
        """A file's state as a read gives it: content and its version, a tombstone, or nothing (version 0). With
        `start`, the content from that byte on (206, Range); without `body`, the headers alone (an upload's 409). A
        409 of a version whose content is lost is its headers alone with Hub-Damaged: 1, so the client can write over
        it or send the same content again, which mends it (#4916); a read of it is 500 damaged."""
        if entry is None:
            return self._head(status, 0, "application/octet-stream", {"Hub-Version": "0"})
        if entry.deleted:
            return self._head(status, 0, "application/octet-stream",
                              {"Hub-Version": str(entry.version), "Hub-Deleted": "1"})
        hdrs = {"Hub-Version": str(entry.version), "Hub-Hash": entry.hash}
        if status == 409 and not self.store.has_content(coll, entry):
            hdrs["Hub-Damaged"] = "1"
            return self._head(status, 0, "application/octet-stream", hdrs)
        if not body:
            return self._head(status, 0, "application/octet-stream", hdrs)
        try:
            f = open(self.store.content_path(coll, entry), "rb")
        except FileNotFoundError:
            self.store.has_content(coll, entry)     # remembered as lost: the changes answer lists it
            # Its history file is lost (hub doctor: damaged). This file's trouble alone: the client skips it and
            # syncs the rest (#4681). The journal gets no name, as for any failure
            print("hub: a read found its content lost (hub doctor)", file=sys.stderr, flush=True)
            raise Fail(500, "damaged", "This file's content is lost on the Hub: hub doctor names it")
        with f:
            if start is not None:
                hdrs["Content-Range"] = "bytes %d-%d/%d" % (start, entry.size - 1, entry.size)
                f.seek(start)
            self._head(status, entry.size - (start or 0), "application/octet-stream", hdrs)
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
        # One handler serves every request on a kept-alive connection
        self._body_read = self._allowed = self._answered = False
        try:
            self._answer(method)
        except GONE:
            self.close_connection = True    # the client is gone or too slow: no one to answer
        except Exception as e:
            # Its type and errno only: a message or a traceback would name people's files in the journal
            print("hub: %s %s failed: %s" % (method, self._kind(), limits.describe(e)), file=sys.stderr, flush=True)
            self.close_connection = True
            if not self._answered:
                try:
                    self._json(500, {"error": "internal", "message": "The Hub failed: try again"})
                except GONE:
                    pass
        finally:
            if self.connection is not None:
                self.connection.settimeout(self.timeout)   # a body's deadline (limits.Body) lowers it

    def _answer(self, method):
        try:
            try:
                self._framing()
                self._allowed = self.access.allowed(self.headers)
                if not self._allowed:
                    raise Fail(403, "forbidden", "Only the Hub's own user")
                self._route(method)
            except limits.Full as e:
                raise Fail(507, "full", str(e))
            except (OSError, sqlite3.Error) as e:
                if isinstance(e, GONE) or not limits.is_full(e):
                    raise
                raise Fail(507, "full", "The Hub's disk is full: free some space on it")
        except Fail as e:
            if self._answered:      # the answer was on its way: nothing more can be said on this connection
                self.close_connection = True
            else:
                self._json(e.status, dict(e.extra, error=e.code, message=e.message))

    def _kind(self):
        """What a request was, without its path: for the journal."""
        path = urlsplit(self.path).path
        for prefix in (FILE_PREFIX, UPLOAD_PREFIX):
            if path.startswith(prefix):
                return prefix + "…"
        return path[:40]

    def _framing(self):
        """A body's length as the protocol takes it: one Content-Length of digits, no Transfer-Encoding. Anything
        else closes the connection, since where its body ends is unknown."""
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) > 1 or (
                lengths and not DIGITS.fullmatch(lengths[0])):
            self.close_connection = True
            raise Fail(400, "bad_request", "A body is sent with one Content-Length (digits), not chunked")

    def _body(self, length):
        return limits.Body(self.rfile, self.connection, length, self.timeout)

    def _route(self, method):
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        # A service's socket (access.OwnUser) has its collection's changes and files and nothing else
        only = getattr(self.access, "collection", None)
        if only and not url.path.startswith((FILE_PREFIX + only + "/files/", FILE_PREFIX + only + "/changes")):
            raise Fail(403, "forbidden", "Only the collection %s here" % only)
        if url.path == "/v1/info":
            self._only(method, "GET")
            info = {"name": "Nightdrive Hub", "protocol": 1, "server": self.store.server_id,
                    "uploads": {"chunk": uploads_mod.CHUNK}}
            away = offsite.public()
            if away:
                info["offsite"] = away
            return self._json(200, info)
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
            if rest.startswith("uploads/"):
                self._only(method, "POST")
                return self._start(coll, _path(rest[len("uploads/"):]))
        if url.path.startswith(UPLOAD_PREFIX):
            return self._upload(method, url.path[len(UPLOAD_PREFIX):], query)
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
        # Every answer lists the live versions whose content is lost, whatever `since`: a device that saw them long
        # ago and has the same content sends it again, which mends them (#4916)
        damaged = self.store.damaged(coll)[:MAX_LIMIT]
        self._json(200, {"changes": [_change(e) for e in entries],
                         "cursor": cursor, "more": more,
                         "damaged": [{"path": e.path, "version": e.version, "hash": e.hash, "size": e.size}
                                     for e in damaged]})

    def _file(self, method, coll, raw, query):
        path = _path(raw)
        if method not in ("GET", "PUT", "DELETE"):
            raise Fail(405, "method", "Only GET, PUT and DELETE here")
        if method == "GET":
            entry = self.store.get(coll, path)
            if entry is None:
                raise Fail(404, "not_found", "No such file")
            if entry.deleted:
                return self._state(410, coll, entry)
            start = _range(self.headers.get("Range"))
            if start == 0 and entry.size == 0:
                start = None        # nothing to send from byte 0 on: the whole (empty) file
            if start is not None and start >= entry.size:
                return self._json(416, {"error": "range", "message": "The file has %d bytes" % entry.size},
                                  {"Content-Range": "bytes */%d" % entry.size, "Hub-Version": str(entry.version),
                                   "Hub-Hash": entry.hash})
            return self._state(206 if start is not None else 200, coll, entry, start)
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

    def _length(self, most, what):
        if "Content-Length" not in self.headers:
            raise Fail(411, "length_required", "Content-Length is needed")
        length = int(self.headers["Content-Length"])        # digits only (_framing)
        if length > most:
            raise Fail(413, "too_large", "%s is at most %d bytes" % (what, most))
        return length

    def _put(self, coll, path, base):
        length = self._length(MAX_BODY, "A file")
        limits.need(self.store.data, length)
        try:
            upload = self.store.receive(self._body(length), length, self.headers.get("Hub-Hash"))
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


    # Big files (protocol.md › Big files)

    def _start(self, coll, path):
        size = self.headers.get("Hub-Size", "")
        if not DIGITS.fullmatch(size):
            raise Fail(400, "bad_request", "Hub-Size is needed: the file's bytes")
        size = int(size)
        if size > uploads_mod.MAX_SIZE:
            raise Fail(413, "too_large", "A file is at most %d bytes" % uploads_mod.MAX_SIZE)
        try:
            up = self.uploads.start(coll, path, self.headers.get("Hub-Hash"), size)
        except uploads_mod.Refused as e:
            raise Fail(400, "bad_request", str(e))
        self._json(200, {"upload": up["upload"], "received": up["received"], "size": up["size"],
                         "chunk": uploads_mod.CHUNK})

    def _upload(self, method, rest, query):
        up, _, action = rest.partition("/")
        try:
            if action == "commit":
                self._only(method, "POST")
                base = _int(query, "base")
                try:
                    entry, changed = self.uploads.commit(up, base)
                except store_mod.Conflict as c:
                    return self._state(409, c.collection, c.entry, body=False)
                except store_mod.Clash as e:
                    raise Fail(400, "path_clash", str(e))
                return self._json(200, {"version": entry.version, "hash": entry.hash, "size": entry.size,
                                        "changed": changed})
            if action:
                raise Fail(404, "not_found", "No such request")
            if method == "GET":
                st = self.uploads.state(up)
                return self._json(200, {k: st[k] for k in ("upload", "collection", "path", "hash", "size",
                                                           "received")})
            if method != "PUT":
                raise Fail(405, "method", "Only GET and PUT here")
            offset = _int(query, "offset")
            length = self._length(uploads_mod.CHUNK, "A piece")
            try:
                received = self.uploads.piece(up, offset, self._body(length), length)
            except store_mod.BadUpload as e:
                self._body_read = True
                self.close_connection = True
                raise Fail(400, "bad_request", str(e))
            self._body_read = True
            self._json(200, {"received": received})
        except uploads_mod.Gone:
            raise Fail(404, "not_found", "No such upload: start it again")
        except uploads_mod.Offset as e:
            raise Fail(409, "offset", "The Hub has %d bytes: go on from there" % e.received, received=e.received)
        except uploads_mod.Refused as e:
            raise Fail(400, "bad_request", str(e))


def _change(e):
    """A changes row; replaced_lost only when the version was made on one whose content was lost (#4916)."""
    row = {"path": e.path, "version": e.version, "hash": e.hash, "size": e.size, "deleted": e.deleted}
    if e.replaced_lost:
        row["replaced_lost"] = e.replaced_lost
    return row


def _path(raw):
    try:
        return names.check_path(unquote(raw, errors="strict"))
    except UnicodeDecodeError:
        raise Fail(400, "bad_name", "A path is UTF-8")
    except names.BadName as e:
        raise Fail(400, "bad_name", str(e))


def _range(value):
    """K of `Range: bytes=K-`, or None: any other range is answered with the whole file, as HTTP lets a server do
    (the protocol asks only for the rest of a file)."""
    m = RANGE.fullmatch((value or "").strip())
    return int(m.group(1)) if m else None


class LocalHandler(Handler):
    # An answer is written in two pieces (headers, then body). On TCP, Nagle holds the second back until the first is
    # ACKed, and the client delays that ACK: 40 ms on every request of a kept-alive connection. Only for TCP: a Unix
    # socket has no Nagle, and setting TCP_NODELAY on one fails.
    disable_nagle_algorithm = True


class Stoppable:
    """A server's mixin: request_stop(), safe in a signal handler, has serve_forever return within its poll (0.5 s).
    The handler only sets a flag: an exception raised from it lands wherever the main thread is, and socketserver
    swallows what comes out of taking a connection, so the Hub served on after SIGTERM (Nightdrive #5766).
    shutdown() waits for serve_forever to end, so its own thread can't call it."""
    _stop_asked = False

    def request_stop(self):
        self._stop_asked = True

    def service_actions(self):      # on each pass of serve_forever's loop, outside what it swallows
        super().service_actions()
        if self._stop_asked:
            raise Stopped

    def serve_forever(self, poll_interval=0.5):
        try:
            super().serve_forever(poll_interval)
        except Stopped:
            pass


class Stopped(Exception):
    """Ends serve_forever's loop (Stoppable)."""


class LocalServer(Stoppable, limits.Gate, ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # HTTPServer.server_bind asks socket.getfqdn for server_name, a reverse lookup the Hub never uses; on macOS
        # it can wait ~35 s in mDNS on every start (Companion's CI, Nightdrive #5620). Bind without it.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


class SocketServer(Stoppable, limits.Gate, socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """HTTP on a Unix socket, for tailscaled alone, or for one service of the Hub's own user (access.py)."""
    daemon_threads = True
    request_queue_size = socket.SOMAXCONN   # tailscaled answers 502 rather than wait on a full backlog

    def verify_request(self, request, client_address):
        return self.access.verify(request)


def make_server(store, access, port=None, sock=None):
    """A server on 127.0.0.1:port (access.Local) or on the Unix socket `sock` (access.Tailnet, access.OwnUser)."""
    base = Handler if sock else LocalHandler
    handler = type("HubHandler", (base,), {"store": store, "access": access,
                                           "uploads": uploads_mod.Uploads(store)})
    if sock is None:
        return LocalServer(("127.0.0.1", port), handler)
    old = os.umask(0o177)       # the socket rw for its user alone; root (tailscaled) gets in regardless
    try:
        server = SocketServer(sock, handler)
    finally:
        os.umask(old)
    server.access = access
    return server
