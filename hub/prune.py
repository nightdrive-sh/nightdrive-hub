"""`python3 -m hub prune --data DATA [--days 90] [--dry-run] [--json]`: let go of old versions (#3398).

The Hub keeps every version a device has written; without pruning, history/ only grows. A version is let go of once
it has been replaced (by a newer version or a deletion) for longer than --days. What stays, whatever its age:

- every file's live version, and every tombstone (a row in hub.db, no file): the devices' sync depends on them;
- the last content of a deleted file, until the deletion is --days old: the Hub's own trash;
- each version's row in hub.db, marked pruned: the history still says what happened when, without the content.

Its file in history/ goes; the row is marked first, so a stop in between leaves only a leftover file (hub doctor).
It runs while the Hub serves: the Hub reads only live versions, and those are never pruned. Nothing calls it by
itself: the nightly job does (install-server.sh), or a person.
"""
import os
import sqlite3
import time

from . import names, rows, store

DAYS = 90

# Versions replaced before the cutoff: the next version of the same path is older than it
CANDIDATES = """
SELECT h.version, h.collection, h.path, h.size FROM history h
WHERE h.deleted = 0 AND h.pruned = 0
  AND (SELECT MIN(n.at) FROM history n
       WHERE n.collection = h.collection AND n.path = h.path AND n.version > h.version) < ?
ORDER BY h.version
"""


def prune(data, days=DAYS, dry_run=False):
    """{"versions": n, "bytes": n, "dry_run": bool}: what was (or would be) let go of."""
    if days < 1:
        raise ValueError("--days is at least 1")
    data = os.path.abspath(data)
    if not os.path.isfile(os.path.join(data, "hub.db")):
        raise FileNotFoundError("No Hub in %s (no hub.db)" % data)
    db = store.connect(data)       # brings an older Hub's hub.db up to date (the pruned column)
    try:
        rows.check(db)      # the files removed below are named by these rows
        found = db.execute(CANDIDATES, (time.time() - days * 86400,)).fetchall()
        total = sum(r[3] for r in found)
        if not dry_run and found:
            with db:        # one transaction, committed before any file goes
                db.execute("BEGIN IMMEDIATE")
                db.executemany("UPDATE history SET pruned = 1 WHERE version = ?", [(r[0],) for r in found])
            for version, coll, path, _ in found:
                try:
                    os.unlink(os.path.join(data, coll, "history", names.history_name(version, path)))
                except FileNotFoundError:
                    pass
    except sqlite3.Error as e:
        raise RuntimeError("hub.db: %s" % e)
    finally:
        db.close()
    return {"versions": len(found), "bytes": total, "days": days, "dry_run": dry_run}
