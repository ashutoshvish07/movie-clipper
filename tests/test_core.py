"""Basic checks for the parts that are easy to break silently. Run:  python -m unittest discover -s tests -v"""
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class SecurityTests(unittest.TestCase):
    def test_host_guard(self):
        import secure
        for h in ("localhost:5000", "127.0.0.1:5000", "127.0.0.1", "[::1]:5000"):
            self.assertTrue(secure.host_ok(h), h)
        for h in ("evil.example.com", "evil.example.com:5000", "127.0.0.1.evil.com", ""):
            self.assertFalse(secure.host_ok(h), h)


class OcrTests(unittest.TestCase):
    def test_events(self):
        import ocr
        labels = [l for l, _ in ocr.match_events("MISSION  PASSED  respect +")]
        self.assertIn("MISSION PASSED", labels)
        self.assertEqual(ocr.match_events("just a calm menu"), [])


class MetadataTests(unittest.TestCase):
    def test_hashtags_clean(self):
        import clipper
        gi = clipper.detect_game("I Built a House in GTA 6")
        tags = clipper._clean_hashtags(["#Viral", "#GTA6", "#house", "#house", "#Trending"], gi, {}).split()
        self.assertTrue(3 <= len(tags) <= 5)
        self.assertNotIn("#viral", [t.lower() for t in tags])
        self.assertEqual(len({t.lower() for t in tags}), len(tags))

    def test_fallback_is_varied(self):
        import clipper
        ctx = {"source_title": "Escaping from 6 Star Police in GTA 6"}
        titles = {clipper._fallback_for(n, "x", 5, "", ctx)["recommended_title"] for n in range(1, 6)}
        self.assertGreaterEqual(len(titles), 4)

    def test_title_cleaning(self):
        import clipper
        gi = clipper.detect_game("GTA 6")
        t = clipper._clean_title_candidate("Wild Chase | Channel Part 4 #Shorts", gi, "")
        self.assertNotIn("Part", t)
        self.assertNotIn("|", t)

    def test_activity_adjust(self):
        import clipper
        self.assertLess(clipper._act_adjust({"act_rank": 0.1, "wps": 3.0}), -8)
        self.assertGreater(clipper._act_adjust({"act_rank": 0.9, "wps": 1.0}), 5)
        self.assertEqual(clipper._act_adjust({}), 0.0)


class QuotaDayTests(unittest.TestCase):
    def test_pacific_offsets(self):
        import youtube_pub as y
        self.assertEqual(y._pt_shift(datetime(2026, 11, 28, 12, tzinfo=timezone.utc)).total_seconds(), -8 * 3600)
        self.assertEqual(y._pt_shift(datetime(2026, 7, 4, 12, tzinfo=timezone.utc)).total_seconds(), -7 * 3600)

    def test_pt_day_boundary(self):
        import youtube_pub as y
        # 2026-11-29 07:59 UTC is still 28 Nov in Pacific time; 08:01 UTC is 29 Nov
        a = datetime(2026, 11, 29, 7, 59, tzinfo=timezone.utc).timestamp()
        b = datetime(2026, 11, 29, 8, 1, tzinfo=timezone.utc).timestamp()
        self.assertEqual(y.pt_day(a).day, 28)
        self.assertEqual(y.pt_day(b).day, 29)


class AudienceTests(unittest.TestCase):
    def test_timestamps(self):
        import audience
        got = audience.parse_timestamps("lol 1:23 and also 12:05 funny", 600)
        self.assertIn(83, [int(x) for x in got])


if __name__ == "__main__":
    unittest.main()
