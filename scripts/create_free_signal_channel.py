"""Create and initialize the public channel using Telegram account 8903212575."""
from __future__ import annotations

import asyncio
import os

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.tl.functions.channels import CreateChannelRequest

load_dotenv()

TITLE = "Market pulse to Greens - Free Nifty Practice Signals"
ABOUT = "Free paper market practice updates. No strategy details are published."
DISCLAIMER = (
    "Research-based recommendation for informational purposes only. Markets are subject to risks and "
    "there is no assurance of returns. Investors should make decisions based on their own risk profile and objectives."
)


async def main() -> None:
    api_id = int(os.environ["TELEGRAM_API_ID"])
    api_hash = os.environ["TELEGRAM_API_HASH"]
    session = os.getenv("FREE_SIGNAL_TELEGRAM_SESSION", "data/telegram_vip.session")
    expected_id = os.getenv("FREE_SIGNAL_ACCOUNT_ID", "")
    expected_phone = os.getenv("FREE_SIGNAL_ACCOUNT_PHONE", "8903212575")
    client = TelegramClient(session, api_id, api_hash)
    await client.start()
    me = await client.get_me()
    phone = str(getattr(me, "phone", "") or "")
    if expected_id and str(me.id) != expected_id:
        raise RuntimeError(f"Wrong Telegram account id {me.id}, expected {expected_id}")
    if expected_phone and not phone.endswith(expected_phone.lstrip("+")):
        raise RuntimeError(f"Wrong Telegram account phone +{phone}, expected suffix {expected_phone}")
    result = await client(CreateChannelRequest(title=TITLE, about=ABOUT, megagroup=False))
    entity = result.chats[0]
    msg = await client.send_message(entity, f"🟢 FREE PAPER SIGNAL\n\n{DISCLAIMER}")
    await client.pin_message(entity, msg, notify=False)
    print(f"FREE_SIGNAL_CHANNEL_ID=-100{entity.id}")
    print(f"FREE_SIGNAL_CHANNEL_ACCESS_HASH={entity.access_hash}")
    print(f"created_by_account_id={me.id}")
    print(f"created_by_account_phone=+{phone}")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
