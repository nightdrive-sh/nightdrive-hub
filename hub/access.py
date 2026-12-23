"""Who gets in (protocol.md › Access). The same model as Nightdrive Companion's (config/companion/lib/access.py).

Tailnet: the Hub listens on a Unix socket and only tailscaled (root) may connect to it, checked from the socket itself
(SO_PEERCRED), not from anything a client says. tailscale serve proxies the tailnet's HTTPS to that socket and sets
Tailscale-User-Login itself, dropping any a device sends, so from tailscaled the header can be trusted: only the
machine's own Tailscale user gets in. A server is often a tagged machine, which has no user; then the owner's login is
given with --owner. A request without a login (a tagged device, Funnel) is refused, never taken as local.

In its systemd sandbox (install-server.sh: ProtectSystem and the like) the Hub runs in a user namespace that maps only
its own user, so root's uid reads as the overflow uid (65534), as does every other user's. There the socket's folder
must be the Hub user's alone (700): then only root can reach the socket, and the overflow uid can only be tailscaled.

OwnUser: a second socket for a service of the Hub's own user on the same machine (hub/podcasts): only that user's
processes, by the socket's own word (SO_PEERCRED), and only the one collection it is for. Such a process could read
the data folder anyway; its unit keeps it from that, and this socket keeps it to its collection.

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


def default_socket(name="hub.sock"):
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
    return os.path.join(runtime, "nightdrive-hub", name)


def _root_mapped(uid_map="/proc/self/uid_map"):
    """Whether root outside shows as itself in this process's user namespace (lines: inside outside count)."""
    try:
        with open(uid_map) as f:
            rows = [line.split() for line in f]
        return any(int(outside) <= 0 < int(outside) + int(count) for _, outside, count in rows)
    except (OSError, ValueError):
        return True         # no user namespaces here at all


def _overflow_uid():
    try:
        with open("/proc/sys/kernel/overflowuid") as f:
            return int(f.read())
    except (OSError, ValueError):
        return 65534


def tailscaled_uid(sock, uid_map="/proc/self/uid_map"):
    """The uid tailscaled (root) shows with on `sock`: 0, or the overflow uid in a user namespace that doesn't map
    root, which only stands for root when the socket's folder keeps every other user out."""
    if _root_mapped(uid_map):
        return TAILSCALED_UID
    folder = os.path.dirname(os.path.abspath(sock))
    st = os.lstat(folder)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise PermissionError("in a user namespace root can't be told from other users: %s must be this user's "
                              "alone (700) for the socket" % folder)
    return _overflow_uid()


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


class OwnUser:
    """A service beside the Hub, on a socket of its own: this user's processes, and `collection` alone."""

    def __init__(self, collection):
        self.collection = collection

    def allowed(self, headers):
        return True         # verify has looked at who connects

    def verify(self, conn):
        # Never the overflow uid, which stands for every user a namespace doesn't map
        return peer_uid(conn) == os.geteuid() != _overflow_uid()


class Tailnet:
    """Requests through tailscale serve: the owner's login only. The socket's own check is in `verify`."""

    def __init__(self, owner, peer=None):
        self.owner = owner
        self.peer = peer        # tailscaled's uid as seen here (tailscaled_uid); None: TAILSCALED_UID

    def allowed(self, headers):
        login = headers.get("Tailscale-User-Login")
        want = self.owner.get()
        return bool(login) and want is not None and login == want

    def verify(self, conn):
        return peer_uid(conn) == (TAILSCALED_UID if self.peer is None else self.peer)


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
