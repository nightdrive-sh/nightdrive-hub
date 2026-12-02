"""Writes tests/cases/inbox_merge.json: Inbox's merge of a message.json edited on two devices (docs/protocol.md ›
Apps' rules › inbox).

The Hub doesn't merge: its clients do, each in its own language (Nightdrive's config/inbox/hub_merge.py, the iOS
app's port of it), so the rule is written down here once as data and every client runs it. Edit the cases below and
run `python3 tools/make_inbox_cases.py`, then commit the JSON with it.

A case gives the three versions of one message.json as the file's text (base: what both devices last agreed on, mine:
this device's, theirs: the Hub's) and what the merge must give:
- "expect": null: they can't be merged (one isn't a JSON object): the caller keeps both, as for any file;
- "expect": {…}: the merged message, compared as JSON objects (key order and spacing aside).
Times are ISO 8601 with the same offset, so the earlier of two sorts first as text.
"""
import json
import os

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests", "cases", "inbox_merge.json")

AT = "2026-12-01T10:00:00+02:00"
BASE = {"v": 1, "id": "20261201-100000-ab12", "title": "Build done", "body": "It built.", "at": AT, "updated": AT,
        "read": None, "archived_at": None, "host": "laptop",
        "from": {"kind": "app", "app": "Godot"}, "task": None,
        "attachments": [{"name": "shot.png", "type": "image/png", "size": 1200}], "actions": []}


def msg(**change):
    return {**BASE, **change}


def text(m):
    return m if isinstance(m, str) else json.dumps(m, ensure_ascii=False, indent=1) + "\n"


def case(name, mine, theirs, expect, base=BASE):
    return {"name": name, "base": text(base), "mine": text(mine), "theirs": text(theirs), "expect": expect}


R1, R2, R3 = "2026-12-01T11:00:00+02:00", "2026-12-01T12:00:00+02:00", "2026-12-01T13:00:00+02:00"
UPDATE = dict(title="Build done again", body="It built twice.", updated=R2,
              attachments=BASE["attachments"] + [{"name": "shot 2.png", "type": "image/png", "size": 900}])

CASES = [
    case("Read here, archived there: both kept",
         msg(read=R1), msg(archived_at=R2), msg(read=R1, archived_at=R2)),
    case("Read on both: the first time it was read",
         msg(read=R2), msg(read=R1), msg(read=R1)),
    case("Archived on both: the first time",
         msg(archived_at=R1), msg(archived_at=R3), msg(archived_at=R1)),
    case("Marked unread on one side only: unread",
         msg(read=None), msg(read=R1), msg(read=None), base=msg(read=R1)),
    case("Back in the inbox on one side only: not archived",
         msg(archived_at=R1), msg(archived_at=None), msg(archived_at=None), base=msg(archived_at=R1)),
    case("Back in the inbox there, back and archived again here: archived wins",
         msg(read=R1, archived_at=R2), msg(read=R1, archived_at=None), msg(read=R1, archived_at=R2),
         base=msg(read=R1, archived_at=R1)),
    case("Its sender updated it there, read here before: the update's text and files, unread again",
         msg(read=R1), msg(**UPDATE), msg(**UPDATE, read=None)),
    case("Its sender updated it there and it was read there after: read",
         msg(), msg(**UPDATE, read=R3), msg(**UPDATE, read=R3)),
    case("Its sender updated it there, archived here: the update's text, still archived",
         msg(archived_at=R1), msg(**UPDATE), msg(**UPDATE, archived_at=R1)),
    case("Updated on both: the newer update whole, never a mix of the two",
         msg(title="Newer", body="Newer text", updated=R3), msg(**UPDATE),
         msg(title="Newer", body="Newer text", updated=R3)),
    case("A task made from it on one side: its number",
         msg(read=R1), msg(made=4075), msg(read=R1, made=4075)),
    case("A task made on both: this side's number",
         msg(made=4075), msg(made=4076), msg(made=4075)),
    case("A field this version doesn't know, changed on one side: that side's",
         msg(read=R1), msg(pinned=True), msg(read=R1, pinned=True)),
    case("One side isn't a message: can't merge, both are kept",
         "not json", msg(read=R1), None),
]


def main():
    doc = {"about": "Inbox's merge of a message.json edited on two devices (docs/protocol.md › Apps' rules; "
                    "tools/make_inbox_cases.py explains the form).",
           "cases": CASES}
    with open(OUT, "w", encoding="utf-8") as f:
        f.write('{"about": ' + json.dumps(doc["about"]) + ',\n "cases": [\n')
        f.write(",\n".join("  " + json.dumps(c) for c in CASES))
        f.write("\n ]}\n")
    print(f"{len(CASES)} cases → {os.path.relpath(OUT)}")


if __name__ == "__main__":
    main()
