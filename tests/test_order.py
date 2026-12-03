"""Saved tab order: placement rules, the order file, and the terminal picker's move command."""
import json
import unittest
from unittest import mock
from fixtures import load_app


def S(sid, cwd="/w/x", running=False):
    return {"id": sid, "cwd": cwd, "running": running, "title": sid, "mtime": 0}


class OrderTests(unittest.TestCase):
    def setUp(self):
        self.app = load_app()

    def ids(self, sessions):
        return [s["id"] for s in sessions]

    def test_no_saved_order_keeps_newest_first(self):
        sessions = [S("a"), S("b"), S("c")]
        self.assertEqual(self.ids(self.app.in_saved_order(sessions)), ["a", "b", "c"])

    def test_placed_first_new_after_their_folder_rest_by_recency(self):
        saved = [("p2", "/w/two"), ("p1", "/w/one"), ("old", "/w/two")]
        sessions = [S("new1", "/w/one"), S("loose"), S("p1", "/w/one"), S("new2", "/w/two"),
                    S("p2", "/w/two"), S("loose2")]
        got = self.ids(self.app.in_saved_order(sessions, saved))
        # new2's folder last appears at "old" (index 2), new1's at p1 (index 1).
        self.assertEqual(got, ["p2", "p1", "new1", "new2", "loose", "loose2"])

    def test_save_load_round_trip_merges_older_entries(self):
        self.app.save_order([S("a", "/1"), S("b", "/2"), S("c", "/3")])
        self.app.save_order([S("c", "/3"), S("a", "/1")])
        self.assertEqual(self.app.load_order(), [("c", "/3"), ("a", "/1"), ("b", "/2")])
        self.assertFalse(self.app.ORDER_FILE.with_name("order.json.tmp").exists())

    def test_save_caps_entries(self):
        with mock.patch.object(self.app, "ORDER_LIMIT", 2):
            self.app.save_order([S("a"), S("b"), S("c")])
        self.assertEqual([i for i, _ in self.app.load_order()], ["a", "b"])

    def test_unreadable_or_odd_file_means_no_order(self):
        self.app.ORDER_FILE.parent.mkdir(parents=True, exist_ok=True)
        for text in ["not json", "[]", '{"order": 3}', '{"order": [1, {"id": 2, "cwd": "x"}]}']:
            self.app.ORDER_FILE.write_text(text, encoding="utf-8")
            self.assertEqual(self.app.load_order(), [], text)
        self.app.ORDER_FILE.write_text(json.dumps({"order": [{"id": "a", "cwd": "/1"}, {"id": 5}]}),
                                       encoding="utf-8")
        self.assertEqual(self.app.load_order(), [("a", "/1")])

    def test_move(self):
        lst = ["a", "b", "c", "d"]
        self.assertTrue(self.app.move(lst, 4, 1))
        self.assertEqual(lst, ["d", "a", "b", "c"])
        self.assertFalse(self.app.move(lst, 0, 1))
        self.assertFalse(self.app.move(lst, 2, 5))

    def picked(self, answers, sessions, selected):
        with mock.patch("builtins.input", side_effect=answers), \
                mock.patch.object(self.app, "print", create=True):
            return self.app.pick(sessions, selected)

    def test_pick_move_reorders_opens_in_list_order_and_saves(self):
        sessions = [S("a"), S("b"), S("c", running=True)]
        chosen = self.picked(["m 2 1", "m3,1", ""], sessions, {"a", "b"})
        self.assertEqual(self.ids(sessions), ["c", "b", "a"])
        self.assertEqual(self.ids(chosen), ["b", "a"])
        self.assertEqual([i for i, _ in self.app.load_order()], ["c", "b", "a"])

    def test_pick_without_move_saves_nothing(self):
        chosen = self.picked(["2", ""], [S("a"), S("b")], {"a"})
        self.assertEqual(self.ids(chosen), ["a", "b"])
        self.assertFalse(self.app.ORDER_FILE.exists())

    def test_pick_bad_move_is_ignored(self):
        sessions = [S("a"), S("b")]
        self.picked(["m 9 1", "q"], sessions, set())
        self.assertEqual(self.ids(sessions), ["a", "b"])


if __name__ == "__main__":
    unittest.main()
