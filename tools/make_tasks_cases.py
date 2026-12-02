"""Writes tests/cases/tasks_merge.json: Tasks' merge of a task edited on two devices (docs/protocol.md › Apps' rules).

The Hub doesn't merge: its clients do, each in its own language (Nightdrive's plugins/tasks/lib/merge.py, the iOS
app's TaskMerge.swift), so the rule is written down here once as data and both run it. Edit the cases below and run
`python3 tools/make_tasks_cases.py`, then commit the JSON with it.

A case gives the three versions of one task file (base: what both devices last agreed on, mine: this device's,
theirs: the Hub's), `here` (this device's name, for the note) and what the merge must give:
- "expect": null: the three can't be merged (no base, not the same task): the caller keeps both;
- "expect": {"theirs": true}: the Hub's file as it is (nothing of this side's to add);
- "expect": {"fields": {NAME: value}, "lost": [...]}: the merged VTODO's own properties, unescaped (null: absent),
  and the values that lost, as {field, value, from}, in order; "contains" and "lacks" list whole lines (unfolded)
  the merged file must and mustn't have (a reminder's).
Times in a note are local: runners set the zone to UTC.
"""
import json
import os

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests", "cases", "tasks_merge.json")
EARLY, LATE = "20261123T100000Z", "20261123T110000Z"


def vtodo(*props, uid="t1", modified="20261123T100000Z", after=()):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Test//EN", "BEGIN:VTODO", "UID:" + uid,
             "DTSTAMP:20261123T090000Z"]
    if modified:
        lines.append("LAST-MODIFIED:" + modified)
    lines += list(props) + list(after) + ["END:VTODO", "END:VCALENDAR"]
    return "\r\n".join(lines) + "\r\n"


BASE_PROPS = ["SUMMARY:Buy milk", "STATUS:NEEDS-ACTION", "DUE;VALUE=DATE:20261201", "PRIORITY:5"]
BASE = vtodo(*BASE_PROPS, modified="20261123T080000Z")


def props(**change):
    """BASE's properties with some changed: SUMMARY="x" sets it, DUE=None takes it away"""
    out, seen = [], set()
    for p in BASE_PROPS:
        name = p.split(":")[0].split(";")[0]
        if name in change:
            seen.add(name)
            if change[name] is not None:
                out.append(change[name])
        else:
            out.append(p)
    return out + [v for k, v in change.items() if k not in seen and v is not None]


def case(name, mine, theirs, expect, base=BASE, here="laptop"):
    return {"name": name, "here": here, "base": base, "mine": mine, "theirs": theirs, "expect": expect}


ALARM = ["BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER:-PT15M", "END:VALARM"]
ALARM_30 = ["BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER:-PT30M", "END:VALARM"]

