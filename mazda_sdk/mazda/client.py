"""Async client for the Mazda CMA gateway (email login, telemetry and controls)."""

import asyncio
import base64
from datetime import UTC, datetime
import json
import logging
import math
import re
import secrets
import ssl
import time
from collections.abc import Callable, Iterable
from typing import Any, Optional

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from mazda.endpoints import (
    DEFAULT_MAZDA_ENVIRONMENT,
    MAZDA_CA_GET_AUTH_TOKEN,
    MAZDA_CA_GET_CAR_CONF_FUNC,
    MAZDA_CA_GET_CONN_CONF,
    MAZDA_CHARGE_ADD_PLAN,
    MAZDA_CHARGE_DELETE_PLAN,
    MAZDA_CHARGE_MODIFY_PLAN,
    MAZDA_CHARGE_PERCENTAGE,
    MAZDA_CHARGE_VALIDITY,
    MAZDA_CHECK_CONTROL_CODE,
    MAZDA_CONDITION_INQUIRY,
    MAZDA_CONTROL_AIR_CONDITIONER,
    MAZDA_CONTROL_DEFROST,
    MAZDA_CONTROL_DOORS,
    MAZDA_CONTROL_FLASHING_HONKING,
    MAZDA_CONTROL_FOTA_PLAN,
    MAZDA_CONTROL_PREFIX,
    MAZDA_CONTROL_RESULT,
    MAZDA_CONTROL_SEATS_HEAT,
    MAZDA_CONTROL_SEATS_WIND,
    MAZDA_CONTROL_STEERING_WHEEL_HEAT,
    MAZDA_CONTROL_TRUNK,
    MAZDA_CONTROL_WINDOWS,
    MAZDA_DEPARTURE_ADD_PLAN,
    MAZDA_DEPARTURE_DELETE,
    MAZDA_DEPARTURE_ENABLED,
    MAZDA_DEPARTURE_MODIFY_PLAN,
    MAZDA_DEPARTURE_PLAN_LIST,
    MAZDA_DEPARTURE_VALIDITY,
    MAZDA_GET_FUNCTION_CONFIG,
    MAZDA_GET_MY_CARS,
    MAZDA_GET_MY_CARS_FALLBACK,
    MAZDA_GET_SERIAL_NO,
    MAZDA_GET_SECURITY_CODE_STATUS,
    MAZDA_GET_VEHICLE_CONDITION,
    MAZDA_HEATING_PLAN_ADD,
    MAZDA_HEATING_PLAN_AVAILABILITY,
    MAZDA_HEATING_PLAN_LIST,
    MAZDA_HEATING_PLAN_REMOVE,
    MAZDA_HEATING_PLAN_UPDATE,
    MAZDA_LOGIN_BY_EMAIL_CODE,
    MAZDA_LOGIN_BY_EMAIL_CODE_V2,
    MAZDA_LOGIN_BY_EMAIL_PASSWORD,
    MAZDA_LOGIN_BY_EMAIL_PASSWORD_V2,
    MAZDA_LOGOUT,
    MAZDA_REFRESH_TOKEN,
    MAZDA_SEND_EMAIL_CODE,
    MAZDA_SEND_DEVICE_CODE,
    MAZDA_VERIFY_DEVICE_CODE,
    REQUEST_ENCRYPTION_PUBLIC_KEY,
    get_mazda_environment,
)
from mazda.exceptions import (
    MazdaAPIError,
    MazdaAuthError,
    MazdaCommandAuthError,
    MazdaCommandNotReady,
    MazdaConnectionError,
    MazdaError,
    MazdaPinError,
    MazdaRateLimitError,
    parse_retry_after,
)
from mazda.redact import is_sensitive_key, redact_for_log, redact_text, safe_headers
from mazda.models import (
    AuthToken,
    BatteryCondition,
    BatteryPreheatPlan,
    ClimateCondition,
    CommandResult,
    CommandResultStatus,
    DoorsCondition,
    FuelCondition,
    LampsCondition,
    RawCommandResult,
    SeatsCondition,
    SeatStatus,
    TiresCondition,
    TireStatus,
    Vehicle,
    VehicleCapabilities,
    VehicleCondition,
    WindowsCondition,
)
from mazda.mqtt_live import (
    MazdaLiveReport,
    MazdaLiveStatus,
    MazdaLiveTelemetry,
    live_mqtt_device,
)
from mazda.mqtt import (
    BATTERY_CHARGE_STATUS_LABELS,
    CHARGE_TIME_SENTINEL,
    MQTT_CONNACK_REASONS,
    MQTT_DEFAULT_KEEPALIVE,
    MQTT_SERVICE_CODES,
    aes_cbc_decrypt,
    basic_identifiers,
    build_connect_packet,
    build_disconnect_packet,
    build_puback_packet,
    build_publish_packet,
    build_subscribe_packet,
    charge_currents,
    charge_gun_flags,
    clean_charge_current_magnitude,
    condition_request_payload,
    config_mqtt_identity,
    login_request_payload,
    new_request_id,
    normalize_mqtt_params,
    observation_millis,
    parse_connack,
    parse_publish,
    parse_suback,
    read_packet,
    read_packet_with_keepalive,
    resolve_mqtt_topics,
    secret_from_login_payload,
    unmapped_mqtt_keys,
)

logger = logging.getLogger("mazda_sdk")

MAZDA_CLIENT_PROFILE = "reference"
MAZDA_CLIENT_PROFILES = ("reference", "apk")
MAZDA_APP_TYPE = "IOS"
MAZDA_APP_VERSION = "V1.2.3"
MAZDA_DEVICE_TYPE = "iPhone"
MAZDA_OS_VERSION = "18.0.0"
MAZDA_USER_AGENT = (
    "overseas/1.2.3 (com.mazda.mazda6e; build:1; iOS 18.0.0) Alamofire/5.5.0"
)
MAZDA_REFERENCE_APP_ID = "cma"
MAZDA_APK_APP_ID = "com.cma.mazda.eu"
MAZDA_APK_APP_TYPE = "Android"
MAZDA_APK_APP_VERSION = "V1.2.0"
MAZDA_APK_DEVICE_TYPE = "samsung"
MAZDA_APK_OS_VERSION = "9"
MAZDA_APK_USER_AGENT = "okhttp/4.12.0"
DEFAULT_DEVICE_NAME = "Mazda SDK"
DEFAULT_COUNTRY = "GB"
DEFAULT_LANGUAGE = "en_US"

# Flash/honk action codes (CarContrlConfig.java:12,84-86).
FLASH_HONK_OFF = 0
FLASH_HONK_FLASH = 1
FLASH_HONK_BEE = 2
FLASH_HONK_FLASH_BEE = 3

# Signing canonical source policy; see docs/intl-api.md section 7.1.
SIGNING_POLICY_APP = "app"
SIGNING_POLICY_LEGACY = "legacy"
SIGNING_POLICIES = (SIGNING_POLICY_APP, SIGNING_POLICY_LEGACY)
APP_SIGN_EXCLUDED_KEYS = {"sign", "class", "command"}

# Gateway kick-out codes the app treats as session failures
# (CaErrorCode.java:10-27). Compared as strings so numeric codes match too.
_AUTH_ERROR_CODES = {
    "APP_1_1_02_003",
    "APP_1_1_02_004",
    "APP_1_1_02_005",
    "APP_1_1_02_006",
    "CAC_1_1_01_045",
    "46000",
}

# App session refresh windows: a static LastGetRefreshTokenTime guarded by a lock
# (RefreshTokenInterceptor.java:14-21) with tokenExpireTime = 1800000 for the
# international session (RefreshTokenInterceptorKt.java:9-10) and 55 minutes for
# car control (RefreshTokenIntercetorKt.java:10). The car-control window guards a
# module the SDK does not model yet; it is recorded for the planned
# remote-command change.
MAZDA_REFRESH_THROTTLE_SECONDS = 1800.0
CAR_CONTROL_REFRESH_THROTTLE_SECONDS = 3300.0

# Account MQTT auth-token reuse window; the CA gateway token is account level, so
# a refresh cycle with several vehicles asks for it once.
MAZDA_MQTT_TOKEN_TTL_SECONDS = 60.0


def _is_auth_failure(code: Any, message: Any = None) -> bool:
    """Return whether an API failure is an invalidated/expired session.

    Some gateway rejections carry no recognised code and only say that the
    token was invalidated; those become auth failures so the coordinator can
    refresh once. A command ``rcToken`` wording is handled by the command flow
    and is never treated as a session failure.
    """
    lowered = str(message or "").lower()
    if "rctoken" in lowered:
        return False
    code_str = str(code)
    return (
        "AUTH" in code_str.upper()
        or code_str.startswith("401")
        or code_str in _AUTH_ERROR_CODES
        or ("token" in lowered and any(
            marker in lowered for marker in ("invalid", "expired", "caduc")
        ))
    )


class _RejectedControlToken(MazdaAPIError):
    """The gateway rejected the control token before forwarding the command."""


def _is_control_token_rejection(message: Any) -> bool:
    if not isinstance(message, str):
        return False
    return re.fullmatch(
        r"(?:rctoken\s+(?:is\s+|has\s+)?(?:invalid|invalidated|expired)"
        r"|(?:invalid|expired)\s+rctoken)[.!]?",
        message.strip(),
        re.IGNORECASE,
    ) is not None



