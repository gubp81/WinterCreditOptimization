"""Google Nest thermostat through the Smart Device Management (SDM) API.

The SDM API cannot edit the thermostat's own schedule; it sends live commands.
A manual setpoint lasts until the next change in the Nest schedule. On the Nest
Learning Thermostat (3rd gen or earlier) and the Thermostat E, manual Eco stays on
until it is turned off; on the Nest Thermostat (2020) the schedule overrides it.
The default setback is a setpoint (SETBACK_MODE=setpoint).
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .config import NestConfig
from .httpclient import request_json

THERMOSTAT_TYPE = "sdm.devices.types.THERMOSTAT"
TRAIT = "sdm.devices.traits."
COMMAND = "sdm.devices.commands."


class NestError(RuntimeError):
    pass


@dataclass(frozen=True)
class ThermostatStatus:
    mode: str | None  # HEAT, COOL, HEATCOOL or OFF
    eco: str | None  # MANUAL_ECO or OFF
    heat_c: float | None  # heat setpoint, present in HEAT and HEATCOOL modes
    ambient_c: float | None


def half_degree(value: float) -> float:
    """Nest setpoints move in 0.5 degree C steps."""
    return round(value * 2) / 2


class NestClient:
    def __init__(self, cfg: NestConfig, clock=time.time):
        self.cfg = cfg
        self._clock = clock
        self._token: str | None = None
        self._token_expiry = 0.0
        self._device_name: str | None = None

    # --- OAuth -----------------------------------------------------------
    def refresh_token(self) -> str:
        """Exchange the long-lived refresh token for a 1-hour access token."""
        data = request_json(
            "POST",
            self.cfg.token_url,
            form={
                "client_id": self.cfg.client_id or "",
                "client_secret": self.cfg.client_secret or "",
                "refresh_token": self.cfg.refresh_token or "",
                "grant_type": "refresh_token",
            },
        )
        self._token = data["access_token"]
        self._token_expiry = self._clock() + int(data.get("expires_in", 3600))
        return self._token

    def _headers(self) -> dict[str, str]:
        if not self._token or self._clock() > self._token_expiry - 60:
            self.refresh_token()
        return {"Authorization": f"Bearer {self._token}"}

    # --- Device ------------------------------------------------------------
    def device_name(self) -> str:
        if self._device_name:
            return self._device_name
        project = f"enterprises/{self.cfg.project_id}"
        if self.cfg.device_id:
            self._device_name = f"{project}/devices/{self.cfg.device_id}"
            return self._device_name
        data = request_json("GET", f"{self.cfg.api_base}/{project}/devices", headers=self._headers())
        thermostats = [d for d in data.get("devices", []) if d.get("type") == THERMOSTAT_TYPE]
        if len(thermostats) != 1:
            raise NestError(f"found {len(thermostats)} thermostats; set NEST_DEVICE_ID to choose one")
        self._device_name = thermostats[0]["name"]
        return self._device_name

    def status(self) -> ThermostatStatus:
        data = request_json("GET", f"{self.cfg.api_base}/{self.device_name()}", headers=self._headers())
        traits = data.get("traits", {})
        return ThermostatStatus(
            mode=traits.get(TRAIT + "ThermostatMode", {}).get("mode"),
            eco=traits.get(TRAIT + "ThermostatEco", {}).get("mode"),
            heat_c=traits.get(TRAIT + "ThermostatTemperatureSetpoint", {}).get("heatCelsius"),
            ambient_c=traits.get(TRAIT + "Temperature", {}).get("ambientTemperatureCelsius"),
        )

    def set_heat(self, celsius: float) -> None:
        self._execute("ThermostatTemperatureSetpoint.SetHeat", {"heatCelsius": half_degree(celsius)})

    def set_eco(self, on: bool) -> None:
        self._execute("ThermostatEco.SetMode", {"mode": "MANUAL_ECO" if on else "OFF"})

    def _execute(self, command: str, params: dict) -> None:
        request_json(
            "POST",
            f"{self.cfg.api_base}/{self.device_name()}:executeCommand",
            headers=self._headers(),
            json_body={"command": COMMAND + command, "params": params},
        )
