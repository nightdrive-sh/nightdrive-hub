"""The nightly copy taken off this machine with restic, for a Hub's machine without Nightdrive (Nightdrive #3517).

    python3 -m hub offsite setup --repo REPO --password-file FILE [--cache DIR]      opens REPO, or makes it
    python3 -m hub offsite run COPY --repo REPO --password-file FILE [--cache DIR]   a snapshot of COPY

install-server.sh --offsite REPO sets both up. COPY is the folder `hub backup` keeps (backup.py), never the live data:
its hub.db is whole, and nothing writes there while restic reads it, as the nightly run starts this once it has ended.
restic encrypts everything here before it leaves. The snapshots kept are those of `nightdrive backup`; prune runs once
a week and a check that reads 5 % of the data back once a month.

How the last run went is in state_file(): GET /v1/info gives its times (never the error's text, which can name files),
so each computer that syncs can say that the copy no longer goes anywhere, on a machine nobody looks at.
"""
import datetime
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import time

from . import backup

TAG = "nightdrive-hub"      # only snapshots with it are ever let go of: the repository may hold others
KEEP = ("--keep-daily", "7", "--keep-weekly", "8", "--keep-monthly", "24", "--keep-yearly", "10")
PRUNE_EVERY = 7 * 86400
CHECK_EVERY = 30 * 86400
CHECK_SUBSET = "5%"
OPEN_TIMEOUT = 60           # seconds for the repository to open: restic tries a wrong address or key for minutes
NO_REPOSITORY = 10          # restic's exit code since 0.17; an older one exits 1 and says NO_CONFIG
NO_CONFIG = "Is there a repository at the following location?"
STALE = 36 * 3600           # a copy older than this isn't last night's: the nightly run no longer makes one
STAMP = "%Y-%m-%dT%H:%M:%S%z"
# What ssh says, as restic passes it on: restic's own last line knows only that the connection closed
SSH_SAID = re.compile(r"^subprocess ssh: (?!\*\*|Warning:)(.+?)\s*$", re.M)


def state_file():
    # Not by XDG_STATE_HOME: set in a shell's profile alone, the installer and the services would each have their own
    return os.path.join(os.path.expanduser("~"), ".local", "state", "nightdrive-hub", "offsite.json")


def read_state():
    """The last run's state, or None when no off-site copy is set up here (or its file can't be read)."""
    try:
        with open(state_file()) as f:
            state = json.load(f)
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def write_state(state):
    path = state_file()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".offsite-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=1)
        os.replace(tmp, path)
    except OSError:
        os.unlink(tmp)
        raise


def public():
    """What Info says of it: {"since", "last_ok", "last_try", "failed"}, None when it isn't set up."""
    state = read_state()
    if state is None:
        return None
    return {"since": state.get("since"), "last_ok": state.get("last_ok"), "last_try": state.get("last_try"), "failed": bool(state.get("error"))}


def _now():
    return time.strftime(STAMP)


def _state_of(repo):
    """The state of the copies in `repo`: a new one when there is none or it was another repository's."""
    state = read_state()
    return state if state and state.get("repository") == repo else {"repository": repo, "since": _now()}


def _age(stamp, now):
    """Seconds since a time in the state or in a copy's backup.json, None when it isn't one."""
    try:
        return now - datetime.datetime.strptime(stamp, STAMP).timestamp()
    except (TypeError, ValueError):
        return None


def _taken(copy):
    """When `hub backup` last brought the copy up to date."""
    try:
        with open(os.path.join(copy, backup.INFO)) as f:
            at = json.load(f).get("at")
    except (OSError, ValueError, AttributeError):
        at = None
    if not os.path.isfile(os.path.join(copy, "hub.db")) or _age(at, 0) is None:
        raise FileNotFoundError("No Hub's copy in %s yet (the nightly run makes it)" % copy)
    return at


def _said(stderr):
    """The line of restic's errors that says why, ssh's own before restic's. With --json they are JSON lines."""
    ssh = SSH_SAID.findall(stderr)
    if ssh:
        return ssh[-1]
    lines = []
    for line in stderr.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            msg = None
        if isinstance(msg, dict):
            err = msg.get("error")
            line = str(msg.get("message") or (err.get("message") if isinstance(err, dict) else err) or line)
        if line.strip():
            lines.append(line.strip())
    fatal = [ln for ln in lines if ln.startswith(("Fatal:", "error:", "Error:")) or "unable to" in ln]
    return (fatal or lines or [""])[-1]


