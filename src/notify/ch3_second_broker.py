"""Run only in the isolated account 2 process. Never fall back to a default token."""
import json
import os
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path.home() / ".config" / "trading-buddy-ch3-second"
ACCOUNT = "63C6MN"
IST = ZoneInfo("Asia/Kolkata")


class OrderRejected(RuntimeError):
    """Upstox explicitly rejected an order; no reconciliation lock is needed."""


def connect():
    from src.broker.upstox_data import UpstoxData
    from src.broker.upstox_client import UpstoxClient
    session = json.loads((ROOT / "session.json").read_text())
    today = datetime.now(IST).date().isoformat()
    token = session.get("access_token")
    if not token or session["user_id"] != ACCOUNT or session["date"] != today:
        raise RuntimeError("Missing or stale account 2 session")
    data = UpstoxData(access_token=token)
    profile = data.profile()
    if profile["user_id"] != ACCOUNT or not profile["is_active"] or not {"NFO","BFO"} <= set(profile["exchanges"]):
        raise RuntimeError("Account 2 identity or segments failed")
    ips = data._get("/v2/user/ip")["data"]
    public = requests.get("http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip",
                          headers={"Metadata-Flavor":"Google"}, timeout=3)
    public.raise_for_status()
    if not public.text.strip() or public.text.strip() not in (ips.get("primary_ip"), ips.get("secondary_ip")):
        raise RuntimeError("Account 2 requires its own registered static IP")
    return data, UpstoxClient(sandbox_token=token)


def position(data, key, product):
    rows = data._get("/v2/portfolio/short-term-positions")["data"]
    return sum(int(r["quantity"]) for r in rows if r["instrument_token"] == key and r["product"] == product)


def fill(data, oid, qty, key, side):
    for _ in range(15):
        order = data._get("/v2/order/details", params={"order_id": oid})["data"]
        if order["order_id"] != oid or order["instrument_token"] != key or order["transaction_type"] != side:
            raise RuntimeError("Broker order mismatch")
        if order["status"] == "complete" and order["filled_quantity"] == qty and order["average_price"] > 0:
            return float(order["average_price"])
        if order["status"] in ("rejected", "cancelled"):
            message = order.get("status_message") or order.get("status_message_raw") or order["status"]
            raise OrderRejected(f"Order {oid} {order['status']}: {message}")
        time.sleep(.2)
    raise RuntimeError("Unconfirmed fill, reconcile account 2")
