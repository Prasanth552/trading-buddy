from datetime import datetime, timezone

import pytest

from src.notify.vip_message_saver import VipMessageSaver


class FakeReply:
    reply_to_msg_id = 41


class FakeMessage:
    id = 42
    date = datetime(2027, 1, 1, 10, 0, tzinfo=timezone.utc)
    text = "BUY NIFTY 24000 CE ABOVE 100"
    reply_to = FakeReply()
    sender_id = 123
    views = 7
    forwards = 1
    media = None
    edit_date = None
    grouped_id = None


class FakeEvent:
    chat_id = -1001839879431
    message = FakeMessage()


@pytest.mark.asyncio
async def test_saver_writes_message_once(tmp_path):
    saver = VipMessageSaver(-1001839879431, tmp_path)
    event = FakeEvent()

    assert await saver.save(event) is True
    assert await saver.save(event) is False

    files = list(tmp_path.glob("vip_trading_house_*.jsonl"))
    assert len(files) == 1
    content = files[0].read_text(encoding="utf-8")
    assert '"message_id": 42' in content
    assert "BUY NIFTY 24000 CE ABOVE 100" in content