def _path_value(data: Any, path: tuple[Any, ...]) -> Any:
    value: Any = data
    for key in path:
        if isinstance(key, int):
            if not isinstance(value, list) or len(value) <= key:
                return None
            value = value[key]
            continue
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_bool(value: Any) -> bool:
    """Return a tolerant boolean for gateway flags."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return False


def _as_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _humidity_percent(value: Any) -> Optional[float]:
    """Return the cabin humidity as a percentage.

    The API reports ``insideHumidity`` as a fixed-point integer from 0 to 1000
    with one implied decimal: ``453`` means 45.3 %. Values outside that range,
    or non-numeric values, are unknown.
    """
    humidity = _as_float(value)
    if humidity is None or not 0 <= humidity <= 1000:
        return None
    return round(humidity / 10, 1)


def _fuel_range_km(fuel: dict[str, Any]) -> Optional[int]:
    """Return the fuel remaining range, preferring the EU WLTC standard.

    ``remainingRange`` is the unit-agnostic key the MQTT normalization emits for
    ``remainedOilMile``; the REST payload carries the standard suffixes instead.
    """
    for key in (
        "remainingRange",
        "fuelWltcRemainingMileage",
        "fuelNedcRemainingMileage",
        "fuelCltcRemainingMileage",
        "fuelSumRemainingMileage",
    ):
        value = _as_int(fuel.get(key))
        if value is not None:
            return value
    return None


VEHICLE_STATE_LABELS = {1: "driving", 2: "parked"}
POWER_STATE_LABELS = {0: "off", 1: "accessory", 2: "on"}
CHARGE_STATE_LABELS = {
    0: "not_charging",
    1: "ac_connected",
    2: "dc_connected",
    3: "ac_charging",
    4: "dc_charging",
    5: "charge_stopped",
}
# The REST Mazda app observed by the live reference reports a different charge
# enum (0/4/6/7). Keep the CMA states as a fallback so both payload families
# expose a label.
CHARGE_REST_STATE_LABELS = {
    0: "not_charging",
    4: "completed",
    6: "charging",
    7: "paused",
}


def _flag(value: Any) -> Optional[bool]:
    """Interpret a 0/1 telemetry flag; an absent value stays unknown."""
    if value is None or isinstance(value, bool):
        return value
    parsed = _as_int(value)
    return None if parsed is None else parsed != 0


def _charge_plan_enabled(charge_plan: dict[str, Any]) -> bool:
    """Return whether the charge schedule of a plan entry is enabled.

    The live 6e toggles the schedule with the plan ``isValid`` flag through
    ``charge/validity`` while ``startSwitch``/``endSwitch`` stay ``1``, so the
    flag wins when present; the switch pair remains the fallback for payloads
    without it.
    """
    valid = charge_plan.get("isValid")
    if valid is not None:
        return bool(_as_int(valid))
    return charge_plan.get("startSwitch") == 1 and charge_plan.get("endSwitch") == 1


class MazdaClient:
    """Asynchronous client for the Mazda CMA gateway."""

    def __init__(
        self,
        country: str = DEFAULT_COUNTRY,
        language: str = DEFAULT_LANGUAGE,
        app_version: Optional[str] = None,
        app_type: Optional[str] = None,
        device_type: Optional[str] = None,
        os_version: Optional[str] = None,
        tsp_token_source: str = "access",
        environment: str = DEFAULT_MAZDA_ENVIRONMENT,
        mqtt_config_fallback: bool = True,
        mqtt_config_ttl: float = 660.0,
        mqtt_token_ttl: float = MAZDA_MQTT_TOKEN_TTL_SECONDS,
        mqtt_client_id: Optional[str] = None,
        mqtt_username: Optional[str] = None,
        mqtt_keepalive: float = MQTT_DEFAULT_KEEPALIVE,
        mqtt_clean_start: bool = True,
        mqtt_tls_insecure: bool = False,
        mqtt_connection_factory: Optional[Any] = None,
        device_id: Optional[str] = None,
        private_key_pem: Optional[str] = None,
        public_key: Optional[str] = None,
        base_url: Optional[str] = None,
        ca_base_url: Optional[str] = None,
        timeout: float = 15.0,
        enable_api_logging: bool = False,
        signing_policy: str = SIGNING_POLICY_APP,
        httpx_client: Optional[httpx.AsyncClient] = None,
        device_name: str = DEFAULT_DEVICE_NAME,
        device_model: Optional[str] = None,
        app_id: Optional[str] = None,
        user_agent: Optional[str] = None,
        client_profile: str = MAZDA_CLIENT_PROFILE,
    ):
        if client_profile not in MAZDA_CLIENT_PROFILES:
            supported = ", ".join(MAZDA_CLIENT_PROFILES)
            raise ValueError(
                f"Unknown client profile {client_profile!r}; supported: {supported}."
            )
        if signing_policy not in SIGNING_POLICIES:
            supported = ", ".join(SIGNING_POLICIES)
            raise ValueError(
                f"Unknown signing policy {signing_policy!r}; supported: {supported}."
            )
        environment_config = get_mazda_environment(environment)
        self.client_profile = client_profile
        reference = client_profile == "reference"
        self.country = country
        self.language = language
        self.app_version = app_version or (
            MAZDA_APP_VERSION if reference else MAZDA_APK_APP_VERSION
        )
        self.app_type = app_type or (
            MAZDA_APP_TYPE if reference else MAZDA_APK_APP_TYPE
        )
        self.device_type = device_type or (
            MAZDA_DEVICE_TYPE if reference else MAZDA_APK_DEVICE_TYPE
        )
        self.os_version = os_version or (
            MAZDA_OS_VERSION if reference else MAZDA_APK_OS_VERSION
        )
        self.user_agent = user_agent or (
            MAZDA_USER_AGENT if reference else MAZDA_APK_USER_AGENT
        )
        self.tsp_token_source = tsp_token_source
        self.environment = environment_config.id
        self.app_id = app_id or (
            MAZDA_REFERENCE_APP_ID if reference else environment_config.app_id
        )
        self._gateway_prefix = environment_config.gateway_prefix
        self.mqtt_config_fallback = mqtt_config_fallback
        self.mqtt_config_ttl = mqtt_config_ttl
        self._mqtt_config_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self.mqtt_token_ttl = mqtt_token_ttl
        self._mqtt_token: Optional[str] = None
        self._mqtt_token_expires_at: float = 0.0
        self.mqtt_client_id = mqtt_client_id
        self.mqtt_username = mqtt_username
        self.mqtt_keepalive = mqtt_keepalive
        self.mqtt_clean_start = mqtt_clean_start
        self.mqtt_tls_insecure = mqtt_tls_insecure
        self.mqtt_connection_factory = mqtt_connection_factory
        self.device_id = device_id or secrets.token_hex(16)
        self.device_name = device_name
        self.device_model = device_model or device_name
        self.base_url = (base_url or environment_config.base_url).rstrip("/")
        self.ca_base_url = (ca_base_url or environment_config.ca_base_url).rstrip("/")
        self.timeout = timeout
        self.enable_api_logging = enable_api_logging
        self.signing_policy = signing_policy
        self.access_token: Optional[str] = None
        self.refresh_token: Optional[str] = None
        self.cac_token: Optional[str] = None
        self.access_token_expires_at: Optional[int] = None
        self.user_id: Optional[str] = None
        self.ca_user_id: Optional[str] = None
        self.cac_user_id: Optional[str] = None
        self.control_pin: Optional[str] = None
        self.rc_token: Optional[str] = None
        self.email_verify = False
        self.public_key: Optional[str] = public_key
        self.private_key_pem: Optional[str] = private_key_pem
        self._external_client = httpx_client is not None
        self._client: Optional[httpx.AsyncClient] = httpx_client
        self._client_lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()
        self._session_generation = 0
        self._last_refresh_attempt_at: Optional[float] = None
        self._refresh_attempt_sequence = 0
        self._refresh_attempt_error: Optional[BaseException] = None

    async def _http_client(self) -> httpx.AsyncClient:
        """Return the managed HTTP client, creating it outside the event loop."""
        if self._client is None:
            async with self._client_lock:
                if self._client is None:
                    self._client = await asyncio.to_thread(
                        httpx.AsyncClient, timeout=self.timeout
                    )
        return self._client

    async def close(self) -> None:
        """Close the underlying HTTP client if managed internally."""
        if self._external_client or self._client is None:
            return
        if not self._client.is_closed:
            await self._client.aclose()

    async def __aenter__(self) -> "MazdaClient":
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

    @staticmethod
    def _public_body(public_key: rsa.RSAPublicKey) -> str:
        """Render an RSA public key as the app ``pubKey`` body."""
        public_pem = public_key.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()
        return "\n".join(
            line
            for line in public_pem.splitlines()
            if "BEGIN" not in line and "END" not in line
        ) + "\n"

    @staticmethod
    def generate_login_keypair() -> tuple[str, str]:
        """Generate the RSA keypair used for the login pubKey field."""
        key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        private_pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
        return private_pem, MazdaClient._public_body(key.public_key())

    @staticmethod
    def public_key_body_from_private(private_key_pem: str) -> str:
        """Derive the app ``pubKey`` body from a stored login private PEM."""
        private_key = serialization.load_pem_private_key(
            private_key_pem.encode(), password=None
        )
        return MazdaClient._public_body(private_key.public_key())

    def set_login_keypair(
        self, private_key_pem: str, public_key: Optional[str] = None
    ) -> str:
        """Restore the persisted login keypair on this client.

        Stores the private PEM and resolves the app ``pubKey`` body: the
        provided public key when given, otherwise the public key derived from
        the private PEM. Returns the resolved public key body.
        """
        if not private_key_pem:
            raise ValueError("private_key_pem is required.")
        self.private_key_pem = private_key_pem
        self.public_key = public_key or self.public_key_body_from_private(
            private_key_pem
        )
        return self.public_key

    @staticmethod
    def encrypt_request_value(value: str) -> str:
        """Encrypt a sensitive value with the app RSA public key (PKCS#1 v1.5)."""
        public_key = serialization.load_der_public_key(
            base64.b64decode(REQUEST_ENCRYPTION_PUBLIC_KEY)
        )
        ciphertext = public_key.encrypt(value.encode(), padding.PKCS1v15())
        return base64.b64encode(ciphertext).decode()

    def _get_headers(self) -> dict[str, str]:
        headers = {
            "appid": self.app_id,
            "language": self.language,
            "appversion": self.app_version,
            "apptype": self.app_type,
            "devicetype": self.device_type,
            "deviceid": self.device_id,
            "accept-language": self.language,
            "content-type": "application/json; charset=UTF-8",
            "user-agent": self.user_agent,
        }
        if self.client_profile == "apk":
            headers["selectcountry"] = self.country
            headers["x-os-version"] = self.os_version
        if self.access_token:
            headers["authorization"] = self._authorization_value()
            tsp_value = {
                "access": self.access_token,
                "cac": self.cac_token,
                "cac_user_id": self.cac_user_id,
                "ca_user_id": self.ca_user_id,
            }.get(self.tsp_token_source, self.access_token)
            if tsp_value:
                headers["X-Tsp-User-Token"] = tsp_value
                headers["X-VCS-User-Token"] = tsp_value
        return headers

    def _authorization_value(self) -> str:
        if self.cac_token and "|" not in self.access_token:
            return f"{self.access_token}|{self.cac_token}"
        return self.access_token

    async def _request(
        self,
        path: str,
        json_data: Optional[dict[str, Any]] = None,
        auth_required: bool = False,
        base_url: Optional[str] = None,
        header_overrides: Optional[dict[str, str]] = None,
        *,
        sensitive_values: tuple[str, ...] = (),
    ) -> Any:
        """Perform an HTTP request against the Mazda gateway."""
        if auth_required and not self.access_token:
            raise MazdaAuthError("Access token is required for this operation.")

        url = f"{base_url or self.base_url}{path}" if path.startswith("/") else path
        operation = path if path.startswith("/") else "absolute URL"
        body = json.dumps(json_data or {}, separators=(",", ":"), ensure_ascii=False)
        request_session = (self.access_token, self.cac_token)
        headers = self._get_headers()
        headers.update(header_overrides or {})
        known_secrets = (
            *sensitive_values,
            self.access_token,
            self.refresh_token,
            self.cac_token,
            self.rc_token,
            self.control_pin,
            self.user_id,
            self.device_id,
            self.ca_user_id,
            self.cac_user_id,
            *(value for key, value in (json_data or {}).items() if is_sensitive_key(key)),
        )
        if self.enable_api_logging:
            logger.warning(
                "Mazda API request path=%s headers=%s payload=%s",
                operation,
                safe_headers(headers),
                redact_for_log(json_data or {}),
            )

        try:
            http_client = await self._http_client()
            response = await http_client.request(
                method="POST",
                url=url,
                content=body,
                headers=headers,
                timeout=self.timeout,
            )
        except httpx.RequestError as exc:
            logger.error("Network error requesting %s: %s", operation, type(exc).__name__)
            raise MazdaConnectionError(
                f"Failed to connect to Mazda API ({type(exc).__name__})."
            ) from None

        try:
            payload = response.json()
        except ValueError:
            payload = None

        status = response.status_code
        envelope = payload if isinstance(payload, dict) else {}
        code = envelope.get("code")
        code = code if isinstance(code, (str, int)) else None
        if isinstance(code, str):
            code = redact_text(code, known_secrets)
        message = envelope.get("msg") or envelope.get("message")
        message = message if isinstance(message, str) else None
        safe_message = redact_text(message, known_secrets) if message else f"HTTP {status}"
        detail = f"{code} {safe_message}" if code is not None else safe_message

        if self.enable_api_logging:
            logger.warning(
                "Mazda API response path=%s status=%s body=%s",
                operation,
                status,
                redact_for_log(envelope, secrets=known_secrets)
                if isinstance(payload, dict) else "<unusable body>",
            )

        if status == 429 or code in ("CAC_1_1_01_033", "HW_1_1_01_047"):
            if code == "HW_1_1_01_047":
                detail = (
                    f"Too many control-code attempts ({code}); wait for the lockout "
                    "to expire or reset the PIN in the Mazda app."
                )
            raise MazdaRateLimitError(
                f"Mazda rate limit: {detail}",
                status_code=status,
                code=code,
                retry_after=parse_retry_after(response.headers.get("Retry-After")),
            )

        # A server error does not prove a mutation was rejected, even if its
        # body resembles an authentication error from an upstream gateway.
        if status >= 500:
            raise MazdaAPIError(f"API Error: {detail}", status_code=status, code=code)

        if envelope.get("success") is not True or not response.is_success:
            if _is_control_token_rejection(message):
                raise _RejectedControlToken(
                    f"Remote control token rejected: {detail}", status_code=status, code=code
                )
            if code in ("HW_1_1_01_073", "HW_1_1_01_074"):
                state = (
                    "the control code expired"
                    if code == "HW_1_1_01_073"
                    else "no control code is set"
                )
                raise MazdaCommandAuthError(
                    f"Remote control unavailable: {state}. Set or reset the PIN in the Mazda app."
                    f" Gateway response: {detail}",
                    status_code=status,
                    code=code,
                )
            if code == "COMMON_1_1_01_001" and path.endswith("/serial-no/get"):
                raise MazdaCommandAuthError(
                    "Remote command signing was rejected; log in again to register "
                    f"a new command-signing key. Gateway response: {detail}",
                    status_code=status,
                    code=code,
                )
            if "rctoken" in (message or "").lower():
                raise MazdaCommandAuthError(
                    f"Remote control authorization failed: {detail}", status_code=status, code=code
                )
            if status in (401, 403) or _is_auth_failure(code, message):
                error = MazdaAuthError(
                    f"Authentication failed: {detail}", status_code=status, code=code
                )
                error._request_session = request_session
                raise error

        if not isinstance(payload, dict):
            raise MazdaAPIError(f"Invalid Mazda response (HTTP {status}).", status_code=status)
        if payload.get("success") is False or not response.is_success:
            error = MazdaAPIError(f"API Error: {detail}", status_code=status, code=code)
            error._request_session = request_session
            raise error
        return payload.get("data")

    def _ensure_pub_key(self, pub_key: Optional[str] = None) -> str:
        """Resolve the login ``pubKey`` without replacing stored key material.

        Order: the caller-provided key for this login, the client's public key,
        the public key derived from a stored private key, and only then a new
        keypair. A stored private key is never replaced while only the public
        half is missing.
        """
        if pub_key:
            return pub_key
        if self.public_key:
            return self.public_key
        if self.private_key_pem:
            self.public_key = self.public_key_body_from_private(self.private_key_pem)
            return self.public_key
        self.private_key_pem, self.public_key = self.generate_login_keypair()
        return self.public_key

    def _store_tokens(self, data: Any) -> AuthToken:
        if not isinstance(data, dict) or not data.get("token"):
            raise MazdaAuthError("Login response did not contain an access token.")

        self._reset_session_caches()
        self.access_token = str(data["token"])
        self.refresh_token = data.get("refreshToken")
        self.cac_token = data.get("cacToken")
        self.access_token_expires_at = self._jwt_expiry(self.access_token)
        self.user_id = data.get("userId")
        self.ca_user_id = data.get("caUserId")
        self.cac_user_id = data.get("cacUserId")
        self.email_verify = _as_bool(data.get("emailVerify"))
        self._log_session_fields()

        return AuthToken(
            access_token=self.access_token,
            refresh_token=self.refresh_token,
            cac_token=self.cac_token,
            ca_user_id=self.ca_user_id,
            cac_user_id=self.cac_user_id,
            user_id=self.user_id,
            email_verify=self.email_verify,
        )

    def _log_session_fields(self) -> None:
        """Log which session fields are present, never their values."""
        logger.warning(
            "Mazda session fields present: token=%s refreshToken=%s cacToken=%s "
            "userId=%s caUserId=%s cacUserId=%s",
            bool(self.access_token),
            bool(self.refresh_token),
            bool(self.cac_token),
            bool(self.user_id),
            bool(self.ca_user_id),
            bool(self.cac_user_id),
        )

    def _current_auth_token(self) -> AuthToken:
        """Return the current session as an ``AuthToken``.

        Omitted fields keep the previous value; ``user_id`` is included so a
        refresh response without ``userId`` does not drop the stored one.
        """
        return AuthToken(
            access_token=self.access_token or "",
            refresh_token=self.refresh_token,
            cac_token=self.cac_token,
            ca_user_id=self.ca_user_id,
            cac_user_id=self.cac_user_id,
            user_id=self.user_id,
            email_verify=self.email_verify,
        )

    def _refresh_is_throttled(self) -> bool:
        """Return whether the last automatic attempt is inside the app window."""
        if self._last_refresh_attempt_at is None:
            return False
        elapsed = time.monotonic() - self._last_refresh_attempt_at
        return elapsed < MAZDA_REFRESH_THROTTLE_SECONDS

    async def request_email_code(self, email: str) -> None:
        """Request an email login verification code."""
        await self._request(
            MAZDA_SEND_EMAIL_CODE,
            json_data={
                "type": "0",
                "email": self.encrypt_request_value(email),
            },
        )

    async def login_with_email_code(
        self,
        email: str,
        code: str,
        sales_country: Optional[str] = None,
        pub_key: Optional[str] = None,
        use_v2: bool = False,
    ) -> AuthToken:
        """Login with an email verification code and return the account tokens.

        ``use_v2`` targets the newer ``/v2`` route the app uses in recent
        builds; the request body is the same in both variants.
        """
        data = await self._request(
            MAZDA_LOGIN_BY_EMAIL_CODE_V2 if use_v2 else MAZDA_LOGIN_BY_EMAIL_CODE,
            json_data={
                "authCode": code,
                "salesCountry": sales_country or self.country,
                "email": self.encrypt_request_value(email),
                "pubKey": self._ensure_pub_key(pub_key),
            },
        )
        return self._store_tokens(data)

    async def login_with_email_password(
        self,
        email: str,
        password: str,
        sales_country: Optional[str] = None,
        pub_key: Optional[str] = None,
        use_v2: bool = True,
    ) -> AuthToken:
        """Log in with an email and password and return the account tokens.

        The v2 route is the default: it sends the app ``loginTime`` field and
        omits ``salesCountry``, matching the live-tested app flow. ``use_v2``
        can be turned off for the v1 fallback, which keeps ``salesCountry`` and
        has no ``loginTime``. The email and password are RSA-encrypted with the
        app public key in both variants.
        """
        body: dict[str, Any] = {
            "email": self.encrypt_request_value(email),
            "password": self.encrypt_request_value(password),
            "pubKey": self._ensure_pub_key(pub_key),
        }
        if use_v2:
            body["loginTime"] = str(int(time.time()))
        else:
            body["salesCountry"] = sales_country or self.country
        data = await self._request(
            MAZDA_LOGIN_BY_EMAIL_PASSWORD_V2 if use_v2 else MAZDA_LOGIN_BY_EMAIL_PASSWORD,
            json_data=body,
        )
        return self._store_tokens(data)

    async def request_device_code(self, email: str) -> None:
        """Ask the backend to email the code for an unknown device.

        The login response carries ``emailVerify: true`` when the gateway does
        not trust this ``deviceid`` yet. The app then sends this code request
        and confirms the received code with ``verify_device_code``.
        """
        await self._request(
            MAZDA_SEND_DEVICE_CODE,
            json_data={
                "email": self.encrypt_request_value(email),
                "deviceName": self.device_name,
                "loginTime": str(int(time.time())),
                "type": "1",
            },
        )

    async def verify_device_code(
        self, email: str, code: str, device_model: Optional[str] = None
    ) -> None:
        """Confirm the new-device email code and clear the pending state."""
        result = await self._request(
            MAZDA_VERIFY_DEVICE_CODE,
            json_data={
                "authCode": code.strip(),
                "email": self.encrypt_request_value(email),
                "deviceName": self.device_name,
                "deviceModel": device_model or self.device_model,
                "lastLoginTime": str(int(time.time())),
                "type": "3",
            },
        )
        if not _as_bool(result):
            raise MazdaAPIError("Device verification code was not accepted.")
        self.email_verify = False

    async def logout(self) -> None:
        """Terminate the session (experiment E14, unverified response).

        Posts to ``MAZDA_LOGOUT`` with the session headers and clears the local
        access, refresh, CAC and control tokens afterwards, even when the
        remote call fails. Does nothing without an access token.
        """
        if not self.access_token:
            return
        generation = self._session_generation
        try:
            await self._request(MAZDA_LOGOUT, json_data={}, auth_required=True)
        except MazdaError as exc:
            logger.warning(
                "Mazda logout failed (%s); clearing the local session anyway", exc
            )
        finally:
            if generation == self._session_generation:
                self._reset_session_caches()
                self.access_token = None
                self.refresh_token = None
                self.cac_token = None
                self.access_token_expires_at = None
                self.user_id = None
                self.ca_user_id = None
                self.cac_user_id = None
                self.email_verify = False

    def _reset_session_caches(self) -> None:
        """Invalidate credentials and refresh work from a previous login."""
        self._session_generation += 1
        self.rc_token = None
        self._invalidate_mqtt_token()
        self._invalidate_mqtt_config()
        self._last_refresh_attempt_at = None
        self._refresh_attempt_error = None

    def _require_session_generation(
        self, generation: int, error_type: type[MazdaAuthError] = MazdaAuthError
    ) -> None:
        if generation != self._session_generation:
            raise error_type("The Mazda session changed during the request.")

    @staticmethod
    def _jwt_expiry(token: Optional[str]) -> Optional[int]:
        """Return the ``exp`` claim of a JWT access token, if present."""
        if not token or token.count(".") < 2:
            return None
        try:
            payload_b64 = token.split(".")[1]
            payload_b64 += "=" * (-len(payload_b64) % 4)
            payload = json.loads(base64.urlsafe_b64decode(payload_b64))
            exp = payload.get("exp")
            return int(exp) if exp is not None else None
        except (ValueError, TypeError):
            return None

    def access_token_expires_soon(self, margin_seconds: int = 300) -> bool:
        """Return whether the access token expires within the margin."""
        if self.access_token_expires_at is None and self.access_token:
            self.access_token_expires_at = self._jwt_expiry(self.access_token)
        if self.access_token_expires_at is None:
            return False
        return time.time() >= self.access_token_expires_at - margin_seconds

    async def refresh_tokens(
        self,
        force: bool = False,
        *,
        rejected_token: str | None = None,
        rejected_session: tuple[str | None, str | None] | None = None,
    ) -> AuthToken:
        """Refresh the international session tokens.

        Periodic attempts are throttled with the app's monotonic 30-minute
        window and serialized with a per-client lock, so concurrent callers
        cause at most one request in flight and share its outcome. A refresh
        justified by the access token JWT ``exp``, or an explicit ``force`` for
        an authentication rejection, bypasses the throttle. Pass the rejected
        access token or the access/CAC pair to reuse a session already refreshed.
        """
        if not self.refresh_token:
            raise MazdaAuthError("No refresh token is available.")

        generation = self._session_generation
        seen_attempt = self._refresh_attempt_sequence
        async with self._refresh_lock:
            self._require_session_generation(generation)
            if rejected_session is not None:
                if rejected_session != (self.access_token, self.cac_token):
                    return self._current_auth_token()
            elif rejected_token is not None and self.access_token != rejected_token:
                return self._current_auth_token()
            if self._refresh_attempt_sequence != seen_attempt:
                if self._refresh_attempt_error is not None:
                    raise self._refresh_attempt_error
                return self._current_auth_token()
            return await self._refresh_tokens_locked(force=force)

    async def _refresh_tokens_locked(self, force: bool = False) -> AuthToken:
        """Run one refresh attempt while holding the per-client lock."""
        if (
            not force
            and not self.access_token_expires_soon()
            and self._refresh_is_throttled()
        ):
            logger.info(
                "Mazda refresh throttled by the app window (%.0f s); keeping the "
                "current session",
                MAZDA_REFRESH_THROTTLE_SECONDS,
            )
            return self._current_auth_token()

        # The attempt is recorded before the request, so failures occupy the
        # window for reactive attempts too, like the app interceptor does.
        generation = self._session_generation
        self._last_refresh_attempt_at = time.monotonic()
        self._refresh_attempt_error = None
        try:
            data = await self._request(
                MAZDA_REFRESH_TOKEN,
                json_data={"refreshToken": self.refresh_token},
            )
            self._require_session_generation(generation)

            if not isinstance(data, dict) or not data.get("token"):
                raise MazdaAuthError(
                    "Refresh response did not contain an access token."
                )

            previous_access_token = self.access_token
            self.access_token = str(data["token"])
            rotated = self.access_token != previous_access_token
            self.refresh_token = data.get("refreshToken") or self.refresh_token
            self.cac_token = data.get("cacToken") or self.cac_token
            self.access_token_expires_at = self._jwt_expiry(self.access_token)
            self.user_id = data.get("userId") or self.user_id
            self.ca_user_id = data.get("caUserId") or self.ca_user_id
            self.cac_user_id = data.get("cacUserId") or self.cac_user_id
            self._log_session_fields()
            self._invalidate_mqtt_token()

            if not rotated:
                logger.debug(
                    "Mazda token refresh returned the same access token; keeping "
                    "the refresh window"
                )
            if data.get("cacToken"):
                logger.info("Mazda token refresh returned a new CAC token")
            else:
                logger.warning(
                    "Mazda token refresh did not return a new CAC token; the CA/MQTT "
                    "bootstrap keeps the previous one"
                )

            token = self._current_auth_token()
        except Exception as exc:
            if generation == self._session_generation:
                self._refresh_attempt_sequence += 1
                self._refresh_attempt_error = exc
            raise
        else:
            self._refresh_attempt_sequence += 1
            return token

    @staticmethod
    def _parse_vehicle_items(items: Any) -> list[Vehicle]:
        """Map the vehicle-list payload to typed vehicles.

        Rows without a VIN are kept with an empty VIN (the model allows it), so
        a car-id-only payload is not silently dropped; a row with neither a car
        id nor a VIN is unusable and is skipped.
        """
        rows = items if isinstance(items, list) else (items or {}).get("list", [])
        vehicles = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            car_id = (
                item.get("carId")
                or item.get("car_id")
                or item.get("vehicleId")
                or item.get("vehicle_id")
            )
            vin = item.get("vin") or ""
            if not car_id and not vin:
                continue
            vehicles.append(
                Vehicle(
                    car_id=str(car_id or ""),
                    vin=vin,
                    series_name=item.get("seriesName") or item.get("series_name") or "Mazda",
                    series_code=item.get("seriesCode") or item.get("series_code"),
                    model_name=item.get("modelName") or item.get("model_name"),
                    model_code=item.get("modelCode") or item.get("model_code"),
                    car_name=item.get("nickName") or item.get("carName"),
                    license_plate=item.get("licensePlate") or item.get("plateNumber"),
                    thumbnail_url=(
                        item.get("imgUrl")
                        or item.get("vehicleImageUrl")
                        or item.get("imageUrl")
                        or item.get("carImageUrl")
                        or item.get("modelImageUrl")
                    ),
                    protocol_type=item.get("protocolType") or item.get("protocol_type"),
                )
            )
        return vehicles

    async def _vehicle_list(self, path: str) -> list[Vehicle]:
        """Fetch and parse one vehicle-list route."""
        data = await self._request(path, auth_required=True)
        return self._parse_vehicle_items(data)

    async def get_vehicles(self) -> list[Vehicle]:
        """Fetch the account vehicles from the Mazda gateway.

        The gateway exposes two sibling list routes and some accounts only
        answer on one of them, so the fallback is tried when the primary route
        returns no usable vehicle. A business error on the primary route is
        logged and treated as empty; rate limits and session failures still
        propagate.
        """
        try:
            vehicles = await self._vehicle_list(MAZDA_GET_MY_CARS)
        except MazdaRateLimitError:
            raise
        except MazdaAPIError as err:
            logger.debug("Primary vehicle list route failed: %s", err)
            vehicles = []

        if vehicles:
            return vehicles

        # The fallback is also the last chance: a business error here propagates,
        # so a gateway failure is not reported as an empty account.
        return await self._vehicle_list(MAZDA_GET_MY_CARS_FALLBACK)

    async def get_vehicle_capabilities(
        self, vehicle_id: str, vin: Optional[str] = None
    ) -> Optional[VehicleCapabilities]:
        """Fetch the per-vehicle function configuration, or None when unavailable.

        The app uses this server-side list to decide which controls a vehicle
        supports (seat ventilation, roof, ...). The request body key was not
        recovered from the DEX (the builder is VMP-extracted), so the known
        candidates are tried in order. Any failure is non-fatal: callers fall
        back to their generic behavior.
        """
        candidates: list[dict[str, Any]] = [
            {"carId": vehicle_id},
            {"vehicleId": vehicle_id},
        ]
        if vin:
            candidates.append({"vin": vin})

        for body in candidates:
            try:
                data = await self._request(
                    MAZDA_GET_FUNCTION_CONFIG, json_data=body, auth_required=True
                )
            except MazdaRateLimitError as exc:
                logger.warning(
                    "Vehicle capabilities request was rate limited; skipping: %s", exc
                )
                return None
            except MazdaAuthError as exc:
                logger.debug("Vehicle capabilities authentication failed: %s", exc)
                return None
            except MazdaAPIError as exc:
                logger.debug(
                    "Vehicle capabilities body %s was rejected: %s",
                    next(iter(body)),
                    exc,
                )
                continue
            except MazdaError as exc:
                logger.debug("Vehicle capabilities unavailable: %s", exc)
                return None

            codes = data.get("confList") if isinstance(data, dict) else None
            if not isinstance(codes, list):
                logger.debug(
                    "Vehicle capabilities response carried no confList: %r", data
                )
                return None
            logger.debug(
                "Vehicle capabilities accepted body key=%s", next(iter(body))
            )
            return VehicleCapabilities.from_codes([str(code) for code in codes])

        logger.debug(
            "Vehicle capabilities were rejected for every known body candidate"
        )
        return None

    async def get_departure_plans(self, vehicle_id: str) -> list[dict[str, Any]]:
        """Fetch the departure plans the gateway stores for a vehicle.

        The app's ``reservationTravelList`` posts a map body and returns the
        entries; the builder method is VMP-extracted, so the body key ships as
        ``vehicleId`` until the live verification confirms it.
        """
        data = await self._request(
            MAZDA_DEPARTURE_PLAN_LIST,
            json_data={"vehicleId": vehicle_id},
            auth_required=True,
        )
        return data if isinstance(data, list) else []

    async def get_heating_plans(self, vehicle_id: str) -> list[dict[str, Any]]:
        """Fetch the battery heating plans the gateway stores for a vehicle."""
        data = await self._request(
            MAZDA_HEATING_PLAN_LIST,
            json_data={"vehicleId": vehicle_id},
            auth_required=True,
        )
        return data if isinstance(data, list) else []

    async def get_battery_preheat_plan(
        self, vehicle_id: str
    ) -> Optional[BatteryPreheatPlan]:
        """Fetch the car's own battery preheating plan (planType 0)."""
        plans = await self.get_heating_plans(vehicle_id)
        plan = next(
            (
                entry
                for entry in plans
                if isinstance(entry, dict) and _as_int(entry.get("planType")) == 0
            ),
            None,
        )
        return BatteryPreheatPlan.from_payload(plan) if plan else None

    async def get_vehicle_condition(
        self, vehicle_id: str, vin: Optional[str] = None
    ) -> VehicleCondition:
        """Fetch the telemetry condition of a Mazda vehicle."""
        raw = await self._request(
            MAZDA_GET_VEHICLE_CONDITION,
            json_data={
                "vechileCriteria": {
                    "seat": "1",
                    "door": "1",
                    "hvac": "1",
                    "charge": "1",
                    "lamp": "1",
                    "window": "1",
                    "tire": "1",
                    "vehicleStatus": "1",
                    "fuel": "1",
                },
                "vehicleId": vehicle_id,
            },
            auth_required=True,
        )
        if not isinstance(raw, dict):
            raw = {}

        return self.parse_condition(raw, vehicle_id, vin=vin, source="rest")

    def parse_condition(
        self,
        raw: dict[str, Any],
        vehicle_id: str,
        vin: Optional[str] = None,
        *,
        source: str = "rest",
    ) -> VehicleCondition:
        """Map a raw condition payload into the shared vehicle model."""
        status = raw.get("vehicleStatus") or {}
        door = raw.get("door") or {}
        hvac = raw.get("hvac") or {}
        charge = raw.get("charge") or {}
        fuel = raw.get("fuel") or {}
        tire = raw.get("tire") or {}
        seat = raw.get("seat") or {}
        window = raw.get("window") or {}
        lamp = raw.get("lamp") or {}
        charge_plans = charge.get("chargePlanList") or []
        charge_plan = next(
            (
                plan
                for plan in charge_plans
                if isinstance(plan, dict)
                and _as_int(plan.get("planType", 1)) != 0
            ),
            {},
        )

        def _tenths(value: Any) -> Optional[float]:
            parsed = _as_float(value)
            return parsed / 10 if parsed is not None else None

        def _level(value: Any) -> Optional[int]:
            level = _as_int(value)
            return level if level is not None and 0 <= level <= 3 else None

        charge_status = charge.get("chargeStatus")
        parsed_status = _as_int(charge_status)
        alternate_status = (
            _as_int(charge.get("batteryChargeStatus"))
            if source == "mqtt" and parsed_status is None
            else None
        )
        alternate_label = BATTERY_CHARGE_STATUS_LABELS.get(alternate_status)
        if alternate_label is not None or (
            source == "mqtt" and parsed_status is None and "batteryChargeStatus" in charge
        ):
            charger_connected = _flag(charge.get("chargeConStatus"))
            ac_gun_connected = _flag(charge.get("acChargeGunConnectStatus"))
            dc_gun_connected = _flag(charge.get("dcChargeGunConnectStatus"))
        elif source == "rest":
            if parsed_status == 0:
                charger_connected = False
                ac_gun_connected = False
                dc_gun_connected = False
            elif parsed_status in (1, 3):
                charger_connected = True
                ac_gun_connected = True
                dc_gun_connected = False
            elif parsed_status == 2:
                charger_connected = True
                ac_gun_connected = False
                dc_gun_connected = True
            else:
                charger_connected = (
                    True
                    if parsed_status in (4, 5, 6, 7)
                    else _flag(charge.get("chargeConStatus"))
                )
                ac_gun_connected = _flag(
                    charge.get("acChargeGunConnectStatus")
                )
                dc_gun_connected = _flag(
                    charge.get("dcChargeGunConnectStatus")
                )
        else:
            (
                charger_connected,
                ac_gun_connected,
                dc_gun_connected,
            ) = charge_gun_flags(
                parsed_status,
                ac_gun_value=charge.get("acChargeGunConnectStatus"),
                dc_gun_value=charge.get("dcChargeGunConnectStatus"),
            )

        doors = door.get("doors") or []

        def door_open(index: int) -> Optional[bool]:
            return _flag(_path_value(doors, (index,)))

        driver_lock = door.get("driverLock")
        passenger_lock = door.get("passengerLock")
        if driver_lock is not None:
            locked = driver_lock == 0
        elif passenger_lock is not None:
            locked = passenger_lock == 0
        else:
            locked = None

        target_temp = _as_float(hvac.get("remoteTemp"))

        remaining_charge_time = _as_int(charge.get("remainChargeTime"))
        if remaining_charge_time == CHARGE_TIME_SENTINEL:
            remaining_charge_time = None

        ac_current, dc_current, active_current = charge_currents(
            charge.get("acChargeCurrent"),
            charge.get("dcChargeCurrent"),
            parsed_status,
        )
        if active_current is None and charge.get("chargeCurrent") is not None:
            active_current = clean_charge_current_magnitude(
                charge.get("chargeCurrent"), "charge.chargeCurrent"
            )

        battery = BatteryCondition(
            soc_percentage=_as_int(status.get("soc")),
            remaining_range_km=_as_int(status.get("drvMileage")),
            charging_status=(
                str(alternate_status)
                if alternate_label is not None
                else str(charge_status) if charge_status is not None else None
            ),
            charger_connected=charger_connected,
            dc_gun_connected=dc_gun_connected,
            ac_gun_connected=ac_gun_connected,
            charge_current_a=active_current,
            ac_charge_current_a=ac_current,
            dc_charge_current_a=dc_current,
            remaining_charge_time_min=remaining_charge_time,
            charge_limit_percent=_as_int(charge.get("maxSocPercent")),
            charge_schedule_enabled=_charge_plan_enabled(charge_plan),
            charge_schedule_start=(
                str(charge_plan["startTime"])
                if charge_plan.get("startTime") is not None
                else None
            ),
            charge_schedule_end=(
                str(charge_plan["endTime"])
                if charge_plan.get("endTime") is not None
                else None
            ),
            charge_plan_id=(
                str(charge_plan["planId"])
                if charge_plan.get("planId") is not None
                else None
            ),
            charge_plan_type=_as_int(charge_plan.get("planType")),
            charge_plan_time_format=_as_int(charge_plan.get("timeFormat")),
            charge_plan_time_zone=(
                str(charge_plan["timeZone"])
                if charge_plan.get("timeZone") is not None
                else None
            ),
            charge_schedule_end_switch=_as_int(charge_plan.get("endSwitch")),
        )

        fuel_condition = FuelCondition(
            level_percent=_as_int(fuel.get("leftPercent")),
            volume_l=_as_float(fuel.get("leftVolume")),
            tank_capacity_l=_as_float(fuel.get("tankVolume")),
            remaining_range_km=_fuel_range_km(fuel),
            temperature_c=_as_float(fuel.get("temperature")),
        )

        doors_condition = DoorsCondition(
            locked=locked,
            driver_locked=driver_lock == 0 if driver_lock is not None else None,
            passenger_locked=(
                passenger_lock == 0 if passenger_lock is not None else None
            ),
            driver_door_open=door_open(0),
            passenger_door_open=door_open(1),
            rear_left_door_open=door_open(2),
            rear_right_door_open=door_open(3),
            trunk_open=_flag(door.get("trunk")),
            hood_open=_flag(door.get("hood")),
        )

        window_list = window.get("windows") or []

        def window_open(index: int) -> Optional[bool]:
            return _flag(_path_value(window_list, (index,)))

        windows_condition = WindowsCondition(
            rear_left_open=window_open(0),
            rear_right_open=window_open(1),
            front_left_open=window_open(2),
            front_right_open=window_open(3),
        )

        def seat_status(position: str) -> SeatStatus:
            data = seat.get(position) or {}
            heating = data.get("heatStatus")
            if heating is None:
                heating = data.get("level")
            return SeatStatus(
                heating_level=_level(heating),
                ventilation_level=_level(data.get("ventStatus")),
            )

        seats_condition = SeatsCondition(
            front_left=seat_status("leftFront"),
            front_right=seat_status("rightFront"),
            rear_left=seat_status("leftBack"),
            rear_right=seat_status("rightBack"),
        )

        def tire_status(position: str) -> TireStatus:
            data = tire.get(position) or {}
            pressure = _as_float(data.get("pressure"))
            status_value = data.get("status")
            alarm = _flag(data.get("alarm"))
            status_alarm = _flag(status_value)
            if alarm is True or status_alarm is True:
                alarm = True
            elif alarm is False or status_alarm is False:
                alarm = False
            else:
                alarm = None
            return TireStatus(
                pressure_bar=round(pressure / 100, 2) if pressure is not None else None,
                temperature_c=_as_float(data.get("temperature")),
                alarm=alarm,
            )

        tires_condition = TiresCondition(
            front_left=tire_status("leftFront"),
            front_right=tire_status("rightFront"),
            rear_left=tire_status("leftBack"),
            rear_right=tire_status("rightBack"),
        )

        steering_heater = _as_int(status.get("steeringWheelHeater"))
        ac_status = hvac.get("acStatus")

        climate = ClimateCondition(
            power_on=(
                ac_status not in (None, 0) if ac_status is not None else None
            ),
            target_temperature_c=target_temp / 10 if target_temp is not None else None,
            inside_temperature_c=_tenths(hvac.get("insideTemp")),
            outside_temperature_c=_tenths(hvac.get("outsideTemp")),
            humidity=_humidity_percent(hvac.get("insideHumidity")),
            inside_pm25=_as_float(hvac.get("insidePm25")),
            air_quality_level=_as_int(hvac.get("insideAirQualityLevel")),
            defrost_on=(
                hvac.get("defrostStatus") not in (None, 0)
                if hvac.get("defrostStatus") is not None
                else None
            ),
            fan_level=_as_int(hvac.get("fanLevel")),
            steering_wheel_heater_on=(
                steering_heater not in (None, 0)
                if steering_heater is not None
                else None
            ),
            steering_wheel_heater_level=_as_int(
                status.get("steeringWheelHeaterLevel")
            ),
        )

        lamps = LampsCondition(
            high_beam=_flag(lamp.get("highBeam")),
            low_beam=_flag(lamp.get("lowBeam")),
            position_lamp=_flag(lamp.get("positionLamp")),
            front_fog=_flag(lamp.get("frontFoglamp")),
            rear_fog=_flag(lamp.get("rearFoglamp")),
            left_turn=_flag(lamp.get("leftTurn")),
            right_turn=_flag(lamp.get("rightTurn")),
        )

        last_updated = observation_millis(
            raw.get("lastUpdatedAt")
            if raw.get("lastUpdatedAt") is not None
            else status.get("lastUpdatedAt")
        )
        power_status = _as_int(status.get("powerStatus"))
        vehicle_status = _as_int(status.get("status"))
        engine_on = (
            power_status not in (None, 0)
            if power_status is not None
            else _as_int(status.get("engineSts")) not in (None, 0)
        )

        return VehicleCondition(
            car_id=vehicle_id,
            vin=raw.get("vin") or vin or "",
            total_odometer_km=_as_float(status.get("totalMileage")),
            mileage_yesterday_km=_as_float(status.get("totalMeterYesterday")),
            trip_mileage_km=_as_float(status.get("igniteCumulativeMileage")),
            speed_kmh=_as_float(status.get("speed")),
            gear=(
                str(status["gearSignal"])
                if status.get("gearSignal") is not None
                else None
            ),
            epb_status=_as_int(status.get("epbSts")),
            power_status=power_status,
            vehicle_status=vehicle_status,
            vehicle_state_label=VEHICLE_STATE_LABELS.get(vehicle_status),
            power_state_label=POWER_STATE_LABELS.get(power_status),
            charge_state_label=(
                CHARGE_REST_STATE_LABELS.get(parsed_status)
                or CHARGE_STATE_LABELS.get(parsed_status)
            )
            if source == "rest"
            else alternate_label or CHARGE_STATE_LABELS.get(parsed_status),
            engine_on=engine_on,
            connected=(
                status.get("connectStatus") == 1
                if status.get("connectStatus") is not None
                else None
            ),
            battery=battery,
            fuel=fuel_condition,
            doors=doors_condition,
            windows=windows_condition,
            seats=seats_condition,
            climate=climate,
            tires=tires_condition,
            lamps=lamps,
            last_updated_timestamp=last_updated // 1000 if last_updated is not None else None,
            raw_data=raw,
        )

    @staticmethod
    def is_mqtt_vehicle(vehicle: Vehicle) -> bool:
        """Return whether the vehicle reports telemetry over MQTT."""
        return (vehicle.protocol_type or "").upper() == "MQTT"

    def live_telemetry(
        self,
        vehicles: Iterable[Vehicle],
        on_report: Callable[[str, MazdaLiveReport], None],
        on_status: Callable[[str, MazdaLiveStatus], None],
    ) -> MazdaLiveTelemetry:
        """Create a supervised European MQTT listener for these vehicles."""
        return MazdaLiveTelemetry(self, vehicles, on_report, on_status)

    async def _live_mqtt_request(
        self, path: str, payload: dict[str, Any]
    ) -> Any:
        if self.environment != "prod_eu":
            raise MazdaAPIError(
                "Live MQTT requires European production.", code="MQTT_UNSUPPORTED"
            )
        if not self.access_token:
            raise MazdaAuthError("Access token is required for MQTT telemetry.")
        return await self._request(
            path,
            payload,
            auth_required=True,
            base_url=self.ca_base_url,
            header_overrides={
                "X-Tsp-User-Token": self._authorization_value().rsplit("|", 1)[-1],
            },
        )

    async def _get_live_mqtt_config(self, vehicle_id: str) -> dict[str, Any]:
        """Discover the car's THU and its European MQTT subscription configuration."""
        functions = await self._live_mqtt_request(
            MAZDA_CA_GET_CAR_CONF_FUNC, {"carId": str(vehicle_id)}
        )
        telematics_unit = live_mqtt_device(functions)
        if telematics_unit is None:
            raise MazdaAPIError(
                "European MQTT cloud device is missing.", code="MQTT_UNSUPPORTED"
            )
        config = await self._live_mqtt_request(
            MAZDA_CA_GET_CONN_CONF, {"deviceType": "1", "deviceId": telematics_unit}
        )
        if not isinstance(config, dict):
            raise MazdaAPIError(
                "European MQTT connection configuration is unusable.",
                code="MQTT_UNSUPPORTED",
            )
        return config

    async def _get_live_mqtt_token(self) -> str:
        """Ask the European CA gateway for a fresh live broker credential."""
        data = await self._live_mqtt_request(MAZDA_CA_GET_AUTH_TOKEN, {})
        token = data.get("authToken") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            raise MazdaAPIError("European MQTT auth response did not include authToken.")
        return token

    async def get_mqtt_config(self, vehicle_id: str) -> dict[str, Any]:
        """Fetch the CA gateway MQTT connection configuration for a vehicle.

        The per-vehicle connection config changes rarely, so it is reused within
        ``mqtt_config_ttl`` (660 s by default) to avoid one CA request per poll.
        A failed fetch, logout or rejected CONNACK clears the cached value.
        """
        generation = self._session_generation
        cached = self._mqtt_config_cache.get(vehicle_id)
        if cached is not None:
            expires_at, value = cached
            if time.monotonic() < expires_at:
                return value
            self._mqtt_config_cache.pop(vehicle_id, None)
        payload = {
            "deviceId": self.device_id,
            "carId": vehicle_id,
            "deviceType": 1,
            "confTimestamp": 0,
            "deviceTimestamp": str(int(time.time() * 1000)),
        }
        try:
            data = await self._request(
                MAZDA_CA_GET_CONN_CONF,
                json_data=payload,
                auth_required=True,
                base_url=self.ca_base_url,
            )
        except MazdaRateLimitError:
            raise
        except (MazdaAPIError, MazdaAuthError) as exc:
            if not self.mqtt_config_fallback:
                raise
            logger.warning(
                "getConnConf failed (%s); retrying with appGetCarConfFunc", exc
            )
            data = await self._request(
                MAZDA_CA_GET_CAR_CONF_FUNC,
                json_data=payload,
                auth_required=True,
                base_url=self.ca_base_url,
            )
        if not isinstance(data, dict):
            self._mqtt_config_cache.pop(vehicle_id, None)
            raise MazdaAPIError("Unexpected MQTT configuration response.")
        self._require_session_generation(generation)
        self._mqtt_config_cache[vehicle_id] = (
            time.monotonic() + self.mqtt_config_ttl,
            data,
        )
        return data

    def _invalidate_mqtt_config(self) -> None:
        """Drop the cached MQTT connection configurations."""
        self._mqtt_config_cache.clear()

    def _invalidate_mqtt_token(self) -> None:
        """Drop the cached MQTT auth token (rejected, or the session changed)."""
        self._mqtt_token = None
        self._mqtt_token_expires_at = 0.0

    async def get_mqtt_token(self, force: bool = False) -> str:
        """Exchange the account user id for an MQTT auth token.

        The token is account level and is reused within ``mqtt_token_ttl`` (one
        minute by default), so a refresh cycle with several vehicles asks the CA
        gateway once instead of once per MQTT session. ``force`` bypasses the
        cache after a rejection, and a failed fetch never leaves a stale value
        behind.
        """
        if not self.user_id:
            raise MazdaAPIError(
                "MQTT telemetry requires the account user id; log in again."
            )
        if (
            not force
            and self._mqtt_token is not None
            and time.monotonic() < self._mqtt_token_expires_at
        ):
            return self._mqtt_token
        generation = self._session_generation
        self._invalidate_mqtt_token()
        data = await self._request(
            MAZDA_CA_GET_AUTH_TOKEN,
            json_data={"userId": self.user_id},
            auth_required=True,
            base_url=self.ca_base_url,
        )
        if not isinstance(data, dict) or not data.get("authToken"):
            raise MazdaAPIError("MQTT auth response did not include authToken.")
        self._require_session_generation(generation)
        self._mqtt_token = str(data["authToken"])
        self._mqtt_token_expires_at = time.monotonic() + self.mqtt_token_ttl
        return self._mqtt_token

    async def mqtt_condition(
        self, vehicle_id: str, vin: Optional[str] = None
    ) -> VehicleCondition:
        """Fetch a live condition snapshot over MQTT."""
        config = await self.get_mqtt_config(vehicle_id)
        token = await self.get_mqtt_token()
        try:
            params = await self._read_mqtt_params(config, token)
        except (TimeoutError, EOFError, OSError) as exc:
            raise MazdaAPIError(f"MQTT telemetry failed ({type(exc).__name__}).") from None
        if not params:
            raise MazdaAPIError("MQTT telemetry did not return vehicle condition.")
        condition = self.parse_condition(
            normalize_mqtt_params(params), vehicle_id, vin=vin, source="mqtt"
        )
        condition.mqtt_raw_data = params
        return condition

    @staticmethod
    def _log_mqtt_discovery(params: dict[str, Any]) -> None:
        """Log the parameters the normalization does not consume yet.

        Debug-only discovery aid: it formats the candidate values only when
        debug logging is enabled and never changes the returned condition.
        """
        if not params or not logger.isEnabledFor(logging.DEBUG):
            return
        unmapped = unmapped_mqtt_keys(params)
        if not unmapped:
            return
        logger.debug(
            "MQTT unmapped parameters: %s",
            json.dumps(
                redact_for_log({key: params[key] for key in sorted(unmapped)}),
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ),
        )

    def _mqtt_ssl_context(self) -> ssl.SSLContext:
        """Build the TLS context, honouring the explicit insecure override."""
        if self.mqtt_tls_insecure:
            logger.warning(
                "Mazda MQTT TLS verification is disabled (mqtt_tls_insecure=True); "
                "certificate and hostname checks are skipped."
            )
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            return context
        return ssl.create_default_context()

    def _mqtt_basic_identifiers(
        self, config: dict[str, Any], login_did: str
    ) -> dict[str, Any]:
        """Collect the basic ReqPayLoad identifiers known to this client."""
        info = ((config.get("mqttConnectionInfos") or [None])[0]) or {}
        cluster = ((info.get("clusterInfos") or [None])[0]) or {}
        car_data = info.get("carConfigJson")
        if isinstance(car_data, str) and car_data.strip().startswith("{"):
            try:
                parsed = json.loads(car_data)
            except ValueError:
                parsed = {}
            car_data = parsed if isinstance(parsed, dict) else {}
        if not isinstance(car_data, dict):
            car_data = {}
        sources = (info, cluster, car_data, config)

        def first_value(*keys: str) -> Optional[str]:
            for source in sources:
                for key in keys:
                    value = source.get(key)
                    if value is not None and str(value):
                        return str(value)
            return None

        return basic_identifiers(
            ruid=login_did,
            uid=self.user_id or first_value("userId", "uid"),
            vin=first_value("vin"),
            cid=first_value("carId", "car_id", "cid"),
        )

    async def _read_mqtt_params(
        self, config: dict[str, Any], token: str
    ) -> dict[str, Any]:
        """Run one MQTT 5.0 login + condition exchange and return the raw parameters."""
        info = ((config.get("mqttConnectionInfos") or [None])[0]) or {}
        cluster = ((info.get("clusterInfos") or [None])[0]) or {}
        host = str(cluster.get("brokerUrl", "")).replace("ssl://", "")
        port = int(cluster.get("brokerPort") or 8883)
        resolved = resolve_mqtt_topics(config, fallback_did=self.mqtt_client_id)
        login_topic = resolved.login_publish
        login_did = resolved.login_did
        properties_topic = resolved.properties_publish
        device_did = resolved.device_did

        if not host or not login_topic or not login_did or not properties_topic or not device_did:
            raise MazdaAPIError(
                "MQTT configuration did not include required topics."
            )

        client_id, username = config_mqtt_identity(
            config,
            login_did,
            client_id=self.mqtt_client_id,
            username=self.mqtt_username,
        )
        basic_info = self._mqtt_basic_identifiers(config, login_did)
        context = await asyncio.to_thread(self._mqtt_ssl_context)
        open_connection = self.mqtt_connection_factory or asyncio.open_connection
        reader, writer = await asyncio.wait_for(
            open_connection(host, port, ssl=context, server_hostname=host),
            timeout=self.timeout,
        )
        try:
            writer.write(
                build_connect_packet(
                    client_id,
                    username,
                    token,
                    keepalive=self.mqtt_keepalive,
                    clean_start=self.mqtt_clean_start,
                )
            )
            await writer.drain()
            first, body = await asyncio.wait_for(
                read_packet(reader), timeout=self.timeout
            )
            _session_present, reason_code = parse_connack(first, body)
            if reason_code != 0:
                reason = MQTT_CONNACK_REASONS.get(reason_code, "unknown reason code")
                # A rejected token must not survive the reuse window; force a
                # fresh fetch on the next attempt.
                self._invalidate_mqtt_token()
                self._invalidate_mqtt_config()
                raise MazdaAPIError(
                    "MQTT broker rejected connection: "
                    f"reason code {reason_code} ({reason})"
                )

            writer.write(build_subscribe_packet(1, sorted(set(resolved.subscriptions))))
            await writer.drain()
            first, body = await asyncio.wait_for(
                read_packet(reader), timeout=self.timeout
            )
            packet_id, reasons = parse_suback(first, body)
            if packet_id != 1 or not reasons or any(
                reason >= 0x80 for reason in reasons
            ):
                raise MazdaAPIError(
                    "MQTT broker did not acknowledge the subscription."
                )

            login_req_id = new_request_id(login_did)
            writer.write(
                build_publish_packet(
                    login_topic,
                    login_request_payload(
                        login_did, login_req_id, basic_info=basic_info
                    ),
                )
            )
            await writer.drain()

            secret_key: Optional[str] = None
            partial: dict[str, Any] = {}
            requested = False
            loop = asyncio.get_running_loop()
            deadline = loop.time() + max(self.timeout, 20.0)

            while loop.time() < deadline:
                try:
                    first, body = await read_packet_with_keepalive(
                        reader,
                        writer,
                        max(0.05, deadline - loop.time()),
                        self.mqtt_keepalive,
                    )
                except asyncio.TimeoutError:
                    break
                if first >> 4 != 3:
                    continue
                try:
                    topic, payload, packet_id = parse_publish(first, body)
                except (ValueError, json.JSONDecodeError):
                    continue
                if packet_id is not None:
                    writer.write(build_puback_packet(packet_id))
                    await writer.drain()

                if not secret_key:
                    secret_key = secret_from_login_payload(payload)
                    if secret_key:
                        req_id = new_request_id(device_did)
                        writer.write(
                            build_publish_packet(
                                properties_topic,
                                condition_request_payload(
                                    device_did,
                                    login_did,
                                    secret_key,
                                    req_id,
                                    basic_info=basic_info,
                                ),
                            )
                        )
                        await writer.drain()
                        requested = True
                    continue

                params = self._mqtt_params_from_payload(payload, secret_key)
                if not params:
                    continue
                if topic.endswith("/properties/get/res") and len(params) > 10:
                    self._log_mqtt_discovery(params)
                    return params
                partial.update(params)
                if requested and len(partial) > 30:
                    self._log_mqtt_discovery(partial)
                    return partial

            self._log_mqtt_discovery(partial)
            return partial
        finally:
            try:
                writer.write(build_disconnect_packet())
                await writer.drain()
            except (ConnectionError, OSError, ssl.SSLError):
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, TimeoutError, ssl.SSLError):
                pass

    @staticmethod
    def _mqtt_params_from_payload(
        payload: dict[str, Any], secret_key: str
    ) -> dict[str, Any]:
        """Decrypt the ``rs``/``sers`` fields of one MQTT message into parameters."""
        req_id = payload.get("r")
        if not isinstance(req_id, str):
            return {}
        params: dict[str, Any] = {}
        for field in ("rs", "sers"):
            encrypted = payload.get(field)
            if not isinstance(encrypted, str) or not encrypted:
                continue
            try:
                items = aes_cbc_decrypt(encrypted, secret_key, req_id)
            except (ValueError, json.JSONDecodeError, OSError):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                service_code = item.get("service_code")
                item_params = item.get("params")
                if service_code in MQTT_SERVICE_CODES and isinstance(
                    item_params, dict
                ):
                    params.update(item_params)
                elif logger.isEnabledFor(logging.DEBUG):
                    logger.debug(
                        "MQTT unmapped service_code=%s keys=%s",
                        redact_for_log(service_code) if isinstance(service_code, str) else None,
                        sorted(redact_for_log(key) for key in item_params if isinstance(key, str))
                        if isinstance(item_params, dict)
                        else type(item_params).__name__,
                    )
        return params

    def _load_private_key(self):
        if not self.private_key_pem:
            raise MazdaCommandNotReady(
                "Login private key is required to sign commands."
            )
        return serialization.load_pem_private_key(
            self.private_key_pem.encode(), password=None
        )

    def sign_payload(
        self, payload: dict[str, Any], omit_keys: Optional[set[str]] = None
    ) -> str:
        """Sign a command payload with the login keypair.

        The default ``app`` policy signs alphabetically sorted ``key=value``
        pairs excluding exactly ``sign``, ``class`` and ``command``, including
        an empty ``rcToken``. The ``legacy`` policy keeps the per-command
        omission sets for rollback and live A/B checks.
        """
        private_key = self._load_private_key()
        if self.signing_policy == SIGNING_POLICY_LEGACY:
            omitted = set(omit_keys or ())
            omitted.add("sign")
        else:
            omitted = APP_SIGN_EXCLUDED_KEYS
        parts = []
        for key in sorted(payload):
            if key in omitted:
                continue
            value = payload[key]
            if isinstance(value, bool):
                value = str(value).lower()
            elif value is None:
                value = "null"
            parts.append(f"{key}={value}")
        canonical = "&".join(parts)
        signature = private_key.sign(
            canonical.encode(), padding.PKCS1v15(), hashes.SHA256()
        )
        return base64.encodebytes(signature).decode()

    async def get_serial_data(self, serial_type: str = "1") -> str:
        """Fetch the encrypted vehicle serial number used by signed commands."""
        data = await self._request(
            MAZDA_GET_SERIAL_NO,
            json_data={"type": serial_type},
            auth_required=True,
        )
        if not isinstance(data, str):
            raise MazdaAPIError("Unexpected serial number response.")
        return data

    def decrypt_serial_no(self, serial_data: str) -> str:
        """Decrypt a serial number with the login private key."""
        private_key = self._load_private_key()
        ciphertext = base64.b64decode("".join(serial_data.split()))
        try:
            return private_key.decrypt(ciphertext, padding.PKCS1v15()).decode().strip()
        except ValueError as exc:
            raise MazdaCommandAuthError(
                "Could not decrypt the vehicle serial number; log in again to "
                "register a new command-signing key."
            ) from exc

    async def get_security_code_status(self) -> dict[str, Any]:
        """Fetch the control PIN status before exchanging it.

        The official app always calls this immediately before ``check-code``
        (live capture, changelog of BeauGiles/ha-mazda-cloud 0.3.4).
        """
        data = await self._request(
            MAZDA_GET_SECURITY_CODE_STATUS, json_data={}, auth_required=True
        )
        return data if isinstance(data, dict) else {}

    async def check_control_code(self, control_pin: str) -> str:
        """Exchange the remote-control PIN for an rcToken."""
        generation = self._session_generation
        token = await self._exchange_control_code(control_pin)
        self._require_session_generation(generation, MazdaCommandAuthError)
        self.rc_token = token
        return token

    async def _exchange_control_code(self, control_pin: str) -> str:
        generation = self._session_generation
        status = await self.get_security_code_status()
        self._require_session_generation(generation, MazdaCommandAuthError)
        retry_quantity = status.get("retryQuantity")
        try:
            remaining = int(retry_quantity) if retry_quantity is not None else None
        except (TypeError, ValueError):
            remaining = None
        if remaining is not None and remaining <= 0:
            raise MazdaRateLimitError(
                "No control-code attempts left; wait for the lockout to expire or "
                "reset the PIN in the Mazda app."
            )
        try:
            data = await self._request(
                MAZDA_CHECK_CONTROL_CODE,
                json_data={"safeCode": self.encrypt_request_value(control_pin)},
                auth_required=True,
                sensitive_values=(control_pin,),
            )
        except MazdaRateLimitError:
            raise
        except MazdaAPIError as err:
            if err.code is None or (err.status_code is not None and err.status_code >= 500):
                # A gateway outage or a malformed response is not a wrong PIN.
                raise
            attempts_left = remaining - 1 if remaining is not None else None
            raise MazdaPinError(
                f"Control PIN rejected ({err.code})",
                attempts_left=attempts_left,
            ) from err
        self._require_session_generation(generation, MazdaCommandAuthError)
        if not isinstance(data, dict) or not data.get("rcToken"):
            raise MazdaCommandAuthError("Control-code check did not return an rcToken.")
        return str(data["rcToken"])

    async def _signed_command(
        self,
        path: str,
        vehicle_id: str,
        payload: dict[str, Any],
        serial_type: str = "1",
        require_rc_token: bool = False,
        sign_omit_keys: Optional[set[str]] = None,
        pin: Optional[str] = None,
    ) -> str:
        if not self.private_key_pem:
            raise MazdaCommandNotReady(
                "Login private key is required to sign commands."
            )
        generation = self._session_generation
        cached_token = self.rc_token if require_rc_token and not pin else None
        rc_token = cached_token
        if require_rc_token and rc_token is None:
            if pin:
                rc_token = await self._exchange_control_code(pin)
            elif self.control_pin:
                rc_token = await self.check_control_code(self.control_pin)
            else:
                raise MazdaCommandNotReady("Control PIN is required for this command.")
        self._require_session_generation(generation, MazdaCommandAuthError)
        serial_data = await self.get_serial_data(serial_type)
        self._require_session_generation(generation, MazdaCommandAuthError)
        serial_no = self.decrypt_serial_no(serial_data)
        signed_payload = {
            **payload,
            "seriralNo": serial_no,
            "vehicleId": vehicle_id,
        }
        if rc_token is not None:
            signed_payload["rcToken"] = rc_token
        signed_payload["sign"] = self.sign_payload(
            signed_payload, omit_keys=sign_omit_keys
        )

        try:
            data = await self._request(
                path, json_data=signed_payload, auth_required=True,
                **({"sensitive_values": (pin,)} if pin else {}),
            )
        except _RejectedControlToken:
            self._require_session_generation(generation, MazdaCommandAuthError)
            if cached_token is None:
                raise
            if self.rc_token == cached_token:
                self.rc_token = None
            if not self.control_pin:
                raise
            rc_token = self.rc_token or await self.check_control_code(self.control_pin)
            signed_payload["rcToken"] = rc_token
            signed_payload["sign"] = self.sign_payload(
                signed_payload, omit_keys=sign_omit_keys
            )
            data = await self._request(
                path, json_data=signed_payload, auth_required=True
            )

        if not isinstance(data, dict) or not data.get("commandId"):
            raise MazdaAPIError("Control command did not return a commandId.")
        return str(data["commandId"])

    async def control_air_conditioner(
        self,
        vehicle_id: str,
        enabled: bool,
        target_temp_c: float,
        run_time: int = 15,
        wind_mode: Optional[int] = None,
    ) -> str:
        """Turn the cabin air conditioner on or off and set its target temperature.

        The defaults match the live-tested community profile: 15 minutes and no
        ``windMode`` field. Pass ``run_time=30, wind_mode=1`` to send the
        APK-derived shape instead.
        """
        payload: dict[str, Any] = {
            "command": "air",
            "enabled": enabled,
            "runTime": run_time,
            "targetTemp": int(round(target_temp_c * 10)),
        }
        if wind_mode is not None:
            payload["windMode"] = wind_mode
        return await self._signed_command(
            path=MAZDA_CONTROL_AIR_CONDITIONER,
            vehicle_id=vehicle_id,
            payload=payload,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_condition_inquiry(self, vehicle_id: str) -> str:
        """Ask the vehicle to report fresh condition data."""
        return await self._signed_command(
            path=MAZDA_CONDITION_INQUIRY,
            vehicle_id=vehicle_id,
            payload={"command": "COMMAND_GET_NEW_CONDITION"},
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_doors(
        self, vehicle_id: str, open_value: bool, pin: Optional[str] = None
    ) -> str:
        """Lock (`open_value=False`) or unlock (`open_value=True`) the vehicle.

        ``pin`` overrides the stored control PIN for this command and forces a
        fresh rcToken exchange, so a Home Assistant lock can ask for the code on
        demand. The app base request class always carries ``command``, set to
        ``lock`` for this endpoint; it stays outside the canonical signature.
        """
        return await self._signed_command(
            path=MAZDA_CONTROL_DOORS,
            vehicle_id=vehicle_id,
            payload={"command": "lock", "open": open_value},
            require_rc_token=True,
            sign_omit_keys={"command"},
            pin=pin,
        )

    async def control_windows(
        self, vehicle_id: str, open_value: bool, open_type: Optional[int] = None
    ) -> str:
        """Open or close all windows.

        ``openType`` is omitted by default: the live-tested Mazda 6e rejects
        opening with ``openType: 10`` ("The Controller Is Not Responding"), so
        it is kept only as an explicit A/B override.
        """
        payload: dict[str, Any] = {"command": "window", "open": open_value}
        if open_type is not None:
            payload["openType"] = open_type
        return await self._signed_command(
            path=MAZDA_CONTROL_WINDOWS,
            vehicle_id=vehicle_id,
            payload=payload,
            require_rc_token=True,
            sign_omit_keys={"command"},
        )

    async def control_trunk(self, vehicle_id: str, open_value: bool) -> str:
        """Open or close the boot/trunk."""
        return await self._signed_command(
            path=MAZDA_CONTROL_TRUNK,
            vehicle_id=vehicle_id,
            payload={"command": "trunk", "open": open_value},
            require_rc_token=True,
            sign_omit_keys={"command"},
        )

    async def control_charge_limit(self, vehicle_id: str, percentage: int) -> str:
        """Set the maximum charge percentage."""
        return await self._signed_command(
            path=MAZDA_CHARGE_PERCENTAGE,
            vehicle_id=vehicle_id,
            payload={
                "chargePercentageMax": int(percentage),
                "command": "charge_max",
            },
            serial_type="2",
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_charge_schedule(
        self,
        vehicle_id: str,
        plan_id: str,
        start_time: str,
        end_time: str,
        enabled: bool,
        plan_type: int = 1,
        time_format: int = 1,
        time_zone: str = "GMT+08:00",
    ) -> str:
        """Update the charging schedule plan."""
        switch = 1 if enabled else 0
        return await self._signed_command(
            path=MAZDA_CHARGE_MODIFY_PLAN,
            vehicle_id=vehicle_id,
            payload={
                "command": "modify-plan",
                "endSwitch": switch,
                "endTime": end_time,
                "planId": str(plan_id),
                "planType": plan_type,
                "startTime": start_time,
                "timeFormat": time_format,
                "timeZone": time_zone,
            },
            serial_type="2",
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_flashing_honking(self, vehicle_id: str, action_type: int) -> str:
        """Flash the lights (`FLASH_HONK_FLASH`), sound the horn (`FLASH_HONK_BEE`),
        combine both (`FLASH_HONK_FLASH_BEE`) or turn them off (`FLASH_HONK_OFF`)."""
        return await self._signed_command(
            path=MAZDA_CONTROL_FLASHING_HONKING,
            vehicle_id=vehicle_id,
            payload={"command": "flash_bee", "type": action_type},
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_defrost(
        self,
        vehicle_id: str,
        enabled: bool,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Turn the front defrost on or off (optional command)."""
        return await self._signed_command(
            path=MAZDA_CONTROL_DEFROST,
            vehicle_id=vehicle_id,
            payload={"command": "defrost", "enabled": enabled},
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    @staticmethod
    def _seat_payload(
        command: str,
        master_switch: Optional[int],
        master_level: Optional[int],
        copilot_switch: Optional[int],
        copilot_level: Optional[int],
    ) -> dict[str, Any]:
        """Build a seat command body with only the provided positions.

        The app omits null fields (no ``serializeNulls``), and the live probe
        showed that turning a seat off must send ``switch: 0`` without a level:
        a zero level is rejected with ``COMMON_1_1_01_005``.
        """
        payload: dict[str, Any] = {"command": command}
        if master_switch is not None:
            payload["masterSwitch"] = master_switch
        if master_level:
            payload["masterLevel"] = master_level
        if copilot_switch is not None:
            payload["copilotSwitch"] = copilot_switch
        if copilot_level:
            payload["copilotLevel"] = copilot_level
        return payload

    async def control_seats_heat(
        self,
        vehicle_id: str,
        master_switch: Optional[int] = None,
        master_level: Optional[int] = None,
        copilot_switch: Optional[int] = None,
        copilot_level: Optional[int] = None,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Set the driver/copilot seat heating levels (optional command).

        Only the requested position is serialized: the app's Gson body omits null
        fields, and the endpoint rejects explicit nulls.
        """
        return await self._signed_command(
            path=MAZDA_CONTROL_SEATS_HEAT,
            vehicle_id=vehicle_id,
            payload=self._seat_payload(
                "seats_heat",
                master_switch,
                master_level,
                copilot_switch,
                copilot_level,
            ),
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_seats_wind(
        self,
        vehicle_id: str,
        master_switch: Optional[int] = None,
        master_level: Optional[int] = None,
        copilot_switch: Optional[int] = None,
        copilot_level: Optional[int] = None,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Set the driver/copilot seat ventilation levels (optional command)."""
        return await self._signed_command(
            path=MAZDA_CONTROL_SEATS_WIND,
            vehicle_id=vehicle_id,
            payload=self._seat_payload(
                "seats_wind",
                master_switch,
                master_level,
                copilot_switch,
                copilot_level,
            ),
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_steering_wheel_heat(
        self,
        vehicle_id: str,
        open_value: bool,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Turn the steering wheel heating on or off (optional command)."""
        return await self._signed_command(
            path=MAZDA_CONTROL_STEERING_WHEEL_HEAT,
            vehicle_id=vehicle_id,
            payload={"command": "steering_wheel_heating", "open": open_value},
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_charge_plan_add(
        self,
        vehicle_id: str,
        start_time: str,
        end_time: str,
        end_switch: int,
        plan_type: int = 1,
        time_format: int = 1,
        time_zone: str = "GMT+08:00",
        serial_type: str = "2",
        require_rc_token: bool = False,
    ) -> str:
        """Add a charging schedule plan (optional command)."""
        return await self._signed_command(
            path=MAZDA_CHARGE_ADD_PLAN,
            vehicle_id=vehicle_id,
            payload={
                "command": "add_charge_plan",
                "endSwitch": end_switch,
                "endTime": end_time,
                "planType": plan_type,
                "startTime": start_time,
                "timeFormat": time_format,
                "timeZone": time_zone,
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_charge_plan_delete(
        self,
        vehicle_id: str,
        plan_id: str,
        serial_type: str = "2",
        require_rc_token: bool = False,
    ) -> str:
        """Delete a charging schedule plan (optional command)."""
        return await self._signed_command(
            path=MAZDA_CHARGE_DELETE_PLAN,
            vehicle_id=vehicle_id,
            payload={"command": "delete_charge_plan", "planId": str(plan_id)},
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_charge_plan_validity(
        self,
        vehicle_id: str,
        plan_id: str,
        enabled: bool,
        serial_type: str = "2",
        require_rc_token: bool = False,
    ) -> str:
        """Enable or disable a charging schedule plan (optional command)."""
        return await self._signed_command(
            path=MAZDA_CHARGE_VALIDITY,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_VALID_CHARGE_PLAN",
                "enabled": enabled,
                "planId": str(plan_id),
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_departure_plan_add(
        self,
        vehicle_id: str,
        start_time: str,
        weeks: str,
        plan_type: int = 1,
        schedule_type: int = 1,
        is_valid: int = 1,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Add a departure/charging-travel plan (optional command)."""
        return await self._signed_command(
            path=MAZDA_DEPARTURE_ADD_PLAN,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_TRAVELPLAN_ADD",
                "isValid": is_valid,
                "planType": plan_type,
                "startTime": start_time,
                "type": schedule_type,
                "weeks": weeks,
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_departure_plan_modify(
        self,
        vehicle_id: str,
        plan_id: int,
        start_time: str,
        weeks: str,
        plan_type: int = 1,
        schedule_type: int = 1,
        is_valid: int = 1,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Modify a departure/charging-travel plan (optional command)."""
        return await self._signed_command(
            path=MAZDA_DEPARTURE_MODIFY_PLAN,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_TRAVELPLAN_MODIFY_PLAN",
                "isValid": is_valid,
                "planId": int(plan_id),
                "planType": plan_type,
                "startTime": start_time,
                "type": schedule_type,
                "weeks": weeks,
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_departure_plan_delete(
        self,
        vehicle_id: str,
        plan_id: int,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Delete a departure/charging-travel plan (optional command)."""
        return await self._signed_command(
            path=MAZDA_DEPARTURE_DELETE,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_TRAVELPLAN_DELETE",
                "planId": int(plan_id),
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_departure_plan_validity(
        self,
        vehicle_id: str,
        plan_id: int,
        enabled: bool,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Enable or disable a departure/charging-travel plan (optional command)."""
        return await self._signed_command(
            path=MAZDA_DEPARTURE_VALIDITY,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_TRAVELPLAN_MODIFY_VALIDITY",
                "enabled": enabled,
                "planId": int(plan_id),
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_departure_plan_enabled(
        self,
        vehicle_id: str,
        plan_id: int,
        enabled: bool,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Start or stop a departure plan immediately (optional command)."""
        return await self._signed_command(
            path=MAZDA_DEPARTURE_ENABLED,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_TRAVELPLAN_STARTSTOPPINGPLANNOW",
                "enabled": enabled,
                "planId": int(plan_id),
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_heating_plan_add(
        self,
        vehicle_id: str,
        end_data: str,
        plan_type: int = 1,
        serial_type: str = "5",
        require_rc_token: bool = False,
    ) -> str:
        """Add a battery heating plan (optional command).

        ``endData`` and ``planType`` mirror the app's ``AddheatingPlan`` payload.
        The serial type defaults to the heating family (``"5"``), matching the
        community live report; it stays parameterised for A/B validation.
        """
        return await self._signed_command(
            path=MAZDA_HEATING_PLAN_ADD,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_HEATING_PLANS_ADD",
                "endData": end_data,
                "planType": plan_type,
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_heating_plan_update(
        self,
        vehicle_id: str,
        plan_id: str,
        end_data: str,
        plan_type: int = 1,
        serial_type: str = "5",
        require_rc_token: bool = False,
    ) -> str:
        """Update a battery heating plan (optional command)."""
        return await self._signed_command(
            path=MAZDA_HEATING_PLAN_UPDATE,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_HEATING_PLANS_UPDATE",
                "endData": end_data,
                "planId": str(plan_id),
                "planType": plan_type,
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_heating_plan_remove(
        self,
        vehicle_id: str,
        plan_id: str,
        serial_type: str = "5",
        require_rc_token: bool = False,
    ) -> str:
        """Remove a battery heating plan (optional command)."""
        return await self._signed_command(
            path=MAZDA_HEATING_PLAN_REMOVE,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_HEATING_PLANS_DELETE",
                "planId": str(plan_id),
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_heating_plan_availability(
        self,
        vehicle_id: str,
        plan_id: str,
        enabled: bool,
        serial_type: str = "5",
        require_rc_token: bool = False,
    ) -> str:
        """Enable or disable a battery heating plan (optional command)."""
        return await self._signed_command(
            path=MAZDA_HEATING_PLAN_AVAILABILITY,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_HEATING_PLANS_AVAILABILITY",
                "enabled": enabled,
                "planId": str(plan_id),
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_fota_plan(
        self,
        vehicle_id: str,
        appointment: bool,
        timestamp: str,
        serial_type: str = "1",
        require_rc_token: bool = False,
    ) -> str:
        """Schedule an OTA appointment (optional command)."""
        return await self._signed_command(
            path=MAZDA_CONTROL_FOTA_PLAN,
            vehicle_id=vehicle_id,
            payload={
                "command": "COMMAND_APPOINT_UPGRADE",
                "appointment": appointment,
                "timestamp": timestamp,
            },
            serial_type=serial_type,
            require_rc_token=require_rc_token,
            sign_omit_keys={"command", "rcToken"},
        )

    async def send_raw_command(
        self,
        vehicle_id: str,
        control: str,
        params: Optional[dict[str, Any]] = None,
        *,
        needs_pin: bool = True,
        wait: bool = True,
        timeout: float = 30.0,
        interval: float = 1.0,
    ) -> RawCommandResult:
        """Send an arbitrary signed command in the ``control/*`` family.

        This is the diagnostics path used to probe the app's parameters during
        live verification, not a normal control API. The control name is
        validated so it cannot escape the control family, and the request uses
        the same PIN, serial and signing flow as the typed commands.
        """
        if (
            not math.isfinite(timeout)
            or not math.isfinite(interval)
            or timeout <= 0
            or interval <= 0
        ):
            raise ValueError("timeout and interval must be positive finite values")

        control = control.strip("/")
        if not control or any(
            not part.isascii()
            or not part.replace("-", "").replace("_", "").isalnum()
            for part in control.split("/")
        ):
            raise ValueError(f"Invalid control endpoint: {control!r}")

        command_id = await self._signed_command(
            f"{MAZDA_CONTROL_PREFIX}/{control}",
            vehicle_id,
            dict(params or {}),
            require_rc_token=needs_pin,
            sign_omit_keys={"command"},
        )
        if not wait:
            return RawCommandResult(command_id=command_id)

        deadline = time.monotonic() + timeout
        while True:
            result = await self.control_result_status(vehicle_id, command_id)
            if result.status != CommandResultStatus.PENDING:
                return RawCommandResult(command_id=command_id, result=result)
            if time.monotonic() >= deadline:
                raise MazdaAPIError("The command did not confirm in time")
            await asyncio.sleep(interval)

    async def control_result(self, vehicle_id: str, command_id: str) -> dict[str, Any]:
        """Fetch the raw status payload of a signed command."""
        data = await self._request(
            MAZDA_CONTROL_RESULT,
            json_data={"vehicleId": vehicle_id, "commandId": command_id},
            auth_required=True,
        )
        return data if isinstance(data, dict) else {}

    async def control_result_status(
        self, vehicle_id: str, command_id: str
    ) -> CommandResult:
        """Fetch and classify the status of a signed command."""
        raw = await self.control_result(vehicle_id, command_id)
        result = CommandResult.from_payload(raw)
        if result.error_message:
            result.error_message = redact_text(
                result.error_message, (vehicle_id, command_id, self.device_id, self.access_token)
            )
        return result
