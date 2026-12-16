"""Exchange one FYERS redirect URL for a local access token."""
from getpass import getpass
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import hashlib
import os
import requests


def main():
    client_id = os.environ.get("FYERS_CLIENT_ID", "VI9X1PBPCK-200")
    secret = getpass("FYERS secret: ")
    redirect_url = input("Paste the complete FYERS redirect URL: ").strip()
    code = parse_qs(urlparse(redirect_url).query).get("auth_code", [None])[0]
    if not code:
        raise SystemExit("No auth_code was found in that URL")
    app_hash = hashlib.sha256(f"{client_id}:{secret}".encode()).hexdigest()
    response = requests.post(
        "https://api-t1.fyers.in/api/v3/validate-authcode",
        json={"grant_type": "authorization_code", "appIdHash": app_hash, "code": code},
        timeout=20,
    )
    data = response.json()
    token = data.get("access_token")
    if not token:
        raise SystemExit(f"FYERS error: {data.get('code')} {data.get('message')}")
    path = Path("/Users/prasanth-23564/Home2/ch1-audit/.env")
    path.write_text(f"FYERS_CLIENT_ID={client_id}\nFYERS_ACCESS_TOKEN={token}\n")
    path.chmod(0o600)
    print("Token saved successfully")


if __name__ == "__main__":
    main()
