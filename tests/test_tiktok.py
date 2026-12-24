"""TikTok transform + inbox-draft upload tests (no network)."""
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from src import tiktok
from src.config import load_config, validate_config
from src.publisher import PublishError, publish


class FakeResponse:
    def __init__(self, payload=b"{}"):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code, payload):
    return urllib.error.HTTPError(
        "https://open.tiktokapis.com", code, "err", {},
        io.BytesIO(json.dumps(payload).encode()))


class ChunkPlanTest(unittest.TestCase):
    def test_small_file_one_chunk(self):
        self.assertEqual(tiktok.plan_chunks(5 * tiktok.MB),
                         [(0, 5 * tiktok.MB - 1)])

    def test_exactly_64mb_one_chunk(self):
        size = 64 * tiktok.MB
        self.assertEqual(tiktok.plan_chunks(size), [(0, size - 1)])

    def test_large_file_chunks_within_rules(self):
        size = 200 * tiktok.MB
        chunks = tiktok.plan_chunks(size)
        self.assertEqual(chunks[0][0], 0)
        self.assertEqual(chunks[-1][1], size - 1)
        for i, (start, end) in enumerate(chunks):
            length = end - start + 1
            if i < len(chunks) - 1:
                self.assertGreaterEqual(length, 5 * tiktok.MB)
                self.assertLessEqual(length, 64 * tiktok.MB)
                self.assertEqual(chunks[i + 1][0], end + 1)
            else:
                self.assertLessEqual(length, 128 * tiktok.MB)

    def test_empty_file_rejected(self):
        with self.assertRaises(PublishError):
            tiktok.plan_chunks(0)


class TransformCommandTest(unittest.TestCase):
    def test_filter_reframes_with_blur_banner_logo(self):
        filt = tiktok.build_transform_filter({}, has_banner=True)
        self.assertIn("gblur", filt)
        self.assertIn("scale=1080:1920", filt)
        self.assertIn("[2]overlay=0:120", filt)       # headline banner
        self.assertIn("scale=140:-1", filt)            # small logo
        self.assertIn("tpad=start_duration=0.8", filt)  # intro freeze
        self.assertNotIn("hflip", filt)
        self.assertNotIn("setpts", filt)  # no speed tricks

    def test_command_trim_loudnorm_audio_delay(self):
        cmd = tiktok.build_transform_command(
            "in.mp4", "out.mp4", banner="banner.png",
            settings={"trim_start_seconds": 2, "trim_end_seconds": 1},
            duration_seconds=30)
        joined = " ".join(cmd)
        self.assertIn("-ss 2", joined)
        self.assertIn("-t 27.0", joined)
        self.assertIn("loudnorm", joined)
        self.assertIn("adelay=800", joined)
        self.assertIn("banner.png", cmd)

    def test_banner_renders_arabic_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = tiktok.render_headline_banner(
                "الجزائر تفوز في مباراة مثيرة بهدف قاتل في الدقيقة الأخيرة",
                Path(tmp) / "banner.png")
            self.assertTrue(out.exists())
            self.assertGreater(out.stat().st_size, 0)


class UploadDraftTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.video = Path(self.tmp.name) / "clip.mp4"
        self.video.write_bytes(b"\x00" * (6 * tiktok.MB))

    def tearDown(self):
        self.tmp.cleanup()

    def _urlopen(self, statuses=("SEND_TO_USER_INBOX",), calls=None):
        calls = calls if calls is not None else []
        status_iter = iter(statuses)

        def urlopen(req, timeout=None):
            calls.append(req)
            url = req.full_url
            if url.endswith("/inbox/video/init/"):
                return FakeResponse(json.dumps({"data": {
                    "publish_id": "pub-1",
                    "upload_url": "https://upload.example/v?x=1",
                }}).encode())
            if req.get_method() == "PUT":
                return FakeResponse(b"")
            if url.endswith("/status/fetch/"):
                return FakeResponse(json.dumps({"data": {
                    "status": next(status_iter)}}).encode())
            raise AssertionError(f"unexpected url {url}")

        return urlopen, calls

    def test_upload_flow_init_put_status(self):
        urlopen, calls = self._urlopen(
            statuses=("PROCESSING_UPLOAD", "SEND_TO_USER_INBOX"))
        result = tiktok.upload_tiktok_draft(
            self.video, token="tok", urlopen=urlopen,
            sleep=lambda s: None)
        self.assertEqual(result["status"], "SEND_TO_USER_INBOX")
        self.assertEqual(result["publish_id"], "pub-1")
        init_body = json.loads(calls[0].data)
        self.assertEqual(init_body["source_info"]["source"],
                         "FILE_UPLOAD")
        self.assertEqual(init_body["source_info"]["video_size"],
                         6 * tiktok.MB)
        self.assertEqual(init_body["source_info"]["total_chunk_count"], 1)
        put = calls[1]
        self.assertEqual(put.get_method(), "PUT")
        self.assertEqual(put.headers["Content-range"],
                         f"bytes 0-{6 * tiktok.MB - 1}/{6 * tiktok.MB}")
        self.assertEqual(put.headers["Content-type"], "video/mp4")

    def test_failed_status_raises(self):
        def urlopen(req, timeout=None):
            if req.full_url.endswith("/inbox/video/init/"):
                return FakeResponse(json.dumps({"data": {
                    "publish_id": "p", "upload_url": "https://u/x",
                }}).encode())
            if req.get_method() == "PUT":
                return FakeResponse(b"")
            return FakeResponse(json.dumps({"data": {
                "status": "FAILED", "fail_reason": "bad_codec"}}).encode())

        with self.assertRaises(PublishError) as ctx:
            tiktok.upload_tiktok_draft(self.video, token="tok",
                                       urlopen=urlopen,
                                       sleep=lambda s: None)
        self.assertIn("bad_codec", str(ctx.exception))

    def test_pending_draft_limit_clear_message(self):
        def urlopen(req, timeout=None):
            raise http_error(403, {"error": {
                "code": "spam_risk_too_many_pending_share",
                "message": "too many"}})

        with self.assertRaises(tiktok.TikTokPendingLimitError) as ctx:
            tiktok.upload_tiktok_draft(self.video, token="tok",
                                       urlopen=urlopen)
        self.assertIn("5 مسودات", str(ctx.exception))

    def test_missing_token_is_auth_error(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(tiktok, "env", return_value=""):
            with self.assertRaises(tiktok.TikTokAuthError):
                tiktok.access_token(urlopen=lambda *a, **k: None)

    def test_photo_rejected(self):
        photo = Path(self.tmp.name) / "x.jpg"
        photo.write_bytes(b"123")
        with self.assertRaises(PublishError):
            tiktok.upload_tiktok_draft(photo, token="tok",
                                       urlopen=lambda *a, **k: None)


class RefreshTokenTest(unittest.TestCase):
    def test_refresh_saves_rotated_tokens(self):
        saved = {}

        def urlopen(req, timeout=None):
            self.assertIn(b"grant_type=refresh_token", req.data)
            return FakeResponse(json.dumps({
                "access_token": "new-access",
                "refresh_token": "new-refresh",
            }).encode())

        values = {"TIKTOK_CLIENT_KEY": "k",
                  "TIKTOK_CLIENT_SECRET": "s",
                  "TIKTOK_REFRESH_TOKEN": "old-refresh"}
        with mock.patch.object(tiktok, "env",
                               side_effect=lambda k: values.get(k, "")):
            token = tiktok.refresh_access_token(
                urlopen=urlopen, write_env=saved.update)
        self.assertEqual(token, "new-access")
        self.assertEqual(saved, {"TIKTOK_ACCESS_TOKEN": "new-access",
                                 "TIKTOK_REFRESH_TOKEN": "new-refresh"})


class DestinationIntegrationTest(unittest.TestCase):
    def test_publish_routes_tiktok_kind(self):
        dest = {"name": "TikTok", "kind": "tiktok",
                "username": "aljazaer7"}
        with mock.patch.object(tiktok, "publish_tiktok",
                               return_value={"status": "ok"}) as fake:
            result = publish(dest, "title", "clip.mp4",
                             tiktok_transform={"headline": True})
        self.assertEqual(result["status"], "ok")
        fake.assert_called_once()

    def test_publish_tiktok_scheduling_rejected(self):
        dest = {"name": "TikTok", "kind": "tiktok",
                "username": "aljazaer7"}
        with self.assertRaises(PublishError):
            publish(dest, "t", "clip.mp4", scheduled_at=123)

    def test_config_tiktok_destination_disabled_by_default(self):
        cfg = load_config()
        tiktok_dests = [d for d in cfg["destinations"]
                        if d.get("kind") == "tiktok"]
        self.assertEqual(len(tiktok_dests), 1)
        self.assertFalse(tiktok_dests[0]["enabled"])
        self.assertEqual(tiktok_dests[0]["username"], "aljazaer7")
        self.assertEqual(validate_config(cfg), [])
        self.assertIn("tiktok_transform", cfg["settings"])

    def test_validate_enabled_tiktok_needs_username(self):
        cfg = load_config()
        for d in cfg["destinations"]:
            if d.get("kind") == "tiktok":
                d["enabled"] = True
                d.pop("username", None)
        problems = validate_config(cfg)
        self.assertTrue(any("username" in p for p in problems))


if __name__ == "__main__":
    unittest.main()
