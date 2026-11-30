"""Tests for Telegram notifications (src/notify.py)."""
import io
import json
import os
import unittest
from unittest import mock

from src import config as config_mod
from src import notify


class FakeResponse:
    def __init__(self, payload: dict):
        self._payload = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class NotifyTest(unittest.TestCase):
    def setUp(self):
        self._orig = {k: os.environ.get(k) for k in
                      ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")}
        os.environ["TELEGRAM_BOT_TOKEN"] = "123456:FAKE-TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "987654321"
        # config.env reads os.environ directly; keep dotenv out of the way
        self._orig_loaded = config_mod._DOTENV_LOADED
        config_mod._DOTENV_LOADED = True

    def tearDown(self):
        for key, value in self._orig.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        config_mod._DOTENV_LOADED = self._orig_loaded

    def test_configured_when_both_set(self):
        self.assertTrue(notify.configured())

    def test_not_configured_when_token_missing(self):
        os.environ.pop("TELEGRAM_BOT_TOKEN")
        self.assertFalse(notify.configured())
        self.assertFalse(notify.send_telegram("hi"))

    def test_send_posts_to_bot_api(self):
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            seen["body"] = req.data.decode("utf-8")
            return FakeResponse({"ok": True, "result": {}})

        self.assertTrue(notify.send_telegram("hello", urlopen=fake_urlopen))
        self.assertIn("api.telegram.org/bot123456:FAKE-TOKEN/sendMessage",
                      seen["url"])
        self.assertIn("chat_id=987654321", seen["body"])
        self.assertIn("text=hello", seen["body"])

    def test_send_returns_false_on_telegram_error(self):
        def fake_urlopen(req, timeout=None):
            return FakeResponse({"ok": False, "description": "bad token"})

        self.assertFalse(notify.send_telegram("hi", urlopen=fake_urlopen))

    def test_send_never_raises_on_network_error(self):
        def fake_urlopen(req, timeout=None):
            raise OSError("network down")

        self.assertFalse(notify.send_telegram("hi", urlopen=fake_urlopen))


class WhatsAppTest(unittest.TestCase):
    def setUp(self):
        self._orig = {k: os.environ.get(k) for k in
                      ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
                       "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_ACCESS_TOKEN",
                       "WHATSAPP_TO")}
        for key in self._orig:
            os.environ.pop(key, None)
        os.environ["WHATSAPP_PHONE_NUMBER_ID"] = "123456789012345"
        os.environ["WHATSAPP_ACCESS_TOKEN"] = "EAAWhatsappToken"
        os.environ["WHATSAPP_TO"] = "213555123456"
        self._orig_loaded = config_mod._DOTENV_LOADED
        config_mod._DOTENV_LOADED = True

    def tearDown(self):
        for key, value in self._orig.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        config_mod._DOTENV_LOADED = self._orig_loaded

    def test_configured_when_all_set(self):
        self.assertTrue(notify.whatsapp_configured())

    def test_not_configured_when_token_missing(self):
        os.environ.pop("WHATSAPP_ACCESS_TOKEN")
        self.assertFalse(notify.whatsapp_configured())
        self.assertFalse(notify.send_whatsapp("hi"))

    def test_send_posts_to_graph_messages_endpoint(self):
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            seen["auth"] = req.headers.get("Authorization")
            seen["body"] = json.loads(req.data.decode("utf-8"))
            return FakeResponse({"messages": [{"id": "wamid.123"}]})

        self.assertTrue(notify.send_whatsapp("hello",
                                             urlopen=fake_urlopen))
        self.assertEqual(
            seen["url"],
            "https://graph.facebook.com/v21.0/123456789012345/messages")
        self.assertEqual(seen["auth"], "Bearer EAAWhatsappToken")
        self.assertEqual(seen["body"], {
            "messaging_product": "whatsapp",
            "to": "213555123456",
            "type": "text",
            "text": {"body": "hello"},
        })

    def test_send_returns_false_on_graph_error(self):
        def fake_urlopen(req, timeout=None):
            return FakeResponse({"error": {"message": "bad token"}})

        self.assertFalse(notify.send_whatsapp("hi", urlopen=fake_urlopen))

    def test_send_never_raises_on_network_error(self):
        def fake_urlopen(req, timeout=None):
            raise OSError("network down")

        self.assertFalse(notify.send_whatsapp("hi", urlopen=fake_urlopen))

    def test_notify_fans_out_to_both_channels(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = "123456:FAKE-TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "987654321"
        seen = {"hosts": []}

        def fake_urlopen(req, timeout=None):
            seen["hosts"].append(req.full_url)
            if "api.telegram.org" in req.full_url:
                return FakeResponse({"ok": True, "result": {}})
            return FakeResponse({"messages": [{"id": "wamid.1"}]})

        self.assertTrue(notify.notify("hi", urlopen=fake_urlopen))
        self.assertEqual(len(seen["hosts"]), 2)
        self.assertTrue(any("api.telegram.org" in h for h in seen["hosts"]))
        self.assertTrue(any("graph.facebook.com" in h
                            for h in seen["hosts"]))

    def test_notify_false_when_nothing_configured(self):
        for key in ("WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_ACCESS_TOKEN",
                    "WHATSAPP_TO"):
            os.environ.pop(key, None)
        self.assertFalse(notify.notify("hi"))


if __name__ == "__main__":
    unittest.main()
