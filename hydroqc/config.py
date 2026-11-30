"""Runtime configuration.

Every key, private ID and private URI is a parameter. Non-secret settings come
from environment variables; secrets come from Secret Manager, mounted as
environment variables by ``deploy/deploy.sh``. Public API endpoints have
defaults that can be overridden. Nothing private is hard-coded in this repo.

Behaviour parameters (RUNTIME_KEYS) can also be changed while the function is
deployed, without redeploying: put them in the Firestore document
``<STATE_COLLECTION>/settings`` (see ``tools/settings.py``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HQ_API_URL_DEFAULT = (
    "https://donnees.hydroquebec.com/api/explore/v2.1/catalog/datasets/"
    "evenements-pointe/records"
)
GOOGLE_TOKEN_URL_DEFAULT = "https://oauth2.googleapis.com/token"
NEST_API_BASE_DEFAULT = "https://smartdevicemanagement.googleapis.com/v1"
TESLA_TOKEN_URL_DEFAULT = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token"
TESLA_API_BASE_DEFAULT = "https://fleet-api.prd.na.vn.cloud.tesla.com"

TESLA_MODES = ("disabled", "fleet", "proxy")
SETBACK_MODES = ("eco", "setpoint")
PHASE_NAMES = ("notice", "preheat", "event")

# Behaviour parameters that may be overridden at runtime from Firestore.
# Secrets, private IDs, endpoints and the state collection are deploy-time only.
RUNTIME_KEYS = frozenset(
    {
        "AUTOMATION_ENABLED", "DRY_RUN", "PAUSE_UNTIL",
        "HQ_OFFER", "HQ_REFRESH_MINUTES", "TIMEZONE", "PEAK_HOURS",
        "ANCHOR_MORNING_LEAD_H", "ANCHOR_MORNING_HOURS", "ANCHOR_EVENING_LEAD_H", "ANCHOR_EVENING_HOURS",
        "PREHEAT_START", "MAX_TEMP_C", "PREHEAT_DELTA_C", "MIN_TEMP_C", "SETBACK_MODE",
        "NOTICE_SETBACK", "NOTICE_SETBACK_MAX_HOURS", "NOTICE_SKIP_PEAK_HOURS",
        "ENFORCE_PHASES", "RESTORE_C", "TOLERANCE_C", "NOTIFY_ON_NEW_EVENT",
        "NEST_ENABLED", "TESLA_MODE", "TESLA_HOLD_DURING_EVENT", "TESLA_ANCHOR_CHARGE",
        "TESLA_RESUME_GRACE_MINUTES", "TESLA_WAKE_TIMEOUT_S",
    }
)
SECRET_FIELDS = frozenset(
    {"client_secret", "refresh_token", "private_key_pem", "proxy_token", "notify_url", "notify_token"}
)


class ConfigError(ValueError):
    """A required parameter is missing or a value is invalid."""


class _Env:
    """Typed accessors over an environment mapping."""

    def __init__(self, env: Mapping[str, str]):
        self._env = env

    def get_str(self, name: str, default: str | None = None) -> str | None:
        value = str(self._env.get(name) or "").strip()
        return value or default

    def get_bool(self, name: str, default: bool) -> bool:
        value = self.get_str(name)
        if value is None:
            return default
        if value.lower() in ("1", "true", "yes", "on"):
            return True
        if value.lower() in ("0", "false", "no", "off"):
            return False
        raise ConfigError(f"{name} must be true or false, got {value!r}")

    def get_float(self, name: str, default: float | None) -> float | None:
        value = self.get_str(name)
        if value is None:
            return default
        try:
            return float(value)
        except ValueError:
            raise ConfigError(f"{name} must be a number, got {value!r}") from None

    def get_int(self, name: str, default: int) -> int:
        value = self.get_str(name)
        if value is None:
            return default
        try:
            return int(value)
        except ValueError:
            raise ConfigError(f"{name} must be an integer, got {value!r}") from None

    def get_hour_ranges(self, name: str, default: str) -> tuple[tuple[float, float], ...]:
        """Parse '06-10,16-20' (or '06:00-10:00,...') into ((6.0, 10.0), (16.0, 20.0))."""
        text = self.get_str(name, default) or ""
        ranges = []
        for part in filter(None, (p.strip() for p in text.split(","))):
            try:
                start, end = (self._hour(x) for x in part.split("-", 1))
            except ValueError:
                raise ConfigError(f"{name} must look like 06-10,16-20, got {text!r}") from None
            if not 0 <= start < end <= 24:
                raise ConfigError(f"{name}: invalid range {part!r}")
            ranges.append((start, end))
        return tuple(ranges)

    @staticmethod
    def _hour(text: str) -> float:
        text = text.strip()
        if ":" in text:
            hours, minutes = text.split(":", 1)
            return int(hours) + int(minutes) / 60
        return float(text)


@dataclass(frozen=True)
class NestConfig:
    enabled: bool
    project_id: str | None  # Device Access project ID (private)
    device_id: str | None  # thermostat device ID (private, optional: auto-discovered)
    client_id: str | None  # Google OAuth client ID
    client_secret: str | None  # secret
    refresh_token: str | None  # secret
    token_url: str
    api_base: str


@dataclass(frozen=True)
class TeslaConfig:
    mode: str  # disabled | fleet | proxy
    vin: str | None  # private
    client_id: str | None  # Tesla developer app client ID
    refresh_token: str | None  # secret, bootstrap value (rotated copies live in the state store)
    private_key_pem: str | None  # secret, EC P-256 key registered with Tesla (fleet mode)
    token_url: str
    api_base: str
    proxy_url: str | None  # private: tesla-http-proxy or a Fleet-compatible relay (proxy mode)
    proxy_token: str | None  # secret, static relay token (optional)
    wake_timeout_s: int
    hold_during_event: bool  # stop charging during peak events
    anchor_charge: bool  # start charging during the anchor window (raises the temperature adjustment)
    resume_grace_minutes: int


@dataclass(frozen=True)
class Settings:
    enabled: bool
    dry_run: bool
    pause_until: datetime | None
    hq_api_url: str
    hq_offer: str
    hq_refresh_minutes: int
    timezone: str
    peak_hours: tuple[tuple[float, float], ...]
    anchor_morning_lead_h: float
    anchor_morning_hours: float
    anchor_evening_lead_h: float
    anchor_evening_hours: float
    preheat_minutes: int | None  # None = pre-heat from the start of the anchor window
    max_temp_c: float
    preheat_delta_c: float  # 0 = heat straight to MAX_TEMP_C
    min_temp_c: float
    setback_mode: str
    notice_setback: bool
    notice_max_hours: float  # 0 = from the moment the event is announced
    notice_skip_peak: bool
    enforce_phases: frozenset[str]
    restore_c: float | None  # None = restore the setpoint saved before the event
    tolerance_c: float
    notify_on_new_event: bool
    state_collection: str
    notify_url: str | None  # secret: contains your private topic
    notify_token: str | None  # secret
    nest: NestConfig
    tesla: TeslaConfig

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, validate: bool = True) -> "Settings":
        e = _Env(os.environ if env is None else env)
        timezone = e.get_str("TIMEZONE", "America/Toronto") or "America/Toronto"
        try:
            tz = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ConfigError(f"TIMEZONE {timezone!r} is not a known time zone") from None
        settings = cls(
            enabled=e.get_bool("AUTOMATION_ENABLED", True),
            dry_run=e.get_bool("DRY_RUN", True),
            pause_until=_parse_local_datetime(e.get_str("PAUSE_UNTIL"), tz),
            hq_api_url=e.get_str("HQ_API_URL", HQ_API_URL_DEFAULT),
            hq_offer=e.get_str("HQ_OFFER", "CPC-D"),
            hq_refresh_minutes=e.get_int("HQ_REFRESH_MINUTES", 15),
            timezone=timezone,
            peak_hours=e.get_hour_ranges("PEAK_HOURS", "06-10,16-20"),
            anchor_morning_lead_h=e.get_float("ANCHOR_MORNING_LEAD_H", 5.0),
            anchor_morning_hours=e.get_float("ANCHOR_MORNING_HOURS", 3.0),
            anchor_evening_lead_h=e.get_float("ANCHOR_EVENING_LEAD_H", 4.0),
            anchor_evening_hours=e.get_float("ANCHOR_EVENING_HOURS", 2.0),
            preheat_minutes=_parse_preheat_start(e.get_str("PREHEAT_START", "anchor")),
            max_temp_c=e.get_float("MAX_TEMP_C", 23.0),
            preheat_delta_c=e.get_float("PREHEAT_DELTA_C", 0.0),
            min_temp_c=e.get_float("MIN_TEMP_C", 17.0),
            setback_mode=(e.get_str("SETBACK_MODE", "setpoint") or "setpoint").lower(),
            notice_setback=e.get_bool("NOTICE_SETBACK", True),
            notice_max_hours=e.get_float("NOTICE_SETBACK_MAX_HOURS", 0.0),
            notice_skip_peak=e.get_bool("NOTICE_SKIP_PEAK_HOURS", True),
            enforce_phases=_parse_phases(e.get_str("ENFORCE_PHASES", "preheat,event")),
            restore_c=e.get_float("RESTORE_C", None),
            tolerance_c=e.get_float("TOLERANCE_C", 0.3),
            notify_on_new_event=e.get_bool("NOTIFY_ON_NEW_EVENT", True),
            state_collection=e.get_str("STATE_COLLECTION", "hydroqc"),
            notify_url=e.get_str("NOTIFY_URL"),
            notify_token=e.get_str("NOTIFY_TOKEN"),
            nest=NestConfig(
                enabled=e.get_bool("NEST_ENABLED", True),
                project_id=e.get_str("NEST_PROJECT_ID"),
                device_id=e.get_str("NEST_DEVICE_ID"),
                client_id=e.get_str("GOOGLE_CLIENT_ID"),
                client_secret=e.get_str("GOOGLE_CLIENT_SECRET"),
                refresh_token=e.get_str("GOOGLE_REFRESH_TOKEN"),
                token_url=e.get_str("GOOGLE_TOKEN_URL", GOOGLE_TOKEN_URL_DEFAULT),
                api_base=e.get_str("NEST_API_BASE", NEST_API_BASE_DEFAULT),
            ),
            tesla=TeslaConfig(
                mode=(e.get_str("TESLA_MODE", "disabled") or "disabled").lower(),
                vin=e.get_str("TESLA_VIN"),
                client_id=e.get_str("TESLA_CLIENT_ID"),
                refresh_token=e.get_str("TESLA_REFRESH_TOKEN"),
                private_key_pem=e.get_str("TESLA_PRIVATE_KEY"),
                token_url=e.get_str("TESLA_TOKEN_URL", TESLA_TOKEN_URL_DEFAULT),
                api_base=e.get_str("TESLA_API_BASE", TESLA_API_BASE_DEFAULT),
                proxy_url=e.get_str("TESLA_PROXY_URL"),
                proxy_token=e.get_str("TESLA_PROXY_TOKEN"),
                wake_timeout_s=e.get_int("TESLA_WAKE_TIMEOUT_S", 90),
                hold_during_event=e.get_bool("TESLA_HOLD_DURING_EVENT", True),
                anchor_charge=e.get_bool("TESLA_ANCHOR_CHARGE", False),
                resume_grace_minutes=e.get_int("TESLA_RESUME_GRACE_MINUTES", 60),
            ),
        )
        if validate:
            settings.validate()
        return settings

    def validate(self) -> None:
        problems: list[str] = []

        def need(value: object, name: str, why: str) -> None:
            if not value:
                problems.append(f"{name} is required {why}")

        if self.setback_mode not in SETBACK_MODES:
            problems.append(f"SETBACK_MODE must be one of {SETBACK_MODES}")
        if self.hq_refresh_minutes < 1:
            problems.append("HQ_REFRESH_MINUTES must be at least 1")
        if not 5 <= self.min_temp_c <= 25:
            problems.append("MIN_TEMP_C must be between 5 and 25")
        if not 10 <= self.max_temp_c <= 30:
            problems.append("MAX_TEMP_C must be between 10 and 30")
        if self.min_temp_c >= self.max_temp_c:
            problems.append("MIN_TEMP_C must be lower than MAX_TEMP_C")
        if self.preheat_delta_c < 0:
            problems.append("PREHEAT_DELTA_C cannot be negative")
        if self.restore_c is not None and not 5 <= self.restore_c <= 30:
            problems.append("RESTORE_C must be between 5 and 30")
        if self.tolerance_c <= 0:
            problems.append("TOLERANCE_C must be positive")
        if self.notice_max_hours < 0:
            problems.append("NOTICE_SETBACK_MAX_HOURS cannot be negative")
        for name, lead, hours in (
            ("ANCHOR_MORNING", self.anchor_morning_lead_h, self.anchor_morning_hours),
            ("ANCHOR_EVENING", self.anchor_evening_lead_h, self.anchor_evening_hours),
        ):
            if not 0 < hours <= lead <= 24:
                problems.append(f"{name}_LEAD_H must be at least {name}_HOURS, and both between 0 and 24")
        if self.nest.enabled:
            why = "when NEST_ENABLED=true"
            need(self.nest.project_id, "NEST_PROJECT_ID", why)
            need(self.nest.client_id, "GOOGLE_CLIENT_ID", why)
            need(self.nest.client_secret, "GOOGLE_CLIENT_SECRET", why)
            need(self.nest.refresh_token, "GOOGLE_REFRESH_TOKEN", why)
        t = self.tesla
        if t.mode not in TESLA_MODES:
            problems.append(f"TESLA_MODE must be one of {TESLA_MODES}")
        elif t.mode == "fleet":
            why = "when TESLA_MODE=fleet"
            need(t.vin, "TESLA_VIN", why)
            need(t.client_id, "TESLA_CLIENT_ID", why)
            need(t.private_key_pem, "TESLA_PRIVATE_KEY", why)
        elif t.mode == "proxy":
            why = "when TESLA_MODE=proxy"
            need(t.vin, "TESLA_VIN", why)
            need(t.proxy_url, "TESLA_PROXY_URL", why)
            if not t.proxy_token:
                need(t.client_id, "TESLA_CLIENT_ID (or TESLA_PROXY_TOKEN)", why)
        if problems:
            raise ConfigError("; ".join(problems))


def _parse_local_datetime(text: str | None, tz: ZoneInfo) -> datetime | None:
    if not text:
        return None
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ConfigError(f"PAUSE_UNTIL must be a date and time like 2026-12-15T22:00, got {text!r}") from None
    return value if value.tzinfo else value.replace(tzinfo=tz)


def _parse_preheat_start(text: str | None) -> int | None:
    if not text or text.lower() == "anchor":
        return None
    try:
        minutes = int(text)
    except ValueError:
        raise ConfigError(f"PREHEAT_START must be 'anchor' or a number of minutes, got {text!r}") from None
    if not 0 <= minutes <= 600:
        raise ConfigError("PREHEAT_START minutes must be between 0 and 600")
    return minutes


def _parse_phases(text: str | None) -> frozenset[str]:
    if not text or text.lower() == "none":
        return frozenset()
    if text.lower() == "all":
        return frozenset(PHASE_NAMES)
    phases = frozenset(p.strip().lower() for p in text.split(",") if p.strip())
    unknown = phases - set(PHASE_NAMES)
    if unknown:
        raise ConfigError(f"ENFORCE_PHASES accepts {', '.join(PHASE_NAMES)}, all or none; got {', '.join(sorted(unknown))}")
    return phases


def _as_env_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def apply_runtime_overrides(
    base: Settings, env: Mapping[str, str], overrides: Mapping[str, Any] | None
) -> tuple[Settings, str | None]:
    """Merge runtime overrides (Firestore) over the deployed environment.

    Returns the effective settings and a warning. Invalid overrides are ignored
    as a whole (the deployed settings stay in force); keys that may not change
    at runtime are skipped.
    """
    overrides = {k: v for k, v in (overrides or {}).items() if not str(k).startswith("_")}
    if not overrides:
        return base, None
    skipped = sorted(k for k in overrides if k not in RUNTIME_KEYS)
    allowed = {k: _as_env_value(v) for k, v in overrides.items() if k in RUNTIME_KEYS}
    warning = f"runtime settings skipped (deploy-time only): {', '.join(skipped)}" if skipped else None
    try:
        return Settings.from_env({**env, **allowed}), warning
    except ConfigError as exc:
        return base, f"runtime settings ignored: {exc}"


def public_view(settings: Settings) -> dict[str, Any]:
    """Settings without secrets, for logs and the status endpoint."""

    def convert(obj: Any) -> Any:
        if is_dataclass(obj):
            return {f.name: convert(getattr(obj, f.name)) for f in fields(obj) if f.name not in SECRET_FIELDS}
        if isinstance(obj, (frozenset, set)):
            return sorted(obj)
        if isinstance(obj, tuple):
            return [convert(x) for x in obj]
        if isinstance(obj, datetime):
            return obj.isoformat()
        return obj

    return convert(settings)
