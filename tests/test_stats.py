"""Tests for post-publish stats helpers."""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import config as config_mod
from src import state as state_mod
from src import stats


class StatsTest(unittest.TestCase):
    def test_extract_engagement(self):
        post = {
            "post_id": "1",
            "post_caption": "hello",
            "likes": 120,
            "comments_count": 5,
            "shares": 2,
            "insights": {"views": 900, "plays": 800},
            "random_number": 42,
        }
        eng = stats.extract_engagement(post)
        self.assertEqual(eng.get("likes"), 120)
        self.assertEqual(eng.get("comments_count"), 5)
        self.assertEqual(eng.get("shares"), 2)
        self.assertEqual(eng.get("views"), 900)
        self.assertNotIn("random_number", eng)

    def test_stats_url(self):
        self.assertEqual(
            stats.stats_url({"url": "https://www.facebook.com/reel/1"}),
            "https://www.facebook.com/reel/1")
        self.assertEqual(stats.stats_url({"id": "123"}),
                         "https://www.facebook.com/reel/123")
        self.assertIsNone(stats.stats_url({"note": "no id here"}))
        self.assertIsNone(stats.stats_url("not a dict"))

    def test_stats_url_photo(self):
        self.assertEqual(
            stats.stats_url({"id": "123456789", "media_type": "photo"}),
            "https://www.facebook.com/photo/?fbid=123456789")
        # a photo id must never be guessed as a reel URL
        self.assertNotIn("reel", stats.stats_url(
            {"id": "123456789", "media_type": "photo"}) or "")


