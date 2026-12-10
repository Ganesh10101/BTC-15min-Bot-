import base64
import json
import logging
import os
import time
import uuid
from typing import Any, Dict, List, Optional, Set

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

# ==============================================================================
# 1. USER CONFIGURATION — PASTE YOUR KALSHI CREDENTIALS & SETTINGS HERE
# ==============================================================================
KALSHI_API_KEY_ID = "paste-your-api-key-uuid-here"

KALSHI_PRIVATE_KEY_PEM = """
-----BEGIN PRIVATE KEY-----
PASTE_YOUR_PRIVATE_KEY_CONTENT_HERE
-----END PRIVATE KEY-----
""".strip()

# Environment:
#   Demo: "https://external-api.demo.kalshi.co/trade-api/v2"
#   Live: "https://external-api.kalshi.com/trade-api/v2"
KALSHI_BASE_URL = "https://external-api.demo.kalshi.co/trade-api/v2"

# Trading Parameters:
SERIES_TICKER = "KXBTC15M"      # Target recurring interval series (e.g., KXBTC15M, KXETH15M)
CONTRACTS_PER_SIDE = 1          # Number of contracts to buy at $0.01
POLL_INTERVAL_SEC = 0.5         # Seconds between interval scans
# ==============================================================================


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("kalshi_fok_bot")


class KalshiV2Client:
    """Handles Ed25519 / RSA-PSS signing and V2 REST calls."""

    def __init__(self, key_id: str, base_url: str, private_key_pem: str):
        self.key_id = key_id.strip()
        self.base_url = base_url.rstrip("/")
        self.api_prefix = "/trade-api/v2"
        self.session = requests.Session()

        if not self.key_id or "paste-your" in self.key_id:
            raise ValueError("Please set your KALSHI_API_KEY_ID at the top of the script.")

        if not private_key_pem or "PASTE_YOUR" in private_key_pem:
            raise ValueError("Please paste your private key into KALSHI_PRIVATE_KEY_PEM at the top of the script.")

        key_bytes = private_key_pem.strip().encode("utf-8")
        self.private_key = serialization.load_pem_private_key(key_bytes, password=None)

    def _sign(self, timestamp_ms: str, method: str, full_path: str) -> str:
        clean_path = full_path.split("?")[0]
        message = f"{timestamp_ms}{method.upper()}{clean_path}".encode("utf-8")

        if isinstance(self.private_key, ed25519.Ed25519PrivateKey):
            sig = self.private_key.sign(message)
        elif isinstance(self.private_key, rsa.RSAPrivateKey):
            sig = self.private_key.sign(
                message,
                padding.PSS(
                    mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.MAX_LENGTH,
                ),
                hashes.SHA256(),
            )
        else:
            raise ValueError("Unsupported private key type. Must be Ed25519 or RSA.")

        return base64.b64encode(sig).decode("utf-8")

    def _headers(self, method: str, endpoint: str) -> Dict[str, str]:
        ts = str(int(time.time() * 1000))
        full_path = f"{self.api_prefix}{endpoint}"
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": self._sign(ts, method, full_path),
            "Content-Type": "application/json",
        }

    def get(self, endpoint: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = f"{self.base_url}{endpoint}"
        resp = self.session.get(
            url,
            headers=self._headers("GET", endpoint),
            params=params or {},
            timeout=10,
        )
        resp.raise_for_status()
        return resp.json()

    def post(self, endpoint: str, payload: Dict[str, Any]) -> requests.Response:
        url = f"{self.base_url}{endpoint}"
        return self.session.post(
            url,
            headers=self._headers("POST", endpoint),
            data=json.dumps(payload),
            timeout=10,
        )


class DualSideOneCentFOKBot:
    def __init__(
        self,
        client: KalshiV2Client,
        series_ticker: str,
        contracts: int = 1,
        poll_interval: float = 0.5,
        state_file: str = "filled_intervals.json",
    ):
        self.client = client
        self.series_ticker = series_ticker
        self.contracts_str = f"{contracts:.2f