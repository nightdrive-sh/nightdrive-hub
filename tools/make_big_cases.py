"""Writes tests/cases/big_files.json: the shared cases of protocol.md › Big files (uploads in pieces, reads from a
byte on). A file of its own beside protocol.json, as its steps carry an upload's id from one answer to the next: a
step with "save": "upload" keeps its answer's `upload`, and "{upload}" in a later step's URL or expected JSON stands
for it. Edit this and run `python3 tools/make_big_cases.py`, then commit the JSON with it.
"""
import json
import os

from make_cases import OUT, h, step


def f(path):
    return "/v1/c/recorder/files/" + path


def start(path, body, status=200, save=True, size=None, hash_=None, **expect):
    st = step("POST", "/v1/c/recorder/uploads/" + path, None, status, request_headers={
        "Hub-Hash": h(body) if hash_ is None else hash_, "Hub-Size": str(len(body) if size is None else size)},
        **expect)
    if save:
        st["save"] = "upload"
    return st


def piece(offset, body, status=200, **expect):
    return step("PUT", "/v1/uploads/{upload}?offset=%d" % offset, body, status, **expect)


def commit(base, status=200, **expect):
    return step("POST", "/v1/uploads/{upload}/commit?base=%d" % base, None, status, **expect)


def state():
    return step("GET", "/v1/uploads/{upload}", None, 200)


WHOLE = "hello world"

