"""Account 2 only. Run --setup interactively on the VM, then use the timer."""
import argparse
import contextlib
import getpass
import json
import logging
import os
from pathlib import Path
import tempfile
import traceback
import base64

import requests

ROOT = Path.home() / ".config" / "trading-buddy-ch3-second"
PRIMARY = "5VC6MV"
FIELDS = ("MOBILE", "PIN", "TOTP_SECRET", "API_KEY", "API_SECRET")


def failure(exc):
    stages = {"generate_otp": "mobile verification", "validate_otp": "TOTP verification",
              "submit_pin": "PIN submission", "oauth_authorization": "app authorization",
              "get_access_token": "token exchange"}
    stage = "login"
    for frame in traceback.extract_tb(exc.__traceback__):
        if frame.name in stages:
            stage = stages[frame.name]
    code = getattr(getattr(exc, "error_code", None), "name", None)
    return f"{stage} ({code or type(exc).__name__})"


def save(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=ROOT, delete=False) as tmp:
        json.dump(value, tmp)
    os.replace(tmp.name, path)


def verify(expected, profile):
    if not expected or expected == PRIMARY or profile.get("user_id") != expected:
        raise SystemExit("Account identity mismatch. No session saved.")
    if not profile.get("is_active") or not {"NFO", "BFO"}.issubset(profile.get("exchanges") or []):
        raise SystemExit("Check account activation and NFO/BFO permissions. No session saved.")


def check_authenticator(seed):
    import pyotp
    import time
    totp = pyotp.TOTP(seed)
    for _ in range(3):
        code = getpass.getpass("Account 2 authenticator code (6 digits, local check only): ").strip()
        now = int(time.time())
        if totp.verify(code, for_time=now):
            print("Local check passed. Waiting for a fresh code before login.", flush=True)
            time.sleep(31 - now % 30)
            return
        print("No match. Check the account and enter a fresh code. No broker request sent.")
    raise SystemExit("Check the account 2 setup key and phone clock. No login attempted.")


def normalize_seed(raw):
    seed = "".join(raw.split()).upper().rstrip("=")
    try:
        if len(seed) < 16 or seed.isdigit():
            raise ValueError
        base64.b32decode(seed + "=" * (-len(seed) % 8))
    except ValueError:
        raise SystemExit("Use the authenticator setup key, not the changing OTP.") from None
    return seed


def login(values):
    mobile = values["MOBILE"]
    if len(mobile) != 10 or not mobile.isdigit():
        raise SystemExit("Enter the 10-digit mobile number without +91.")
    values["TOTP_SECRET"] = normalize_seed(values["TOTP_SECRET"])
    # Reuse the project's TOTP routine in this dedicated process. Intercept
    # its normal save so no token is written before the profile check.
    for name in list(os.environ):
        if name.startswith("UPSTOX_"):
            del os.environ[name]
    for field in FIELDS:
        if not values[field]:
            raise ValueError(field)
        os.environ["UPSTOX_" + field] = values[field]
    # The shared wrapper requires this legacy field. The SDK permits the PIN.
    os.environ["UPSTOX_PASSWORD"] = values.get("PASSWORD") or values["PIN"]
    import config
    config.DATA_DIR = str(ROOT)
    config.LOG_DIR = str(ROOT)
    config.UPSTOX_REDIRECT_URI = values["redirect"]
    from src.broker import upstox_data
    from unittest.mock import patch
    with patch.object(upstox_data, "save_token", lambda token: None):
        client = upstox_data.automated_login()
    if not client.token:
        raise ValueError("Missing token")
    response = requests.get("https://api.upstox.com/v2/user/profile",
                            headers={"Authorization": "Bearer " + client.token},
                            allow_redirects=False, timeout=15)
    response.raise_for_status()
    verify(values["ucc"], response.json()["data"])
    return dict(user_id=values["ucc"], date=upstox_data._today_iso(), access_token=client.token)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--setup", action="store_true")
    setup = parser.parse_args().setup
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if ROOT.is_symlink() or ROOT.stat().st_mode & 0o077 or ROOT.stat().st_uid != os.getuid():
        raise SystemExit("Account directory must be private.")
    path = ROOT / "credentials.json"
    if setup:
        if not os.isatty(0):
            raise SystemExit("Run setup in an interactive SSH terminal.")
        uid = input("Second Upstox UCC (profile user ID): ").strip().upper()
        if not uid.isalnum() or uid == PRIMARY:
            raise SystemExit("Use the second account UCC.")
        if path.exists() and json.loads(path.read_text())["ucc"] != uid:
            raise SystemExit("A different second account is already configured.")
        redirect = input("Registered redirect URI [https://localhost]: ").strip() or "https://localhost"
        if redirect not in ("https://localhost", "https://127.0.0.1"):
            raise SystemExit("Use the registered loopback URI.")
        values = dict(ucc=uid, redirect=redirect)
        for field in FIELDS:
            values[field] = getpass.getpass("Second account " + field + ": ").strip()
    elif path.exists():
        values = json.loads(path.read_text())
    else:
        raise SystemExit("Account 2 has not been configured. Run --setup first.")
    if not values["ucc"] or values["ucc"] == PRIMARY:
        raise SystemExit("Invalid second account.")
    logging.disable(logging.CRITICAL)
    try:
        if setup:
            check_authenticator(normalize_seed(values["TOTP_SECRET"]))
        with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            session = login(values)
    except Exception as exc:
        raise SystemExit(f"Account 2 failed at {failure(exc)}. No session saved.") from None
    if setup:
        save(path, values)
    save(ROOT / "session.json", session)
    print("Account 2 verified. NFO and BFO enabled. Login only.")


if __name__ == "__main__":
    main()
