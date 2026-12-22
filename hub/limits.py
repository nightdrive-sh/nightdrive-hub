"""What keeps one client or a full disk from taking the Hub down (protocol.md › Limits): how long a connection may be
quiet, how slowly a body may come, how many connections are served at once, and how much of the disk the Hub leaves
free.

A dead phone or a laptop whose lid closed mid-upload sends nothing more and never closes its connection: without a
timeout its thread, its .tmp file and its upload's lock (uploads.py) would be held forever. A body that trickles in
keeps its connection busy within the timeout, so a body also has a deadline, from a slowest rate. Connections over
CONNECTIONS are answered 503 at once, before anything is read, so a flood of them can't run the Hub out of threads.

A disk filled to the last byte breaks more than the Hub (SQLite can't write its journal, the system its logs): a write
or an upload is refused 507 when what it would leave free is under FLOOR. Writing can still run out (another program
fills the disk meanwhile): ENOSPC answers 507 too (http.py).
"""
import errno
import json
import os
import socket
import sqlite3
import sys
import threading
import time

TIMEOUT = 90                    # seconds a connection may send nothing: above the 55 s a changes request waits
MIN_RATE = 8 * 1024             # bytes a second a body must average once past TIMEOUT
CONNECTIONS = 64                # served at once; more are answered 503
RETRY = 5                       # Retry-After of that 503, in seconds
FLOOR = 1024 ** 3               # bytes left free on the data folder's disk...
FLOOR_SHARE = 0.05              # ...or this share of the disk, when that is less (a small disk)
FULL = (errno.ENOSPC, errno.EDQUOT)


class Full(Exception):
    """The disk would be left with less than the floor (507 full)."""


def floor(data):
    st = os.statvfs(data)
    return min(FLOOR, int(st.f_blocks * st.f_frsize * FLOOR_SHARE))


def free(data):
    st = os.statvfs(data)
    return st.f_bavail * st.f_frsize


def need(data, nbytes):
    """Raises Full when writing `nbytes` more would leave the disk under its floor."""
    if free(data) - nbytes < floor(data):
        raise Full("The Hub's disk is full: free some space on it")


def is_full(exc):
    """A write that failed because the disk is full: the OS's ENOSPC (or a quota's) or SQLite's own."""
    if isinstance(exc, OSError):
        return exc.errno in FULL
    return isinstance(exc, sqlite3.OperationalError) and "full" in str(exc)


class Body:
    """A request's body as a stream with a deadline: the connection's timeout (TIMEOUT) plus the time it takes at MIN_RATE. Past it, read()
    raises TimeoutError as a quiet socket does. Each read waits on the socket at most until the deadline."""

    def __init__(self, stream, sock, length, timeout=None, clock=time.monotonic):
        self.stream, self.sock, self.clock = stream, sock, clock
        self.timeout = TIMEOUT if timeout is None else timeout
        self.deadline = clock() + self.timeout + length / MIN_RATE

    def read(self, n):
        left = self.deadline - self.clock()
        if left <= 0:
            raise TimeoutError("The body came too slowly")
        if self.sock is not None:
            self.sock.settimeout(min(self.timeout, left))
        # One read of the socket at most (read1): a buffered read(n) would wait for all n, a byte at a time
        return self.stream.read1(n)


def describe(exc):
    """An exception for the journal: its type and errno, never its message, which may name a person's file."""
    return type(exc).__name__ + (" (errno %s)" % exc.errno if isinstance(exc, OSError) and exc.errno else "")


BUSY = json.dumps({"error": "busy", "message": "The Hub is serving too many connections: try again"}).encode()


class Gate:
    """A ThreadingMixIn server's mixin: at most CONNECTIONS served at once. One over is answered 503 busy in the
    server's own thread, without reading it, and closed."""

    connections = CONNECTIONS

    def process_request(self, request, client_address):
        if not hasattr(self, "_slots"):
            self._slots = threading.BoundedSemaphore(self.connections)
        if not self._slots.acquire(blocking=False):
            try:
                request.settimeout(1)       # a small answer to a socket buffer that has room; never wait on it
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                                b"Content-Length: %d\r\nRetry-After: %d\r\nConnection: close\r\n\r\n%s"
                                % (len(BUSY), RETRY, BUSY))
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:       # no thread was started, so none gives the slot back
            # Not BaseException: an interrupt can come once the thread runs, which gives the slot back itself, and the
            # second release's ValueError would then take the interrupt's place (Nightdrive #5766)
            self._slots.release()
            raise

    def handle_error(self, request, client_address):
        """socketserver's own would print a traceback (file names in it) for a client that left mid-request."""
        exc = sys.exc_info()[1]
        if not isinstance(exc, (ConnectionError, TimeoutError, socket.timeout)):
            print("hub: a connection failed: %s" % describe(exc), file=sys.stderr, flush=True)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()