class FakeResponse:
    def __init__(self, payload: dict):
        self._payload = json.dumps(payload).encode()

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class GraphStatsTest(unittest.TestCase):
    """Stats via the Graph API — the Windows route (no facebook-cli)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self._orig_state = state_mod.STATE
        self._orig_published = state_mod.PUBLISHED
        self._orig_stats = stats.STATS
        self._orig_base = config_mod.BASE
        state_mod.STATE = base / "state"
        state_mod.PUBLISHED = base / "state" / "published.json"
        stats.STATS = base / "state" / "stats.json"
        config_mod.BASE = base
        self._orig_env = os.environ.get("FB_PAGE_ACCESS_TOKEN_111")
        os.environ["FB_PAGE_ACCESS_TOKEN_111"] = "FAKE-PAGE-TOKEN"
        config_mod._DOTENV_LOADED = True
        self.cfg = {"destinations": [
            {"name": "NewsDz9", "page_id": "111"},
            {"name": "Oussama — profile", "kind": "profile"},
        ]}
        state_mod.save_json(state_mod.STATE / "published.json", {
            "999": {"destinations": {
                "NewsDz9": {"id": "555"},
                "Oussama — profile": {"id": "666"},
            }},
        })

    def tearDown(self):
        state_mod.STATE = self._orig_state
        state_mod.PUBLISHED = self._orig_published
        stats.STATS = self._orig_stats
        config_mod.BASE = self._orig_base
        if self._orig_env is None:
            os.environ.pop("FB_PAGE_ACCESS_TOKEN_111", None)
        else:
            os.environ["FB_PAGE_ACCESS_TOKEN_111"] = self._orig_env
        config_mod._DOTENV_LOADED = False
        self.tmp.cleanup()

    def _urlopen(self, req, timeout=None):
        url = req.full_url
        if "video_insights" in url:
            return FakeResponse({"data": [{"values": [{"value": 1234}]}]})
        if "/555?" in url:
            return FakeResponse({
                "likes": {"summary": {"total_count": 42}},
                "comments": {"summary": {"total_count": 7}},
            })
        raise AssertionError(f"unexpected Graph URL: {url}")

    def test_read_post_graph_merges_likes_comments_views(self):
        eng = stats.read_post_graph("555", "TOKEN", urlopen=self._urlopen)
        self.assertEqual(eng, {"likes": 42, "comments": 7, "views": 1234})

    def test_refresh_stats_graph_skips_profile_without_token(self):
        out = stats.refresh_stats_graph(self.cfg, urlopen=self._urlopen)
        dests = out["999"]["destinations"]
        self.assertEqual(dests["NewsDz9"]["engagement"],
                         {"likes": 42, "comments": 7, "views": 1234})
        self.assertEqual(dests["NewsDz9"]["source"], "graph")
        self.assertNotIn("Oussama — profile", dests)

    def test_graph_failure_keeps_partial_engagement(self):
        def flaky(req, timeout=None):
            if "video_insights" in req.full_url:
                raise OSError("down")
            return self._urlopen(req, timeout)

        eng = stats.read_post_graph("555", "TOKEN", urlopen=flaky)
        self.assertEqual(eng, {"likes": 42, "comments": 7})


class BestTimeTest(unittest.TestCase):
    """Best time to post from page_fans_online insights."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self._orig_best = stats.BEST_TIME
        self._orig_base = config_mod.BASE
        stats.BEST_TIME = base / "state" / "best_time.json"
        config_mod.BASE = base
        self._orig_env = os.environ.get("FB_PAGE_ACCESS_TOKEN_111")
        os.environ["FB_PAGE_ACCESS_TOKEN_111"] = "FAKE-PAGE-TOKEN"
        config_mod._DOTENV_LOADED = True
        self.cfg = {"destinations": [
            {"name": "NewsDz9", "page_id": "111"},
            {"name": "Oussama — profile", "kind": "profile"},
        ]}

    def tearDown(self):
        stats.BEST_TIME = self._orig_best
        config_mod.BASE = self._orig_base
        if self._orig_env is None:
            os.environ.pop("FB_PAGE_ACCESS_TOKEN_111", None)
        else:
            os.environ["FB_PAGE_ACCESS_TOKEN_111"] = self._orig_env
        config_mod._DOTENV_LOADED = False
        self.tmp.cleanup()

    def _urlopen(self, req, timeout=None):
        return FakeResponse({"data": [{
            "name": "page_fans_online", "period": "day",
            "values": [
                {"value": {"19": 1000, "20": 800, "3": 50},
                 "end_time": "2026-11-29T00:00:00+0000"},
                {"value": {"19": 1200, "20": 900, "3": 60},
                 "end_time": "2026-11-30T00:00:00+0000"},
            ]}]})

    def test_read_fans_online_averages_days(self):
        fans = stats.read_fans_online("111", "TOKEN",
                                      urlopen=self._urlopen)
        self.assertEqual(fans, {3: 55.0, 19: 1100.0, 20: 850.0})

    def test_best_publish_hours(self):
        self.assertEqual(
            stats.best_publish_hours({3: 55.0, 19: 1100.0, 20: 850.0}),
            [3, 19, 20])
        self.assertEqual(stats.best_publish_hours({}, top_n=3), [])

    def test_best_publish_windows(self):
        self.assertEqual(
            stats.best_publish_windows({19: 1100.0, 20: 850.0, 3: 55.0}),
            ["03:00-05:00", "19:00-21:00", "20:00-22:00"])

    def test_refresh_best_time_saves_and_skips_profile(self):
        out = stats.refresh_best_time(self.cfg, urlopen=self._urlopen)
        self.assertIn("111", out)
        self.assertEqual(out["111"]["hours"], [3, 19, 20])
        self.assertEqual(out["111"]["windows"],
                         ["03:00-05:00", "19:00-21:00", "20:00-22:00"])
        self.assertEqual(len(out), 1)  # profile skipped
        self.assertEqual(stats.load_best_time(), out)

    def test_read_failure_returns_empty(self):
        def failing(req, timeout=None):
            raise OSError("down")

        self.assertEqual(
            stats.read_fans_online("111", "TOKEN", urlopen=failing), {})


if __name__ == "__main__":
    unittest.main()
