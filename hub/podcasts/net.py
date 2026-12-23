"""A feed fetched, for the podcasts' service: a GET with a deadline and a size limit, gzip, and the feed's ETag and
Last-Modified, so one that hasn't changed costs its server only a 304.

Only the public web. A subscription's address comes from a device, and a feed's server may redirect anywhere: what
leads to this machine, the local network or the tailnet is refused, checked on the connection's own address, so a name
that resolves once to a public address and then to a local one gets no further. As Nightdrive Reader's net.py.
"""
import functools
import http.client
import ipaddress
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import zlib

TIMEOUT = 20                    # seconds for a server to answer a read
DEADLINE = 45                   # seconds for the whole request: a server dripping a byte at a time is cut off then
LIMIT = 32 * 1024 * 1024        # bytes, unpacked: a feed of thousands of episodes with long notes is about 10 MB
UA = "NightdriveHub/1 (podcasts; +https://nightdrive.sh)"
ACCEPT = "application/rss+xml, application/xml, text/xml, */*;q=0.5"


NAT64 = ipaddress.ip_network("64:ff9b::/96")


class Error(Exception):
    """The feed can't be had, with the reason in a few words: it is shown on the devices."""


class Unreachable(Error):
    """No server answered at all: the feed's is down, or this machine's own network is."""


class NotModified(Exception):
    pass


def public(ip):
    """Whether an address is on the internet: not this machine, the local network, CGNAT (Tailscale's 100.64/10) …"""
    try:
        a = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    # NAT64: an IPv4 address, a local one too, behind a global prefix
    return a.is_global and not a.is_multicast and not (a.version == 6 and a in NAT64)


def near(peer, own):
    """Whether peer is this machine by its own public address, or on its network: IPv6 gives those global ones too."""
    p, o = (ipaddress.ip_address(x.split("%", 1)[0]) for x in (peer, own))
    return p == o or (p.version == o.version == 6 and int(p) >> 64 == int(o) >> 64)


class _Request:
    """One get's sockets: checked as they connect, cut when the deadline passes."""

    def __init__(self, local):
        self.local, self.socks, self.late = local, [], False
        self.end = time.monotonic() + DEADLINE

    def dial(self, address):
        """A connection to the first of the name's addresses that answers, within the deadline: each may take TIMEOUT,
        and a name may have any number of dead ones."""
        why = None
        for family, kind, proto, _, where in socket.getaddrinfo(*address, 0, socket.SOCK_STREAM):
            left = self.end - time.monotonic()
            if self.late or left <= 0:
                raise Unreachable("too slow")
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                sock.settimeout(min(TIMEOUT, left))
                sock.connect(where)
                sock.settimeout(TIMEOUT)
                return sock
            except OSError as e:
                why = e
                if sock:
                    sock.close()
        raise why or OSError("its name has no address")

    def connect(self, address, *args, **kw):
        sock = self.dial(address)
        # A second handle on the same connection: TLS takes the first one over, and cutting that would do nothing
        self.socks.append(sock.dup())
        peer = sock.getpeername()[0]
        if self.late or not (self.local or (public(peer) and not near(peer, sock.getsockname()[0]))):
            sock.close()
            raise Error("too slow" if self.late else "an address on a local network")
        return sock

    def cut(self):
        self.late = True
        for sock in self.socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self):
        for sock in self.socks:
            sock.close()


def _conn(cls, req, host, **kw):
    c = cls(host, **kw)
    c._create_connection = req.connect      # http.client's own hook, before TLS
    return c


class _HTTP(urllib.request.HTTPHandler):
    def __init__(self, req):
        super().__init__()
        self.req = req

    def http_open(self, r):
        return self.do_open(functools.partial(_conn, http.client.HTTPConnection, self.req), r)


class _HTTPS(urllib.request.HTTPSHandler):
    def __init__(self, req):
        super().__init__()
        self.req = req

    def https_open(self, r):
        return self.do_open(functools.partial(_conn, http.client.HTTPSConnection, self.req), r)


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, r, fp, code, msg, headers, newurl):
        if not re.match(r"https?://", newurl, re.I):        # urllib would follow ftp: too
            raise Error("a redirect that isn't to the web")
        return super().redirect_request(r, fp, code, msg, headers, newurl)


def get(url, etag="", modified="", local=False):
    """(the body, its ETag, its Last-Modified). Raises NotModified on a 304, Error on anything else. local: tests only,
    a server on 127.0.0.1."""
    if not re.match(r"https?://", url, re.I):
        raise Error("not a web address")
    headers = {"User-Agent": UA, "Accept": ACCEPT, "Accept-Encoding": "gzip"}
    if etag:
        headers["If-None-Match"] = etag
    if modified:
        headers["If-Modified-Since"] = modified
    req = _Request(local)
    # No proxy: through one the address checked would be the proxy's
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _HTTP(req), _HTTPS(req), _Redirect())
    timer = threading.Timer(DEADLINE, req.cut)
    timer.daemon = True
    timer.start()
    try:
        with opener.open(urllib.request.Request(url, headers=headers), timeout=TIMEOUT) as r:
            data = r.read(LIMIT + 1)
            etag, modified = r.headers.get("ETag") or "", r.headers.get("Last-Modified") or ""
            packed = (r.headers.get("Content-Encoding") or "").lower() == "gzip" or data[:2] == b"\x1f\x8b"
    except urllib.error.HTTPError as e:
        e.close()
        if e.code == 304:
            raise NotModified()
        raise Error("its server answers %d" % e.code)
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
        kind = Error if req.socks else Unreachable
        if req.late:
            raise kind("too slow")
        raise kind(("%s" % (getattr(e, "reason", None) or e) or type(e).__name__)[:200])
    finally:
        timer.cancel()
        timer.join()                # a cut under way ends before its sockets are closed
        req.close()
    if req.late:                    # cut off: what came may be a part
        raise Error("too slow")
    if packed:
        try:
            data = zlib.decompressobj(zlib.MAX_WBITS | 16).decompress(data, LIMIT + 1)
        except zlib.error:
            raise Error("a broken answer (gzip)")
    if len(data) > LIMIT:
        raise Error("too big (over %d MB)" % (LIMIT >> 20))
    return data, etag, modified