CASES = [
    case("Different fields on each side: both kept, nothing in the note",
         vtodo(*props(SUMMARY="SUMMARY:Buy oat milk"), modified=EARLY),
         vtodo(*props(DUE="DUE;VALUE=DATE:20261205", PRIORITY="PRIORITY:1"), modified=LATE),
         {"fields": {"SUMMARY": "Buy oat milk", "DUE": "20261205", "PRIORITY": "1", "DESCRIPTION": None},
          "lost": []}),
    case("The same field on both sides: this side newer, the Hub's value goes in the note",
         vtodo(*props(SUMMARY="SUMMARY:Buy milk today"), modified=LATE),
         vtodo(*props(SUMMARY="SUMMARY:Buy milk and bread"), modified=EARLY),
         {"fields": {"SUMMARY": "Buy milk today",
                     "DESCRIPTION": "Edited on two computers. Not kept from the older edit (another computer, "
                                    "2026-11-23 10:00):\nTitle: Buy milk and bread"},
          "lost": [{"field": "Title", "value": "Buy milk and bread", "from": "another computer"}]}),
    case("The same field on both sides: the Hub's newer, this side's value goes in the note under its name",
         vtodo(*props(SUMMARY="SUMMARY:Buy milk today"), modified=EARLY),
         vtodo(*props(SUMMARY="SUMMARY:Buy milk and bread"), modified=LATE),
         {"fields": {"SUMMARY": "Buy milk and bread",
                     "DESCRIPTION": "Edited on two computers. Not kept from the older edit (iPhone, "
                                    "2026-11-23 10:00):\nTitle: Buy milk today"},
          "lost": [{"field": "Title", "value": "Buy milk today", "from": "iPhone"}]}, here="iPhone"),
    case("A tie: the Hub's side wins (it was there first)",
         vtodo(*props(PRIORITY="PRIORITY:1"), modified=EARLY),
         vtodo(*props(PRIORITY="PRIORITY:9"), modified=EARLY),
         {"fields": {"PRIORITY": "9",
                     "DESCRIPTION": "Edited on two computers. Not kept from the older edit (laptop, "
                                    "2026-11-23 10:00):\nPriority: 1"},
          "lost": [{"field": "Priority", "value": "1", "from": "laptop"}]}),
    case("No LAST-MODIFIED on this side: the Hub's wins, dated by DTSTAMP",
         vtodo(*props(SUMMARY="SUMMARY:Mine"), modified=None),
         vtodo(*props(SUMMARY="SUMMARY:Theirs"), modified=EARLY),
         {"fields": {"SUMMARY": "Theirs",
                     "DESCRIPTION": "Edited on two computers. Not kept from the older edit (laptop, "
                                    "2026-11-23 09:00):\nTitle: Mine"},
          "lost": [{"field": "Title", "value": "Mine", "from": "laptop"}]}),
    case("A due taken away here and moved there: the edit stays",
         vtodo(*props(DUE=None), modified=LATE),
         vtodo(*props(DUE="DUE;VALUE=DATE:20261210"), modified=EARLY),
         {"fields": {"DUE": "20261210", "DESCRIPTION": None}, "lost": []}),
    case("A due moved here and taken away there: the edit stays",
         vtodo(*props(DUE="DUE:20261203T140000"), modified=EARLY),
         vtodo(*props(DUE=None), modified=LATE),
         {"fields": {"DUE": "20261203T140000", "DESCRIPTION": None}, "lost": []}),
    case("Done here, retitled there: done is STATUS, COMPLETED and PERCENT-COMPLETE together, and both stay",
         vtodo(*props(STATUS="STATUS:COMPLETED", COMPLETED="COMPLETED:20261123T103000Z",
                      PCT="PERCENT-COMPLETE:100"), modified=LATE),
         vtodo(*props(SUMMARY="SUMMARY:Buy milk (2 l)"), modified=EARLY),
         {"fields": {"SUMMARY": "Buy milk (2 l)", "STATUS": "COMPLETED", "COMPLETED": "20261123T103000Z",
                     "PERCENT-COMPLETE": "100"}, "lost": []}),
    case("Done on both sides at different times: the newer completion whole, the older in the note",
         vtodo(*props(STATUS="STATUS:COMPLETED", COMPLETED="COMPLETED:20261123T103000Z"), modified=LATE),
         vtodo(*props(STATUS="STATUS:COMPLETED", COMPLETED="COMPLETED:20261123T095000Z"), modified=EARLY),
         {"fields": {"STATUS": "COMPLETED", "COMPLETED": "20261123T103000Z",
                     "DESCRIPTION": "Edited on two computers. Not kept from the older edit (another computer, "
                                    "2026-11-23 10:00):\nDone: yes"},
          "lost": [{"field": "Done", "value": "yes", "from": "another computer"}]}),
    case("Nothing changed here: the Hub's file as it is",
         BASE,
         vtodo(*props(SUMMARY="SUMMARY:Buy milk, eggs"), modified=LATE),
         {"theirs": True}),
    case("The same change on both sides: no conflict",
         vtodo(*props(SUMMARY="SUMMARY:Same"), modified=EARLY),
         vtodo(*props(SUMMARY="SUMMARY:Same"), modified=LATE),
         {"theirs": True}),
    case("Notes edited on both sides: the newer's notes, then the older's in the note's own lines",
         vtodo(*props(DESCRIPTION="DESCRIPTION:Two litres\\, lactose free"), modified=EARLY),
         vtodo(*props(DESCRIPTION="DESCRIPTION:From the corner shop\\nnot the big one"), modified=LATE),
         {"fields": {"DESCRIPTION": "From the corner shop\nnot the big one\n\nEdited on two computers. Not kept "
                                    "from the older edit (laptop, 2026-11-23 10:00):\nNotes: Two litres, lactose free"},
          "lost": [{"field": "Notes", "value": "Two litres, lactose free", "from": "laptop"}]}),
    case("Moved in the list on both sides: the newer place, without a line in the notes",
         vtodo(*props(ORDER="X-APPLE-SORT-ORDER:1024"), modified=LATE),
         vtodo(*props(ORDER="X-APPLE-SORT-ORDER:4096"), modified=EARLY),
         {"fields": {"X-APPLE-SORT-ORDER": "1024", "DESCRIPTION": None}, "lost": []}),
    case("Numbered on two computers at once: the Hub's number stays, whichever is newer, quietly",
         vtodo(*props(NUMBER="X-NIGHTDRIVE-NUMBER:4210"), modified=LATE),
         vtodo(*props(NUMBER="X-NIGHTDRIVE-NUMBER:4209"), modified=EARLY),
         {"fields": {"X-NIGHTDRIVE-NUMBER": "4209", "DESCRIPTION": None}, "lost": []}),
    case("Numbered there, retitled here: the number and the title both stay",
         vtodo(*props(SUMMARY="SUMMARY:Buy milk now"), modified=LATE),
         vtodo(*props(NUMBER="X-NIGHTDRIVE-NUMBER:4209"), modified=EARLY),
         {"fields": {"X-NIGHTDRIVE-NUMBER": "4209", "SUMMARY": "Buy milk now"}, "lost": []}),
    case("Fields the app doesn't know are carried: added here, the Hub's edit beside them",
         vtodo(*props(SESSION="X-NIGHTDRIVE-SESSION:5f0c", PARENT="RELATED-TO;RELTYPE=PARENT:p1"), modified=EARLY),
         vtodo(*props(SUMMARY="SUMMARY:Buy milk!"), modified=LATE),
         {"fields": {"X-NIGHTDRIVE-SESSION": "5f0c", "RELATED-TO": "p1", "SUMMARY": "Buy milk!"}, "lost": []}),
    case("A type set here, another category there: CATEGORIES is one field, the newer's",
         vtodo(*props(CATEGORIES="CATEGORIES:bug"), modified=LATE),
         vtodo(*props(CATEGORIES="CATEGORIES:Home"), modified=EARLY),
         {"fields": {"CATEGORIES": "bug",
                     "DESCRIPTION": "Edited on two computers. Not kept from the older edit (another computer, "
                                    "2026-11-23 10:00):\nTags: Home"},
          "lost": [{"field": "Tags", "value": "Home", "from": "another computer"}]}),
    case("A reminder changed here, the title there: the reminder is a field of its own",
         vtodo(*props(), modified=LATE, after=ALARM_30),
         vtodo(*props(SUMMARY="SUMMARY:Milk"), modified=EARLY, after=ALARM),
         {"fields": {"SUMMARY": "Milk", "DESCRIPTION": None}, "lost": [],
          "contains": ["TRIGGER:-PT30M"], "lacks": ["TRIGGER:-PT15M"]},
         base=vtodo(*BASE_PROPS, modified="20261123T080000Z", after=ALARM)),
    case("A title with a comma, a semicolon and a line break on the losing side: in the note as written",
         vtodo(*props(SUMMARY="SUMMARY:Milk\\, bread\\; eggs\\nand jam"), modified=EARLY),
         vtodo(*props(SUMMARY="SUMMARY:Groceries"), modified=LATE),
         {"fields": {"SUMMARY": "Groceries",
                     "DESCRIPTION": "Edited on two computers. Not kept from the older edit (laptop, "
                                    "2026-11-23 10:00):\nTitle: Milk, bread; eggs\nand jam"},
          "lost": [{"field": "Title", "value": "Milk, bread; eggs\nand jam", "from": "laptop"}]}),
    case("A due with a time in another zone on the losing side: in the note as local time",
         vtodo(*props(DUE="DUE;TZID=Europe/Helsinki:20261204T090000"), modified=EARLY),
         vtodo(*props(DUE="DUE;VALUE=DATE:20261206"), modified=LATE),
         {"fields": {"DUE": "20261206",
                     "DESCRIPTION": "Edited on two computers. Not kept from the older edit (laptop, "
                                    "2026-11-23 10:00):\nDue: 2026-12-04T07:00"},
          "lost": [{"field": "Due", "value": "2026-12-04T07:00", "from": "laptop"}]}),
    case("A long title, folded at 75 octets in the file, merged as one value",
         vtodo("SUMMARY:A very long title that goes on and on past the seventy-five octets a\r\n  line may hold",
               *BASE_PROPS[1:], modified=LATE),
         vtodo(*props(PRIORITY="PRIORITY:1"), modified=EARLY),
         {"fields": {"SUMMARY": "A very long title that goes on and on past the seventy-five octets a line may "
                                "hold", "PRIORITY": "1"}, "lost": []}),
    case("No agreed version (a first sync, a new Hub): can't be merged, both are kept",
         vtodo(*props(SUMMARY="SUMMARY:A"), modified=LATE),
         vtodo(*props(SUMMARY="SUMMARY:B"), modified=EARLY),
         None, base=None),
    case("Not the same task (another UID): can't be merged",
         vtodo(*props(SUMMARY="SUMMARY:A"), uid="t2", modified=LATE),
         vtodo(*props(SUMMARY="SUMMARY:B"), modified=EARLY),
         None),
    case("Not a task at all: can't be merged",
         "not a calendar\r\n",
         vtodo(*props(SUMMARY="SUMMARY:B"), modified=EARLY),
         None),
]


def main():
    about = ("Tasks' merge of a task edited on two devices (docs/protocol.md › Apps' rules; tools/make_tasks_cases.py "
             "explains the form). Run with the local zone set to UTC.")
    lines = ['{"about": %s,' % json.dumps(about), ' "cases": [']
    lines.append(",\n".join("  " + json.dumps(c, ensure_ascii=False) for c in CASES))
    lines.append("]}")
    with open(OUT, "w") as out:
        out.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
