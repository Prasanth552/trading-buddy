"""Interactively verify a third Telegram account and locate one joined channel."""
import asyncio
import os
import sys
from getpass import getpass
from pathlib import Path

from telethon import TelegramClient
from telethon.tl.types import Channel


async def main():
    if not sys.stdin.isatty():
        raise SystemExit("Run in an interactive terminal.")
    os.umask(0o077)
    folder = Path.home() / ".local/share/trading-buddy"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    client = TelegramClient(str(folder / "telegram_account3.session"),
                            int(os.environ["TELEGRAM_API_ID"]), os.environ["TELEGRAM_API_HASH"],
                            receive_updates=False)
    phone = input("Third account mobile number (10 digits): ").strip()
    if len(phone) != 10 or not phone.isdecimal():
        raise SystemExit("Expected a 10-digit Indian mobile number.")
    try:
        await client.start(phone="+91" + phone, code_callback=lambda: getpass("Telegram login code: "),
                           password=lambda: getpass("Telegram 2FA password: "))
        if (await client.get_me()).phone != "91" + phone:
            raise SystemExit("Session belongs to a different number. Stopping.")
        print("Account verified.")
        matches = []
        async for dialog in client.iter_dialogs():
            if isinstance(dialog.entity, Channel) and " ".join(dialog.name.upper().split()) == "EXPERT MENTORSHIP":
                matches.append(dialog.id)
        if not matches:
            raise SystemExit("No exact match. Check channel membership and spelling.")
        print("EXPERT MENTORSHIP matching IDs:", *matches)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
