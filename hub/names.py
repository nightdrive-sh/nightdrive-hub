"""What a collection or a path may be called (protocol.md › Terms).

The rules are strict on purpose: a name that is refused here can't turn into two files on another device (NFC vs NFD
on iOS), escape the data folder (`..`), or clash with the Hub's own files (collections have no dots, `hub.db` and
`.tmp` do). tests/cases/names.json holds the same rules as examples for every client.
"""
import re
import unicodedata

COLLECTION = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
MAX_SEGMENT = 255       # bytes: a file name on Linux and APFS
MAX_PATH = 1024         # bytes in all
# Control characters break terminals and logs; a backslash is a separator on some systems a client may run on.
BAD_CHARS = re.compile(r"[\x00-\x1f\x7f\\]")


class BadName(ValueError):
    """A collection or path the protocol refuses; the message says why."""


def check_collection(name):
    if not isinstance(name, str) or not COLLECTION.fullmatch(name):
        raise BadName("A collection is 1-32 of a-z, 0-9 and -, starting with a letter or digit")
    return name


def check_path(path):
    """The path as given, if it follows the rules; BadName otherwise. Never rewrites it: a rewritten path would be a
    different file from the one the client keeps."""
    if not isinstance(path, str) or not path:
        raise BadName("A path is needed")
    if unicodedata.normalize("NFC", path) != path:
        raise BadName("A path is UTF-8 in NFC")
    if BAD_CHARS.search(path):
        raise BadName("A path has no control characters and no backslash")
    if len(path.encode("utf-8")) > MAX_PATH:
        raise BadName("A path is at most %d bytes" % MAX_PATH)
    for seg in path.split("/"):
        if not seg:
            raise BadName("A path has no empty segments (no leading, trailing or double /)")
        if seg.startswith("."):
            raise BadName("A segment doesn't start with a dot")
        if len(seg.encode("utf-8")) > MAX_SEGMENT:
            raise BadName("A segment is at most %d bytes" % MAX_SEGMENT)
    return path


def parents(path):
    """Each folder the path is in, outermost first: 'a/b/c' -> ['a', 'a/b']."""
    segs = path.split("/")
    return ["/".join(segs[:i]) for i in range(1, len(segs))]


def history_name(version, path):
    """The file name of a version in history/: the version first, then the file's own name for a person browsing the
    folder. The name is cut to fit a file name's 255 bytes (on a character boundary); the version alone tells them
    apart."""
    prefix = "%d-" % version
    base = path.rsplit("/", 1)[-1].encode("utf-8")[:MAX_SEGMENT - len(prefix)]
    return prefix + base.decode("utf-8", "ignore")
