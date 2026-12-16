"""Asynchronous HTTP Client for Changan Deepal API."""

import asyncio
import logging
import math
import time
from collections.abc import Callable
from typing import Any, Optional
import httpx

from deepal.endpoints import (
    DEFAULT_BASE_URL,
    LOGIN_SMS_CODE,
    OAUTH_TOKEN_BIND,
    GET_MY_CARS,
    GET_CAR_FULL_CONDITION,
    REMOTE_CLIMATE_CONTROL,
    REMOTE_DOOR_LOCK,
)
from deepal.exceptions import (
    DeepalAPIError,
    DeepalAuthError,
    DeepalConnectionError,
    DeepalRateLimitError,
    parse_retry_after,
)
from deepal.exchange import error_body, new_exchange_id, rest_event
from deepal.models import (
    AuthToken,
    Vehicle,
    VehicleCondition,
    BatteryCondition,
    DoorsCondition,
    ClimateCondition,
)
from deepal.timeouts import HTTP_TIMEOUT_SECONDS

logger = logging.getLogger("deepal_sdk")


def _optional_int(value: Any) -> Optional[int]:
    """Return an integer reading, or ``None`` when missing or unparsable.

    Numeric strings such as ``"85"``, ``"85.0"`` or ``"85.7"`` follow the same
    truncation as their float form; a non-finite value (``inf``, ``nan``) is
    unknown instead of an ``OverflowError`` that would abort the poll.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return int(number)


def _percentage(value: Any) -> Optional[int]:
    """Return a 0-100 percentage, or ``None`` when missing or out of range.

    The app uses a ``255`` "invalid" marker for the SDA battery. Pydantic
    rejects it for ``BatteryCondition.soc_percentage``, and a ``ValidationError``
    is not a ``DeepalError``: one impossible reading would abort the vehicle
    poll, so an impossible percentage is unknown instead.
    """
    number = _optional_int(value)
    return number if number is not None and 0 <= number <= 100 else None


def _optional_float(value: Any) -> Optional[float]:
    """Return a finite float reading, or ``None`` when missing or unparsable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _flag(value: Any) -> bool:
    """Return whether an on/off flag is set; absent or unparsable is not.

    Booleans are taken as they are and numeric strings by their value, so
    ``"0"`` reads as off instead of as a non-empty string.
    """
    if isinstance(value, bool):
        return value
    number = _optional_int(value)
    return number is not None and number != 0


def _first_present(data: dict[str, Any], *keys: str) -> Any:
    """Return the first value that is not ``None``, so a ``0`` reading stays."""
    for key in keys:
        value = data.get(key)
        if value is not None:
            return value
    return None


def _text(value: Any) -> Optional[str]:
    """Return a string for a scalar field, or ``None`` when it is unusable."""
    if value is None or isinstance(value, (dict, list, tuple)):
        return None
    return value if isinstance(value, str) else str(value)


