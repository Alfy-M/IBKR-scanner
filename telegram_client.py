"""Minimal async Telegram bot client.

Only the single capability we need: send a text message to a configured
chat. Uses ``httpx`` for async HTTP. Silent + safe: if the token or
chat_id is missing, :meth:`send` returns ``False`` without raising.
"""
from __future__ import annotations

import html as _html
import logging
from typing import Optional

import httpx

log = logging.getLogger(__name__)


def escape_html(text: Optional[object]) -> str:
    """Escape untrusted text for Telegram's HTML parse mode.

    Telegram only recognises a small set of tags (b, i, u, s, code, pre, a);
    anything else, including stray <, >, & in a ticker or reason string,
    must be escaped or the message will be rejected with 400.
    """
    if text is None:
        return "-"
    return _html.escape(str(text), quote=False)


class TelegramClient:
    def __init__(
        self,
        bot_token: Optional[str],
        chat_id: Optional[str],
        enabled: bool = True,
        timeout: float = 10.0,
    ) -> None:
        self.bot_token = (bot_token or "").strip() or None
        self.chat_id = (chat_id or "").strip() or None
        self.enabled = bool(enabled)
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    @property
    def active(self) -> bool:
        return self.enabled and self.configured

    async def send(
        self,
        text: str,
        *,
        parse_mode: Optional[str] = "HTML",
        disable_web_page_preview: bool = True,
    ) -> bool:
        """Return True on a successful send, False otherwise.
        Never raises on delivery failures."""
        if not self.active:
            log.debug("Telegram disabled or unconfigured; skipping send.")
            return False
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "disable_web_page_preview": disable_web_page_preview,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as hc:
                r = await hc.post(url, data=payload)
            if r.status_code != 200:
                log.warning("Telegram send failed: HTTP %s body=%s", r.status_code, r.text[:200])
                return False
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram send error: %s", e)
            return False

    async def test(self) -> bool:
        return await self.send("✅ IBKR Swing Options Scanner — Telegram is reachable.")
