"""A copy of the Hub's data that can be taken while it runs, and the Hub made again from one (#3398).

    python3 -m hub backup --data DATA DEST [--link]     DEST: the copy, brought up to date (made if missing)
    python3 -m hub restore COPY --data DATA     DATA: a new, empty folder made into the Hub the copy was

The copy is hub.db, taken with SQLite's own backup (consistent while the Hub writes), and every version's file in
history/. files/ isn't copied: it is a view of history/, and the restored Hub makes it again on start (Store.settle).
History files never change once written, so a copy only adds the new ones and removes those pruned since. They are
copied, not linked: the newest version of a file is the same file as files/ shows, and an edit made there by hand
would change a hard-linked copy too. --link saves the space on the same disk when that doesn't matter (big Recorder
files). DEST is a folder to keep, or to hand to restic or another tool. It is the Hub user's alone (700, its files 600), and
only an empty folder or an earlier copy (backup.json in it) is taken: a copy removes what it doesn't keep, so a
mistyped DEST mustn't be someone's folder. Nor is it inside the data folder, or the data folder inside it.

That holds only while DEST is an earlier state of this same Hub. A new Hub put in place of a lost one numbers its
versions from 1 again, and one restored from an older state goes on from there: their 3-message.json isn't the copy's,
and the copy's versions they don't have aren't pruned but are the only place left that holds them (#4675). So before
it adds or removes anything, a copy compares DEST with the Hub: every version in DEST's hub.db must be the Hub's same
version (collection, path, hash, size), and a history file there that its hub.db doesn't list must be one the Hub
keeps, with the same hash. When they don't agree, all of DEST is set aside whole in DEST/_earlier/<date>-<id> (inside
DEST: the nightly run's sandbox can write nowhere else) and the copy starts afresh beside it; that folder is a copy
`hub restore` takes like any other. A Hub restored from the newest copy agrees with it, so it goes on in the same DEST.

A copy's hub.db is checked before anything is made from it (rows.py): SQLite's integrity check, and every row's
collection, path, version and hash by the protocol's rules, so a crafted copy can't lead a restore out of DATA.

A restored Hub gets a new id. Its versions are older than the ones the devices have seen, so to them it is a new Hub:
each starts fresh, adds and merges and deletes nothing, and doesn't take the copy's older content over its own newer
edits (the client's fresh.py). Devices that still have their files don't need a backup at all: a new, empty Hub is
filled again by them. The backup is for the day they are lost too, and for the versions only the Hub keeps.
"""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import uuid

from . import names, rows, store

INFO = "backup.json"
EARLIER = "_earlier"        # copies set aside; never a collection's name (names.COLLECTION has no _)
MOVING = ".moving"          # in a copy being set aside, until all of it is there
# A file being copied: short, as the history file's own name may already take all of a name's 255 bytes
PART = re.compile(r"\.copy-[0-9a-f]{12}\.part")


def _history_names(db):
    """{(collection, history file name): (hash, size)} of the versions whose content the Hub still keeps."""
    rows = db.execute("SELECT version, collection, path, hash, size FROM history WHERE deleted = 0 AND pruned = 0")
    return {(c, names.history_name(v, p)): (h, n) for v, c, p, h, n in rows}


def _versions(db):
    """{version: its row}, pruned or not: what makes two Hubs' pasts the same."""
    return {r[0]: r[1:] for r in db.execute("SELECT version, collection, path, hash, size, deleted FROM history")}


def _hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _history_files(top):
    """(collection, name) of every history file in `top` as a copy makes them, never through a link."""
    for coll in sorted(os.listdir(top)):
        hdir = os.path.join(top, coll, "history")
        if (not names.COLLECTION.fullmatch(coll) or os.path.islink(os.path.join(top, coll))
                or os.path.islink(hdir) or not os.path.isdir(hdir)):
            continue
        for name in sorted(os.listdir(hdir)):
            if rows.HISTORY_NAME.fullmatch(name):
                yield coll, name


def _disagrees(dest, versions, keep):
    """Why the copy in `dest` isn't an earlier state of the Hub whose rows are `versions` and `keep`, or None."""
    vouched = set()
    db_path = os.path.join(dest, "hub.db")
    if os.path.exists(db_path):
        try:
            db = _open_db(db_path)
            try:
                old = _versions(db)
            finally:
                db.close()
        except sqlite3.Error as e:
            return "its hub.db can't be read (%s)" % e
        for v, row in old.items():
            if versions.get(v) != row:
                return "its version %d isn't the Hub's" % v
            if not row[4]:
                vouched.add((row[0], names.history_name(v, row[1])))
    # Not in its hub.db: a copy broken off before it wrote one. Kept only if it is the Hub's to the byte.
    for coll, name in _history_files(dest):
        if (coll, name) in vouched:
            continue
        want = keep.get((coll, name))
        if want is None or _hash(os.path.join(dest, coll, "history", name)) != want[0]:
            return "%s/history/%s isn't the Hub's" % (coll, name)
    return None


