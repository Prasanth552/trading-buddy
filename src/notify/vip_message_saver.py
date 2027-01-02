"""Read-only JSONL saver for an auto-deleting Telegram signal channel.

This module deliberately has no signal parser and no broker imports.  It is
intended to preserve the exact messages first; strategy parsing can be added
after the captured week has been reviewed.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import config


class VipMessageSaver:
    """Append Telegram messages to one UTF-8 JSONL file per IST day."""

    def __init__(
        self,
        channel_id: int,
        output_dir: str | Path,
        until: datetime | None = None,
        label: str = "vip_trading_house",
    ) -> None:
        self.channel_id = int(channel_id)
        self.output_dir = Path(output_dir)
        self.until = until
        self.label = label or "vip_trading_house"
        self._seen: set[int] = set()
        self._lock = asyncio.Lock()
        self._ist = ZoneInfo(getattr(config, "TIMEZONE", "Asia/Kolkata"))

    @classmethod
    def from_env(cls, channel_id: int) -> "VipMessageSaver | None":
        """Build a saver only when explicitly enabled in the environment."""
        enabled = os.getenv("VIP_MESSAGE_SAVER_ENABLED", "0").strip().lower()
        if enabled not in {"1", "true", "yes", "on"}:
            return None

        until_raw = os.getenv("VIP_MESSAGE_SAVER_UNTIL", "").strip()
        until: datetime | None = None
        if until_raw:
            try:
                until = datetime.fromisoformat(until_raw.replace("Z", "+00:00"))
                if until.tzinfo is None:
                    until = until.replace(tzinfo=timezone.utc)
                until = until.astimezone(timezone.utc)
            except ValueError as exc:
                raise ValueError("VIP_MESSAGE_SAVER_UNTIL must be ISO-8601") from exc

        return cls(
            channel_id=channel_id,
            output_dir=os.getenv("VIP_MESSAGE_SAVER_DIR", "data/vip_message_saver"),
            until=until,
            label=os.getenv("VIP_MESSAGE_SAVER_LABEL", "vip_trading_house"),
        )

    def _now_utc(self) -> datetime:
        return datetime.now(timezone.utc)

    def _message_date(self, message: Any) -> datetime:
        value = getattr(message, "date", None)
        if not isinstance(value, datetime):
            value = self._now_utc()
        elif value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @staticmethod
    def _media_type(message: Any) -> str | None:
        media = getattr(message, "media", None)
        return type(media).__name__ if media is not None else None

    def _record(self, event: Any) -> tuple[Path, str] | None:
        message = getattr(event, "message", event)
        message_id = getattr(message, "id", None)
        if message_id is None:
            return None
        try:
            message_id = int(message_id)
        except (TypeError, ValueError):
            return None

        message_date = self._message_date(message)
        if self.until is not None and message_date >= self.until:
            return None

        text = getattr(message, "text", None)
        if text is None:
            text = getattr(message, "message", "") or ""

        ist_date = message_date.astimezone(self._ist)
        reply_to = getattr(message, "reply_to", None)
        reply_to_id = getattr(reply_to, "reply_to_msg_id", None)
        chat_id = getattr(event, "chat_id", None)
        if chat_id is None:
            chat_id = getattr(message, "chat_id", self.channel_id)

        row = {
            "channel_id": int(chat_id) if chat_id is not None else self.channel_id,
            "message_id": message_id,
            "timestamp_utc": message_date.isoformat(),
            "timestamp_ist": ist_date.isoformat(),
            "text": str(text),
            "reply_to_msg_id": reply_to_id,
            "sender_id": getattr(message, "sender_id", None),
            "views": getattr(message, "views", None),
            "forwards": getattr(message, "forwards", None),
            "edit_date": (
                getattr(message, "edit_date", None).isoformat()
                if isinstance(getattr(message, "edit_date", None), datetime)
                else None
            ),
            "grouped_id": getattr(message, "grouped_id", None),
            "has_media": getattr(message, "media", None) is not None,
            "media_type": self._media_type(message),
        }
        path = self.output_dir / f"{self.label}_{ist_date:%Y-%m-%d}.jsonl"
        line = json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
        return path, line

    async def save(self, event: Any) -> bool:
        """Save one event; return True only when a new row was written."""
        message = getattr(event, "message", event)
        message_id = getattr(message, "id", None)
        if message_id is None:
            return False
        try:
            message_id = int(message_id)
        except (TypeError, ValueError):
            return False

        async with self._lock:
            if message_id in self._seen:
                return False
            record = self._record(event)
            if record is None:
                return False
            path, line = record
            self.output_dir.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(self._append, path, line)
            self._seen.add(message_id)
            return True

    @staticmethod
    def _append(path: Path, line: str) -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()