SCENARIOS = [
    {"name": "Info says the Hub takes uploads, and the most a piece may be", "steps": [
        step("GET", "/v1/info", None, 200, json={"uploads": {"chunk": 8388608}}),
    ]},
    {"name": "A file in pieces, committed as a write", "steps": [
        start("a.wav", WHOLE, json={"received": 0, "size": 11, "chunk": 8388608}),
        piece(0, "hello ", json={"received": 6}),
        dict(state(), expect={"status": 200, "json": {
            "upload": "{upload}", "collection": "recorder", "path": "a.wav", "hash": h(WHOLE), "size": 11,
            "received": 6}}),
        piece(6, "world", json={"received": 11}),
        commit(0, json={"version": 1, "hash": h(WHOLE), "size": 11, "changed": True}),
        step("GET", f("a.wav"), None, 200, headers={"Hub-Version": "1", "Hub-Hash": h(WHOLE)}, body_is=WHOLE),
        step("GET", "/v1/uploads/{upload}", None, 404, json={"error": "not_found"}),
        commit(1, 404, json={"error": "not_found"}),
        step("GET", "/v1/c/recorder/changes?since=0", None, 200, json={"changes": [
            {"path": "a.wav", "version": 1, "hash": h(WHOLE), "size": 11, "deleted": False}]}),
    ]},
    {"name": "An upload that broke off is found again by its path and hash, and goes on from the bytes the Hub has",
     "steps": [
        start("a.wav", WHOLE),
        piece(0, "hello ", json={"received": 6}),
        start("a.wav", WHOLE, save=False, json={"upload": "{upload}", "received": 6}),
        piece(0, "hello ", 409, json={"error": "offset", "received": 6}),
        piece(8, "rld", 409, json={"error": "offset", "received": 6}),
        piece(6, "world!", 400, json={"error": "bad_request"}),
        piece(6, "world", json={"received": 11}),
        commit(0, json={"version": 1, "changed": True}),
    ]},
    {"name": "Another hash or another path is another upload", "steps": [
        start("a.wav", WHOLE),
        piece(0, "hello ", json={"received": 6}),
        start("a.wav", "hello there", save=False, json={"received": 0}),
        start("b.wav", WHOLE, save=False, json={"received": 0}),
        start("a.wav", WHOLE, save=False, json={"upload": "{upload}", "received": 6}),
    ]},
    {"name": "A commit on an old base answers 409 with the state in headers only; the upload stays for another base",
     "steps": [
        step("PUT", f("a.wav") + "?base=0", "the Hub's", 200, json={"version": 1}),
        start("a.wav", WHOLE),
        piece(0, WHOLE),
        commit(0, 409, headers={"Hub-Version": "1", "Hub-Hash": h("the Hub's"), "Hub-Deleted": None},
               body_is=""),
        commit(1, json={"version": 2, "hash": h(WHOLE), "changed": True}),
        step("DELETE", f("a.wav") + "?base=2", None, 200, json={"version": 3}),
        start("a.wav", "again"),
        piece(0, "again"),
        commit(2, 409, headers={"Hub-Version": "3", "Hub-Deleted": "1"}, body_is=""),
        commit(3, json={"version": 4, "changed": True}),
    ]},
    {"name": "Content the Hub already holds starts complete (a renamed recording) and isn't sent again", "steps": [
        step("PUT", f("Untitled.wav") + "?base=0", WHOLE, 200, json={"version": 1}),
        start("Interview.wav", WHOLE, json={"received": 11, "size": 11}),
        commit(0, json={"version": 2, "hash": h(WHOLE), "size": 11, "changed": True}),
        step("DELETE", f("Untitled.wav") + "?base=1", None, 200, json={"version": 3}),
        step("GET", f("Interview.wav"), None, 200, body_is=WHOLE),
    ]},
    {"name": "The same content as the live file is no change, whatever the base", "steps": [
        step("PUT", f("a.wav") + "?base=0", WHOLE, 200, json={"version": 1}),
        start("a.wav", WHOLE, json={"received": 11}),
        commit(7, json={"version": 1, "changed": False}),
        step("GET", "/v1/uploads/{upload}", None, 404),
    ]},
    {"name": "A commit before all is received is refused and the upload stays; bytes of another hash drop it",
     "steps": [
        start("a.wav", WHOLE),
        piece(0, "hello "),
        commit(0, 400, json={"error": "bad_request"}),
        dict(state(), expect={"status": 200, "json": {"received": 6}}),
        start("b.wav", "abc"),
        piece(0, "xyz", json={"received": 3}),
        commit(0, 400, json={"error": "bad_request"}),
        step("GET", "/v1/uploads/{upload}", None, 404, json={"error": "not_found"}),
        step("GET", f("b.wav"), None, 404),
    ]},
    {"name": "Starts and pieces that are refused", "steps": [
        start("a.wav", WHOLE, 400, save=False, hash_="not a hash", json={"error": "bad_request"}),
        step("POST", "/v1/c/recorder/uploads/a.wav", None, 400, json={"error": "bad_request"},
             request_headers={"Hub-Hash": h(WHOLE)}),
        start("a.wav", WHOLE, 400, save=False, size=-1, json={"error": "bad_request"}),
        start(".hidden.wav", WHOLE, 400, save=False, json={"error": "bad_name"}),
        step("PUT", "/v1/uploads/0123456789abcdef0123456789abcdef?offset=0", "x", 404, json={"error": "not_found"}),
        step("POST", "/v1/uploads/nothing/commit?base=0", None, 404, json={"error": "not_found"}),
        start("a.wav", WHOLE),
        step("PUT", "/v1/uploads/{upload}", "hello", 400, json={"error": "bad_request"}),
        step("DELETE", "/v1/uploads/{upload}", None, 405, json={"error": "method"}),
        step("GET", "/v1/c/recorder/uploads/a.wav", None, 405, json={"error": "method"}),
    ]},
    {"name": "A read from a byte on: 206 with the rest and the whole file's version and hash; 416 past the end",
     "steps": [
        step("PUT", f("a.wav") + "?base=0", "0123456789", 200, json={"version": 1}),
        step("GET", f("a.wav"), None, 206, request_headers={"Range": "bytes=4-"}, body_is="456789",
             headers={"Content-Range": "bytes 4-9/10", "Hub-Version": "1", "Hub-Hash": h("0123456789")}),
        step("GET", f("a.wav"), None, 206, request_headers={"Range": "bytes=9-"}, body_is="9",
             headers={"Content-Range": "bytes 9-9/10"}),
        step("GET", f("a.wav"), None, 206, request_headers={"Range": "bytes=0-"}, body_is="0123456789",
             headers={"Content-Range": "bytes 0-9/10"}),
        step("GET", f("a.wav"), None, 416, request_headers={"Range": "bytes=10-"}, json={"error": "range"},
             headers={"Content-Range": "bytes */10", "Hub-Version": "1"}),
        step("GET", f("a.wav"), None, 200, body_is="0123456789", headers={"Content-Range": None}),
        step("DELETE", f("a.wav") + "?base=1", None, 200),
        step("GET", f("a.wav"), None, 410, request_headers={"Range": "bytes=4-"},
             headers={"Hub-Deleted": "1"}, body_is=""),
        step("GET", f("none.wav"), None, 404, request_headers={"Range": "bytes=4-"}),
    ]},
]


def main():
    about = ("Each scenario runs against a new, empty Hub; docs/protocol.md › Big files explains the rules. "
             "expect.json is a subset to match; a header that is null must be absent. A step with \"save\": "
             "\"upload\" keeps the answer's upload id, and \"{upload}\" in a later step's url or expected json "
             "stands for it.")
    lines = ['{"about": %s,' % json.dumps(about), ' "scenarios": [']
    for i, sc in enumerate(SCENARIOS):
        lines.append('  {"name": %s, "steps": [' % json.dumps(sc["name"], ensure_ascii=False))
        lines.append(",\n".join("   " + json.dumps(st, ensure_ascii=False) for st in sc["steps"]))
        lines.append("  ]}" + ("," if i < len(SCENARIOS) - 1 else ""))
    lines.append("]}")
    with open(os.path.join(OUT, "big_files.json"), "w") as out:
        out.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