class DeepalClient:
    """Asynchronous client to interact with Changan Deepal Connected Vehicle API."""

    def __init__(
        self,
        access_token: Optional[str] = None,
        base_url: str = DEFAULT_BASE_URL,
        httpx_client: Optional[httpx.AsyncClient] = None,
        on_exchange: Optional[Callable[[dict[str, Any]], None]] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.access_token = access_token
        self.on_exchange = on_exchange
        self._external_client = httpx_client is not None
        self._client: Optional[httpx.AsyncClient] = httpx_client
        self._client_lock = asyncio.Lock()

    @property
    def timeout(self) -> float:
        """Return the fixed HTTP timeout bound (30 seconds)."""
        return HTTP_TIMEOUT_SECONDS

    async def _http_client(self) -> httpx.AsyncClient:
        """Return the managed HTTP client, creating it outside the event loop.

        Building ``httpx.AsyncClient`` loads the certificate stores, which is
        blocking work, so it runs in a worker thread on the first request.
        """
        if self._client is None:
            async with self._client_lock:
                if self._client is None:
                    self._client = await asyncio.to_thread(
                        httpx.AsyncClient, timeout=HTTP_TIMEOUT_SECONDS
                    )
        return self._client

    def _emit_exchange(self, event: dict[str, Any]) -> None:
        """Deliver one structured exchange event to the optional callback."""
        callback = getattr(self, "on_exchange", None)
        if callback is None:
            return
        try:
            callback(event)
        except Exception:  # noqa: BLE001 - diagnostics must never break a call
            logger.exception("Deepal exchange callback failed")

    async def close(self) -> None:
        """Close the underlying HTTP client if managed internally."""
        if self._external_client or self._client is None:
            return
        if not self._client.is_closed:
            await self._client.aclose()

    async def __aenter__(self) -> "DeepalClient":
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

    def _get_headers(self, authenticated: bool = True) -> dict[str, str]:
        """Return the request headers.

        The VCS session header is only sent on authenticated requests: the
        SMS code request and the token bind never carry it.
        """
        headers = {
            "Content-Type": "application/json;charset=utf-8",
            "Timestamp": str(int(time.time())),
            "Version": "1.12.0",
            "User-Agent": "MyChangan/1.12.0 (Android; Deepal S05)",
        }
        if authenticated and self.access_token:
            # The SDA gateway authenticates with the VCS header and ignores
            # Authorization/token (verified live: without it the gateway
            # answers 40005 "X-VCS-User-Token cannot be empty").
            headers["X-VCS-User-Token"] = self.access_token
        return headers

    @staticmethod
    def _is_auth_failure(code: Any, message: str, *, authenticated: bool) -> bool:
        """Return whether an SDA business code means the session is unusable.

        ``46000`` is the gateway's expired/invalid-token code. ``40005`` is a
        generic missing-parameter code, so it only counts as an auth failure on
        an authenticated request whose message names the VCS user token.
        """
        if not authenticated:
            return False
        normalized = str(code)
        if normalized == "46000":
            return True
        lowered = message.lower().replace("_", "-")
        return normalized == "40005" and "vcs" in lowered and "token" in lowered

    async def _request(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
        json_data: Optional[dict[str, Any]] = None,
        form_data: Optional[dict[str, Any]] = None,
        auth_required: bool = True,
    ) -> dict[str, Any]:
        """Perform an HTTP request with error handling and model parsing.

        Exactly one of ``json_data`` and ``form_data`` is expected. The SDA
        login endpoints consume ``application/x-www-form-urlencoded`` bodies;
        the rest of the API uses JSON.
        """
        if auth_required and not self.access_token:
            raise DeepalAuthError("Access token is required for this operation.")

        url = f"{self.base_url}{path}" if path.startswith("/") else path
        headers = self._get_headers(authenticated=auth_required)
        is_form = form_data is not None
        payload = form_data if is_form else json_data
        body = {"data": form_data} if is_form else {"json": json_data}
        if is_form:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        method = method.upper()
        started = time.monotonic()

        exchange_id = new_exchange_id()

        def _event(event: str, **fields: Any) -> dict[str, Any]:
            return rest_event(
                event,
                "sda",
                exchange_id=exchange_id,
                method=method,
                path=path,
                url=url,
                query=params,
                request=payload,
                headers=headers,
                **fields,
            )

        try:
            http_client = await self._http_client()
            response = await http_client.request(
                method=method,
                url=url,
                params=params,
                headers=headers,
                timeout=HTTP_TIMEOUT_SECONDS,
                **body,
            )
        except httpx.RequestError as exc:
            self._emit_exchange(
                _event(
                    "error",
                    error=str(exc),
                    duration_ms=round((time.monotonic() - started) * 1000, 1),
                )
            )
            logger.error("Network error requesting %s: %s", url, exc)
            raise DeepalConnectionError(f"Failed to connect to Deepal API: {exc}") from exc

        if response.status_code == 429:
            self._emit_exchange(
                _event(
                    "response",
                    status=response.status_code,
                    response=error_body(response),
                    duration_ms=round((time.monotonic() - started) * 1000, 1),
                )
            )
            raise DeepalRateLimitError(
                "Deepal rate limit: HTTP 429.",
                status_code=429,
                retry_after=parse_retry_after(response.headers.get("Retry-After")),
            )

        if response.status_code in (401, 403):
            self._emit_exchange(
                _event(
                    "response",
                    status=response.status_code,
                    response=error_body(response),
                    duration_ms=round((time.monotonic() - started) * 1000, 1),
                )
            )
            raise DeepalAuthError("Authentication token expired or invalid.")

        try:
            data = response.json()
        except ValueError as exc:
            self._emit_exchange(
                _event(
                    "response",
                    status=response.status_code,
                    response=error_body(response),
                    error="invalid_json",
                    duration_ms=round((time.monotonic() - started) * 1000, 1),
                )
            )
            raise DeepalAPIError(
                f"Invalid JSON response: {response.text[:200]}",
                status_code=response.status_code,
            ) from exc

        self._emit_exchange(
            _event(
                "response",
                status=response.status_code,
                response=data,
                duration_ms=round((time.monotonic() - started) * 1000, 1),
            )
        )

        if not response.is_success or (isinstance(data, dict) and data.get("code") not in (0, 200, "0", "200", None)):
            body = data if isinstance(data, dict) else {}
            code = body.get("code", response.status_code)
            msg = body.get("msg") or body.get("message") or f"HTTP {response.status_code}"
            if self._is_auth_failure(
                code,
                str(msg),
                authenticated=auth_required and bool(self.access_token),
            ):
                raise DeepalAuthError(f"Authentication token expired or invalid: {msg}")
            raise DeepalAPIError(f"API Error: {msg}", status_code=response.status_code, code=code)

        return data

    async def request_sms_code(self, phone: str) -> bool:
        """Request SMS verification code for login.

        The SDA gateway requires an out-of-band captcha authorization code for
        this request, which the client does not implement; the call surfaces
        the gateway's captcha error as ``DeepalAPIError``.
        """
        payload = {"phone": phone}
        res = await self._request(
            "POST", LOGIN_SMS_CODE, form_data=payload, auth_required=False
        )
        return isinstance(res, dict) and res.get("code") in (0, 200, "0", "200")

    async def login_with_code(self, phone: str, code: str) -> AuthToken:
        """Login using phone number and SMS verification code."""
        payload = {"phone": phone, "code": code}
        data = await self._request(
            "POST", OAUTH_TOKEN_BIND, form_data=payload, auth_required=False
        )
        result_data = data.get("data") if isinstance(data, dict) else None
        if not isinstance(result_data, dict):
            result_data = {}
        token_str = _text(result_data.get("token") or result_data.get("access_token"))
        if not token_str:
            raise DeepalAuthError("Login response did not contain access token.")

        self.access_token = token_str
        return AuthToken(
            access_token=token_str,
            expires_in=_optional_int(result_data.get("expires_in")),
            user_id=_text(result_data.get("user_id")),
        )

    async def get_vehicles(self) -> list[Vehicle]:
        """Fetch list of user's registered vehicles.

        An unusable payload (a missing, non-list or non-object ``data`` value)
        returns an empty list instead of leaking ``AttributeError``/
        ``TypeError``: the coordinator keeps the current vehicles when the
        account reports none, so the next refresh recovers without touching the
        registries.
        """
        res = await self._request("GET", GET_MY_CARS)
        car_list = res.get("data", []) if isinstance(res, dict) else []
        if isinstance(car_list, dict):
            car_list = car_list.get("list", [])
        if not isinstance(car_list, list):
            car_list = []

        vehicles = []
        for c in car_list:
            if not isinstance(c, dict):
                continue
            car_id = c.get("car_id") or c.get("carId") or c.get("id")
            if not car_id:
                continue
            vehicles.append(
                Vehicle(
                    car_id=str(car_id),
                    vin=_text(c.get("vin")) or "",
                    series_name=_text(
                        c.get("series_name") or c.get("carModelName")
                    ),
                    car_name=_text(c.get("car_name") or c.get("nickName")),
                    license_plate=_text(
                        c.get("car_num") or c.get("licensePlate")
                    ),
                    thumbnail_url=_text(
                        c.get("car_pic") or c.get("thumbnailUrl")
                    ),
                )
            )
        return vehicles

    async def get_vehicle_condition(
        self, car_id: str, vin: Optional[str] = None
    ) -> VehicleCondition:
        """Fetch full telemetry condition of a vehicle (battery, doors, mileage, etc.).

        ``vin`` is accepted for call compatibility with the international client
        (the coordinator passes it for every platform) and ignored: the SDA
        condition endpoint addresses vehicles by car id.
        """
        params = {"carId": car_id}
        res = await self._request("GET", GET_CAR_FULL_CONDITION, params=params)
        # An unusable ``data`` value (null, a list, or a non-object body) reads
        # as an empty condition instead of leaking ``AttributeError``.
        raw_data = res.get("data") if isinstance(res, dict) else None
        if not isinstance(raw_data, dict):
            raw_data = {}

        # Parse telemetry parameters. The keys are chosen by presence, so a
        # ``0`` reading is kept instead of falling through to the alias.
        tot_milg_val = _optional_float(
            _first_present(raw_data, "CdcTotMilg", "total_odometer")
        )
        soc_val = _first_present(raw_data, "BatterySoc", "battery_level")
        range_val = _first_present(raw_data, "RemainingRange", "battery_range")

        battery = BatteryCondition(
            soc_percentage=_percentage(soc_val),
            remaining_range_km=_optional_int(range_val),
            charging_status=_text(raw_data.get("ChargingState")),
            charger_connected=_flag(raw_data.get("ChargerPlugged")),
        )

        # A missing lock signal keeps the model's "locked" default: the model
        # has no unknown lock state.
        locked = raw_data.get("DoorsLocked")
        doors = DoorsCondition(
            locked=True if locked is None else _flag(locked),
            driver_door_open=_flag(raw_data.get("DoorFLOpen")),
            passenger_door_open=_flag(raw_data.get("DoorFROpen")),
            rear_left_door_open=_flag(raw_data.get("DoorRLOpen")),
            rear_right_door_open=_flag(raw_data.get("DoorRROpen")),
            trunk_open=_flag(raw_data.get("TrunkOpen")),
            hood_open=_flag(raw_data.get("HoodOpen")),
        )

        climate = ClimateCondition(
            power_on=_flag(raw_data.get("AcPowerOn")),
            target_temperature_c=_optional_float(raw_data.get("AcTargetTemp")),
        )

        return VehicleCondition(
            car_id=car_id,
            vin=_text(raw_data.get("vin")) or "",
            total_odometer_km=tot_milg_val,
            battery=battery,
            doors=doors,
            climate=climate,
            last_updated_timestamp=int(time.time()),
            raw_data=raw_data,
        )

    async def set_climate_control(self, car_id: str, power_on: bool, target_temp_c: Optional[float] = None) -> bool:
        """Send remote climate control command."""
        payload = {
            "carId": car_id,
            "acPower": 1 if power_on else 0,
            "targetTemp": target_temp_c,
        }
        res = await self._request("POST", REMOTE_CLIMATE_CONTROL, json_data=payload)
        return isinstance(res, dict) and res.get("code") in (0, 200, "0", "200")

    async def set_door_lock(self, car_id: str, lock: bool) -> bool:
        """Send remote door lock/unlock command."""
        payload = {
            "carId": car_id,
            "action": "lock" if lock else "unlock",
        }
        res = await self._request("POST", REMOTE_DOOR_LOCK, json_data=payload)
        return isinstance(res, dict) and res.get("code") in (0, 200, "0", "200")
