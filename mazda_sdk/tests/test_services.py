"""Tests for the Mazda diagnostics services."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import ServiceValidationError

from custom_components.mazda_6e_cx6.const import DOMAIN
from custom_components.mazda_6e_cx6.mazda import (
    CommandResult,
    CommandResultStatus,
    MazdaAPIError,
    RawCommandResult,
    Vehicle,
)
from custom_components.mazda_6e_cx6.services import (
    async_send_raw_command,
    setup_preconditioning_services,
)


class _FakeClient:
    """Fake SDK client for the raw-command service."""

    private_key_pem = "test-private-key"

    def __init__(self, result=None, error=None) -> None:
        self.result = result or RawCommandResult(
            command_id="cmd-1",
            result=CommandResult(
                code=0,
                status=CommandResultStatus.SUCCESS,
                raw={"ok": True},
            ),
        )
        self.error = error
        self.calls: list[tuple] = []

    async def send_raw_command(
        self,
        vehicle_id: str,
        control: str,
        params: dict,
        *,
        needs_pin: bool,
    ) -> RawCommandResult:
        self.calls.append((vehicle_id, control, params, needs_pin))
        if self.error is not None:
            raise self.error
        return self.result


class _FakeCoordinator:
    def __init__(self, client: _FakeClient) -> None:
        self.client = client
        self.refreshes = 0
        self.preconditioners = {}

    async def async_request_refresh(self) -> None:
        self.refreshes += 1


class _FakeEntry:
    state = ConfigEntryState.LOADED

    def __init__(self, coordinator: _FakeCoordinator) -> None:
        self.runtime_data = SimpleNamespace(coordinator=coordinator)


class _FakeHass:
    def __init__(self, entries: list[_FakeEntry]) -> None:
        self.config_entries = SimpleNamespace(
            async_entries=lambda domain: entries if domain == DOMAIN else []
        )


class _FakeRegistry:
    def __init__(self, device=None) -> None:
        self.device = device

    def async_get(self, device_id: str):
        return self.device


def _hass_with(client: _FakeClient, vehicles: list[Vehicle] | None = None):
    coordinator = _FakeCoordinator(client)
    entry = _FakeEntry(coordinator)
    hass = _FakeHass([entry])
    coordinator.vehicles = (
        [Vehicle(car_id="car-1", vin="TESTVIN0000000001", series_name="Mazda 6e")]
        if vehicles is None
        else vehicles
    )
    return hass, coordinator


@pytest.mark.asyncio
async def test_send_raw_command_returns_the_result_and_refreshes():
    client = _FakeClient()
    hass, coordinator = _hass_with(client)

    result = await async_send_raw_command(
        hass,
        SimpleNamespace(
            data={
                "control": "windows",
                "params": {"command": "window", "open": False},
            }
        ),
    )

    assert result["success"] is True
    assert result["command_id"] == "cmd-1"
    assert result["result"]["status"] == "success"
    assert client.calls == [
        ("car-1", "windows", {"command": "window", "open": False}, True)
    ]
    assert coordinator.refreshes == 1


@pytest.mark.asyncio
async def test_send_raw_command_can_disable_the_pin():
    client = _FakeClient()
    hass, coordinator = _hass_with(client)

    await async_send_raw_command(
        hass,
        SimpleNamespace(
            data={
                "control": "condition-inquiry",
                "params": {"command": "COMMAND_GET_NEW_CONDITION"},
                "needs_pin": False,
            }
        ),
    )

    assert client.calls == [
        ("car-1", "condition-inquiry", {"command": "COMMAND_GET_NEW_CONDITION"}, False)
    ]
    assert coordinator.refreshes == 1


@pytest.mark.asyncio
async def test_send_raw_command_maps_a_gateway_error():
    client = _FakeClient(error=MazdaAPIError("Operation failed", code="APP_1_1_05_001"))
    hass, _ = _hass_with(client)

    result = await async_send_raw_command(
        hass, SimpleNamespace(data={"control": "windows", "params": {}})
    )

    assert result["success"] is False
    assert result["code"] == "APP_1_1_05_001"
    assert "Operation failed" in result["error"]


@pytest.mark.asyncio
async def test_send_raw_command_requires_a_device_with_several_vehicles():
    client = _FakeClient()
    hass, _ = _hass_with(
        client,
        vehicles=[
            Vehicle(car_id="car-1", vin="TESTVIN0000000001"),
            Vehicle(car_id="car-2", vin="TESTVIN0000000002"),
        ],
    )

    with pytest.raises(ServiceValidationError) as err:
        await async_send_raw_command(
            hass, SimpleNamespace(data={"control": "windows", "params": {}})
        )

    assert err.value.translation_key == "device_required"


@pytest.mark.asyncio
async def test_send_raw_command_without_vehicles_raises_no_vehicle():
    hass, _ = _hass_with(_FakeClient(), vehicles=[])

    with pytest.raises(ServiceValidationError) as err:
        await async_send_raw_command(
            hass, SimpleNamespace(data={"control": "windows", "params": {}})
        )

    assert err.value.translation_key == "no_vehicle"


@pytest.mark.asyncio
async def test_send_raw_command_requires_the_control_key():
    client = _FakeClient()
    client.private_key_pem = ""
    hass, _ = _hass_with(client)

    with pytest.raises(ServiceValidationError) as err:
        await async_send_raw_command(
            hass, SimpleNamespace(data={"control": "windows", "params": {}})
        )

    assert err.value.translation_key == "no_control"


@pytest.mark.asyncio
async def test_send_raw_command_unknown_device():
    hass, _ = _hass_with(_FakeClient())
    with patch(
        "custom_components.mazda_6e_cx6.services.dr.async_get",
        return_value=_FakeRegistry(None),
    ):
        with pytest.raises(ServiceValidationError) as err:
            await async_send_raw_command(
                hass,
                SimpleNamespace(
                    data={
                        "device_id": "missing-device",
                        "control": "windows",
                        "params": {},
                    }
                ),
            )

    assert err.value.translation_key == "unknown_device"


@pytest.mark.asyncio
async def test_send_raw_command_reports_a_car_side_failure():
    client = _FakeClient(
        result=RawCommandResult(
            command_id="cmd-1",
            result=CommandResult(
                code=1,
                status=CommandResultStatus.FAILED,
                error_message="rejected by car",
                raw={},
            ),
        )
    )
    hass, _ = _hass_with(client)

    result = await async_send_raw_command(
        hass, SimpleNamespace(data={"control": "windows", "params": {}})
    )

    assert result["success"] is False
    assert result["code"] == 1
    assert result["error"] == "rejected by car"
    assert result["command_id"] == "cmd-1"


@pytest.mark.asyncio
async def test_send_raw_command_rejects_an_invalid_control():
    client = _FakeClient()
    hass, _ = _hass_with(client)

    for control in ("../auth/login", "", "wind ows", "ventanas\u00f1"):
        with pytest.raises(ServiceValidationError) as err:
            await async_send_raw_command(
                hass, SimpleNamespace(data={"control": control, "params": {}})
            )
        assert err.value.translation_key == "invalid_control"
    assert client.calls == []


@pytest.mark.asyncio
async def test_send_raw_command_redacts_credentials_from_the_result():
    client = _FakeClient(
        result=RawCommandResult(
            command_id="cmd-1",
            result=CommandResult(
                code=0,
                status=CommandResultStatus.SUCCESS,
                raw={
                    "rcToken": "secret",
                    "controlPin": "1234",
                    "controlToken": "t",
                    "caControlToken": "c",
                    "private_key_pem": "p",
                    "nested": {"token": "x", "ok": 1},
                },
            ),
        )
    )
    hass, _ = _hass_with(client)

    result = await async_send_raw_command(
        hass, SimpleNamespace(data={"control": "windows", "params": {}})
    )

    assert result["success"] is True
    assert result["result"]["raw"]["rcToken"] == "[redacted]"
    assert result["result"]["raw"]["controlPin"] == "[redacted]"
    assert result["result"]["raw"]["controlToken"] == "[redacted]"
    assert result["result"]["raw"]["caControlToken"] == "[redacted]"
    assert result["result"]["raw"]["private_key_pem"] == "[redacted]"
    assert result["result"]["raw"]["nested"]["token"] == "[redacted]"
    assert result["result"]["raw"]["nested"]["ok"] == 1


@pytest.mark.asyncio
async def test_service_registration_is_admin_only_and_the_handler_is_callable():
    client = _FakeClient()
    hass, coordinator = _hass_with(client)
    with patch(
        "custom_components.mazda_6e_cx6.services.async_register_admin_service"
    ) as register:
        from custom_components.mazda_6e_cx6.services import setup_services

        setup_services(hass)

    register.assert_called_once()
    assert register.call_args.args[0] is hass
    assert register.call_args.args[1] == DOMAIN
    assert register.call_args.args[2] == "send_raw_command"
    assert register.call_args.kwargs["supports_response"] is SupportsResponse.ONLY

    handler = register.call_args.args[3]
    result = await handler(
        SimpleNamespace(data={"control": "windows", "params": {}})
    )
    assert result["success"] is True
    assert coordinator.refreshes == 1


class _FakePreconditioner:
    """Fake preconditioner recording the service calls."""

    def __init__(self) -> None:
        self.starts: list[dict] = []
        self.stops: list[dict] = []
        self.skips = 0

    async def async_start(self, **kwargs):
        self.starts.append(kwargs)
        return ["seat_heat"]

    async def async_stop(self, **kwargs):
        self.stops.append(kwargs)
        return []

    async def async_skip_next(self, source: str = "button") -> None:
        self.skips += 1
        self.skip_source = source


def _preconditioning_hass(preconditioners: dict[str, _FakePreconditioner]):
    client = _FakeClient()
    coordinator = _FakeCoordinator(client)
    coordinator.preconditioners = preconditioners
    entry = _FakeEntry(coordinator)
    hass = _FakeHass([entry])
    hass.services = SimpleNamespace(async_register=Mock())
    return hass, coordinator


def _registered_handlers(hass) -> dict[str, object]:
    return {
        call.args[1]: call.args[2]
        for call in hass.services.async_register.call_args_list
    }


@pytest.mark.asyncio
async def test_start_preconditioning_service_returns_failed_steps():
    preconditioner = _FakePreconditioner()
    hass, _ = _preconditioning_hass({"car-1": preconditioner})
    setup_preconditioning_services(hass)
    handler = _registered_handlers(hass)["start_preconditioning"]

    result = await handler(
        SimpleNamespace(
            data={
                "temperature": 22.0,
                "duration": 20,
                "seat_heat": 2,
                "steering_wheel": True,
                "defrost": False,
                "battery": False,
            }
        )
    )

    assert result == {"failed": ["seat_heat"]}
    assert preconditioner.starts == [
        {
            "source": "service",
            "temperature": 22.0,
            "duration": 20,
            "seat_heat": 2,
            "steering_wheel": True,
            "defrost": False,
            "battery": False,
        }
    ]


@pytest.mark.asyncio
async def test_stop_and_skip_preconditioning_services():
    preconditioner = _FakePreconditioner()
    hass, _ = _preconditioning_hass({"car-1": preconditioner})
    setup_preconditioning_services(hass)
    handlers = _registered_handlers(hass)

    stop_result = await handlers["stop_preconditioning"](
        SimpleNamespace(data={})
    )
    await handlers["skip_next_departure"](SimpleNamespace(data={}))

    assert stop_result == {"failed": []}
    assert preconditioner.stops == [{"source": "service"}]
    assert preconditioner.skips == 1
    assert preconditioner.skip_source == "service"


@pytest.mark.asyncio
async def test_preconditioning_service_requires_a_device_with_several_cars():
    hass, _ = _preconditioning_hass(
        {"car-1": _FakePreconditioner(), "car-2": _FakePreconditioner()}
    )
    setup_preconditioning_services(hass)
    handler = _registered_handlers(hass)["start_preconditioning"]

    with pytest.raises(ServiceValidationError) as err:
        await handler(SimpleNamespace(data={}))

    assert err.value.translation_key == "device_required"


@pytest.mark.asyncio
async def test_send_raw_command_resolves_a_plan_device_to_its_car():
    client = _FakeClient()
    hass, _ = _hass_with(client)
    plan_device = SimpleNamespace(
        identifiers={("mazda_6e_cx6", "car-1_plan-1")}, via_device_id="parent"
    )
    parent = SimpleNamespace(identifiers={("mazda_6e_cx6", "car-1")})

    class _RegistryMap:
        def async_get(self, device_id):
            return {"plan-device": plan_device, "parent": parent}.get(device_id)

    with patch(
        "custom_components.mazda_6e_cx6.services.dr.async_get",
        return_value=_RegistryMap(),
    ):
        result = await async_send_raw_command(
            hass,
            SimpleNamespace(
                data={
                    "device_id": "plan-device",
                    "control": "windows",
                    "params": {},
                }
            ),
        )

    assert result["success"] is True
    assert client.calls[0][0] == "car-1"


@pytest.mark.asyncio
async def test_service_resolves_a_vin_device():
    client = _FakeClient()
    hass, _ = _hass_with(client)

    with patch(
        "custom_components.mazda_6e_cx6.services.dr.async_get",
        return_value=_FakeRegistry(
            SimpleNamespace(
                identifiers={(DOMAIN, "TESTVIN0000000001")},
                via_device_id=None,
            )
        ),
    ):
        result = await async_send_raw_command(
            hass,
            SimpleNamespace(
                data={
                    "device_id": "vin-device",
                    "control": "windows",
                    "params": {},
                }
            ),
        )

    assert result["success"] is True
    assert client.calls[0][0] == "car-1"
