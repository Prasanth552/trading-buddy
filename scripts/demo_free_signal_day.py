"""Post a saved paper day to the private free channel for review."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3

from telethon import TelegramClient
from telethon.tl.types import InputPeerChannel

from src.notify.free_signal_publisher import _cepe_events, _nifty_events


async def main(day: str) -> None:
    db_path = os.getenv("TRADING_BUDDY_DB", "data/trading_buddy.db")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT payload FROM nifty_paper WHERE day=?", (day,)).fetchone()
    conn.close()
    if not row:
        raise SystemExit(f"No NIFTY paper record for {day}")
    payload = json.loads(row["payload"])
    payload["day"] = day
    events = _nifty_events(payload) + _cepe_events(day)
    print(f"NIFTY and PECE events for {day}: {len(events)}")
    if not events:
        return

    client = TelegramClient(
        os.getenv("FREE_SIGNAL_TELEGRAM_SESSION", "data/free_signal_hide.session"),
        int(os.environ["TELEGRAM_API_ID"]), os.environ["TELEGRAM_API_HASH"],
    )
    await client.connect()
    peer = InputPeerChannel(
        int(os.environ["FREE_SIGNAL_CHANNEL_ID"][4:]),
        int(os.environ["FREE_SIGNAL_CHANNEL_ACCESS_HASH"]),
    )
    parent_ids = {}
    for key, _, text in events:
        prefix = key.split(":")[0] + ":" + key.split(":")[1]
        message = await client.send_message(peer, text, reply_to=parent_ids.get(prefix))
        if key.endswith(":entry"):
            parent_ids[prefix] = message.id
        print(f"posted {key} as {message.id}")
    await client.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", required=True)
    args = parser.parse_args()
    asyncio.run(main(args.day))
