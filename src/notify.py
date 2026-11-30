"""Telegram + WhatsApp notifications for NEWS OUSSAMA.

One-way alerts only: publish summaries, a dead Facebook session, an
invalid Page token. No commands, no polling, no extra dependency —
plain urllib to api.telegram.org and graph.facebook.com.

Telegram setup (2 minutes, once): talk to @BotFather on Telegram,
 /newbot, paste the bot token + your chat id in the dashboard (home
page, "🔔 تنبيهات Telegram") or in .env as TELEGRAM_BOT_TOKEN and
TELEGRAM_CHAT_ID. Until both are set, every call here is a silent
no-op — nothing breaks, nothing is sent.

WhatsApp setup: a WhatsApp Business number (Meta WhatsApp Business
Platform) — paste the phone number id, a permanent access token and
your own number in the dashboard ("💬 تنبيهات واتساب") or in .env as
WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_ACCESS_TOKEN and WHATSAPP_TO
(international format, no "+" — e.g. 213XXXXXXXXX). Honest limit:
WhatsApp only delivers a free-text message when you messaged the
business number within the last 24 hours; outside that window Meta
requires a message template, so the first message after a long
silence may not arrive — send the business number a message first,
or the alert waits for your next message to it.

The bot token and the WhatsApp access token are secrets: they are
never logged and never rendered in full (only the last 4 chars may
appear in a masked status line).
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from src.config import env  # noqa: E402

TELEGRAM_API = "https://api.telegram.org"
WHATSAPP_API = "https://graph.facebook.com/v21.0"


def configured() -> bool:
    """True when a bot token and a chat id are both set."""
    return bool(env("TELEGRAM_BOT_TOKEN") and env("TELEGRAM_CHAT_ID"))


def whatsapp_configured() -> bool:
    """True when the WhatsApp Business credentials are all set."""
    return bool(env("WHATSAPP_PHONE_NUMBER_ID")
                and env("WHATSAPP_ACCESS_TOKEN")
                and env("WHATSAPP_TO"))


def send_whatsapp(text: str, urlopen=None) -> bool:
    """Send one WhatsApp message via the Business Cloud API.

    Never raises; False when not configured or when Meta cannot be
    reached / rejects the message. ``urlopen`` is injectable for
    tests.
    """
    phone_number_id = env("WHATSAPP_PHONE_NUMBER_ID")
    access_token = env("WHATSAPP_ACCESS_TOKEN")
    to = env("WHATSAPP_TO")
    if not phone_number_id or not access_token or not to:
        return False
    urlopen = urlopen or urllib.request.urlopen
    body = json.dumps({
        "messaging_product": "whatsapp",
        "to": to,
        "type": "text",
        "text": {"body": text},
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{WHATSAPP_API}/{phone_number_id}/messages",
        data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {access_token}"},
    )
    try:
        with urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read())
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False
    return bool(isinstance(payload, dict)
                and isinstance(payload.get("messages"), list)
                and payload["messages"])


def send_telegram(text: str, urlopen=None) -> bool:
    """Send one Telegram message. Never raises; False when not
    configured or when Telegram cannot be reached.

    ``urlopen`` is injectable for tests.
    """
    token = env("TELEGRAM_BOT_TOKEN")
    chat_id = env("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return False
    urlopen = urlopen or urllib.request.urlopen
    body = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{TELEGRAM_API}/bot{token}/sendMessage",
        data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read())
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False
    return bool(isinstance(payload, dict) and payload.get("ok"))


def notify(text: str, urlopen=None) -> bool:
    """Notify on every configured channel, silently skip the rest.

    Telegram and WhatsApp are independent: one failing (or
    unconfigured) never blocks the other. True when at least one
    channel accepted the message.
    """
    sent = False
    if configured():
        sent = send_telegram(text, urlopen=urlopen) or sent
    if whatsapp_configured():
        sent = send_whatsapp(text, urlopen=urlopen) or sent
    return sent


if __name__ == "__main__":
    import sys as _sys
    ok = send_telegram(" ".join(_sys.argv[1:])
                       or "🧪 NEWS OUSSAMA — test notification")
    print("sent" if ok else "not configured / failed — set "
          "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first")
