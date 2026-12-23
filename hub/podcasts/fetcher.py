"""The podcasts' service, `python3 -m hub podcasts` (docs/podcasts.md): fetches the feeds the devices subscribed to, so a
new episode is on the phone with every computer off.

A client of the Hub beside it, of the collection `podcasts` alone. It follows the collection with one waiting changes
request, so a new subscription's episodes come within seconds, and fetches each feed about once an hour. It writes only
feeds/<id>.json (when the feed's content changed: each write is a version the Hub keeps 90 days) and fetcher.json (that
feeds are fetched here, and which fail), and reads only subs/ and those.

A process of its own because it needs the internet, which the Hub's own service doesn't have, and reads anyone's XML:
its unit can't see the Hub's data, and its socket serves this collection and no other. It keeps everything in memory: a
restart, or a Hub that went away, reads it anew.
"""
import json
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import client as hub_client, feed, net

EVERY = 3600                # s between two fetches of a feed
DAY = 24 * 3600
FIRST_RETRY = 300           # s before a feed that never came is tried again; four times longer each time
WAIT = 50                   # s the Hub holds a changes request (its most is 55)
TOGETHER = 6                # feeds fetched at once, and in one round: a new subscription waits for no more
SMALL = 64 * 1024           # bytes: no subscription is near it
AGAIN = 60                  # s before a file the Hub couldn't read is asked for again
GRACE = 600                 # s a feed's file may be there without its subscription, which a device sends after it
TELL_AFTER = 3              # failures in a row before a feed that has worked is said to fail
RETRY = (1, 2, 5, 15, 30, 60)       # s before a Hub that doesn't answer is asked again
SUB = re.compile(r"subs/([0-9a-f]{16})\.json")
FEED = re.compile(r"feeds/([0-9a-f]{16})\.json")
STATUS = "fetcher.json"


def log(text):
    print("podcasts: " + text, flush=True)


