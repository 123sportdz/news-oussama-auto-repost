"""Safety round: health, originality, rate limits, approval, backup."""
from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from src import backup as backup_mod
from src import discover as discover_mod
from src import safety


def fake_urlopen(payload):
    def _open(req, timeout=10):
        return io.BytesIO(json.dumps(payload).encode())
    return _open


CFG = {
    "settings": {"publish": {"mode": "auto", "approval_required": False},
                 "safety": {"expiry_warn_days": 14,
                            "originality_mode": "warn",
                            "originality_min_score": 50,
                            "duplicate_distance": 24,
                            "rate_limits": {"max_per_hour": 2,
                                            "max_per_day": 10,
                                            "min_interval_minutes": 20}},
                 "tiktok_transform": {"enabled": True}},
    "sources": [{"url": "https://facebook.com/src", "enabled": True}],
    "destinations": [
        {"name": "NewsDz9", "page_id": "111", "enabled": True},
        {"name": "TikTok", "kind": "tiktok", "username": "aljazaer7",
         "enabled": True},
    ],
}


class HealthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        for attr, name in (("HEALTH", "health.json"),
                           ("APPROVALS", "approvals.json"),
                           ("ORIGINALITY", "originality.json")):
            patcher = mock.patch.object(safety, attr, base / name)
            patcher.start()
            self.addCleanup(patcher.stop)
        auth = mock.patch.object(discover_mod, "AUTH_FILE",
                                 base / "fb-auth.json")
        auth.start()
        self.addCleanup(auth.stop)

    def run_with_env(self, env_values, payload):
        with mock.patch.object(safety, "env",
                               lambda k, d="": env_values.get(k, d)), \
                mock.patch("src.publisher.env",
                           lambda k, d="": env_values.get(k, d)):
            return safety.run_health(
                CFG, urlopen=fake_urlopen(payload), now=1_000_000)

    def test_valid_token_with_expiring_data_access_warns(self):
        soon = 1_000_000 + 5 * 86400
        items = self.run_with_env(
            {"FB_PAGE_ACCESS_TOKEN_111": "tok", "TIKTOK_ACCESS_TOKEN": "t"},
            {"data": {"is_valid": True, "type": "PAGE",
                      "scopes": ["pages_manage_posts"],
                      "expires_at": 0,
                      "data_access_expires_at": soon}})
        by_name = {i["name"]: i for i in items}
        self.assertEqual(by_name["توكن فيسبوك — NewsDz9"]["status"], "ok")
        self.assertEqual(
            by_name["انتهاء الوصول للبيانات — NewsDz9"]["status"], "warn")
        self.assertEqual(by_name["توكن تيك توك — TikTok"]["status"], "ok")
        # token values never appear in the report
        self.assertNotIn("tok", safety.format_health(items).replace(
            "توكن", ""))

    def test_enabled_destination_without_token_is_error(self):
        items = self.run_with_env({}, {"data": {}})
        errors = [i for i in items if i["status"] == "error"]
        self.assertTrue(any("NewsDz9" in i["name"] for i in errors))
        self.assertTrue(any("تيك توك" in i["name"] for i in errors))

    def test_invalid_token_is_error(self):
        items = self.run_with_env(
            {"FB_PAGE_ACCESS_TOKEN_111": "tok"},
            {"data": {"is_valid": False}})
        self.assertTrue(any(i["status"] == "error"
                            and "NewsDz9" in i["name"] for i in items))

    def test_health_notify_once_per_change(self):
        payload = {"data": {"is_valid": False}}
        with mock.patch.object(
                safety, "env",
                lambda k, d="": {"FB_PAGE_ACCESS_TOKEN_111": "x"}.get(k, d)), \
                mock.patch("src.publisher.env",
                           lambda k, d="": {"FB_PAGE_ACCESS_TOKEN_111": "x"}.get(k, d)), \
                mock.patch("src.notify.notify") as notify:
            safety.health_and_save(CFG, urlopen=fake_urlopen(payload),
                                   notify_on_issue=True)
            safety.health_and_save(CFG, urlopen=fake_urlopen(payload),
                                   notify_on_issue=True)
        self.assertEqual(notify.call_count, 1)


class OriginalityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(
            safety, "ORIGINALITY", Path(self.tmp.name) / "originality.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def record(self, pid="1"):
        return {"post_id": pid, "caption": "عنوان",
                "watermarked": "/tmp/clip-watermarked.mp4"}

    def test_duplicate_phash_drops_score(self):
        safety.register_published_phash("old", "0123456789abcdef", "NewsDz9")
        report = safety.check_originality(
            CFG, self.record(), {"name": "NewsDz9", "kind": "page"},
            phash="0123456789abcdef",
            probe={"duration": 30, "width": 720, "has_audio": True})
        self.assertEqual(report["duplicate_of"], "old")
        self.assertLessEqual(report["score"], 40)

    def test_clean_clip_scores_high(self):
        report = safety.check_originality(
            CFG, self.record(), {"name": "NewsDz9", "kind": "page"},
            phash="0123456789abcdef",
            probe={"duration": 30, "width": 720, "has_audio": True})
        self.assertEqual(report["score"], 100)
        self.assertEqual(report["issues"], [])

    def test_tiktok_transform_disabled_deducts(self):
        cfg = json.loads(json.dumps(CFG))
        cfg["settings"]["tiktok_transform"]["enabled"] = False
        report = safety.check_originality(
            cfg, self.record(), {"name": "TikTok", "kind": "tiktok"},
            phash="0123456789abcdef",
            probe={"duration": 30, "width": 720, "has_audio": True})
        self.assertEqual(report["score"], 75)

    def test_block_mode_only_when_configured(self):
        report = {"score": 30, "duplicate_of": "old", "issues": []}
        self.assertFalse(safety.originality_blocks(CFG, report))
        cfg = json.loads(json.dumps(CFG))
        cfg["settings"]["safety"]["originality_mode"] = "block"
        self.assertTrue(safety.originality_blocks(cfg, report))

    def test_hash_distance(self):
        self.assertEqual(safety.hash_distance("ff", "ff"), 0)
        self.assertEqual(safety.hash_distance("ff", "00"), 8)
        self.assertIsNone(safety.hash_distance("", "ff"))


class RateLimitTest(unittest.TestCase):
    def published(self, times):
        return {str(i): {"destinations": {"NewsDz9": {
            "published_at": t}}} for i, t in enumerate(times)}

    def test_min_interval_defers(self):
        now = 1_000_000
        reason = safety.check_rate_limit(
            CFG, {"name": "NewsDz9"},
            published=self.published([now - 300]), now=now)
        self.assertIn("فاصل النشر", reason)

    def test_hourly_cap_defers(self):
        now = 1_000_000
        cfg = json.loads(json.dumps(CFG))
        cfg["settings"]["safety"]["rate_limits"][
            "min_interval_minutes"] = 0
        reason = safety.check_rate_limit(
            cfg, {"name": "NewsDz9"},
            published=self.published([now - 1800, now - 900]), now=now)
        self.assertIn("حد الساعة", reason)

    def test_destination_override_and_zero_disables(self):
        now = 1_000_000
        dest = {"name": "NewsDz9",
                "rate_limits": {"max_per_hour": 0, "max_per_day": 0,
                                "min_interval_minutes": 0}}
        self.assertEqual(safety.check_rate_limit(
            CFG, dest, published=self.published([now - 60]), now=now), "")

    def test_old_history_without_timestamps_ignored(self):
        published = {"1": {"destinations": {"NewsDz9": {"id": "x"}}}}
        self.assertEqual(safety.check_rate_limit(
            CFG, {"name": "NewsDz9"}, published=published,
            now=1_000_000), "")


class ApprovalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(
            safety, "APPROVALS", Path(self.tmp.name) / "approvals.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_pending_then_approved_then_rejected(self):
        self.assertEqual(safety.approval_status("1", "NewsDz9"), "pending")
        safety.set_approval("1", "NewsDz9", "approved")
        self.assertEqual(safety.approval_status("1", "NewsDz9"), "approved")
        safety.set_approval("1", "NewsDz9", "rejected")
        self.assertEqual(safety.approval_status("1", "NewsDz9"), "rejected")

    def test_notify_once(self):
        self.assertTrue(safety.mark_approval_notified("1", "NewsDz9"))
        self.assertFalse(safety.mark_approval_notified("1", "NewsDz9"))


class BackupSecretsTest(unittest.TestCase):
    def test_backup_includes_config_excludes_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state = base / "state"
            state.mkdir()
            (state / "published.json").write_text("{}")
            (state / "fb-auth.json").write_text('{"cookies": "secret"}')
            (base / ".env").write_text("TOKEN=secret")
            (base / "config.yaml").write_text("settings: {}")
            with mock.patch.object(backup_mod, "BASE", base), \
                    mock.patch.object(backup_mod, "STATE_DIR", state), \
                    mock.patch.object(backup_mod, "BACKUP_DIR",
                                      base / "backups"):
                dest = backup_mod.backup_state()
                names = zipfile.ZipFile(dest).namelist()
                self.assertIn("published.json", names)
                self.assertIn("config.yaml", names)
                self.assertNotIn("fb-auth.json", names)
                self.assertNotIn(".env", names)
                # restore brings config back to the root
                (base / "config.yaml").write_text("changed")
                (state / "published.json").unlink()
                backup_mod.restore_state(dest)
                self.assertEqual((base / "config.yaml").read_text(),
                                 "settings: {}")
                self.assertTrue((state / "published.json").exists())


if __name__ == "__main__":
    unittest.main()
