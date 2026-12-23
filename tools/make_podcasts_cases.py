"""Writes tests/cases/podcasts_merge.json: Podcasts' ids and its merge of a file changed on two devices
(docs/podcasts.md).

The Hub doesn't merge: its clients do, each in its own language (Nightdrive's plugins/podcasts/lib/merge.py, the iOS
app's), so the rule is written down here once as data and every client runs it. Edit the cases below and run
`python3 tools/make_podcasts_cases.py`, then commit the JSON with it.

- "ids": a feed's address as given, the address asked for, and the podcast's id made from it.
- "cases": the three versions of the file at "path" as text (base: what both devices last agreed on, or null when there
  is none; mine: this device's; theirs: the Hub's) and what the merge gives, compared as JSON. "expect": null: it can't
  be merged, and this device's is kept aside.
"""
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
from hub.podcasts import feed  # noqa: E402

OUT = os.path.join(ROOT, "tests", "cases", "podcasts_merge.json")

IDS = [("https://feeds.example.com/engines.xml", "https://feeds.example.com/engines.xml"),
       ("http://feeds.example.com/engines.xml", "http://feeds.example.com/engines.xml"),
       ("feed://Feeds.Example.com/engines.xml#top", "https://feeds.example.com/engines.xml"),
       ("feed:https://feeds.example.com:443/engines.xml", "https://feeds.example.com/engines.xml"),
       ("feeds.example.com/engines.xml", "https://feeds.example.com/engines.xml"),
       ("https://example.com", "https://example.com/"),
       ("https://example.com/Case/?a=1&b=%20x", "https://example.com/Case/?a=1&b=%20x"),
       ("https://example.com:8443/ä.xml", "https://example.com:8443/%C3%A4.xml"),
       ("https://me:secret@example.com/f.xml", ""), ("ftp://example.com/f.xml", ""), ("two words", "")]

POD = "aaaaaaaaaaaaaaaa"
PLACE = "places/%s/1111111111111111.json" % POD


def ep(n, **more):
    return {"id": "%s/%s" % (POD, str(n) * 16), "podcast": "Small Engines", "title": "Episode %d" % n,
            "url": "https://cdn.example.com/%d.mp3" % n, "type": "audio/mpeg", "secs": 1800, "published": 1800000000,
            "image": "", **more}


def place(at, secs, played=False, by="laptop", **more):
    return {"v": 1, "id": POD + "/" + "1" * 16, "at": at, "place": secs, "played": played, "by": by, **more}


def queue(at, *eps, **more):
    return {"v": 1, "at": at, "by": "laptop", "items": [ep(n) if isinstance(n, int) else n for n in eps], **more}


def now(at, n, by="laptop"):
    return {"v": 1, "at": at, "by": by, "episode": ep(n) if n else None}


def sub(added, title="Small Engines"):
    return {"v": 1, "id": POD, "feed": "https://feeds.example.com/engines.xml", "title": title, "author": "", "image": "",
            "added": added}


def text(d):
    return d if d is None or isinstance(d, str) else json.dumps(d, ensure_ascii=False)


def case(name, path, base, mine, theirs, expect):
    return {"name": name, "path": path, "base": text(base), "mine": text(mine), "theirs": text(theirs), "expect": expect}


Q = "queue.json"
CASES = [
    case("Listened further here, later: this side's place", PLACE, place(1, 10), place(3, 90), place(2, 60, by="phone"),
         place(3, 90)),
    case("Gone back there, later: the latest wins, not the furthest", PLACE, place(1, 10), place(2, 90),
         place(3, 20, by="phone"), place(3, 20, by="phone")),
    case("Heard here, then a place set there later: not heard", PLACE, None, place(2, 0, True), place(3, 20, by="phone"),
         place(3, 20, by="phone")),
    case("At the same moment: heard wins", PLACE, None, place(2, 0, True), place(2, 500, by="phone"), place(2, 0, True)),
    case("At the same moment, neither heard: the further one", PLACE, None, place(2, 30), place(2, 500, by="phone"),
         place(2, 500, by="phone")),
    case("A field this version doesn't know goes with its side", PLACE, None, place(3, 30, speed=1.5), place(2, 5),
         place(3, 30, speed=1.5)),
    case("The Hub's isn't a place: this side's", PLACE, None, place(3, 30), "not json", place(3, 30)),
    case("This side's isn't a place: kept aside", PLACE, None, place("soon", 30), place(3, 30), None),
    case("What plays: the latest", "now.json", now(1, 1), now(2, 2), now(3, 3, "phone"), now(3, 3, "phone")),
    case("What plays: stopped here later", "now.json", now(1, 1), now(4, 0), now(3, 3, "phone"), now(4, 0)),
    case("Up Next: added on both sides, both stay, each after what it came after", Q,
         queue(1, 1, 2), queue(2, 1, 3, 2), queue(3, 1, 2, 4), queue(3, 1, 3, 2, 4)),
    case("Up Next: added first on the side changed first", Q, queue(1, 1), queue(2, 5, 1), queue(3, 1, 2), queue(3, 5, 1, 2)),
    case("Up Next: taken away on one side, moved on the other", Q,
         queue(1, 1, 2, 3), queue(2, 1, 3), queue(3, 3, 2, 1), queue(3, 3, 1)),
    case("Up Next: taken away on the later side, still there on the other", Q,
         queue(1, 1, 2, 3), queue(3, 1, 3), queue(2, 1, 2, 3, 4), queue(3, 1, 3, 4)),
    case("Up Next: ordered on both: the later order", Q,
         queue(1, 1, 2, 3), queue(3, 3, 2, 1), queue(2, 2, 1, 3), queue(3, 3, 2, 1)),
    case("Up Next: no agreed version: everything stays, the later side's first where nothing tells", Q,
         None, queue(3, 1, 2), queue(2, 2, 3), queue(3, 1, 2, 3)),
    case("Up Next: the same episode added on both: once", Q, queue(1), queue(2, 1, 2), queue(3, 2, 1), queue(3, 2, 1)),
    case("Up Next: an item that is no episode: not a queue", Q, None, queue(3, {"id": "x"}), queue(2, 1), None),
    case("Subscribed on both: the Hub's, since the first of the two", "subs/%s.json" % POD, None, sub(100, "Old name"),
         sub(200), sub(100)),
    case("A feed: the Hub's", "feeds/%s.json" % POD, None,
         dict(sub(0), episodes=[]), dict(sub(0), episodes=[{"id": "1" * 16, "title": "New", "url": "https://c.example/1",
                                                           "published": 1}]),
         dict(sub(0), episodes=[{"id": "1" * 16, "title": "New", "url": "https://c.example/1", "published": 1}])),
]


def main():
    ids = [{"given": g, "address": a, "id": feed.feed_id(a) if a else ""} for g, a in IDS]
    with open(OUT, "w", encoding="utf-8") as f:
        f.write('{"about": ' + json.dumps("Podcasts' ids and merges (docs/podcasts.md; tools/make_podcasts_cases.py "
                                          "explains the form).") + ',\n "ids": [\n')
        f.write(",\n".join("  " + json.dumps(i, ensure_ascii=False) for i in ids))
        f.write('\n ],\n "cases": [\n')
        f.write(",\n".join("  " + json.dumps(c, ensure_ascii=False) for c in CASES))
        f.write("\n ]}\n")
    print("%d ids, %d cases → %s" % (len(ids), len(CASES), os.path.relpath(OUT)))


if __name__ == "__main__":
    main()
