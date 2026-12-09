"""The Hub's files and their versions (protocol.md › On the Hub's disk).

Each version is written once into history/ and never changed; the live file in files/ is a hard link to its newest
version, a plain file anyone can read or back up. The versions themselves are in SQLite (hub.db).

A write goes: body to .tmp (fsync) -> hard link into history/ -> commit the version -> move the .tmp into files/.
A crash before the commit leaves a stray history file and nothing else; one after it leaves files/ a step behind,
which settle() puts right on the next start. Reads come from history/, so they never see a write that is half done.

Every write and deletion holds one lock and one SQLite write transaction, so versions are committed in order: a client
that has seen version 9 of a collection has seen everything below it (protocol.md › Changes).
"""
import collections
import fcntl
import hashlib
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import uuid

from . import names, rows

CHUNK = 64 * 1024
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (
    collection TEXT NOT NULL, path TEXT NOT NULL, version INTEGER NOT NULL,
    hash TEXT, size INTEGER NOT NULL, deleted INTEGER NOT NULL,
    PRIMARY KEY (collection, path));
CREATE INDEX IF NOT EXISTS files_by_version ON files (collection, version);
CREATE TABLE IF NOT EXISTS history (
    version INTEGER PRIMARY KEY, collection TEXT NOT NULL, path TEXT NOT NULL,
    hash TEXT, size INTEGER NOT NULL, deleted INTEGER NOT NULL, at REAL NOT NULL,
    pruned INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS history_by_path ON history (collection, path, version);
CREATE INDEX IF NOT EXISTS history_by_hash ON history (hash);
"""
# Added after the first Hubs were made: (table, column, its definition), put in by Store() where missing
COLUMNS = [("history", "pruned", "INTEGER NOT NULL DEFAULT 0"),
           # The hash of a version whose content was lost when this one was written or deleted on it (#4916)
           ("files", "replaced_lost", "TEXT")]

Entry = collections.namedtuple("Entry", "path version hash size deleted")
# A changes row: an Entry, and the hash of the lost version it was made on (None: none was)
Change = collections.namedtuple("Change", Entry._fields + ("replaced_lost",))
Upload = collections.namedtuple("Upload", "tmp hash size")


class Conflict(Exception):
    """The base version isn't the current one. `entry` is the current state, None when the Hub has no such file;
    `collection` the file's, to read its content for the answer."""

    def __init__(self, entry, collection=None):
        super().__init__("conflict")
        self.entry, self.collection = entry, collection


class Clash(Exception):
    """The path would be a file and a folder at once."""


class BadUpload(ValueError):
    """The body ended early or doesn't match the hash the client gave."""


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _entry(row):
    return Entry(row[0], row[1], row[2], row[3], bool(row[4])) if row else None


class Outside(ValueError):
    """A path that would lead out of the data folder (a symlink, or a row rows.check would refuse)."""


class Busy(Exception):
    """Another Hub (or a restore, or doctor --fix) has this data folder."""


def take(data):
    """The data folder's lock (DATA/hub.lock), held for as long as the returned file is open: one Hub per folder, and
    what changes the folder behind the Hub's back (restore, doctor --fix) waits for it to stop."""
    f = open(os.path.join(data, "hub.lock"), "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise Busy("A Hub is running on %s: stop it first (systemctl --user stop nightdrive-hub)" % data)
    return f


def connect(data):
    """hub.db, made or brought up to date. A second process (backup, prune) waits for the Hub's write rather than
    failing at once."""
    db = sqlite3.connect(os.path.join(data, "hub.db"), check_same_thread=False, isolation_level=None, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")      # a version a client was told about survives a power cut
    rows.harden(db)
    db.executescript(SCHEMA)
    for table, column, decl in COLUMNS:
        if column not in [r[1] for r in db.execute("PRAGMA table_info(%s)" % table)]:
            db.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, decl))
    return db


class Store:
    def __init__(self, data, lock=True):
        self.data = os.path.abspath(data)
        os.makedirs(self.data, mode=0o700, exist_ok=True)
        self.real = os.path.realpath(self.data)
        self.held = take(self.data) if lock else None
        self.tmp = os.path.join(self.data, ".tmp")
        os.makedirs(self.tmp, exist_ok=True)
        for leftover in os.listdir(self.tmp):     # bodies of requests a stop cut short
            os.unlink(os.path.join(self.tmp, leftover))
        self.lock = threading.Lock()
        # A waiting changes request (wait_changes) sleeps on this until a write or deletion commits. `generation`
        # counts the commits, so a wait never misses one made between its query and its sleep.
        self.news = threading.Condition(threading.Lock())
        self.generation = 0
        self.closing = False
        # (collection, path): version of the live versions found with their history file lost (settle, a read):
        # the changes answer lists them as damaged, so a device that has the content sends it again (#4916)
        self.lost = {}
        # One connection behind the lock: the Hub serves one person, and one writer at a time is what keeps versions
        # in order anyway. isolation_level=None so the transactions below are exactly the ones written.
        self.db = connect(self.data)
        try:
            rows.check(self.db)     # settle() and every write make paths from these rows
            self.server_id = self._server_id()
            self.settle()
        except BaseException:
            self.db.close()
            if self.held:
                self.held.close()
            raise

    def close(self):
        self._announce(closing=True)    # waiting requests answer now instead of after their wait
        self.db.close()
        if self.held:
            self.held.close()
            self.held = None

    def _server_id(self):
        row = self.db.execute("SELECT value FROM meta WHERE key = 'server'").fetchone()
        if row:
            return row[0]
        sid = str(uuid.uuid4())
        self.db.execute("INSERT INTO meta (key, value) VALUES ('server', ?)", (sid,))
        return sid

    # Paths on disk

    def _inside(self, path):
        """`path` if its folder is in the data folder once symlinks are followed, Outside otherwise. The last part
        isn't followed: a link put in files/ by hand is replaced or removed, never written through."""
        folder = os.path.realpath(os.path.dirname(path))
        if folder != self.real and not folder.startswith(self.real + os.sep):
            raise Outside("%s leads out of %s" % (path, self.data))
        return path

    def file_path(self, coll, path):
        return self._inside(os.path.join(self.data, coll, "files", *path.split("/")))

    def history_path(self, coll, entry):
        name = names.history_name(entry.version, entry.path)
        return self._inside(os.path.join(self.data, coll, "history", name))

    content_path = history_path     # what a read sends: the version's own file, which never changes

    # Reading

    def get(self, coll, path):
        with self.lock:
            return _entry(self.db.execute(
                "SELECT path, version, hash, size, deleted FROM files WHERE collection = ? AND path = ?",
                (coll, path)).fetchone())

    def changes(self, coll, since, limit):
        """(entries, cursor, more): the paths changed after `since`, oldest first, each with its state now."""
        with self.lock:
            found = self.db.execute(
                "SELECT path, version, hash, size, deleted, replaced_lost FROM files WHERE collection = ? "
                "AND version > ? ORDER BY version LIMIT ?", (coll, since, limit + 1)).fetchall()
        entries = [Change(r[0], r[1], r[2], r[3], bool(r[4]), r[5]) for r in found[:limit]]
        return entries, (entries[-1].version if entries else since), len(found) > limit

    def wait_changes(self, coll, since, limit, wait):
        """changes(), but when there are none yet, sleep up to `wait` seconds for a write or deletion in `coll` and
        answer as soon as one commits (protocol.md › Changes, wait). A write in another collection wakes it to look
        again, not to answer."""
        deadline = time.monotonic() + wait
        while True:
            with self.news:
                seen = self.generation
            found = self.changes(coll, since, limit)
            left = deadline - time.monotonic()
            if found[0] or left <= 0:
                return found
            with self.news:
                if self.generation == seen and not self.closing:
                    self.news.wait(left)
                if self.closing:
                    return [], since, False     # the database is closing: nothing new, ask again elsewhere

    def _announce(self, closing=False):
        with self.news:
            self.generation += 1
            self.closing = self.closing or closing
            self.news.notify_all()

    def known(self, hash_, size):
        """The history file of a version with this content the Hub still keeps, or None (uploads.py: an upload of
        content the Hub has starts complete). Checked by its hash: a damaged one (a disk fault, a hand edit) would have
        every upload of the content start complete from it and its commit refused, again on every try, so the content
        could never be sent in pieces (#4685)."""
        with self.lock:
            found = self.db.execute(
                "SELECT version, collection, path FROM history WHERE hash = ? AND size = ? AND deleted = 0 "
                "AND pruned = 0 ORDER BY version DESC LIMIT 5", (hash_, size)).fetchall()
        for version, coll, path in found:
            entry = Entry(path, version, hash_, size, False)
            hist = self.history_path(coll, entry)
            if _holds(hist, entry):
                return hist
        return None

    def has_content(self, coll, entry):
        """Whether a live version's history file is there; one that isn't is remembered as lost (damaged())."""
        if os.path.isfile(self.history_path(coll, entry)):
            return True
        with self.lock:
            self.lost[(coll, entry.path)] = entry.version
        return False

    def damaged(self, coll):
        """The live versions in `coll` whose content is lost, oldest first: those still live and still lost, the rest
        forgotten (written again, deleted, or sent again: _mend)."""
        with self.lock:
            out = []
            if self.closing:
                return out      # a waiting request answered as the database closes
            for key, version in sorted(self.lost.items(), key=lambda kv: kv[1]):
                if key[0] != coll:
                    continue
                cur = self._current(coll, key[1])
                if cur and not cur.deleted and cur.version == version \
                        and not os.path.isfile(self.history_path(coll, cur)):
                    out.append(cur)
                else:
                    del self.lost[key]
            return out

    def collections(self):
        with self.lock:
            found = self.db.execute(
                "SELECT collection, MAX(version), SUM(deleted = 0) FROM files GROUP BY collection ORDER BY collection"
            ).fetchall()
        return [{"name": r[0], "version": r[1], "files": r[2]} for r in found]

    # Writing

    def receive(self, stream, length, expect_hash=None):
        """Read a body of `length` bytes into .tmp, hashing it on the way. Done before taking the lock, so a slow
        upload doesn't hold up everyone else."""
        fd, tmp = _mkstemp(self.tmp)
        h = hashlib.sha256()
        try:
            with os.fdopen(fd, "wb") as f:
                left = length
                while left > 0:
                    chunk = stream.read(min(CHUNK, left))
                    if not chunk:
                        raise BadUpload("The body ended before Content-Length")
                    h.update(chunk)
                    f.write(chunk)
                    left -= len(chunk)
                f.flush()
                os.fsync(f.fileno())
            digest = h.hexdigest()
            if expect_hash is not None and expect_hash.lower() != digest:
                raise BadUpload("The body doesn't match Hub-Hash")
            return Upload(tmp, digest, length)
        except BaseException:
            _unlink(tmp)
            raise

    def put(self, coll, path, base, upload):
        """(entry, changed). Raises Conflict or Clash; the upload's .tmp is used or removed either way."""
        try:
            with self.lock:
                entry, changed = self._put(coll, path, base, upload)
            if changed:
                self._announce()
            return entry, changed
        finally:
            _unlink(upload.tmp)     # gone already when it became the live file

    def _put(self, coll, path, base, upload):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            cur = self._current(coll, path)
            if cur and not cur.deleted and cur.hash == upload.hash:
                self.db.execute("ROLLBACK")
                self._mend(coll, cur, upload.tmp)
                return cur, False       # already the live content: a retry, or the same file from another device
            if base != (cur.version if cur else 0):
                raise Conflict(cur, coll)
            self._check_clash(coll, path)
            replaced = self._lost_hash(coll, cur)
            entry = Entry(path, self._next_version(), upload.hash, upload.size, False)
            hist = self.history_path(coll, entry)
            os.makedirs(os.path.dirname(hist), exist_ok=True)
            _unlink(hist)       # a stray from a stop before an earlier commit: that version was never given out
            os.link(upload.tmp, hist)
            try:
                self._record(coll, entry, replaced)
                self.db.execute("COMMIT")
            except BaseException:
                _unlink(hist)
                raise
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        fsync_dir(os.path.dirname(hist))
        self._show(coll, path, upload.tmp)
        return entry, True

    def _mend(self, coll, entry, tmp):
        """The live version's content sent again (its hash checked on receipt) gives back a history file that was
        lost, and files/ when that has nothing in its place (#4681)."""
        hist = self.history_path(coll, entry)
        if os.path.isfile(hist):
            return
        os.makedirs(os.path.dirname(hist), exist_ok=True)
        os.link(tmp, hist)
        fsync_dir(os.path.dirname(hist))
        if not os.path.lexists(self.file_path(coll, entry.path)):
            shown = os.path.join(self.tmp, "mend-" + uuid.uuid4().hex)
            os.link(hist, shown)
            self._show(coll, entry.path, shown)

    def delete(self, coll, path, base):
        """(entry, changed): a tombstone. Raises Conflict, or KeyError when there is no such file."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                cur = self._current(coll, path)
                if cur is None:
                    raise KeyError(path)
                if cur.deleted:
                    self.db.execute("ROLLBACK")
                    return cur, False
                if base != cur.version:
                    raise Conflict(cur, coll)
                entry = Entry(path, self._next_version(), None, 0, True)
                self._record(coll, entry, self._lost_hash(coll, cur))
                self.db.execute("COMMIT")
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise
            self._hide(coll, path)
        self._announce()
        return entry, True

    def _current(self, coll, path):
        return _entry(self.db.execute(
            "SELECT path, version, hash, size, deleted FROM files WHERE collection = ? AND path = ?",
            (coll, path)).fetchone())

    def _next_version(self):
        return (self.db.execute("SELECT MAX(version) FROM history").fetchone()[0] or 0) + 1

    def _check_clash(self, coll, path):
        live = "SELECT 1 FROM files WHERE collection = ? AND deleted = 0 AND "
        for folder in names.parents(path):
            if self.db.execute(live + "path = ?", (coll, folder)).fetchone():
                raise Clash("'%s' is a file" % folder)
        prefix = path + "/"
        if self.db.execute(live + "substr(path, 1, ?) = ? LIMIT 1", (coll, len(prefix), prefix)).fetchone():
            raise Clash("'%s' is a folder" % path)

    def _lost_hash(self, coll, cur):
        """cur's hash when its content is lost (a write or deletion is made on it), else None. The change says it, so
        a device whose file is still that content keeps it rather than take this one over it as a plain update: it
        may be the last copy there is (#4916)."""
        if cur is None or cur.deleted or os.path.isfile(self.history_path(coll, cur)):
            return None
        return cur.hash

    def _record(self, coll, e, replaced_lost=None):
        self.db.execute(
            "INSERT INTO history (version, collection, path, hash, size, deleted, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (e.version, coll, e.path, e.hash, e.size, int(e.deleted), time.time()))
        self.db.execute(
            "INSERT OR REPLACE INTO files (collection, path, version, hash, size, deleted, replaced_lost) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", (coll, e.path, e.version, e.hash, e.size, int(e.deleted), replaced_lost))

    # The files/ view

    def _show(self, coll, path, src):
        """Move `src` (a link to the version in history/) into files/ in one rename."""
        dest = self.file_path(coll, path)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        os.replace(src, dest)
        fsync_dir(os.path.dirname(dest))

    def _hide(self, coll, path):
        dest = self.file_path(coll, path)
        _unlink(dest)
        self._prune(coll, os.path.dirname(dest))

    def _prune(self, coll, folder):
        """Remove folders a deletion left empty, so the same name can be a file later."""
        top = os.path.join(self.data, coll, "files")
        while folder != top and folder.startswith(top + os.sep):
            try:
                os.rmdir(folder)
            except OSError:
                return      # not empty
            folder = os.path.dirname(folder)

    def settle(self):
        """Bring files/ in line with the versions after a stop between a commit and its rename. A live version whose
        history file is gone (a disk fault, space freed by hand) is taken back from files/ when that still has its
        content, and otherwise left as it is: the rest of the Hub starts and serves, a read of that file answers
        `damaged`, and hub doctor names it (#4681). Returns how many are lost."""
        lost = found_back = 0
        with self.lock:
            found = self.db.execute(
                "SELECT collection, path, version, hash, size, deleted FROM files").fetchall()
            for row in found:
                coll, e = row[0], _entry(row[1:])
                dest = self.file_path(coll, e.path)
                if e.deleted:
                    # Only a file history also has goes: anything else was put there by hand, and stays.
                    if os.path.isfile(dest) and os.stat(dest).st_nlink > 1:
                        self._hide(coll, e.path)
                    continue
                hist = self.history_path(coll, e)
                if not os.path.isfile(hist):
                    if _holds(dest, e):
                        os.makedirs(os.path.dirname(hist), exist_ok=True)
                        os.link(dest, hist, follow_symlinks=False)
                        fsync_dir(os.path.dirname(hist))
                        found_back += 1
                    else:
                        lost += 1
                        self.lost[(coll, e.path)] = e.version
                    continue
                if not (os.path.exists(dest) and os.path.samefile(dest, hist)):
                    tmp = os.path.join(self.tmp, "settle-" + uuid.uuid4().hex)
                    os.link(hist, tmp)
                    self._show(coll, e.path, tmp)
        # Counts only: a file's name would name people's files in the journal
        if found_back:
            print("hub: %d history files were missing and are taken back from files/" % found_back,
                  file=sys.stderr, flush=True)
        if lost:
            print("hub: %d live files have lost their content: hub doctor names them" % lost,
                  file=sys.stderr, flush=True)
        return lost


def _holds(path, entry):
    """Whether `path` is a plain file (no link) with the version's content, by size and sha256."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_size != entry.size:
        return False
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest() == entry.hash


def _mkstemp(folder):
    return tempfile.mkstemp(dir=folder, prefix="body-")


def _unlink(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
