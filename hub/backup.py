"""A copy of the Hub's data that can be taken while it runs, and the Hub made again from one (#3398).

    python3 -m hub backup --data DATA DEST [--link]     DEST: the copy, brought up to date (made if missing)
    python3 -m hub restore COPY --data DATA     DATA: a new, empty folder made into the Hub the copy was

The copy is hub.db, taken with SQLite's own backup (consistent while the Hub writes), and every version's file in
history/. files/ isn't copied: it is a view of history/, and the restored Hub makes it again on start (Store.settle).
History files never change once written, so a copy only adds the new ones and removes those pruned since. They are
copied, not linked: the newest version of a file is the same file as files/ shows, and an edit made there by hand
would change a hard-linked copy too. --link saves the space on the same disk when that doesn't matter (big Recorder
files). DEST is a folder to keep, or to hand to restic or another tool.

A restored Hub gets a new id. Its versions are older than the ones the devices have seen, so to them it is a new Hub:
each starts fresh, adds and merges and deletes nothing, and doesn't take the copy's older content over its own newer
edits (the client's fresh.py). Devices that still have their files don't need a backup at all: a new, empty Hub is
filled again by them. The backup is for the day they are lost too, and for the versions only the Hub keeps.
"""
import json
import os
import shutil
import sqlite3
import time
import uuid

from . import names, store

INFO = "backup.json"


def _history_names(db):
    """{(collection, history file name)} of the versions whose content the Hub still keeps."""
    rows = db.execute("SELECT version, collection, path FROM history WHERE deleted = 0 AND pruned = 0")
    return {(c, names.history_name(v, p)) for v, c, p in rows}


def _place(src, dst, link):
    """dst as a copy of src: a hard link when it can be (a history file never changes), else a copy."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if link:
        try:
            os.link(src, dst)
            return
        except OSError:
            pass
    shutil.copy2(src, dst + ".part")
    os.replace(dst + ".part", dst)


def backup(data, dest, link=False):
    """Brings `dest` up to date with the Hub in `data`. Returns what it did, for --json."""
    data, dest = os.path.abspath(data), os.path.abspath(dest)
    if not os.path.isfile(os.path.join(data, "hub.db")):
        raise FileNotFoundError("No Hub in %s (no hub.db)" % data)
    os.makedirs(dest, mode=0o700, exist_ok=True)
    src = sqlite3.connect("file:%s?mode=ro" % os.path.join(data, "hub.db"), uri=True, timeout=30)
    tmp = os.path.join(dest, "hub.db.part")
    out = sqlite3.connect(tmp)
    try:
        src.backup(out)     # one consistent moment of the Hub, however long the copy takes
    finally:
        src.close()
    keep = _history_names(out)
    server = out.execute("SELECT value FROM meta WHERE key = 'server'").fetchone()[0]
    newest = out.execute("SELECT MAX(version) FROM history").fetchone()[0] or 0
    live = out.execute("SELECT COUNT(*) FROM files WHERE deleted = 0").fetchone()[0]
    out.close()
    added, missing = 0, []
    for coll, name in sorted(keep):
        dst = os.path.join(dest, coll, "history", name)
        if os.path.exists(dst):
            continue
        hist = os.path.join(data, coll, "history", name)
        if not os.path.exists(hist):
            missing.append("%s/history/%s" % (coll, name))     # pruned meanwhile, or lost: hub doctor says which
            continue
        _place(hist, dst, link)
        added += 1
    removed = 0
    for coll in os.listdir(dest):
        hdir = os.path.join(dest, coll, "history")
        if not os.path.isdir(hdir):
            continue
        for name in os.listdir(hdir):
            if (coll, name) not in keep:
                os.unlink(os.path.join(hdir, name))     # pruned on the Hub since the last copy
                removed += 1
    os.replace(tmp, os.path.join(dest, "hub.db"))      # last: a copy broken off keeps the previous hub.db whole
    info = {"server": server, "newest": newest, "files": live, "versions": len(keep), "added": added,
            "removed": removed, "missing": missing, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    with open(os.path.join(dest, INFO), "w") as f:
        json.dump(info, f, indent=1)
    return info


def restore(copy, data):
    """Makes `data` (missing or empty) the Hub that `copy` holds, with a new id. Returns what it did."""
    copy, data = os.path.abspath(copy), os.path.abspath(data)
    if not os.path.isfile(os.path.join(copy, "hub.db")):
        raise FileNotFoundError("No Hub's copy in %s (no hub.db)" % copy)
    if os.path.isdir(data) and os.listdir(data):
        raise FileExistsError("%s isn't empty: restore into a new folder, then point the Hub at it" % data)
    os.makedirs(data, mode=0o700, exist_ok=True)
    held = store.take(data)
    try:
        src = sqlite3.connect("file:%s?mode=ro" % os.path.join(copy, "hub.db"), uri=True)
        db = sqlite3.connect(os.path.join(data, "hub.db"), isolation_level=None)
        src.backup(db)
        src.close()
        old = db.execute("SELECT value FROM meta WHERE key = 'server'").fetchone()[0]
        newest = db.execute("SELECT MAX(version) FROM history").fetchone()[0] or 0
        for coll, name in sorted(_history_names(db)):
            hist = os.path.join(copy, coll, "history", name)
            if os.path.exists(hist):
                # Copied, not linked: the restored Hub's files are its own, whatever happens to the copy later
                _place(hist, os.path.join(data, coll, "history", name), link=False)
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
    return {"server": sid, "restored_from": old, "newest": newest, "files": live}
