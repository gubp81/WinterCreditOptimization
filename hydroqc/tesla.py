"""Tesla Fleet API: token rotation, vehicle reads and charging commands.

Most Teslas only accept commands signed with Tesla's Vehicle Command Protocol
(pre-2021 Model S/X are the exception). Two ways to send them:

* ``TESLA_MODE=fleet``: commands are signed in-process with the
  `tesla-fleet-api` library and the private key registered for your Tesla
  developer app. Reads (vehicle state, charge state) are plain REST calls.
* ``TESLA_MODE=proxy``: every call goes to a Fleet-compatible endpoint that
  signs for you, such as Tesla's own ``tesla-http-proxy`` or a relay service.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from datetime import datetime, timezone
from typing import Any

from .config import TeslaConfig
from .httpclient import request_json
from .store import StateStore

TOKEN_KEY = "tesla_token"
ALLOWED_COMMANDS = ("charge_start", "charge_stop")


class TeslaError(RuntimeError):
    pass


class TeslaTokens:
    """Tesla refresh tokens are single-use: every refresh returns a new one, saved here.

    The TESLA_REFRESH_TOKEN secret only seeds the chain. Adding a new version of
    that secret (for example after the chain expired: refresh tokens last 3
    months) re-seeds it automatically.
    """

    def __init__(self, cfg: TeslaConfig, store: StateStore, clock=time.time):
        self.cfg = cfg
        self.store = store
        self.clock = clock

    def _seed_id(self) -> str | None:
        if not self.cfg.refresh_token:
            return None
        return hashlib.sha256(self.cfg.refresh_token.encode()).hexdigest()[:16]

    def access_token(self) -> str:
        saved = self.store.get(TOKEN_KEY)
        reseeded = self._seed_id() not in (None, saved.get("seed"))
        valid = float(saved.get("expires_at", 0)) - 300 > self.clock()
        if saved.get("access_token") and valid and not reseeded:
            return saved["access_token"]
        return self.refresh()["access_token"]

    def refresh(self) -> dict[str, Any]:
        saved = self.store.get(TOKEN_KEY)
        seed = self._seed_id()
        if saved.get("refresh_token") and seed in (None, saved.get("seed")):
            refresh_token = saved["refresh_token"]
        else:
            refresh_token = self.cfg.refresh_token
        if not refresh_token:
            raise TeslaError(
                "no Tesla refresh token: run tools/oauth_bootstrap.py tesla-login "
                "and store the result as TESLA_REFRESH_TOKEN"
            )
        data = request_json(
            "POST",
            self.cfg.token_url,
            form={
                "grant_type": "refresh_token",
                "client_id": self.cfg.client_id or "",
                "refresh_token": refresh_token,
            },
        )
        token = {
            "access_token": data["access_token"],
            "refresh_token": data.get("refresh_token") or refresh_token,
            "expires_at": self.clock() + int(data.get("expires_in", 3600)),
            "seed": seed or saved.get("seed"),
            "refreshed_at": datetime.now(timezone.utc).isoformat(),
        }
        self.store.set(TOKEN_KEY, token)
        return token


class TeslaClient:
    def __init__(self, cfg: TeslaConfig, tokens: TeslaTokens | None, sleep=time.sleep, clock=time.monotonic):
        self.cfg = cfg
        self.tokens = tokens
        self._sleep = sleep
        self._clock = clock
        base = cfg.proxy_url if cfg.mode == "proxy" else cfg.api_base
        self.base = (base or "").rstrip("/")

    def _bearer(self) -> str:
        if self.cfg.mode == "proxy" and self.cfg.proxy_token:
            return self.cfg.proxy_token
        if self.tokens is None:
            raise TeslaError("no Tesla credentials configured")
        return self.tokens.access_token()

    def _vehicle(self, method: str, path: str = "", **kwargs: Any) -> dict[str, Any]:
        data = request_json(
            method,
            f"{self.base}/api/1/vehicles/{self.cfg.vin}{path}",
            headers={"Authorization": f"Bearer {self._bearer()}"},
            **kwargs,
        )
        return data.get("response") or {}

    def vehicle_state(self) -> str:
        """'online', 'asleep' or 'offline'. Reading it does not wake the car."""
        return str(self._vehicle("GET").get("state", "unknown"))

    def charge_state(self) -> dict[str, Any]:
        """Only call when the car is online (a sleeping car answers HTTP 408)."""
        data = self._vehicle("GET", "/vehicle_data", params={"endpoints": "charge_state"})
        return data.get("charge_state") or {}

    def wake(self) -> None:
        self._vehicle("POST", "/wake_up")
        deadline = self._clock() + self.cfg.wake_timeout_s
        while self._clock() < deadline:
            self._sleep(5)
            if self.vehicle_state() == "online":
                return
        raise TeslaError(f"vehicle did not wake within {self.cfg.wake_timeout_s}s")

    def command(self, name: str) -> None:
        if name not in ALLOWED_COMMANDS:
            raise ValueError(f"command not allowed: {name}")
        if self.cfg.mode == "proxy":
            result = self._vehicle("POST", f"/command/{name}", json_body={})
        else:
            result = asyncio.run(self._signed(name)).get("response") or {}
        if result.get("result") is False:
            raise TeslaError(f"{name} rejected by the vehicle: {result.get('reason') or 'no reason given'}")

    async def _signed(self, name: str) -> dict[str, Any]:
        # Imported lazily: only needed in fleet mode, and keeps unit tests dependency-free.
        import aiohttp
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from tesla_fleet_api import TeslaFleetApi
        from tesla_fleet_api.exceptions import TeslaFleetError

        pem = self.cfg.private_key_pem or ""
        if "\n" not in pem:  # tolerate keys stored with literal "\n" sequences
            pem = pem.replace("\\n", "\n")
        key = serialization.load_pem_private_key(pem.encode(), password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise TeslaError("TESLA_PRIVATE_KEY must be an EC (prime256v1) private key")
        token = self._bearer()
        async with aiohttp.ClientSession() as session:
            api = TeslaFleetApi(session=session, access_token=token, server=self.base)
            api.private_key = key  # must be set before creating the signed vehicle
            vehicle = api.vehicles.createSigned(self.cfg.vin)
            try:
                return await getattr(vehicle, name)()
            except TeslaFleetError as exc:  # derives from BaseException in this library
                raise TeslaError(f"{name} failed: {type(exc).__name__}: {exc}") from None
