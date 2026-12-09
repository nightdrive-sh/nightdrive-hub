"""Big files sent in pieces (protocol.md › Big files): unfinished uploads and their commit as a write.

Each upload is two files in DATA/.uploads/: `<id>` holds the bytes received so far (its size is `received`) and
`<id>.json` its collection, path, hash and size. The folder starts with a dot so no collection can be called the same
(collection names have none). Nothing about an upload is in hub.db: it isn't a version until it is committed, isn't
part of the history and isn't backed up.

A client keeps no upload id: a start with the same collection, path and hash finds the unfinished one again and says
how much the Hub has. A start whose content the Hub already keeps (a recording renamed) begins complete, its bytes a
hard link to that version's history file; such an upload is never written to, as a piece past its size is refused.

Pieces are read straight into the upload's file, under that upload's own lock, so two requests can't both append at
the same offset and a slow piece holds up nobody else's upload. What arrived of a piece that broke off is kept: the
next start says so and the client goes on from there. The commit hashes the whole file and hands a hard link of it to
Store.put, which makes it a version the way a whole write is made; after a 409 the upload stays, to be committed
again with another base.

The disk (limits.py): a start is refused (Full) when the bytes it and every other unfinished upload still wait for
would leave the disk under its floor, and when MAX_OPEN uploads are unfinished already; a piece when its own bytes
would. A file over MAX_SIZE isn't started at all.
"""
import hashlib
import json
import os
import re
import threading
import time
import uuid

from . import limits, store as store_mod

CHUNK = 8 * 1024 * 1024         # the most one piece may be (Info's uploads.chunk)
MAX_SIZE = 64 * 1024 ** 3       # the biggest file taken (413): days of recording, far over any real one
MAX_OPEN = 32                   # unfinished uploads at once; one more start is refused until some finish or expire
DAYS = 7                        # an upload with no piece for this long is dropped
HASH = re.compile(r"[0-9a-f]{64}")
ID = re.compile(r"[0-9a-f]{32}")
READ = 64 * 1024


class Gone(Exception):
    """No such upload: unknown, committed, or dropped after DAYS."""


class Offset(Exception):
    """A piece that doesn't start where the received bytes end. `received` is where they do."""

    def __init__(self, received):
        super().__init__("offset")
        self.received = received


class Refused(ValueError):
    """A request the protocol refuses (400 bad_request); the message says why."""