class Fetcher:
    def __init__(self, hub, get=net.get, clock=time.time, wait=WAIT, every=EVERY):
        self.hub, self.get, self.clock, self.wait, self.every = hub, get, clock, wait, every
        self.due, self.fails, self.tags = {}, {}, {}       # by podcast; they outlive a Hub that went away
        self.wrote = {}             # podcast: when its feed's file was last written
        self.parsing = threading.Lock()     # one at a time: a hostile feed takes memory, and six would take the unit's
        self.answered = 0           # when any feed's server last answered
        self.errors = {}            # podcast: {"why", "since"}, as in fetcher.json
        self.forget()

    def forget(self):
        """What is known of the Hub's files: read anew after a connection that broke, as the Hub may be another."""
        self.cursor, self.versions = 0, {}
        self.subs, self.feeds, self.status = {}, {}, None       # podcast: its address; its feed's file; fetcher.json
        self.unread = {}            # path: (its change, when it is asked for again)
        self.orphans = {}           # podcast: when its feed's file was seen without a subscription
        self.known = False          # whether the whole collection has been read

    # --- What the devices say ---

    def follow(self, wait):
        """The changes since the last look, the Hub holding the request up to `wait` seconds until there are some."""
        while True:
            d = self.hub.changes(self.cursor, wait)
            for c in d["changes"]:
                if c["version"] > self.versions.get(c["path"], 0):      # else this service's own write
                    self.take(c)
            self.cursor = max(self.cursor, d["cursor"])
            if not d.get("more"):
                self.known = True
                now = self.clock()
                for c, at in list(self.unread.values()):
                    if at <= now:
                        self.take(c)
                self.orphans = {pid: self.orphans.get(pid, now) for pid in self.feeds
                                if pid not in self.subs and "subs/%s.json" % pid not in self.unread}
                return
            wait = 0

    def take(self, c):
        path, version, doc = c["path"], c["version"], None
        sub, own = SUB.fullmatch(path), FEED.fullmatch(path)
        self.unread.pop(path, None)
        if (sub or own or path == STATUS) and not c["deleted"] and (own or c["size"] <= SMALL):
            try:
                now, data = self.hub.get(path)
            except hub_client.Refused as e:
                # Not known, which isn't gone: what was known of it stays. A device that sends lost content again
                # makes no new version, so it is asked for until it can be read
                log("a file can't be read now (%s)" % e)
                self.unread[path] = (c, self.clock() + AGAIN)
                return
            version = max(version, now)
            try:
                doc = json.loads(data) if data is not None else None
            except (ValueError, RecursionError):
                pass
        self.versions[path] = version
        doc = doc if isinstance(doc, dict) else None
        if sub:
            self.subscribed(sub.group(1), doc)
        elif own:
            self.feeds.pop(own.group(1), None)
            self.tags.pop(own.group(1), None)       # they were of what this service wrote: a 304 would keep this one
            if doc and isinstance(doc.get("episodes"), list):
                self.feeds[own.group(1)] = doc
            elif own.group(1) in self.subs:
                self.due[own.group(1)] = 0      # deleted or broken by a device, but still subscribed to
        elif path == STATUS:
            self.status = doc

    def subscribed(self, pid, doc):
        url = feed.feed_url(doc.get("feed")) if doc and isinstance(doc.get("feed"), str) else ""
        if url and feed.feed_id(url) == pid:
            self.subs[pid] = url
            self.due.setdefault(pid, 0)
        else:                       # unsubscribed, or not a subscription
            for d in (self.subs, self.due, self.fails, self.tags, self.errors, self.wrote):
                d.pop(pid, None)

    # --- The feeds ---

    def fetch(self, pid):
        """(pid, the feed's file or None when it hasn't changed, its error or "", its tags; None when no server
        answered)."""
        etag, modified = self.tags.get(pid, ("", "")) if pid in self.feeds else ("", "")
        try:
            data, etag, modified = self.get(self.subs[pid], etag, modified)
            with self.parsing:
                return pid, feed.parse(data, self.subs[pid]), "", (etag, modified)
        except net.NotModified:
            return pid, None, "", ()
        except net.Unreachable as e:
            return pid, None, str(e), None
        except (net.Error, feed.NotAFeed) as e:
            return pid, None, str(e), ()
        except Exception as e:      # one feed's trouble mustn't end the others'
            return pid, None, "it can't be read (%s)" % type(e).__name__, ()

    def fetch_due(self):
        now = self.clock()
        ready = sorted((t, pid) for pid, t in self.due.items() if t <= now and pid in self.subs)[:TOGETHER]
        if not ready:
            return
        self.hub.close()            # it ends a connection idle for as long as slow feeds take: a new one afterwards
        with ThreadPoolExecutor(TOGETHER) as pool:
            got = list(pool.map(self.fetch, [pid for _, pid in ready]))
        self.follow(0)              # one unsubscribed meanwhile gets no file
        if any(tags is not None for _, _, _, tags in got):
            self.answered = self.clock()
        # No server has answered for longer than each feed's turn takes: this machine is offline, or its only feed's
        # server is down, which looks the same
        silent = self.clock() - self.answered > 1.2 * self.every
        for pid, doc, why, tags in got:
            if pid not in self.subs:
                continue
            if why and silent and len(self.subs) > 1:
                self.due[pid] = self.clock() + FIRST_RETRY      # no feed's failure: all are fetched soon after it ends
                continue
            if why:
                self.failed(pid, why)
                if silent:
                    self.due[pid] = min(self.due[pid], self.clock() + self.every)
                continue
            self.fails.pop(pid, None)
            self.errors.pop(pid, None)
            try:
                if doc is not None and self.keep(pid, doc):
                    self.tags[pid] = tags       # once written: what isn't is fetched whole again
            except hub_client.Refused as e:         # the Hub's disk is full
                log("a feed can't be written (%s)" % e)
                self.due[pid] = self.clock() + FIRST_RETRY
                continue
            # Only now: with the Hub gone meanwhile it is still due. Not all at the same moment, as after a start
            self.due[pid] = self.clock() + self.every * random.uniform(0.9, 1.1)

    def failed(self, pid, why):
        n = self.fails[pid] = self.fails.get(pid, 0) + 1
        first = FIRST_RETRY * 4 ** min(n - 1, 5) if pid not in self.feeds else self.every * 2 ** min(n - 1, 5)
        self.due[pid] = self.clock() + min(DAY, first)
        if n >= TELL_AFTER or pid not in self.feeds:
            since = self.errors.get(pid, {}).get("since") or int(self.clock())
            self.errors[pid] = {"why": why, "since": since}

    def keep(self, pid, doc):
        """Writes the feed's file when it says something new; whether the file is now the feed. A host that puts a new
        token in every address on every fetch gets one write a day for those alone, so that they don't grow old."""
        old = self.feeds.get(pid)
        if old == doc:
            return True
        try:
            tokens = old is not None and feed.without_queries(old) == feed.without_queries(doc)
        except (TypeError, KeyError, AttributeError):       # a file some device wrote wrong
            tokens = False
        if tokens and self.clock() - self.wrote.get(pid, 0) < DAY:
            return False
        self.write("feeds/%s.json" % pid, doc)
        self.feeds[pid], self.wrote[pid] = doc, self.clock()
        return True

    # --- What it writes ---

    def write(self, path, doc):
        """Over whatever is there: only this service has the say in its files. A Conflict tells what version that is."""
        data = feed.dump(doc)
        for _ in range(3):
            try:
                self.versions[path] = self.hub.put(path, data, self.versions.get(path, 0))
                return
            except hub_client.Conflict as e:
                self.versions[path] = e.version
        raise hub_client.Refused(409, "keeps changing")

    def tidy(self):
        """Feeds whose subscription has gone, after a while: a device that subscribes sends the feed's file first."""
        for pid, since in list(self.orphans.items()):
            if self.clock() - since >= GRACE:
                path = "feeds/%s.json" % pid
                try:
                    self.versions[path] = self.hub.delete(path, self.versions.get(path, 0))
                except hub_client.Conflict:
                    continue        # changed: it comes with the next look
                del self.feeds[pid], self.orphans[pid]

    def tell(self):
        """fetcher.json: that the Hub fetches (a computer does it itself where none does, or none has for days), and
        which feeds fail. Once a day, and when the failures change."""
        errors = {pid: e for pid, e in self.errors.items() if pid in self.subs}
        old = self.status or {}
        at = old.get("at") if isinstance(old.get("at"), int) else 0
        now = int(self.clock())
        if old.get("by") == "hub" and old.get("errors") == errors and 0 <= now - at < DAY:
            return
        self.status = {"v": feed.VERSION, "by": "hub", "at": now, "errors": errors}
        self.write(STATUS, self.status)

    # --- The loop ---

    def round(self):
        if not self.known:
            self.follow(0)
        self.fetch_due()
        self.tidy()
        self.tell()
        now = self.clock()
        times = [self.due[pid] for pid in self.subs] + [t + GRACE for t in self.orphans.values()] + [
            at for _, at in self.unread.values()]
        self.follow(max(0, min(self.wait, int(min(times, default=now + self.wait) - now) + 1)))

    def run(self, stop=lambda: False, pause=time.sleep):
        fails = 0
        while not stop():
            try:
                self.round()
                fails = 0
                continue
            except hub_client.Offline as e:
                why = "the Hub doesn't answer (%s)" % e
            except (hub_client.Refused, KeyError, TypeError, ValueError) as e:
                why = "%s: %s" % (type(e).__name__, e)
            self.hub.close()
            self.forget()
            fails += 1
            if fails in (3, len(RETRY)):        # not of a Hub that restarts
                log(why)
            pause(RETRY[min(fails, len(RETRY)) - 1])


def run(where, local=False):
    get = (lambda url, etag, modified: net.get(url, etag, modified, local=True)) if local else net.get
    log("following %s" % where)
    try:
        Fetcher(hub_client.Client(where), get).run()
    except KeyboardInterrupt:
        pass
    return 0
