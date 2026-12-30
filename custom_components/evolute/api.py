"""Evolute API client — direct access to app.evassist.ru."""

from __future__ import annotations

import logging
import math
import re
from typing import Any

import requests

from .const import BASE_URL, DEFAULT_TIMEOUT, LOGIN_URL, REFRESH_URL, USER_AGENT

_LOGGER = logging.getLogger(__name__)


class EvolUteAuthError(Exception):
    """Raised when a login code or session is no longer valid."""


class EvolUteAPIError(Exception):
    """General API error."""


class EvolUteRateLimitError(EvolUteAPIError):
    """Raised when the service asks the user to wait before retrying."""


class EvolUteClient:
    """Low-level HTTP client for evassist.ru."""

    def __init__(
        self,
        car_id: str = "",
        access_token: str = "",
        refresh_token: str = "",
        timeout: int = DEFAULT_TIMEOUT,
    ) -> None:
        self.car_id = car_id
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": USER_AGENT, "x-app": "web"})

    def close(self) -> None:
        """Release the HTTP session."""
        self._session.close()

    def _cookies(self) -> dict[str, str]:
        return {
            "evy-platform-access": self.access_token,
            "evy-platform-refresh": self.refresh_token,
        }

    def _request_json(
        self,
        method: str,
        url: str,
        payload: dict | None = None,
        *,
        timeout: int | None = None,
        allow_empty: bool = False,
        auth_statuses: tuple[int, ...] = (401, 403),
    ) -> Any:
        """Make a request without exposing credentials in error messages."""
        try:
            resp = self._session.request(
                method,
                url,
                cookies=self._cookies() if self.access_token else {},
                json=payload,
                timeout=timeout or self.timeout,
            )
        except requests.RequestException as exc:
            raise EvolUteAPIError("Could not connect to evassist.ru") from exc

        if resp.status_code in auth_statuses:
            raise EvolUteAuthError("Login code or session rejected")
        if resp.status_code == 429:
            raise EvolUteRateLimitError("Too many requests; try again later")
        if not resp.ok:
            raise EvolUteAPIError(f"Evolute API returned HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as exc:
            if allow_empty:
                return None
            raise EvolUteAPIError("Evolute API returned invalid JSON") from exc

    def _set_tokens(self, data: Any) -> tuple[str, str]:
        """Validate the complete pair before changing either token."""
        if not isinstance(data, dict) or any(
            not isinstance(data.get(key), str) or not data[key].strip()
            for key in ("accessToken", "refreshToken")
        ):
            raise EvolUteAPIError("Evolute API returned an invalid session")
        self.access_token, self.refresh_token = (
            data["accessToken"],
            data["refreshToken"],
        )
        # Send exactly the current pair, even when the response also set cookies.
        self._session.cookies.clear()
        return self.access_token, self.refresh_token

    def login(self, phone: str, code: str) -> tuple[str, str]:
        """Sign in with the SMS code requested on the official login page."""
        return self._set_tokens(
            self._request_json(
                "POST",
                LOGIN_URL,
                {"phone": phone, "code": code},
                auth_statuses=(400, 401, 403),
            )
        )

    def refresh_tokens(self) -> tuple[str, str]:
        """Exchange the refresh token for a new session."""
        tokens = self._set_tokens(
            self._request_json(
                "POST",
                REFRESH_URL,
                {"refreshToken": self.refresh_token},
                auth_statuses=(400, 401, 403),
            )
        )
        _LOGGER.debug("Tokens refreshed successfully")
        return tokens

    def _get(self, url: str) -> Any:
        return self._request_json("GET", url)

    def fetch_cars(self) -> list[dict]:
        """List cars in the personal account using the app's paginated API."""
        cars: list[dict] = []
        offset = 0
        while True:
            data = self._request_json(
                "POST",
                f"{BASE_URL}/car-service/car/v2/search",
                {"limit": 50, "offset": offset, "addSensors": False, "filters": []},
            )
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("rows"), list)
                or type(data.get("total")) is not int
                or data["total"] < 0
                or any(
                    not isinstance(car, dict)
                    or not isinstance(car.get("_id"), str)
                    or not car["_id"]
                    for car in data["rows"]
                )
            ):
                raise EvolUteAPIError("Evolute API returned an invalid car list")
            rows = data["rows"]
            cars.extend(rows)
            offset += len(rows)
            if offset >= data["total"]:
                return cars
            if not rows:
                raise EvolUteAPIError("Evolute API returned an incomplete car list")

    def fetch_telemetry(self, device_id: str) -> dict:
        """Fetch current telemetry by device IMEI."""
        url = f"{BASE_URL}/client-bff-service/telemetry/{device_id}"
        return self._request_json("GET", url)

    def fetch_car_info(self) -> dict:
        url = f"{BASE_URL}/car-service/car/v2/{self.car_id}"
        return self._get(url)

    def send_telemetry_command(self, device_id: str, command: str) -> str:
        """Submit once; an accepted command is not yet an executed command."""
        data = self._request_json(
            "POST",
            f"{BASE_URL}/client-bff-service/telemetry-commands",
            {"commandName": command, "imei": device_id},
        )
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("commandId"), str)
            or not data["commandId"].strip()
        ):
            raise EvolUteAPIError("Evolute API did not return a command id")
        return data["commandId"]

    def fetch_command_status(self, device_id: str) -> dict | None:
        """The endpoint returns the device's latest command, not one by UUID."""
        data = self._request_json(
            "GET",
            f"{BASE_URL}/client-bff-service/telemetry-commands/{device_id}",
            allow_empty=True,
        )
        if data is None:
            return None
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("commandId"), str)
            or not data["commandId"].strip()
            or data.get("status") not in {"pending", "delivered", "success", "error"}
        ):
            raise EvolUteAPIError("Evolute API returned an invalid command status")
        return {"commandId": data["commandId"], "status": data["status"]}