def _aside_folder(dest, server):
    """DEST/_earlier/<date>-<id>: new, or the one a set-aside broken off left (it still has MOVING)."""
    top = os.path.join(dest, EARLIER)
    os.makedirs(top, mode=0o700, exist_ok=True)
    for name in sorted(os.listdir(top)):
        if os.path.exists(os.path.join(top, name, MOVING)):
            return os.path.join(top, name)
    tag = server[:8] if isinstance(server, str) and re.fullmatch(r"[0-9a-f-]{1,8}", server[:8]) else "unknown"
    base = os.path.join(top, "%s-%s" % (time.strftime("%Y-%m-%d"), tag))
    folder, n = base, 1
    while os.path.lexists(folder):
        n += 1
        folder = "%s-%d" % (base, n)
    os.mkdir(folder, 0o700)
    return folder


def _set_aside(dest, keep_here):
    """Moves all of DEST but `keep_here` and _earlier into a folder of _earlier, whole. Returns it, relative to DEST."""
    try:
        with open(os.path.join(dest, INFO)) as f:
            server = json.load(f).get("server")
    except (OSError, ValueError, AttributeError):
        server = None
    folder = _aside_folder(dest, server)
    open(_private(os.path.join(folder, MOVING)), "w").close()
    # hub.db and backup.json last: until they are moved, a broken-off run finds the copy as it was and goes on
    rest = [n for n in os.listdir(dest) if n not in (EARLIER, keep_here, "hub.db", INFO)]
    for name in rest + [n for n in ("hub.db", INFO) if os.path.lexists(os.path.join(dest, n))]:
        os.rename(os.path.join(dest, name), os.path.join(folder, name))
    os.unlink(os.path.join(folder, MOVING))
    return os.path.relpath(folder, dest)


def _open_db(path, ro=True):
    db = sqlite3.connect("file:%s?mode=ro" % path if ro else path, uri=ro, timeout=30,
                         **({} if ro else {"isolation_level": None}))
    return rows.harden(db)


def _private(path):
    """An empty file of the user's alone, whatever the umask, for SQLite or json to fill."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    os.close(fd)
    return path


def _within(inner, outer):
    return inner == outer or inner.startswith(outer.rstrip(os.sep) + os.sep)


def _check_dest(data, dest):
    """Refuses a DEST that isn't empty and isn't an earlier copy, or that overlaps the data folder."""
    rd, rdest = os.path.realpath(data), os.path.realpath(dest)
    if _within(rdest, rd) or _within(rd, rdest):
        raise ValueError("%s and the data folder %s are inside one another: keep the copy elsewhere" % (dest, data))
    if os.path.isdir(dest):
        found = os.listdir(dest)
        # hub.db.part alone: a first copy broken off before it wrote backup.json; _earlier: one set aside
        if found and INFO not in found and "hub.db.part" not in found and EARLIER not in found:
            raise FileExistsError("%s isn't empty and isn't a Hub's copy (no %s): give a new folder" % (dest, INFO))
    elif os.path.exists(dest):
        raise FileExistsError("%s isn't a folder" % dest)


def _place(src, dst, link):
    """dst as a copy of src, in place of any dst there was: a hard link when it can be (a history file never
    changes), else a copy. Made under a short name of its own and renamed, so dst is never half there."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = os.path.join(os.path.dirname(dst), ".copy-%s.part" % uuid.uuid4().hex[:12])
    try:
        try:
            if not link:
                raise OSError
            os.link(src, tmp)
        except OSError:
            shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise


