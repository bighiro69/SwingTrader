"""Deduplicated, observation-only Telegram notifications."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
import socket
import ssl
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import certifi

UTC = timezone.utc


@dataclass(frozen=True)
class TelegramTestResult:
    delivered: bool
    detail: str


class SQLiteNotificationRepository:
    """Claims event IDs before delivery; ambiguous attempts are never auto-replayed."""
    def __init__(self, database_path: str):
        self.path = database_path
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS research_notifications (
                event_id TEXT PRIMARY KEY, event_type TEXT NOT NULL, created_at TEXT NOT NULL,
                status TEXT NOT NULL, detail TEXT NOT NULL)""")

    def claim(self, event_id: str, event_type: str, created_at: datetime, detail: str) -> bool:
        with self._connect() as db:
            cursor = db.execute("INSERT OR IGNORE INTO research_notifications VALUES (?, ?, ?, 'CLAIMED', ?)",
                (event_id, event_type, created_at.astimezone(UTC).isoformat(), detail))
            return cursor.rowcount == 1

    def finish(self, event_id: str, status: str, detail: str) -> None:
        with self._connect() as db:
            db.execute("UPDATE research_notifications SET status=?, detail=? WHERE event_id=? AND status='CLAIMED'",
                (status, detail[:500], event_id))

    def latest(self, limit: int = 100) -> tuple[dict, ...]:
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            return tuple(dict(row) for row in db.execute(
                "SELECT * FROM research_notifications ORDER BY created_at DESC LIMIT ?", (limit,)))

    def _connect(self):
        return sqlite3.connect(self.path, timeout=30)


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, *, transport: Callable[[str, str, str], None] | None = None):
        self.token, self.chat_id = token, chat_id
        self.transport = transport or self._send

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def test_connection(self) -> TelegramTestResult:
        """Send one fixed harmless test message and return a credential-safe result."""
        if not self.enabled:
            return TelegramTestResult(False, "Telegram credentials are not configured.")
        try:
            self.transport(self.token, self.chat_id,
                "SwingTrader Telegram connection test. No scan or order was run.")
        except HTTPError as exc:
            return TelegramTestResult(False, f"Telegram returned HTTP {exc.code}.")
        except URLError as exc:
            reason = exc.reason
            if isinstance(reason, ssl.SSLCertVerificationError):
                detail = "TLS certificate verification failed."
            elif isinstance(reason, TimeoutError):
                detail = "Telegram request timed out."
            elif isinstance(reason, socket.gaierror):
                detail = "DNS resolution for Telegram failed."
            elif isinstance(reason, ConnectionRefusedError):
                detail = "Telegram connection was refused."
            else:
                detail = "Telegram connection could not be established."
            return TelegramTestResult(False, detail)
        except TimeoutError:
            return TelegramTestResult(False, "Telegram request timed out.")
        except ssl.SSLError:
            return TelegramTestResult(False, "TLS connection to Telegram failed.")
        except Exception as exc:
            # Deliberately omit exception text: urllib errors may contain the bot
            # token because Telegram embeds it in the request path.
            return TelegramTestResult(False, f"Telegram delivery failed ({type(exc).__name__}).")
        return TelegramTestResult(True, "Telegram test message delivered.")

    def _send(self, token: str, chat_id: str, text: str) -> None:
        data = urlencode({"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}).encode()
        request = Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data, method="POST")
        with urlopen(request, timeout=15, context=ssl.create_default_context(cafile=certifi.where())) as response:
            if response.status < 200 or response.status >= 300:
                raise RuntimeError("Telegram rejected the notification")

    def notify(self, repository: SQLiteNotificationRepository, *, event_type: str,
               event_key: str, text: str, at: datetime) -> bool:
        event_id = hashlib.sha256(f"{event_type}|{event_key}".encode()).hexdigest()
        detail = json.dumps({"message": text[:3500]})
        if not repository.claim(event_id, event_type, at, detail):
            return False
        if not self.enabled:
            repository.finish(event_id, "DISABLED", "Telegram credentials are not configured")
            return False
        try:
            self.transport(self.token, self.chat_id, text[:3500])
        except Exception as exc:
            # Delivery may have succeeded before a timeout. Preserve the claim to
            # avoid duplicate messages; the dashboard surfaces the error category.
            repository.finish(event_id, "ERROR_AMBIGUOUS", type(exc).__name__)
            return False
        repository.finish(event_id, "SENT", "accepted by Telegram")
        return True
