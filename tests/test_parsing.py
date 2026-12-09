"""Unit tests for the Bookitit parser, session store and URL builders.

Run from the repo root with the stdlib only:
    python3 -m unittest discover -s tests -t . -v
"""

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import citas_common as cc


class TestJsonp(unittest.TestCase):
    def test_callback_unwrap(self):
        body = 'callback=jQuery21109210914096104588_1({"Slots":[],"maxDays":"2026-12-09"});'
        self.assertEqual(cc.unwrap_jsonp(body), {"Slots": [], "maxDays": "2026-12-09"})

    def test_plain_json(self):
        self.assertEqual(cc.unwrap_jsonp('{"Slots":[]}'), {"Slots": []})


class TestSlots(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(cc.find_slots({"Slots": [], "maxDays": "2026-12-09"}), [])

    def test_dict_times_with_free_filter(self):
        data = {
            "Slots": [
                {
                    "date": "2027-01-05",
                    "times": {
                        "480": {"time": "08:00", "freeSlots": 3},
                        "490": {"time": "08:10", "freeSlots": "0"},
                        "500": {"time": "08:20", "freeSlots": "False"},
                    },
                }
            ]
        }
        self.assertEqual(cc.find_slots(data), ["2027-01-05 08:00"])

    def test_list_times(self):
        data = {
            "Slots": [
                {
                    "date": "2027-02-01",
                    "times": [
                        {"time": "09:00", "freeSlots": 1},
                        {"time": "09:15", "freeSlots": 0},
                    ],
                }
            ]
        }
        self.assertEqual(cc.find_slots(data), ["2027-02-01 09:00"])

    def test_date_inherited_through_nesting(self):
        slot = {"date": "2027-03-01", "times": {"1": {"time": "10:00", "freeSlots": 2}}}
        data = {"Outer": {"Slots": [slot]}, "Meta": {"maxDays": "2027-03-01"}}
        self.assertEqual(cc.find_slots(data), ["2027-03-01 10:00"])

    def test_captured_live_shape(self):
        # exactly what the live API returned on 2026-12-09
        body = (
            "callback=jQuery21109210914096104588_1796784055188"
            '({"Slots":[],"maxDays":"2026-12-09"});'
        )
        data = cc.unwrap_jsonp(body)
        self.assertEqual(cc.find_slots(data), [])
        self.assertEqual(cc.find_max_days(data), "2026-12-09")
        self.assertTrue(cc.looks_like_schema(data))


class TestMaxDays(unittest.TestCase):
    def test_top_level(self):
        self.assertEqual(
            cc.find_max_days({"Slots": [], "maxDays": "2026-12-09"}), "2026-12-09"
        )

    def test_nested(self):
        self.assertEqual(
            cc.find_max_days({"a": [{"maxDays": "2027-01-01"}]}), "2027-01-01"
        )

    def test_missing(self):
        self.assertIsNone(cc.find_max_days({"Slots": []}))


class TestSchema(unittest.TestCase):
    def test_positive(self):
        self.assertTrue(cc.looks_like_schema({"Slots": [], "maxDays": "x"}))
        self.assertTrue(cc.looks_like_schema({"a": {"Slots": []}}))

    def test_negative(self):
        self.assertFalse(cc.looks_like_schema({"error": "bad"}))
        self.assertFalse(cc.looks_like_schema([]))
        self.assertFalse(cc.looks_like_schema("Just a moment..."))


class TestChallengeDetection(unittest.TestCase):
    def test_detect(self):
        self.assertTrue(cc.is_challenge(403, ""))
        self.assertTrue(cc.is_challenge(503, "<html>"))
        self.assertTrue(cc.is_challenge(200, "Just a moment..."))
        self.assertTrue(cc.is_challenge(200, "<html>_cf_chl_opt</html>"))
        self.assertFalse(cc.is_challenge(200, '{"Slots":[]}'))


class TestSession(unittest.TestCase):
    def test_save_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "session.json"
            cc.save_session(
                p,
                {"PHPSESSID": "abc", "cf_clearance": "xyz"},
                "Mozilla/5.0 Test",
                "camoufox",
            )
            s = cc.load_session(p)
            self.assertIsNotNone(s)
            self.assertEqual(s["cookie_header"], "PHPSESSID=abc; cf_clearance=xyz")
            self.assertEqual(s["user_agent"], "Mozilla/5.0 Test")
            self.assertEqual(s["engine"], "camoufox")
            self.assertIn("fetched_at", s)

    def test_load_rejects_incomplete(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "session.json"
            p.write_text(json.dumps({"cookies": {}}))
            self.assertIsNone(cc.load_session(p))
            self.assertIsNone(cc.load_session(Path(d) / "missing.json"))


class TestUrls(unittest.TestCase):
    def test_month_windows(self):
        windows = cc.month_windows(dt.date(2026, 12, 8), 3)
        self.assertEqual(windows[0], (dt.date(2026, 12, 8), dt.date(2026, 12, 31)))
        self.assertEqual(windows[1], (dt.date(2027, 1, 1), dt.date(2027, 1, 31)))
        self.assertEqual(windows[2], (dt.date(2027, 2, 1), dt.date(2027, 2, 28)))
        self.assertEqual(len(windows), 3)

    def test_build_url_params(self):
        url = cc.build_url(
            "bkt1165538", "bkt119284", dt.date(2027, 1, 1), dt.date(2027, 1, 31)
        )
        self.assertIn("/onlinebookings/datetime/", url)
        self.assertIn("services%5B%5D=bkt1165538", url)
        self.assertIn("agendas%5B%5D=bkt119284", url)
        self.assertIn("start=2027-01-01", url)
        self.assertIn("end=2027-01-31", url)
        self.assertIn(cc.PUBLIC_KEY, url)
        self.assertIn("callback=", url)


if __name__ == "__main__":
    unittest.main()
