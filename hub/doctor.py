"""`python3 -m hub doctor --data DATA [--fix] [--json]`: is the Hub's data whole? (#3398)

It checks that hub.db is sound, that every version the Hub still keeps has its file in history/ with the hash
recorded for it, and that files/ shows exactly the live versions. What it finds, by kind:

- damaged: a version's file is missing or its content isn't what was recorded (a disk fault, a hand edit through
  files/, which is the same file). The devices still have it, but they won't send it again by themselves: they think
  the Hub has it. Restoring a backup (backup.py) or starting a new Hub has them send it.
- view: files/ doesn't show a live version (missing, an older one, or a file edited by hand). --fix puts files/ right
  from history/; a file edited by hand is moved to DATA/.doctor/<time>/ first, never overwritten.
- stray: a file in files/ that isn't the Hub's. Left alone (it may be someone's); --fix moves it aside too.
- leftover: a history file no version points to, from a stop in the middle of a write. Harmless; --fix removes it.

Read-only without --fix, so it can run while the Hub serves (a write meanwhile may show as a view problem: run it
again). --fix needs the Hub stopped: it takes the data folder's lock.
"""
import hashlib
import os
import sqlite3
import time

from . import names, rows, store

CHUNK = 1 << 20


def _hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def check(data):
    """[problem], each {"kind", "collection", "path", "detail"}; [] when all is well."""
    data = os.path.abspath(data)
    if not os.path.isfile(os.path.join(data, "hub.db")):
        raise FileNotFoundError("No Hub in %s (no hub.db)" % data)
    started = time.time()
    db = rows.harden(sqlite3.connect("file:%s?mode=ro" % os.path.join(data, "hub.db"), uri=True, timeout=30))
    out = []

    def problem(kind, coll, path, detail):
        out.append({"kind": kind, "collection": coll, "path": path, "detail": detail})

    try:
        try:
            rows.check(db, integrity=True)      # the paths below are made from its rows
        except rows.BadRow as e:
            problem("damaged", None, "hub.db", str(e))
            return out
        kept_rows = _kept_rows(db)
        kept = set()
        for version, coll, path, digest, size in kept_rows:
            name = names.history_name(version, path)
            kept.add((coll, name))
            hist = os.path.join(data, coll, "history", name)
            if not os.path.isfile(hist):
                problem("damaged", coll, path, "version %d: its file is missing" % version)
            elif os.path.getsize(hist) != size or _hash(hist) != digest:
                problem("damaged", coll, path, "version %d: its content isn't what was written" % version)
        live = {}
        for coll, path, version, deleted in db.execute("SELECT collection, path, version, deleted FROM files"):
            if not deleted:
                live[(coll, path)] = version
                if not db.execute("SELECT 1 FROM history WHERE version = ? AND collection = ? AND path = ?",
                                  (version, coll, path)).fetchone():
                    problem("damaged", coll, path, "version %d isn't in the history" % version)
    finally:
        db.close()
    for (coll, path), version in sorted(live.items()):
        shown = os.path.join(data, coll, "files", *path.split("/"))
        hist = os.path.join(data, coll, "history", names.history_name(version, path))
        if not os.path.isfile(hist):
            continue        # damaged above: files/ has nothing to show, and --fix nothing to put there
        if not os.path.isfile(shown):
            problem("view", coll, path, "missing from files/")
        elif not os.path.samefile(shown, hist):
            same = _hash(shown) == _hash(hist)
            problem("view", coll, path, "files/ has a copy" if same else "files/ has other content (edited by hand?)")
    for coll in sorted(os.listdir(data)):
        top = os.path.join(data, coll, "files")
        if os.path.isdir(top):
            for d, _, files in os.walk(top):
                for n in files:
                    rel = os.path.relpath(os.path.join(d, n), top).replace(os.sep, "/")
                    if (coll, rel) not in live:
                        problem("stray", coll, rel, "in files/ but not one of the Hub's files")
    # The history files are listed last, after minutes of hashing on a big Hub: one written meanwhile (its row read
    # above before it was made) isn't a leftover. So the rows are read again after the listing, and a file newer than
    # this check is left out, whose row may be on its way still (the file comes first, then the row) (#4685).
    unknown = []
    for coll in sorted(os.listdir(data)):
        hdir = os.path.join(data, coll, "history")
        if os.path.isdir(hdir):
            unknown += [(coll, n) for n in sorted(os.listdir(hdir)) if (coll, n) not in kept]
    if unknown:
        db = rows.harden(sqlite3.connect("file:%s?mode=ro" % os.path.join(data, "hub.db"), uri=True, timeout=30))
        try:
            kept |= {(coll, names.history_name(version, path)) for version, coll, path, _, _ in _kept_rows(db)}
        finally:
            db.close()
    for coll, n in unknown:
        if (coll, n) not in kept and not _newer(os.path.join(data, coll, "history", n), started):
            problem("leftover", coll, n, "a history file no version points to")
    return out


def _kept_rows(db):
    """(version, collection, path, hash, size) of every version the Hub still keeps."""
    pruned = "pruned" in [r[1] for r in db.execute("PRAGMA table_info(history)")]
    return db.execute("SELECT version, collection, path, hash, size FROM history WHERE deleted = 0%s"
                      % (" AND pruned = 0" if pruned else "")).fetchall()


def _newer(path, started):
    """Whether path was written since `started` (gone meanwhile counts as new: not a leftover to report)."""
    try:
        return os.path.getmtime(path) >= started
    except OSError:
        return True


def fix(data, found):
    """Puts right what --fix can (view, stray, leftover), with the Hub stopped. Returns where it moved files aside,
    or None when it moved nothing."""
    data = os.path.abspath(data)
    held = store.take(data)
    aside = os.path.join(data, ".doctor", time.strftime("%Y%m%d-%H%M%S"))
    moved = False
    try:
        for p in found:
            if p["kind"] == "leftover":
                os.unlink(os.path.join(data, p["collection"], "history", p["path"]))
            elif p["kind"] in ("view", "stray"):
                shown = os.path.join(data, p["collection"], "files", *p["path"].split("/"))
                if os.path.isfile(shown) and "copy" not in p["detail"]:
                    dest = os.path.join(aside, p["collection"], *p["path"].split("/"))
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    os.replace(shown, dest)
                    moved = True
    finally:
        held.close()
    store.Store(data).close()       # settle() makes files/ right from history/
    return aside if moved else None
