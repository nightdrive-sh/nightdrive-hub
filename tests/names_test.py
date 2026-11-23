"""Names the Hub takes and refuses (hub/names.py), from the shared cases in tests/cases/names.json.

    python3 tests/names_test.py
"""
import unittest

from helpers import load_case
from hub import names


class NamesTest(unittest.TestCase):
    cases = load_case("names.json")

    def test_valid_collections(self):
        for name in self.cases["collections"]["valid"]:
            with self.subTest(name=name):
                self.assertEqual(names.check_collection(name), name)

    def test_invalid_collections(self):
        for name in self.cases["collections"]["invalid"]:
            with self.subTest(name=name), self.assertRaises(names.BadName):
                names.check_collection(name)

    def test_valid_paths(self):
        for path in self.cases["paths"]["valid"]:
            with self.subTest(path=path[:40]):
                self.assertEqual(names.check_path(path), path)

    def test_invalid_paths(self):
        for path in self.cases["paths"]["invalid"]:
            with self.subTest(path=repr(path[:40])), self.assertRaises(names.BadName):
                names.check_path(path)

    def test_parents(self):
        self.assertEqual(names.parents("a/b/c"), ["a", "a/b"])
        self.assertEqual(names.parents("a"), [])

    def test_history_name_fits_a_file_name(self):
        # 2-byte characters cut at a byte limit must not leave half a character
        long = "ä" * 200
        name = names.history_name(12345, "list/" + long)
        self.assertTrue(name.startswith("12345-ää"))
        self.assertLessEqual(len(name.encode()), names.MAX_SEGMENT)
        name.encode("utf-8").decode("utf-8")
        self.assertEqual(names.history_name(3, "a/b.ics"), "3-b.ics")


if __name__ == "__main__":
    unittest.main()