class Restic:
    def __init__(self, repo, password_file, cache=None):
        self.binary = shutil.which("restic")
        if not self.binary:
            raise RuntimeError("restic isn't installed (dnf install restic, on EL from EPEL; apt install restic)")
        self.repo = repo
        self.args = ["--repo", repo, "--password-file", password_file] + (["--cache-dir", cache] if cache else [])
        # A password or repository of the user's own shell isn't this one's
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("RESTIC_PASSWORD", "RESTIC_REPOSITORY"))}

    def call(self, *args, timeout=None):
        return subprocess.run([self.binary, *self.args, *args], env=self.env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace", timeout=timeout)

    def run(self, *args, ok=(0,)):
        r = self.call(*args)
        if r.returncode not in ok:
            raise RuntimeError("restic %s: %s" % (args[0], _said(r.stderr) or "exit %d" % r.returncode))
        return r


def _password(path):
    """Makes the password file when there is none. True when it was made. Never replaces one: nothing in a repository
    can be read without the password it was made with."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if not os.path.getsize(path):
            raise ValueError("%s is empty: write the repository's password in it" % path)
        os.chmod(path, 0o600)
        return False
    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_urlsafe(32) + "\n")
    return True


def setup(repo, password_file, cache=None):
    """Opens the repository, or makes it where there is none. A password file made here goes again when the
    repository can't be reached, but never once init was tried: it may have made one before it failed."""
    restic = Restic(repo, password_file, cache)
    made = _password(password_file)
    try:
        try:
            r = restic.call("cat", "config", timeout=OPEN_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise RuntimeError("%s didn't open in %d seconds" % (repo, OPEN_TIMEOUT))
        new = r.returncode == NO_REPOSITORY or NO_CONFIG in r.stderr and not SSH_SAID.search(r.stderr)
        if r.returncode and not new:
            raise RuntimeError("can't open %s: %s" % (repo, _said(r.stderr) or "restic's exit %d" % r.returncode))
    except BaseException:
        if made:
            os.unlink(password_file)
        raise
    if new:
        restic.run("init")
    # From here on the devices know of it: a copy that never goes is late too
    write_state(_state_of(repo))
    return {"repository": repo, "created": new, "password_file": password_file, "password_made": made}


def _due(stamp, every, now):
    age = _age(stamp, now)
    return age is None or age >= every


def run(copy, repo, password_file, cache=None):
    """One snapshot of `copy`, and the prune and check when they are due. The state says how it went, whatever
    happened. A prune or check that fails is an error, but the snapshot made before it counts. last_ok is when
    the copy that went was taken, not when it went: the nightly run starts this after a night it made none too, and the
    old copy sent again would look like a new one."""
    now, stamp = time.time(), _now()
    state = _state_of(repo)
    state["last_try"] = stamp
    write_state(state)
    state["error"] = None
    try:
        copy = os.path.abspath(copy)
        taken = _taken(copy)
        restic = Restic(repo, password_file, cache)
        # Only stale locks: one left by a prune or check cut off would fail every run from then on
        restic.call("unlock")
        # Exit 3 is a snapshot with files left out: not whole, so not ok
        out = restic.run("backup", "--json", "--tag", TAG, copy).stdout
        done = next((m for m in map(_json, reversed(out.splitlines())) if m.get("message_type") == "summary"), {})
        state.update(last_ok=taken, snapshot=done.get("snapshot_id"), files=done.get("total_files_processed"),
                     added=done.get("data_added"))
        prune, check = (_due(state.get(k), n, now) for k, n in (("last_prune", PRUNE_EVERY),
                                                                ("last_check", CHECK_EVERY)))
        if prune:
            restic.run("forget", "--host", socket.gethostname(), "--tag", TAG, "--group-by", "host,paths", "--prune",
                       *KEEP)
            state["last_prune"] = stamp
        if check:
            restic.run("check", "--read-data-subset", CHECK_SUBSET)
            state["last_check"] = stamp
        if _age(taken, now) > STALE:
            raise RuntimeError("the copy in %s is from %s: the nightly run no longer makes it (systemctl --user status "
                               "nightdrive-hub-nightly)" % (copy, taken))
    except KeyboardInterrupt:       # SIGTERM too (main.py): systemd's time limit, a shutdown
        state["error"] = "stopped before it had finished"
        raise
    except Exception as e:
        state["error"] = str(e) or type(e).__name__
        raise
    finally:
        # Not over the state of another repository set up meanwhile
        if (read_state() or state).get("repository") == repo:
            write_state(state)
    return state


def _json(line):
    try:
        msg = json.loads(line)
    except ValueError:
        return {}
    return msg if isinstance(msg, dict) else {}