# ---------------------------------------------------------------------------
# Helpers for the new client-bff telemetry API (pure functions, no HA deps)
# ---------------------------------------------------------------------------

# Normalised keys used by the existing entities. Keeping these internal names
# preserves entity IDs; all values come from client-bff telemetry.
_TELEMETRY_ENTITY_MAP: dict[str, tuple[str, bool]] = {
    "isIgnitionOn": ("ignitionStatus", True),
    "isCentralLockingOn": ("centralLockingStatus", True),
    "isTrunkOpen": ("trunkStatus", True),
    "isParkedOn": ("isParked", False),
    "remainsBatteryMileage": ("remainsMileage", False),
    "remainsFuelMileage": ("remainsMileageFuel", False),
}

_IMEI_RE = re.compile(r"^\d{15,17}$")


def _as_int_flag(value: Any) -> int:
    """Coerce bool / \"true\" / \"1\" style values to a 0/1 int."""
    if isinstance(value, str):
        return 1 if value.strip().lower() in ("1", "true", "on") else 0
    return int(bool(value))


def _gps_number(value: Any) -> float | None:
    """Accept numeric telemetry strings, excluding flags and non-finite values."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _parse_position(sensors: dict) -> dict[str, float | int]:
    """Keep GPS measurements from the current fix, including valid zeroes."""
    lat = _gps_number(sensors.get("lat"))
    lon = _gps_number(sensors.get("lon"))
    if lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180:
        return {}
    # A pair near (0, 0) means the position is hidden or there is no fix.
    if abs(lat) <= 1e-6 and abs(lon) <= 1e-6:
        return {}

    position = {"lat": lat, "lon": lon}
    speed = _gps_number(sensors.get("speed"))
    height = _gps_number(sensors.get("height"))
    course = _gps_number(sensors.get("course"))
    sats = _gps_number(sensors.get("sats"))
    hdop = _gps_number(sensors.get("hdop"))
    if speed is not None and speed >= 0:
        position["speed"] = speed
    if height is not None:
        position["height"] = height
    if course is not None and 0 <= course <= 360:
        position["course"] = course
    if sats is not None and sats >= 0 and sats.is_integer():
        position["sats"] = int(sats)
    if hdop is not None and hdop > 0:
        position["hdop"] = hdop
    return position


def parse_telemetry(raw: Any) -> tuple[dict, dict] | None:
    """Validate + normalise a client-bff telemetry payload.

    Returns ``(sensors, position)`` on success or ``None`` for invalid telemetry.
    """
    if not isinstance(raw, dict):
        return None
    src = raw.get("sensors")
    if not isinstance(src, dict) or not src:
        return None

    sensors = dict(src)
    buttons = raw.get("buttons")
    buttons = buttons if isinstance(buttons, list) else []

    # Merge scalar meta fields from the top level (isOnline, onlineState,
    # isCarStateReady, carStateUpdatedAt, …).
    for key, value in raw.items():
        if isinstance(value, (dict, list)):
            continue
        sensors.setdefault(key, value)

    # Preserve entity keys while using the current telemetry field names.
    for new_key, (legacy_key, to_flag) in _TELEMETRY_ENTITY_MAP.items():
        if new_key in sensors and legacy_key not in sensors:
            val = sensors[new_key]
            sensors[legacy_key] = _as_int_flag(val) if to_flag else val

    # climateStatus is not exposed directly — derive it from the heating /
    # cooling button states in the same payload.
    if "climateStatus" not in sensors:
        climate_on = any(
            _as_int_flag(btn.get("status"))
            and btn.get("activateCommand") in ("heatingOn", "coolingOn")
            for btn in buttons
            if isinstance(btn, dict)
        )
        sensors["climateStatus"] = 1 if climate_on else 0

    # Keep the «Время данных» sensor and the coordinator's stale-data guard
    # working: carStateUpdatedAt is a ms unix timestamp.
    if "sensorDataTime" not in sensors and raw.get("carStateUpdatedAt"):
        sensors["sensorDataTime"] = raw["carStateUpdatedAt"]

    # Firmware version lives in the firmwareCheck object (actual = reported
    # by the device, expected = what the server wants; actual is often null).
    # The flat sensors dict carries a junk boolean "firmwareVersion", hence
    # the dedicated keys below.
    fw = raw.get("firmwareCheck")
    if isinstance(fw, dict):
        for src_key, dst_key in (
            ("actual", "firmwareActual"),
            ("expected", "firmwareExpected"),
            ("mismatch", "firmwareMismatch"),
        ):
            if fw.get(src_key) is not None:
                sensors[dst_key] = fw[src_key]
        version = fw.get("actual") or fw.get("expected")
        if version:
            sensors["firmwareVersionText"] = version

    settings = raw.get("settingsCheck")
    if isinstance(settings, dict):
        for src_key, dst_key in (
            ("actual", "settingsActual"),
            ("expected", "settingsExpected"),
            ("mismatch", "settingsMismatch"),
        ):
            if settings.get(src_key) is not None:
                sensors[dst_key] = settings[src_key]

    # These modes have separate states; climateStatus alone cannot tell which
    # stop command the dashboard should send.
    mode_keys = {
        "heatingOn": "heatingRunning",
        "coolingOn": "coolingRunning",
        "tripPreparationOn": "tripPreparationRunning",
    }
    for button in buttons:
        if not isinstance(button, dict):
            continue
        key = mode_keys.get(button.get("activateCommand"))
        if key and button.get("status") is not None:
            sensors[key] = _as_int_flag(button["status"])

    # Signal quality in percent: signalLevel is the modem CSQ value
    # (0–31, 99 = unknown/undetectable). The app renders it as
    # round(csq / 31 * 100) — e.g. 18 → 58 %, 19 → 61 %.
    try:
        csq = int(float(sensors.get("signalLevel")))
    except (TypeError, ValueError):
        csq = None
    if csq is not None and 0 <= csq <= 31:
        sensors["signalPercent"] = round(csq * 100 / 31)

    return sensors, _parse_position(sensors)


def find_device_id(*payloads: Any) -> str | None:
    """Best-effort search for the device IMEI in car information.

    The new telemetry endpoint is keyed by a 15-digit device id rather than
    the car id, and the id is not entered by the user — so we hunt for it in
    the car-info response. Preference order: keys containing
    ``imei`` → device/tbox/terminal-like keys → any bare 15–17 digit value.
    """
    by_key: list[str] = []
    by_hint: list[str] = []
    by_value: list[str] = []

    def _walk(node: Any, key: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                _walk(v, k)
        elif isinstance(node, list):
            for item in node:
                _walk(item, key)
        else:
            text = str(node)
            if not _IMEI_RE.match(text):
                return
            key_l = key.lower()
            if "imei" in key_l:
                by_key.append(text)
            elif any(h in key_l for h in ("device", "tbox", "terminal", "modem")):
                by_hint.append(text)
            else:
                by_value.append(text)

    for payload in payloads:
        _walk(payload)

    for bucket in (by_key, by_hint, by_value):
        if bucket:
            return bucket[0]
    return None