class Uploads:
    def __init__(self, store, days=DAYS):
        self.store = store
        self.days = days
        self.dir = os.path.join(store.data, ".uploads")
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self._guard = threading.Lock()      # the index of locks, and a start's find-or-make
        self._locks = {}
        self.sweep()

    # Files and locks

    def _data(self, up):
        return os.path.join(self.dir, up)

    def _meta(self, up):
        return os.path.join(self.dir, up + ".json")

    def _lock(self, up):
        if not ID.fullmatch(up or ""):
            raise Gone(up)      # before it has a lock: an id made up mustn't stay in _locks
        with self._guard:
            return self._locks.setdefault(up, threading.Lock())

    def _read(self, up):
        """The upload's {"upload", "collection", "path", "hash", "size", "received"}; Gone when there is none."""
        if not ID.fullmatch(up or ""):
            raise Gone(up)
        try:
            with open(self._meta(up)) as f:
                meta = json.load(f)
            received = os.path.getsize(self._data(up))
        except (OSError, ValueError):
            raise Gone(up)
        return dict(meta, upload=up, received=received)

    def _drop(self, up):
        for p in (self._meta(up), self._data(up)):     # the meta first: without it the upload is gone
            store_mod._unlink(p)
        with self._guard:
            self._locks.pop(up, None)

    def sweep(self):
        """Drops uploads no piece has come to for `days` (by their meta's time, touched by every piece), and any
        half of one a stop left."""
        now = time.time()
        for name in os.listdir(self.dir):
            up = name.partition(".")[0]
            if not ID.fullmatch(up):
                continue
            try:
                stale = os.path.getmtime(self._meta(up)) < now - self.days * 86400
            except FileNotFoundError:
                # Bytes or a .part without their meta: a stop in the middle of a start (or one being made now)
                try:
                    stale = os.path.getmtime(os.path.join(self.dir, name)) < now - 60
                except FileNotFoundError:
                    continue
                if stale:
                    store_mod._unlink(os.path.join(self.dir, name))
                continue
            if stale:
                self._drop(up)

    # Requests

    def start(self, coll, path, hash_, size):
        """The unfinished upload of this collection, path and hash, or a new one: complete at once when the Hub keeps
        that content already."""
        hash_ = (hash_ or "").lower()
        if not HASH.fullmatch(hash_):
            raise Refused("Hub-Hash is the file's SHA-256 in hex")
        if size < 0:
            raise Refused("Hub-Size is a number of bytes")
        self.sweep()
        # Content the Hub keeps already, checked by its hash (store.known): read before the guard, which every
        # upload's pieces take too, so a big file's hashing holds up no other upload (#4685)
        known = self.store.known(hash_, size)
        with self._guard:
            waiting, count = 0, 0       # bytes the unfinished uploads still wait for, and how many there are
            for name in os.listdir(self.dir):
                if name.endswith(".json") and ID.fullmatch(name[:-5]):
                    try:
                        found = self._read(name[:-5])
                    except Gone:
                        continue
                    if (found["collection"], found["path"], found["hash"], found["size"]) == (coll, path, hash_,
                                                                                              size):
                        os.utime(self._meta(found["upload"]))     # a start is a sign of life too
                        return found
                    waiting += max(0, found["size"] - found["received"])
                    count += 1
            if count >= MAX_OPEN:
                raise limits.Full("%d uploads are unfinished on the Hub: finish them or wait a week" % count)
            up = uuid.uuid4().hex
            try:
                if not known:
                    raise FileNotFoundError
                os.link(known, self._data(up))
            except FileNotFoundError:   # none, or pruned since known() found it: the bytes are sent after all
                limits.need(self.store.data, waiting + size)
                open(self._data(up), "wb").close()
            meta = {"collection": coll, "path": path, "hash": hash_, "size": size}
            tmp = self._meta(up) + ".part"
            with open(tmp, "w") as f:
                json.dump(meta, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._meta(up))
            store_mod.fsync_dir(self.dir)
        return self._read(up)

    def state(self, up):
        return self._read(up)

    def piece(self, up, offset, stream, length):
        """Appends `length` bytes from `stream` at `offset`; returns the bytes received now. Gone, Offset (nothing
        read), or Refused for a piece past the size. A body that ends early keeps what came and raises BadUpload."""
        with self._lock(up):
            cur = self._read(up)
            if offset != cur["received"]:
                raise Offset(cur["received"])
            if offset + length > cur["size"]:
                raise Refused("The piece goes past Hub-Size")
            if length == 0:
                return offset
            limits.need(self.store.data, length)
            os.utime(self._meta(up))
            with open(self._data(up), "r+b") as f:
                f.seek(offset)
                left = length
                try:
                    while left > 0:
                        data = stream.read(min(READ, left))
                        if not data:
                            raise store_mod.BadUpload("The body ended before Content-Length")
                        f.write(data)
                        left -= len(data)
                finally:
                    f.flush()
                    os.fsync(f.fileno())
                return f.tell()

    def commit(self, up, base):
        """Store.put's (entry, changed) of the upload as a write on `base`; the upload is gone after it. Raises Gone,
        Refused (not all received; a wrong hash drops the upload), and Store.put's Conflict (the upload stays) or
        Clash."""
        with self._lock(up):
            cur = self._read(up)
            if cur["received"] != cur["size"]:
                raise Refused("%d of %d bytes received" % (cur["received"], cur["size"]))
            h = hashlib.sha256()
            with open(self._data(up), "rb") as f:
                for data in iter(lambda: f.read(1 << 20), b""):
                    h.update(data)
            if h.hexdigest() != cur["hash"]:
                self._drop(up)
                raise Refused("The bytes received aren't Hub-Hash: the upload is dropped")
            # A link of its own for put(), which moves it into files/ or removes it: the upload's file stays for
            # another commit after a Conflict
            tmp = os.path.join(self.store.tmp, "upload-" + uuid.uuid4().hex)
            os.link(self._data(up), tmp)
            result = self.store.put(cur["collection"], cur["path"], base,
                                    store_mod.Upload(tmp, cur["hash"], cur["size"]))
            self._drop(up)
            return result
