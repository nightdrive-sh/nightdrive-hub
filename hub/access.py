"""Who gets in (protocol.md › Access). The same model as Nightdrive Companion's (config/companion/lib/access.py).

Tailnet: the Hub listens on a Unix socket and only tailscaled (root) may connect to it, checked from the socket itself
(SO_PEERCRED), not from anything a client says. tailscale serve proxies the tailnet's HTTPS to that socket and sets
Tailscale-User-Login itself, dropping any a device sends, so from tailscaled the header can be trusted: only the
machine's own Tailscale user gets in. A server is often a tagged machine, which has no user; then the owner's login is
given with --owner. A request without a login (a tagged device, Funnel) is refused, never taken as local.

Local: 127.0.0.1:PORT for development and tests. It only lets in a Host of its own, so a web page in a browser here
can't reach it through a rebound name (DNS rebinding). Any user of this computer could, which is why it's for tests.
"""
import json
import os
import socket
import stat
import struct
import subprocess
import threading
import time

TAILSCALED_UID = 0      # tailscaled runs as root
OWNER_RETRY = 30        # seconds before asking Tailscale again when it didn't answer
OWNER_KEEP = 300        # seconds a known owner is kept before asking again (a login to another account)
LOCAL_HOSTS = ("127.0.0.1", "localhost")


def default_socket():
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
    return os.path.join(runtime, "nightdrive-hub", "hub.sock")


def peer_uid(conn):
    """The uid of the process at the other end of a Unix socket (SO_PEERCRED: pid, uid, gid)."""
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


def tailscale_owner():
    """The login of this machine's Tailscale user, or None (not connected, or a tagged machine: no user's)."""
    try:
        out = subprocess.run(["tailscale", "status", "--json"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=5).stdout
        st = json.loads(out)
        if st.get("BackendState") != "Running" or st["Self"].get("Tags"):
            return None
        return st["User"][str(st["Self"]["UserID"])]["LoginName"] or None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        return None


class Owner:
    """The login that gets in: the one given (--owner), or the machine's Tailscale user, asked again now and then
    because Tailscale may come up after the Hub."""

    def __init__(self, fixed=None, ask=tailscale_owner):
        self.fixed, self.ask = fixed, ask
        self.login, self.at = None, 0.0
        self.lock = threading.Lock()

    def get(self):
        if self.fixed:
            return self.fixed
        # One request asks and the others wait for its answer, so none of them takes "not known yet" for "no one"
        with self.lock:
            if time.time() - self.at >= (OWNER_KEEP if self.login else OWNER_RETRY):
                self.login = self.ask()
                self.at = time.time()
            return self.login


class Tailnet:
    """Requests through tailscale serve: the owner's login only. The socket's own check is in `verify`."""

    def __init__(self, owner):
        self.owner = owner

    def allowed(self, headers):
        login = headers.get("Tailscale-User-Login")
        want = self.owner.get()
        return bool(login) and want is not None and login == want

    @staticmethod
    def verify(conn):
        return peer_uid(conn) == TAILSCALED_UID


class Local:
    """127.0.0.1:PORT: a Host of its own only."""

    def __init__(self, port):
        self.port = port

    def allowed(self, headers):
        return headers.get("Host", "") in {"%s:%d" % (h, self.port) for h in LOCAL_HOSTS}


def make_socket_dir(path):
    """The socket's folder, the user's alone, and no socket left behind by a Hub that died (bind would fail). Only a
    socket is removed: a mistyped --socket mustn't take someone's file with it."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(st.st_mode):
        raise FileExistsError("%s is there and isn't a socket: give --socket a free name" % path)
    os.unlink(path)
