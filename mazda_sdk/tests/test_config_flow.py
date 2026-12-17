"""Tests for the Mazda config and options flows.

The flows are driven directly with a lightweight fake Home Assistant, because
the repository test environment does not ship the full Home Assistant test
framework. The API client is replaced with a fake that records the login calls.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.mazda_6e_cx6 import (
    _async_migrate_registry,
    async_migrate_entry,
)
from custom_components.mazda_6e_cx6.config_flow import (
    LOGIN_METHOD_EMAIL,
    LOGIN_METHOD_PASSWORD,
    DeparturePlanFlow,
    MazdaConfigFlow,
    MazdaOptionsFlow,
    _login_error,
    _plan_data,
    _plan_errors,
)
from homeassistant.config_entries import ConfigEntryState

from custom_components.mazda_6e_cx6.const import (
    CONF_PRIVATE_KEY,
    DOMAIN,
    PLAN_ENABLED,
    PLAN_TIME,
    PLAN_VEHICLE,
    PLAN_WEEKDAYS,
    SUBENTRY_PLAN,
)
from custom_components.mazda_6e_cx6.mazda import (
    AuthToken,
    MazdaAPIError,
    MazdaAuthError,
    MazdaConnectionError,
    MazdaPinError,
    MazdaRateLimitError,
    Vehicle,
)


class _FakeHass:
    """Minimal stand-in for HomeAssistant."""

    def async_create_task(self, coro):
        return asyncio.create_task(coro)


def _flow(source: str = "user") -> MazdaConfigFlow:
    flow = MazdaConfigFlow()
    flow.hass = _FakeHass()
    flow.context = {"source": source}
    flow.flow_id = "test-flow"
    flow.handler = "mazda_6e_cx6"
    return flow


class _FakeClient:
    """Fake Mazda client recording the login calls."""

    instances: list["_FakeClient"] = []
    error: Exception | None = None
    email_verify: bool = False
    device_error: Exception | None = None
    verify_error: Exception | None = None

    def __init__(self, **kwargs) -> None:
        self.private_key_pem = "test_private_key"
        self.public_key = "test_public_key"
        self.device_id = kwargs.get("device_id") or "test-device-id"
        self.user_id = "user-1"
        self.email_code_requests: list[str] = []
        self.password_logins: list[tuple[str, str, str | None]] = []
        self.email_code_logins: list[tuple[str, str, str | None]] = []
        self.device_code_requests: list[str] = []
        self.verify_calls: list[tuple[str, str]] = []
        self.closed = False
        type(self).instances.append(self)

    async def request_email_code(self, email: str) -> None:
        if self.error is not None:
            raise self.error
        self.email_code_requests.append(email)

    async def request_device_code(self, email: str) -> None:
        if type(self).device_error is not None:
            raise type(self).device_error
        self.device_code_requests.append(email)

    async def verify_device_code(self, email: str, code: str) -> None:
        if type(self).verify_error is not None:
            raise type(self).verify_error
        self.verify_calls.append((email, code))

    async def login_with_email_password(
        self, email: str, password: str, sales_country: str | None = None
    ) -> AuthToken:
        if self.error is not None:
            raise self.error
        self.password_logins.append((email, password, sales_country))
        return _token(email_verify=type(self).email_verify)

    async def login_with_email_code(
        self, email: str, code: str, sales_country: str | None = None
    ) -> AuthToken:
        if self.error is not None:
            raise self.error
        self.email_code_logins.append((email, code, sales_country))
        return _token()

    async def get_vehicles(self) -> list[Vehicle]:
        if self.error is not None:
            raise self.error
        return [
            Vehicle(car_id="car-1", vin="TESTVIN0000000001", series_name="Mazda 6e")
        ]

    async def close(self) -> None:
        self.closed = True


def _token(email_verify: bool = False) -> AuthToken:
    return AuthToken(
        access_token="test_access_token",
        refresh_token="test_refresh_token",
        cac_token="test_cac_token",
        user_id="user-1",
        email_verify=email_verify,
    )


@pytest.fixture(autouse=True)
def _reset_fake_client():
    _FakeClient.instances = []
    _FakeClient.error = None
    _FakeClient.email_verify = False
    _FakeClient.device_error = None
    _FakeClient.verify_error = None
    yield
    _FakeClient.instances = []
    _FakeClient.error = None
    _FakeClient.email_verify = False
    _FakeClient.device_error = None
    _FakeClient.verify_error = None


def _patched_flow(source: str = "user") -> MazdaConfigFlow:
    flow = _flow(source)
    flow.async_set_unique_id = AsyncMock()
    flow._abort_if_unique_id_configured = lambda *args, **kwargs: None
    return flow


@pytest.mark.asyncio
async def test_user_step_offers_password_and_email_code():
    flow = _flow()
    result = await flow.async_step_user()
    schema = result["data_schema"].schema
    assert result["step_id"] == "user"
    login_method = next(key for key in schema if key.schema == "login_method")
    assert login_method.default() == LOGIN_METHOD_PASSWORD
    assert set(schema[login_method].container) == {
        LOGIN_METHOD_PASSWORD,
        LOGIN_METHOD_EMAIL,
    }


@pytest.mark.asyncio
async def test_password_login_creates_entry():
    flow = _patched_flow()
    with patch(
        "custom_components.mazda_6e_cx6.config_flow.MazdaClient", _FakeClient
    ), patch(
        "custom_components.mazda_6e_cx6.config_flow._vehicle_device_entry",
        return_value=None,
    ):
        result = await flow.async_step_email_password(
            {
                "country": "ES",
                "email": "test.user@example.com",
                "password": "secret-password",
            }
        )

    assert result["type"] == "create_entry"
    data = result["data"]
    assert data["access_token"] == "test_access_token"
    assert data["refresh_token"] == "test_refresh_token"
    assert data["cac_token"] == "test_cac_token"
    assert data["private_key"] == "test_private_key"
    assert "vehicle_id" not in data
    assert data["email"] == "test.user@example.com"
    assert data["country"] == "ES"
    assert result["title"] == "test.user@example.com"
    flow.async_set_unique_id.assert_awaited_with("test.user@example.com")
    client = _FakeClient.instances[-1]
    assert client.password_logins == [
        ("test.user@example.com", "secret-password", "ES")
    ]
    assert client.closed is True


@pytest.mark.asyncio
async def test_password_login_requests_the_new_device_code():
    _FakeClient.email_verify = True
    flow = _patched_flow()
    with patch(
        "custom_components.mazda_6e_cx6.config_flow.MazdaClient", _FakeClient
    ), patch(
        "custom_components.mazda_6e_cx6.config_flow._vehicle_device_entry",
        return_value=None,
    ):
        result = await flow.async_step_email_password(
            {
                "country": "ES",
                "email": "test.user@example.com",
                "password": "secret-password",
            }
        )
        assert result["type"] == "form"
        assert result["step_id"] == "intl_device_code"
        client = _FakeClient.instances[-1]
        assert client.device_code_requests == ["test.user@example.com"]
        assert client.closed is False

        result = await flow.async_step_intl_device_code({"code": "123456"})

    assert result["type"] == "create_entry"
    assert client.verify_calls == [("test.user@example.com", "123456")]
    assert client.closed is True


@pytest.mark.asyncio
async def test_new_device_code_rejection_keeps_the_form():
    _FakeClient.email_verify = True
    _FakeClient.verify_error = MazdaAPIError("Device verification code was not accepted.")
    flow = _patched_flow()
    with patch(
        "custom_components.mazda_6e_cx6.config_flow.MazdaClient", _FakeClient
    ), patch(
        "custom_components.mazda_6e_cx6.config_flow._vehicle_device_entry",
        return_value=None,
    ):
        await flow.async_step_email_password(
            {
                "country": "ES",
                "email": "test.user@example.com",
                "password": "secret-password",
            }
        )
        result = await flow.async_step_intl_device_code({"code": "000000"})

    assert result["type"] == "form"
    assert result["step_id"] == "intl_device_code"
    assert result["errors"] == {"base": "bad_code"}


@pytest.mark.asyncio
async def test_device_code_request_failure_returns_to_password_form():
    _FakeClient.email_verify = True
    _FakeClient.device_error = MazdaConnectionError("offline")
    flow = _patched_flow()
    with patch(
        "custom_components.mazda_6e_cx6.config_flow.MazdaClient", _FakeClient
    ), patch(
        "custom_components.mazda_6e_cx6.config_flow._vehicle_device_entry",
        return_value=None,
    ):
        result = await flow.async_step_email_password(
            {
                "country": "ES",
                "email": "test.user@example.com",
                "password": "secret-password",
            }
        )

    assert result["type"] == "form"
    assert result["step_id"] == "email_password"
    assert result["errors"] == {"base": "cannot_connect"}
    assert _FakeClient.instances[-1].closed is True


@pytest.mark.asyncio
async def test_new_device_code_rate_limit_is_mapped():
    _FakeClient.email_verify = True
    _FakeClient.verify_error = MazdaRateLimitError("too many attempts")
    flow = _patched_flow()
    with patch(
        "custom_components.mazda_6e_cx6.config_flow.MazdaClient", _FakeClient
    ), patch(
        "custom_components.mazda_6e_cx6.config_flow._vehicle_device_entry",
        return_value=None,
    ):
        await flow.async_step_email_password(
            {
                "country": "ES",
                "email": "test.user@example.com",
                "password": "secret-password",
            }
        )
        result = await flow.async_step_intl_device_code({"code": "000000"})

    assert result["type"] == "form"
    assert result["step_id"] == "intl_device_code"
    assert result["errors"] == {"base": "too_many_codes"}


@pytest.mark.asyncio
async def test_failure_after_device_verification_returns_to_password_form():
    _FakeClient.email_verify = True
    flow = _patched_flow()
    with patch(
        "custom_components.mazda_6e_cx6.config_flow.MazdaClient", _FakeClient
    ), patch(
        "custom_components.mazda_6e_cx6.config_flow._vehicle_device_entry",
        return_value=None,
    ):
        await flow.async_step_email_password(
            {
                "country": "ES",
                "email": "test.user@example.com",
                "password": "secret-password",
            }
        )
        _FakeClient.error = MazdaConnectionError("offline")
        result = await flow.async_step_intl_device_code({"code": "123456"})

    assert result["type"] == "form"
    assert result["step_id"] == "email_password"
    assert result["errors"] == {"base": "cannot_connect"}
    assert _FakeClient.instances[-1].closed is True


@pytest.mark.asyncio
async def test_async_remove_closes_a_pending_client():
    flow = _flow()
    client = _FakeClient()
    flow._pending_client = client
    flow._pending_token = _token(email_verify=True)

    flow.async_remove()
    await asyncio.sleep(0)

    assert client.closed is True
    assert flow._pending_client is None
    assert flow._pending_token is None


@pytest.mark.asyncio
async def test_device_code_step_without_pending_login_aborts():
    flow = _flow()
    result = await flow.async_step_intl_device_code({"code": "123456"})
    assert result["type"] == "abort"
    assert result["reason"] == "login_expired"


@pytest.mark.asyncio
async def test_invalid_credentials_map_to_invalid_auth():
    _FakeClient.error = MazdaAuthError("Authentication failed: bad credentials")
    flow = _patched_flow()
    with patch(
        "custom_components.mazda_6e_cx6.config_flow.MazdaClient", _FakeClient
    ):
        result = await flow.async_step_email_password(
            {
                "country": "ES",
                "email": "test.user@example.com",
                "password": "wrong-password",
            }
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_auth"}


@pytest.mark.asyncio
async def test_email_code_flow_requests_code_and_creates_entry():
    flow = _patched_flow()
    with patch(
        "custom_components.mazda_6e_cx6.config_flow.MazdaClient", _FakeClient
    ):
        request_result = await flow.async_step_intl_email(
            {"country": "ES", "email": "test.user@example.com"}
        )
        assert request_result["step_id"] == "intl_email_code"
        assert _FakeClient.instances[-1].email_code_requests == [
            "test.user@example.com"
        ]

    with patch(
        "custom_components.mazda_6e_cx6.config_flow.MazdaClient", _FakeClient
    ), patch(
        "custom_components.mazda_6e_cx6.config_flow._vehicle_device_entry",
        return_value=None,
    ):
        result = await flow.async_step_intl_email_code({"auth_code": "123456"})

    assert result["type"] == "create_entry"
    assert result["data"]["access_token"] == "test_access_token"
    assert _FakeClient.instances[-1].email_code_logins == [
        ("test.user@example.com", "123456", "ES")
    ]


@pytest.mark.asyncio
async def test_login_without_vehicles_keeps_the_form():
    class _NoVehicleClient(_FakeClient):
        async def get_vehicles(self):
            return []

    flow = _patched_flow()
    with patch(
        "custom_components.mazda_6e_cx6.config_flow.MazdaClient", _NoVehicleClient
    ):
        result = await flow.async_step_email_password(
            {
                "country": "ES",
                "email": "test.user@example.com",
                "password": "secret-password",
            }
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "no_vehicles"}


def test_login_error_mapping():
    assert _login_error(MazdaRateLimitError("too many")) == "too_many_codes"
    assert (
        _login_error(MazdaAuthError("CAC_1_1_01_024 not registered"))
        == "account_not_registered"
    )
    assert _login_error(MazdaAuthError("APP_1_1_07_002 bad code")) == "bad_code"
    assert _login_error(MazdaAuthError("rejected")) == "invalid_auth"
    assert _login_error(MazdaConnectionError("offline")) == "cannot_connect"


class _FakeConfigEntries:
    """Config entries registry stub returning one fake entry."""

    def __init__(self, entry):
        self._entry = entry

    def async_get_known_entry(self, entry_id):
        return self._entry


class _PinClient:
    """Fake client for the options-flow PIN validation."""

    def __init__(self, error=None) -> None:
        self.error = error
        self.calls: list[str] = []

    async def check_control_code(self, pin: str) -> str:
        self.calls.append(pin)
        if self.error is not None:
            raise self.error
        return "rc-token"


def _options_flow(
    options: dict | None = None, client: _PinClient | None = None
) -> MazdaOptionsFlow:
    runtime = type("Runtime", (), {"client": client or _PinClient()})()
    entry = type(
        "Entry", (), {"options": options or {}, "runtime_data": runtime}
    )()
    flow = MazdaOptionsFlow()
    flow.hass = type("Hass", (), {"config_entries": _FakeConfigEntries(entry)})()
    flow.handler = "test-entry"
    return flow


@pytest.mark.asyncio
async def test_options_flow_exposes_mazda_environments():
    flow = _options_flow()
    result = await flow.async_step_init()
    schema = result["data_schema"].schema
    environment = next(
        value for key, value in schema.items() if key.schema == "environment"
    )
    values = [option["value"] for option in environment.config["options"]]
    assert values == ["prod_eu", "preprod_eu", "asia"]


@pytest.mark.asyncio
async def test_options_flow_round_trip():
    flow = _options_flow()
    result = await flow.async_step_init(
        {"scan_interval": 10, "environment": "preprod_eu"}
    )
    assert result["type"] == "create_entry"
    assert result["data"]["scan_interval"] == 10
    assert result["data"]["environment"] == "preprod_eu"


@pytest.mark.asyncio
async def test_live_telemetry_option_is_off_by_default_and_europe_only():
    flow = _options_flow()
    result = await flow.async_step_init()
    marker = next(
        key for key in result["data_schema"].schema if key.schema == "live_telemetry"
    )
    assert marker.default() is False

    result = await flow.async_step_init({"live_telemetry": True})
    assert result["data"]["live_telemetry"] is True

    result = await flow.async_step_init({"live_telemetry": True, "environment": "asia"})
    assert "live_telemetry" not in result["data"]

    result = await _options_flow({"environment": "asia"}).async_step_init()
    assert all(key.schema != "live_telemetry" for key in result["data_schema"].schema)


@pytest.mark.asyncio
async def test_options_flow_validates_a_new_pin():
    client = _PinClient()
    flow = _options_flow(client=client)
    result = await flow.async_step_init(
        {"scan_interval": 300, "store_pin": True, "control_pin": "123456"}
    )

    assert result["type"] == "create_entry"
    assert result["data"]["control_pin"] == "123456"
    assert client.calls == ["123456"]


@pytest.mark.asyncio
async def test_options_flow_rejects_an_invalid_pin_format():
    client = _PinClient()
    flow = _options_flow(client=client)
    result = await flow.async_step_init(
        {"scan_interval": 300, "store_pin": True, "control_pin": "12a"}
    )

    assert result["type"] == "form"
    assert result["errors"] == {"control_pin": "invalid_pin_format"}
    assert client.calls == []


@pytest.mark.asyncio
async def test_options_flow_reports_the_remaining_pin_attempts():
    client = _PinClient(MazdaPinError("rejected", attempts_left=2))
    flow = _options_flow(client=client)
    result = await flow.async_step_init(
        {"scan_interval": 300, "store_pin": True, "control_pin": "999999"}
    )

    assert result["type"] == "form"
    assert result["errors"] == {"control_pin": "invalid_pin_attempts"}
    assert result["description_placeholders"] == {"attempts": "2"}


@pytest.mark.asyncio
async def test_options_flow_keeps_an_existing_pin_without_re_entering_it():
    client = _PinClient()
    flow = _options_flow(options={"control_pin": "123456"}, client=client)
    result = await flow.async_step_init({"scan_interval": 300, "store_pin": True})

    assert result["type"] == "create_entry"
    assert result["data"]["control_pin"] == "123456"
    assert client.calls == []


@pytest.mark.asyncio
async def test_options_flow_removes_the_pin():
    flow = _options_flow(options={"control_pin": "123456"})
    result = await flow.async_step_init({"scan_interval": 300, "store_pin": False})

    assert result["type"] == "create_entry"
    assert "control_pin" not in result["data"]


@pytest.mark.asyncio
async def test_options_flow_requires_a_pin_when_storing_without_existing_one():
    flow = _options_flow()
    result = await flow.async_step_init({"scan_interval": 300, "store_pin": True})

    assert result["type"] == "form"
    assert result["errors"] == {"control_pin": "pin_required"}


@pytest.mark.asyncio
async def test_options_flow_refuses_to_save_a_pin_without_a_loaded_entry():
    entry = type("Entry", (), {"options": {}})()
    flow = MazdaOptionsFlow()
    flow.hass = type("Hass", (), {"config_entries": _FakeConfigEntries(entry)})()
    flow.handler = "test-entry"

    result = await flow.async_step_init(
        {"scan_interval": 300, "store_pin": True, "control_pin": "123456"}
    )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "not_loaded"}


@pytest.mark.asyncio
async def test_options_flow_maps_a_gateway_rate_limit():
    client = _PinClient(MazdaRateLimitError("429", status_code=429))
    flow = _options_flow(client=client)
    result = await flow.async_step_init(
        {"scan_interval": 300, "store_pin": True, "control_pin": "123456"}
    )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "rate_limited"}


@pytest.mark.asyncio
async def test_options_flow_maps_a_control_code_lockout():
    client = _PinClient(
        MazdaRateLimitError("No control-code attempts left", code="HW_1_1_01_047")
    )
    flow = _options_flow(client=client)
    result = await flow.async_step_init(
        {"scan_interval": 300, "store_pin": True, "control_pin": "123456"}
    )

    assert result["type"] == "form"
    assert result["errors"] == {"control_pin": "pin_locked"}


def test_departure_plan_validation_and_data():
    assert _plan_errors({"name": "", "weekdays": ["mon"]}) == {
        "name": "name_required"
    }
    assert _plan_errors({"name": "Work", "weekdays": []}) == {
        "weekdays": "weekday_required"
    }
    data = _plan_data(
        {
            "name": " Work ",
            "time": "07:30:00",
            "weekdays": ["wed", "mon"],
            "temperature": 21.5,
            "frost": True,
            "frost_below": 2.0,
        }
    )
    assert data == {
        "time": "07:30",
        "weekdays": ["mon", "wed"],
        "temperature": 21.5,
        "frost": True,
        "frost_below": 2.0,
    }


def test_departure_subentry_is_only_offered_with_a_control_key():
    entry = type("Entry", (), {"data": {}})()
    assert MazdaConfigFlow.async_get_supported_subentry_types(entry) == {}

    entry = type("Entry", (), {"data": {CONF_PRIVATE_KEY: "key"}})()
    assert MazdaConfigFlow.async_get_supported_subentry_types(entry) == {
        SUBENTRY_PLAN: DeparturePlanFlow
    }


@pytest.mark.asyncio
async def test_departure_plan_flow_offers_a_vehicle_selector_with_two_cars():
    vehicles = [
        Vehicle(car_id="car-1", vin="VIN1", series_name="Mazda 6e"),
        Vehicle(car_id="car-2", vin="VIN2", series_name="Mazda CX-6e"),
    ]
    entry = type(
        "Entry",
        (),
        {
            "state": ConfigEntryState.LOADED,
            "runtime_data": type(
                "Runtime",
                (),
                {
                    "coordinator": type(
                        "Coordinator", (), {"vehicles": vehicles}
                    )()
                },
            )(),
        },
    )()
    flow = DeparturePlanFlow()
    flow.hass = type(
        "Hass", (), {"config_entries": _FakeConfigEntries(entry)}
    )()
    flow.handler = "test-entry"
    flow.context = {"source": "user"}

    form = await flow.async_step_user()
    fields = {key.schema for key in form["data_schema"].schema}
    assert "vehicle_id" in fields

    result = await flow.async_step_user(
        {
            "name": "Gym",
            "time": "18:00:00",
            "weekdays": ["tue", "thu"],
            "temperature": 20.0,
            "frost": False,
            "frost_below": 3.0,
            "vehicle_id": "car-2",
        }
    )
    assert result["type"] == "create_entry"
    assert result["data"][PLAN_VEHICLE] == "car-2"


@pytest.mark.asyncio
async def test_departure_plan_flow_creates_a_plan():
    vehicle = Vehicle(car_id="car-1", vin="VIN", series_name="Mazda 6e")
    entry = type(
        "Entry",
        (),
        {
            "state": ConfigEntryState.LOADED,
            "runtime_data": type(
                "Runtime",
                (),
                {
                    "coordinator": type(
                        "Coordinator", (), {"vehicles": [vehicle]}
                    )()
                },
            )(),
        },
    )()
    flow = DeparturePlanFlow()
    flow.hass = type(
        "Hass", (), {"config_entries": _FakeConfigEntries(entry)}
    )()
    flow.handler = "test-entry"
    flow.context = {"source": "user"}

    form = await flow.async_step_user()
    assert form["step_id"] == "user"

    result = await flow.async_step_user(
        {
            "name": "Work",
            "time": "07:30:00",
            "weekdays": ["mon", "tue"],
            "temperature": 21.0,
            "frost": False,
            "frost_below": 3.0,
        }
    )
    assert result["type"] == "create_entry"
    assert result["title"] == "Work"
    assert result["data"][PLAN_TIME] == "07:30"
    assert result["data"][PLAN_WEEKDAYS] == ["mon", "tue"]
    assert result["data"][PLAN_VEHICLE] == "car-1"
    assert result["data"][PLAN_ENABLED] is True


class _MigrationEntries:
    def __init__(self, entry):
        self.entry = entry

    def async_entries(self, domain):
        assert domain == DOMAIN
        return [self.entry]

    def async_update_entry(self, entry, **kwargs):
        for key, value in kwargs.items():
            setattr(entry, key, value)


@pytest.mark.asyncio
async def test_entry_migration_converts_seconds_and_email_identity():
    entry = SimpleNamespace(
        entry_id="entry-1",
        version=1,
        unique_id="TESTVIN0000000001",
        title="Mazda 6e",
        data={"email": "Test.User@Example.com"},
        options={"scan_interval": 120},
    )
    hass = SimpleNamespace(config_entries=_MigrationEntries(entry))

    assert await async_migrate_entry(hass, entry) is True
    assert entry.version == 2
    assert entry.options["scan_interval"] == 2
    assert entry.unique_id == "test.user@example.com"
    assert entry.title == "test.user@example.com"


class _FakeDeviceRegistry:
    def __init__(self, devices):
        self.devices = devices
        self.updates = []

    def async_get_device(self, identifiers):
        for device in self.devices:
            if device.identifiers & identifiers:
                return device
        return None

    def async_update_device(self, device_id, **kwargs):
        self.updates.append((device_id, kwargs))
        device = next(item for item in self.devices if item.id == device_id)
        device.identifiers = kwargs.get("new_identifiers", device.identifiers)
        device.name = kwargs.get("name", device.name)


class _FakeEntityRegistry:
    def __init__(self, entities):
        self.entities = entities
        self.updates = []

    def async_entries_for_config_entry(self, entry_id):
        return self.entities

    def async_update_entity(self, entity_id, new_unique_id):
        self.updates.append((entity_id, new_unique_id))


@pytest.mark.asyncio
async def test_registry_migration_moves_car_and_plan_devices_to_vin():
    car = SimpleNamespace(
        id="device-car",
        identifiers={(DOMAIN, "car-1")},
        name="Old car",
        config_entries={"entry-1"},
    )
    plan = SimpleNamespace(
        id="device-plan",
        identifiers={(DOMAIN, "car-1_plan-1")},
        name="Old plan",
        config_entries={"entry-1"},
    )
    devices = _FakeDeviceRegistry([car, plan])
    entities = _FakeEntityRegistry(
        [SimpleNamespace(entity_id="sensor.soc", unique_id="mazda_car-1_battery_soc")]
    )
    entry = SimpleNamespace(
        entry_id="entry-1",
        subentries={"plan-1": SimpleNamespace(title="Work")},
    )
    vehicle = Vehicle(
        car_id="car-1", vin="TESTVIN0000000001", car_name="My car"
    )

    with patch(
        "custom_components.mazda_6e_cx6.dr.async_get", return_value=devices
    ), patch(
        "custom_components.mazda_6e_cx6.dr.async_entries_for_config_entry",
        return_value=[car, plan],
    ), patch(
        "custom_components.mazda_6e_cx6.er.async_get", return_value=entities
    ), patch(
        "custom_components.mazda_6e_cx6.er.async_entries_for_config_entry",
        return_value=entities.entities,
    ):
        await _async_migrate_registry(SimpleNamespace(), entry, [vehicle])

    assert car.identifiers == {(DOMAIN, "TESTVIN0000000001")}
    assert plan.identifiers == {(DOMAIN, "TESTVIN0000000001_plan-1")}
    assert entities.updates == [("sensor.soc", "TESTVIN0000000001_battery_soc")]


@pytest.mark.asyncio
async def test_reauth_starts_from_the_stored_account():
    from custom_components.mazda_6e_cx6.const import (
        CONF_CLIENT_PROFILE,
        CONF_COUNTRY,
        CONF_EMAIL,
        CONF_ENVIRONMENT,
    )

    flow = _patched_flow(source="reauth")
    entry = SimpleNamespace(
        data={
            "device_id": "device-1",
            "private_key": "private",
            "public_key": "public",
            CONF_EMAIL: "user@example.com",
            CONF_COUNTRY: "PT",
        },
        options={CONF_ENVIRONMENT: "asia", CONF_CLIENT_PROFILE: "apk"},
    )
    flow._get_reauth_entry = lambda: entry

    result = await flow.async_step_reauth({})

    assert result["step_id"] == "email_password"
    schema = {key.schema: key for key in result["data_schema"].schema}
    assert schema[CONF_EMAIL].default() == "user@example.com"
    assert schema[CONF_COUNTRY].default() == "PT"
    assert schema[CONF_ENVIRONMENT].default() == "asia"
    assert flow._reauth_identity[CONF_CLIENT_PROFILE] == "apk"


def test_login_client_uses_the_selected_environment_and_profile():
    flow = _flow()
    client = flow._login_client("ES", "asia", "apk")
    assert client.environment == "asia"
    assert client.client_profile == "apk"
    assert client.base_url == "https://cma.iov.changanauto.sg"


def test_vehicle_device_lookup_uses_the_vin_identifier():
    from custom_components.mazda_6e_cx6.config_flow import _vehicle_device_entry

    entry = SimpleNamespace(entry_id="entry-1")
    device = SimpleNamespace(primary_config_entry="entry-1")

    class _Registry:
        def async_get_devices(self, identifiers):
            assert identifiers == {(DOMAIN, "TESTVIN0000000001")}
            return [device]

    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_get_entry=lambda entry_id: entry if entry_id == "entry-1" else None
        )
    )

    with patch(
        "custom_components.mazda_6e_cx6.config_flow.dr.async_get",
        return_value=_Registry(),
    ):
        assert _vehicle_device_entry(hass, "car-1", "TESTVIN0000000001") is entry


@pytest.mark.asyncio
async def test_options_flow_exposes_and_saves_the_client_profile():
    flow = _options_flow()
    result = await flow.async_step_init()
    schema = result["data_schema"].schema
    profile = next(
        value for key, value in schema.items() if key.schema == "client_profile"
    )
    assert profile.config["options"] == ["reference", "apk"]

    result = await flow.async_step_init(
        {"scan_interval": 5, "client_profile": "apk"}
    )
    assert result["data"]["client_profile"] == "apk"


def test_build_client_forwards_the_selected_profile_and_environment():
    from custom_components.mazda_6e_cx6 import _build_client
    from custom_components.mazda_6e_cx6.const import (
        CONF_ACCESS_TOKEN,
        CONF_CLIENT_PROFILE,
        CONF_ENVIRONMENT,
    )

    entry = SimpleNamespace(
        entry_id="entry-1",
        data={CONF_ACCESS_TOKEN: "token", "country": "ES"},
        options={CONF_CLIENT_PROFILE: "apk", CONF_ENVIRONMENT: "asia"},
    )
    with patch(
        "custom_components.mazda_6e_cx6.MazdaClient"
    ) as client_cls, patch(
        "custom_components.mazda_6e_cx6.get_async_client",
        return_value=object(),
    ):
        _build_client(SimpleNamespace(), entry)

    kwargs = client_cls.call_args.kwargs
    assert kwargs["client_profile"] == "apk"
    assert kwargs["device_name"] == "Home Assistant"


@pytest.mark.asyncio
async def test_registry_migration_keeps_the_car_id_for_an_empty_vin():
    car = SimpleNamespace(
        id="device-car",
        identifiers={(DOMAIN, "car-1")},
        name="Old car",
        config_entries={"entry-1"},
    )
    devices = _FakeDeviceRegistry([car])
    entities = _FakeEntityRegistry(
        [SimpleNamespace(entity_id="sensor.soc", unique_id="mazda_car-1_battery_soc")]
    )
    entry = SimpleNamespace(entry_id="entry-1", subentries={})
    vehicle = Vehicle(car_id="car-1", vin="")

    with patch(
        "custom_components.mazda_6e_cx6.dr.async_get", return_value=devices
    ), patch(
        "custom_components.mazda_6e_cx6.dr.async_entries_for_config_entry",
        return_value=[car],
    ), patch(
        "custom_components.mazda_6e_cx6.er.async_get", return_value=entities
    ), patch(
        "custom_components.mazda_6e_cx6.er.async_entries_for_config_entry",
        return_value=entities.entities,
    ):
        await _async_migrate_registry(SimpleNamespace(), entry, [vehicle])

    assert car.identifiers == {(DOMAIN, "car-1")}
    assert entities.updates == [("sensor.soc", "car-1_battery_soc")]


@pytest.mark.parametrize(
    ("entry_data", "unique_id", "login_email", "expected"),
    [
        ({"email": "same@example.com", "user_id": "different"}, "same@example.com",
         "same@example.com", False),
        ({"email": "same@example.com"}, "same@example.com", "different@example.com", False),
        ({"email": " SAME@example.com "}, "same@example.com", "same@example.com", True),
        ({"vehicle_id": "car-1"}, "old-placeholder", "same@example.com", True),
        ({}, "old-placeholder", "same@example.com", False),
    ],
)
async def test_reauth_verifies_account_before_persisting(entry_data, unique_id, login_email, expected):
    flow = _patched_flow(source="reauth")
    entry = SimpleNamespace(entry_id="entry-1", data=entry_data, options={}, unique_id=unique_id)
    flow.hass.config_entries = SimpleNamespace(async_entries=lambda domain: [entry])
    flow._get_reauth_entry = lambda: entry
    flow.async_update_reload_and_abort = lambda *args, **kwargs: kwargs
    client = _FakeClient()
    token = AuthToken(access_token="test_access_token", user_id="user-1")

    result = await flow._async_finish_login(
        client, token, {"email": login_email}, step_id="email_password", errors={}
    )

    if expected:
        assert result["reason"] == "reauth_successful"
        assert result["data_updates"]["user_id"] == "user-1"
    else:
        assert result["errors"] == {"base": "wrong_account"}
    assert client.closed


@pytest.mark.parametrize("stage", ["first_refresh", "precondition", "platforms", "cancel"])
async def test_setup_failure_unwinds_owned_resources(monkeypatch, stage):
    import custom_components.mazda_6e_cx6 as integration

    from homeassistant.exceptions import ConfigEntryNotReady

    entry = SimpleNamespace(
        entry_id="test-entry",
        options={},
        data={"device_id": "test-device", "public_key": "test-public-key",
              "private_key": "test-private-key", "vehicle_ids": ["car-1"]},
        subentries={},
        async_on_unload=lambda callback: None,
    )
    vehicle = Vehicle(car_id="car-1", vin="")
    failure = (ConfigEntryNotReady("no vehicles") if stage == "first_refresh" else
               asyncio.CancelledError() if stage == "cancel" else RuntimeError("load failed"))
    client = SimpleNamespace(close=AsyncMock())
    coordinator = SimpleNamespace(
        preconditioners={},
        vehicles=[vehicle],
        vehicle_uses_mqtt=lambda car_id: False,
        async_shutdown=AsyncMock(),
        async_config_entry_first_refresh=AsyncMock(
            side_effect=failure if stage == "first_refresh" else None
        ),
    )
    preconditioner = SimpleNamespace(
        async_load=AsyncMock(side_effect=failure if stage == "precondition" else None),
        async_unload=AsyncMock(),
    )
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_forward_entry_setups=AsyncMock(
                side_effect=failure if stage in ("platforms", "cancel") else None
            ),
            async_unload_platforms=AsyncMock(return_value=True),
        )
    )
    monkeypatch.setattr(integration, "_build_client", lambda *args: client)
    monkeypatch.setattr(integration, "MazdaDataUpdateCoordinator", lambda *args, **kwargs: coordinator)
    monkeypatch.setattr(
        integration, "_charging_store",
        lambda *args: SimpleNamespace(async_load=AsyncMock(return_value={})),
    )
    monkeypatch.setattr(integration, "_async_migrate_registry", AsyncMock())
    monkeypatch.setattr(integration, "Preconditioner", lambda *args: preconditioner)

    with pytest.raises(type(failure)):
        await integration.async_setup_entry(hass, entry)

    assert not hasattr(entry, "runtime_data")
    client.close.assert_awaited_once()
    coordinator.async_shutdown.assert_awaited_once()
    if stage != "first_refresh":
        preconditioner.async_unload.assert_awaited_once()
    if stage in {"platforms", "cancel"}:
        hass.config_entries.async_unload_platforms.assert_awaited_once()
    else:
        hass.config_entries.async_forward_entry_setups.assert_not_awaited()
