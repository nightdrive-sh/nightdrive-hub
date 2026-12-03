"""hub.db's rows checked before anything on disk is made from them (#4350).

The Hub builds paths from the rows of `files` and `history` (DATA/<collection>/files/<path>, history/<version>-<name>)
and writes, links, replaces and deletes there. Names are checked on the HTTP path, but a hub.db can come from
elsewhere: a restored copy, a folder handed over. One crafted row (collection "../../.config", path "../x") would
otherwise have settle() overwrite any file the Hub's user can write, so every row is checked the same way as a request
would be, and one bad row refuses the whole database: none of it is trusted.

The Hub never makes triggers or views either. One in a copy could run on the Hub's own statements and change rows
after they were checked, so a hub.db with one is refused too (and trusted_schema=OFF keeps it from calling functions
while it is looked at).
"""
import re
import sqlite3

from . import names

HASH = re.compile(r"[0-9a-f]{64}")
# A history file's name as names.history_name makes it: the version, a dash, the file's own name
HISTORY_NAME = re.compile(r"[1-9][0-9]*-[^/]+")


class BadRow(ValueError):
    """A row of hub.db that doesn't follow the protocol's rules; the message says which and why."""


def harden(db):
    """No functions run from the database's own schema (triggers, views), whoever made it."""
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def _row(table, version, coll, path, digest, size, deleted, seen):
    where = "%s row of version %r" % (table, version)
    if type(version) is not int or version < 1:
        raise BadRow("%s: a version is a whole number from 1" % where)
    if (coll, path) not in seen:
        try:
            names.check_collection(coll)
            names.check_path(path)
        except names.BadName as e:
            raise BadRow("%s (%r, %r): %s" % (where, coll, path, e))
        seen.add((coll, path))
    if deleted not in (0, 1):
        raise BadRow("%s: deleted is 0 or 1" % where)
    if type(size) is not int or size < 0:
        raise BadRow("%s: a size is a whole number from 0" % where)
    if not deleted and not (isinstance(digest, str) and HASH.fullmatch(digest)):
        raise BadRow("%s: a hash is 64 lowercase hex digits" % where)


def check(db, integrity=False):
    """Raises BadRow at the first row that isn't sound, or when hub.db has what the Hub never makes. `integrity`
    first runs SQLite's own check, for a database from elsewhere."""
    try:
        if integrity:
            ok = db.execute("PRAGMA integrity_check").fetchone()[0]
            if ok != "ok":
                raise BadRow("hub.db is damaged (SQLite: %s)" % ok)
        extra = db.execute("SELECT type, name FROM sqlite_master WHERE type IN ('trigger', 'view')").fetchone()
        if extra:
            raise BadRow("hub.db has a %s (%s) the Hub never makes" % extra)
        seen = set()
        for row in db.execute("SELECT version, collection, path, hash, size, deleted FROM files"):
            _row("files", *row, seen=seen)
        for row in db.execute("SELECT version, collection, path, hash, size, deleted FROM history"):
            _row("history", *row, seen=seen)
    except sqlite3.DatabaseError as e:
        raise BadRow("hub.db: %s" % e)
