"""Writes tests/cases/*.json, the protocol's shared examples (docs/protocol.md).

The cases are data, not code, so the Swift client can run the same ones; this script only spares typing hashes and
long names by hand. Edit it and run `python3 tools/make_cases.py`, then commit the JSON with it.
"""
import hashlib
import json
import os

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests", "cases")


def h(text):
    return hashlib.sha256(text.encode()).hexdigest()


def put(path, base, body, status=200, **expect):
    return step("PUT", "%s?base=%d" % (f(path), base), body, status, **expect)


def get(path, status=200, **expect):
    return step("GET", f(path), None, status, **expect)


def delete(path, base, status=200, **expect):
    return step("DELETE", "%s?base=%d" % (f(path), base), None, status, **expect)


def step(method, url, body, status, json=None, headers=None, body_is=None, request_headers=None):
    req = {"method": method, "url": url}
    if body is not None:
        req["body"] = body
    if request_headers:
        req["headers"] = request_headers
    exp = {"status": status}
    if json is not None:
        exp["json"] = json
    if headers is not None:
        exp["headers"] = headers
    if body_is is not None:
        exp["body"] = body_is
    return {"request": req, "expect": exp}


def f(path):
    return "/v1/c/tasks/files/" + path


def state(version, body):
    """The headers and body of a file's state (a read, or a 409)."""
    return {"headers": {"Hub-Version": str(version), "Hub-Hash": h(body), "Hub-Deleted": None}, "body_is": body}


def tomb(version):
    return {"headers": {"Hub-Version": str(version), "Hub-Deleted": "1"}, "body_is": ""}


SCENARIOS = [
    {"name": "Write, read and update with the right base", "steps": [
        put("a.ics", 0, "one", json={"version": 1, "hash": h("one"), "size": 3, "changed": True}),
        get("a.ics", **state(1, "one")),
        put("a.ics", 1, "two", json={"version": 2, "changed": True}),
        get("a.ics", **state(2, "two")),
    ]},
    {"name": "Two clients write the same file from the same base: the second gets 409 and the first's content",
     "steps": [
        put("a.ics", 0, "base"),
        put("a.ics", 1, "from laptop", json={"version": 2, "changed": True}),
        put("a.ics", 1, "from phone", 409, **state(2, "from laptop")),
        put("a.ics", 2, "merged", json={"version": 3, "changed": True}),
    ]},
    {"name": "The same content again is no change, whatever the base", "steps": [
        put("a.ics", 0, "one"),
        put("a.ics", 0, "one", json={"version": 1, "changed": False}),
        put("a.ics", 7, "one", json={"version": 1, "changed": False}),
    ]},
    {"name": "A deletion leaves a tombstone and never wins over an edit it hadn't seen", "steps": [
        put("a.ics", 0, "one"),
        put("a.ics", 1, "edited"),
        delete("a.ics", 1, 409, **state(2, "edited")),
        delete("a.ics", 2, json={"version": 3, "changed": True}),
        delete("a.ics", 2, json={"version": 3, "changed": False}),
        get("a.ics", 410, **tomb(3)),
        step("GET", "/v1/c/tasks/changes?since=0", None, 200, json={"changes": [
            {"path": "a.ics", "version": 3, "hash": None, "size": 0, "deleted": True}], "cursor": 3, "more": False}),
        put("a.ics", 0, "new", 409, **tomb(3)),
        put("a.ics", 3, "back", json={"version": 4, "changed": True}),
    ]},
    {"name": "Files that don't exist", "steps": [
        get("none.ics", 404, json={"error": "not_found"}),
        delete("none.ics", 0, 404, json={"error": "not_found"}),
        put("none.ics", 5, "x", 409, headers={"Hub-Version": "0", "Hub-Deleted": None}, body_is=""),
    ]},
    {"name": "Changes, oldest first, in pages", "steps": [
        put("a.ics", 0, "a"), put("b.ics", 0, "b"), put("c.ics", 0, "c"), put("a.ics", 1, "a2"),
        step("GET", "/v1/c/tasks/changes?since=0&limit=2", None, 200, json={"changes": [
            {"path": "b.ics", "version": 2, "hash": h("b"), "size": 1, "deleted": False},
            {"path": "c.ics", "version": 3, "hash": h("c"), "size": 1, "deleted": False}],
            "cursor": 3, "more": True}),
        step("GET", "/v1/c/tasks/changes?since=3&limit=2", None, 200, json={"changes": [
            {"path": "a.ics", "version": 4, "hash": h("a2"), "size": 2, "deleted": False}],
            "cursor": 4, "more": False}),
        step("GET", "/v1/c/tasks/changes?since=4", None, 200, json={"changes": [], "cursor": 4, "more": False}),
        step("GET", "/v1/c/notes/changes?since=0", None, 200, json={"changes": [], "cursor": 0, "more": False}),
    ]},
    {"name": "A waiting changes request answers at once when there are changes, and empty after its wait", "steps": [
        put("a.ics", 0, "a"),
        step("GET", "/v1/c/tasks/changes?since=0&wait=30", None, 200, json={"changes": [
            {"path": "a.ics", "version": 1, "hash": h("a"), "size": 1, "deleted": False}],
            "cursor": 1, "more": False}),
        step("GET", "/v1/c/tasks/changes?since=1&wait=1", None, 200, json={"changes": [], "cursor": 1,
                                                                          "more": False}),
        step("GET", "/v1/c/tasks/changes?since=1&wait=0", None, 200, json={"changes": [], "cursor": 1}),
        step("GET", "/v1/c/tasks/changes?since=1&wait=56", None, 400, json={"error": "bad_request"}),
        step("GET", "/v1/c/tasks/changes?since=1&wait=x", None, 400, json={"error": "bad_request"}),
    ]},
    {"name": "A path can't be a file and a folder at once", "steps": [
        put("list/x.ics", 0, "x"),
        put("list", 0, "file", 400, json={"error": "path_clash"}),
        put("list/x.ics/y", 0, "y", 400, json={"error": "path_clash"}),
        delete("list/x.ics", 1),
        put("list", 0, "file now", json={"changed": True}),
    ]},
    {"name": "Names in URLs", "steps": [
        put("My%20list/Caf%C3%A9.md", 0, "nfc", json={"version": 1}),
        get("My%20list/Caf%C3%A9.md", **state(1, "nfc")),
        put("Cafe%CC%81.md", 0, "nfd", 400, json={"error": "bad_name"}),
        put("%2E%2E/escape", 0, "x", 400, json={"error": "bad_name"}),
        put(".hidden", 0, "x", 400, json={"error": "bad_name"}),
        put("a%5Cb", 0, "x", 400, json={"error": "bad_name"}),
        step("PUT", "/v1/c/Tasks/files/a.ics?base=0", "x", 400, json={"error": "bad_name"}),
    ]},
    {"name": "Requests that are refused", "steps": [
        step("PUT", f("a.ics"), "no base", 400, json={"error": "bad_request"}),
        step("PUT", f("a.ics") + "?base=x", "x", 400, json={"error": "bad_request"}),
        step("PUT", f("a.ics") + "?base=0", "body", 400, json={"error": "bad_request"},
             request_headers={"Hub-Hash": h("something else")}),
        step("PUT", f("a.ics") + "?base=0", "body", 200, json={"version": 1},
             request_headers={"Hub-Hash": h("body")}),
        step("PUT", "/v1/info", "x", 405, json={"error": "method"}),
        step("POST", f("a.ics") + "?base=1", "x", 405, json={"error": "method"}),
        get("a.ics", 200, body_is="body"),
        step("GET", "/v1/nothing", None, 404, json={"error": "not_found"}),
    ]},
    {"name": "Info and collections", "steps": [
        step("GET", "/v1/info", None, 200, json={"name": "Nightdrive Hub", "protocol": 1}),
        step("GET", "/v1/collections", None, 200, json={"collections": []}),
        put("a.ics", 0, "a"), put("b.ics", 0, "b"), delete("b.ics", 2),
        step("GET", "/v1/collections", None, 200, json={"collections": [{"name": "tasks", "version": 3, "files": 1}]}),
    ]},
]

