"""The protocol's shared cases (tests/cases/protocol.json and big_files.json) against a real Hub over HTTP. The Swift client runs the
same file, so a change to the rules is a change to the cases first (tools/make_cases.py).

    python3 tests/cases_test.py
"""
import json
import unittest

import helpers


def subset(want, got, where="json"):
    """Problems where `got` doesn't hold everything `want` has (dicts by key, lists item by item)."""
    if isinstance(want, dict):
        if not isinstance(got, dict):
            return ["%s: want an object, got %r" % (where, got)]
        out = []
        for k, v in want.items():
            if k not in got:
                out.append("%s.%s: missing" % (where, k))
            else:
                out += subset(v, got[k], "%s.%s" % (where, k))
        return out
    if isinstance(want, list):
        if not isinstance(got, list) or len(want) != len(got):
            return ["%s: want %r, got %r" % (where, want, got)]
        return [p for i, (w, g) in enumerate(zip(want, got)) for p in subset(w, g, "%s[%d]" % (where, i))]
    return [] if want == got else ["%s: want %r, got %r" % (where, want, got)]


def check(expect, status, headers, body):
    problems = [] if status == expect["status"] else ["status: want %d, got %d" % (expect["status"], status)]
    for name, value in expect.get("headers", {}).items():
        got = headers.get(name)
        if got != value:
            problems.append("header %s: want %r, got %r" % (name, value, got))
    if "body" in expect and body.decode("utf-8", "replace") != expect["body"]:
        problems.append("body: want %r, got %r" % (expect["body"], body[:200]))
    if "json" in expect:
        try:
            problems += subset(expect["json"], json.loads(body))
        except ValueError:
            problems.append("body is not JSON: %r" % body[:200])
    return problems


def fill(value, saved):
    """`value` with each "{name}" a step saved replaced by its value (big_files.json: the upload's id)."""
    if isinstance(value, str):
        for k, v in saved.items():
            value = value.replace("{%s}" % k, v)
        return value
    if isinstance(value, dict):
        return {k: fill(v, saved) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, saved) for v in value]
    return value


class CasesTest(unittest.TestCase):
    def test_scenarios(self):
        self.run_file("protocol.json")

    def test_big_files(self):
        self.run_file("big_files.json")

    def run_file(self, name):
        for sc in helpers.load_case(name)["scenarios"]:
            with self.subTest(sc["name"]):
                hub = helpers.TempHub()
                saved = {}
                try:
                    for i, st in enumerate(sc["steps"]):
                        req = fill(st["request"], saved)
                        status, headers, body = hub.request(req["method"], req["url"], req.get("body"),
                                                            req.get("headers"))
                        problems = check(fill(st["expect"], saved), status, headers, body)
                        if "save" in st and status == 200:
                            saved[st["save"]] = json.loads(body)[st["save"]]
                        self.assertFalse(problems, "step %d %s %s: %s" % (i + 1, req["method"], req["url"],
                                                                           "; ".join(problems)))
                        self.assertEqual(headers.get("Hub-Server"), hub.store.server_id)
                finally:
                    hub.close()


if __name__ == "__main__":
    unittest.main()