def backup(data, dest, link=False):
    """Brings `dest` up to date with the Hub in `data`. Returns what it did, for --json."""
    data, dest = os.path.abspath(data), os.path.abspath(dest)
    if not os.path.isfile(os.path.join(data, "hub.db")):
        raise FileNotFoundError("No Hub in %s (no hub.db)" % data)
    _check_dest(data, dest)
    os.makedirs(dest, mode=0o700, exist_ok=True)
    os.chmod(dest, 0o700)       # an existing folder too: the copy holds every version of every file
    src = _open_db(os.path.join(data, "hub.db"))
    tmp = _private(os.path.join(dest, "hub.db.part"))
    out = rows.harden(sqlite3.connect(tmp))
    try:
        src.backup(out)     # one consistent moment of the Hub, however long the copy takes
    finally:
        src.close()
    try:
        rows.check(out)     # its rows name the files copied below
    except rows.BadRow:
        out.close()
        os.unlink(tmp)
        raise
    keep = _history_names(out)
    versions = _versions(out)
    server = out.execute("SELECT value FROM meta WHERE key = 'server'").fetchone()[0]
    newest = out.execute("SELECT MAX(version) FROM history").fetchone()[0] or 0
    live = out.execute("SELECT COUNT(*) FROM files WHERE deleted = 0").fetchone()[0]
    out.close()
    why = _disagrees(dest, versions, keep)
    aside = _set_aside(dest, os.path.basename(tmp)) if why else None
    added, missing = 0, []
    for coll, name in sorted(keep):
        dst = os.path.join(dest, coll, "history", name)
        if os.path.exists(dst) and os.path.getsize(dst) == keep[(coll, name)][1]:
            continue        # the same version of the same Hub (_disagrees), so the same content
        hist = os.path.join(data, coll, "history", name)
        if not os.path.exists(hist):
            missing.append("%s/history/%s" % (coll, name))     # pruned meanwhile, or lost: hub doctor says which
            continue
        _place(hist, dst, link)
        added += 1
    removed = 0
    # Only what a copy makes: a collection's history/ of version files, never through a link
    for coll, name in list(_history_files(dest)):
        if (coll, name) not in keep:
            os.unlink(os.path.join(dest, coll, "history", name))     # pruned on the Hub since the last copy
            removed += 1
    for coll in os.listdir(dest):
        hdir = os.path.join(dest, coll, "history")
        if names.COLLECTION.fullmatch(coll) and not os.path.islink(os.path.join(dest, coll)) \
                and not os.path.islink(hdir) and os.path.isdir(hdir):
            for name in os.listdir(hdir):
                if PART.fullmatch(name):
                    os.unlink(os.path.join(hdir, name))     # left by a copy broken off
    os.replace(tmp, os.path.join(dest, "hub.db"))      # last: a copy broken off keeps the previous hub.db whole
    info = {"server": server, "newest": newest, "files": live, "versions": len(keep), "added": added,
            "removed": removed, "missing": missing, "set_aside": aside, "why": why, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    with open(_private(os.path.join(dest, INFO)), "w") as f:
        json.dump(info, f, indent=1)
    return info


def restore(copy, data):
    """Makes `data` (missing or empty) the Hub that `copy` holds, with a new id. Returns what it did."""
    copy, data = os.path.abspath(copy), os.path.abspath(data)
    if not os.path.isfile(os.path.join(copy, "hub.db")):
        raise FileNotFoundError("No Hub's copy in %s (no hub.db)" % copy)
    if os.path.isdir(data) and os.listdir(data):
        raise FileExistsError("%s isn't empty: restore into a new folder, then point the Hub at it" % data)
    src = _open_db(os.path.join(copy, "hub.db"))
    try:
        rows.check(src, integrity=True)     # one bad row and nothing of the copy is taken, DATA not even made
    except BaseException:
        src.close()
        raise
    os.makedirs(data, mode=0o700, exist_ok=True)
    held = store.take(data)
    try:
        try:
            db = _open_db(_private(os.path.join(data, "hub.db")), ro=False)
            src.backup(db)
        finally:
            src.close()
        old = db.execute("SELECT value FROM meta WHERE key = 'server'").fetchone()[0]
        newest = db.execute("SELECT MAX(version) FROM history").fetchone()[0] or 0
        missing, gone = [], []
        for version, coll, path, live in db.execute(
                "SELECT h.version, h.collection, h.path, f.version IS NOT NULL FROM history h LEFT JOIN files f "
                "ON f.collection = h.collection AND f.path = h.path AND f.version = h.version "
                "WHERE h.deleted = 0 AND h.pruned = 0 ORDER BY h.version").fetchall():
            name = names.history_name(version, path)
            hist = os.path.join(copy, coll, "history", name)
            if os.path.isfile(hist):
                # Copied, not linked: the restored Hub's files are its own, whatever happens to the copy later
                _place(hist, os.path.join(data, coll, "history", name), link=False)
            elif live:
                # Missing from the copy (backup listed it so): the rest is restored, and doctor names it (#4681)
                missing.append("%s/%s (version %d)" % (coll, path, version))
            else:
                gone.append(version)    # an older version, most likely pruned while the copy was made
        # Let go of as prune does, so doctor doesn't call them damaged for good
        db.executemany("UPDATE history SET pruned = 1 WHERE version = ?", [(v,) for v in gone])
        sid = str(uuid.uuid4())
        for key, value in (("server", sid), ("restored_from", old), ("restored_version", str(newest)),
                           ("restored_at", time.strftime("%Y-%m-%dT%H:%M:%S%z"))):
            db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))
        db.close()
    finally:
        held.close()
    st = store.Store(data)      # makes files/ again from history/
    try:
        live = len(st.db.execute("SELECT 1 FROM files WHERE deleted = 0").fetchall())
    finally:
        st.close()
    return {"server": sid, "restored_from": old, "newest": newest, "files": live, "missing": missing}