NAMES = {
    "collections": {
        "valid": ["tasks", "notes", "inbox-2", "0", "a" * 32],
        "invalid": ["", "Tasks", "-tasks", "a" * 33, "my_notes", "a.b", "hub.db", ".tmp", "ä"],
    },
    "paths": {
        "valid": ["a.ics", "list/2f1c-77.ics", "My list/Café.md", "a b/c d/e f", "😀.md", "x" * 255,
                  "/".join(["y" * 200] * 5)],
        "invalid": ["", "/a", "a/", "a//b", ".", "..", "../a", "a/../b", ".DS_Store", "a/.git/x",
                    "Café.md", "a\\b", "a\u0001b", "a\nb", "a\u007fb", "x" * 256, "/".join(["y" * 200] * 6)],
    },
}


def main():
    # One step a line: the file stays short and a change to a step is a one-line diff
    about = ("Each scenario runs against a new, empty Hub; docs/protocol.md explains the rules. "
             "expect.json is a subset to match; a header that is null must be absent.")
    lines = ['{"about": %s,' % json.dumps(about), ' "scenarios": [']
    for i, sc in enumerate(SCENARIOS):
        lines.append('  {"name": %s, "steps": [' % json.dumps(sc["name"], ensure_ascii=False))
        steps = [json.dumps(st, ensure_ascii=False) for st in sc["steps"]]
        lines.append(",\n".join("   " + st for st in steps))
        lines.append("  ]}" + ("," if i < len(SCENARIOS) - 1 else ""))
    lines.append("]}")
    with open(os.path.join(OUT, "protocol.json"), "w") as out:
        out.write("\n".join(lines) + "\n")
    with open(os.path.join(OUT, "names.json"), "w") as out:
        json.dump(dict(about="Names the Hub takes and refuses (docs/protocol.md › Terms).", **NAMES),
                  out, indent=1, ensure_ascii=False)
        out.write("\n")


if __name__ == "__main__":
    main()
