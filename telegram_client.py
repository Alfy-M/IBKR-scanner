"""Minimal async Telegram bot client.

Only the single capability we need: send a text message to a configured
chat. Uses ``httpx`` for async HTTP. Silent + safe: if the token or
chat_id is missing, :meth:`send` returns ``False`` without raising.
"""
from __future__ import annotations

import asyncio
import html as _html
import logging
import random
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

    _MAX_ATTEMPTS = 3
    _BACKOFF_BASE = 1.0  # seconds; grows 1s -> 2s -> 4s (plus jitter)
    _MAX_BACKOFF = 30.0

    async def send(
        self,
        text: str,
        *,
        parse_mode: Optional[str] = "HTML",
        disable_web_page_preview: bool = True,
    ) -> bool:
        """Return True on a successful send, False otherwise.
        Never raises on delivery failures.

        Retries transient failures (HTTP 429 rate-limits, 5xx, and
        network errors) with exponential backoff. Honors Telegram's
        ``retry_after`` hint on 429 when provided.
        """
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

        async with httpx.AsyncClient(timeout=self.timeout) as hc:
            for attempt in range(1, self._MAX_ATTEMPTS + 1):
                retry_after: Optional[float] = None
                try:
                    r = await hc.post(url, data=payload)
                    if r.status_code == 200:
                        return True
                    transient = r.status_code == 429 or 500 <= r.status_code < 600
                    if r.status_code == 429:
                        try:
                            body = r.json()
                            retry_after = float(
                                body.get("parameters", {}).get("retry_after")
                                or body.get("retry_after")
                                or 0
                            ) or None
                        except Exception:
                            retry_after = None
                    log.warning(
                        "Telegram send failed (attempt %d/%d): HTTP %s body=%s",
                        attempt, self._MAX_ATTEMPTS, r.status_code, r.text[:200],
                    )
                    if not transient or attempt == self._MAX_ATTEMPTS:
                        return False
                except (httpx.TransportError, httpx.TimeoutException) as e:
                    log.warning(
                        "Telegram send error (attempt %d/%d): %s",
                        attempt, self._MAX_ATTEMPTS, e,
                    )
                    if attempt == self._MAX_ATTEMPTS:
                        return False
                except Exception as e:  # noqa: BLE001
                    log.warning("Telegram send error (non-retriable): %s", e)
                    return False

                delay = retry_after if retry_after is not None else (
                    self._BACKOFF_BASE * (2 ** (attempt - 1))
                )
                delay = min(delay, self._MAX_BACKOFF)
                delay += random.uniform(0, max(delay * 0.25, 0.05))
                await asyncio.sleep(delay)
        return False

    async def test(self) -> bool:
        return await self.send("✅ IBKR Swing Options Scanner — Telegram is reachable.")
