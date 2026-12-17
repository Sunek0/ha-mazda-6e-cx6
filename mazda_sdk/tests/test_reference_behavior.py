"""Regression tests for the behavior adopted from the live community reference."""

from datetime import time, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import HomeAssistantError

from custom_components.mazda_6e_cx6.climate import MazdaCabinClimateEntity
from custom_components.mazda_6e_cx6.cover import MazdaWindowsCover
from custom_components.mazda_6e_cx6.mazda import (
    MazdaCommandNotReady,
    Vehicle,
    VehicleCondition,
)
from custom_components.mazda_6e_cx6.button import (
    STATUS_UPLOAD_DELAY,
    MazdaRefreshButton,
)
from custom_components.mazda_6e_cx6.switch import MazdaChargeScheduleSwitch
from custom_components.mazda_6e_cx6.time import MazdaChargeScheduleTime

VEHICLE = Vehicle(car_id="car-1", vin="TESTVIN0000000001", series_name="Mazda 6e")


class _FakeClient:
    """Record the signed-command calls made by the entities."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.raise_pin = False

    async def control_charge_plan_validity(self, vehicle_id, plan_id, enabled):
        self.calls.append(("validity", vehicle_id, plan_id, enabled))
        return "cmd"

    async def control_charge_schedule(
        self,
        vehicle_id,
        plan_id,
        start_time,
        end_time,
        enabled,
        plan_type=1,
        time_format=1,
        time_zone="GMT+08:00",
    ):
        self.calls.append(
            (
                "schedule",
                vehicle_id,
                plan_id,
                start_time,
                end_time,
                enabled,
                plan_type,
                time_format,
                time_zone,
            )
        )
        return "cmd"

    async def control_air_conditioner(
        self, vehicle_id, enabled, target_temp_c, run_time=15, wind_mode=None
    ):
        self.calls.append(
            ("climate", vehicle_id, enabled, target_temp_c, run_time, wind_mode)
        )
        return "cmd"

    async def control_windows(self, vehicle_id, open_value):
        if self.raise_pin:
            raise MazdaCommandNotReady("Control PIN is required")
        self.calls.append(("windows", vehicle_id, open_value))
        return "cmd"


class _FakeCoordinator:
    """Coordinator stub with one condition and one client."""

    def __init__(self, condition, client=None) -> None:
        self.data = {VEHICLE.car_id: condition}
        self.client = client or _FakeClient()
        self.entry = SimpleNamespace(options={})
        self.refreshes = 0
        self.inquiries = 0

    async def async_execute_command(self, vehicle_id, send_command, **kwargs):
        return await send_command()

    async def async_request_refresh(self):
        self.refreshes += 1

    async def async_condition_inquiry(self, vehicle_id):
        self.inquiries += 1


def _entity(entity):
    entity.entity_id = "test.entity"
    entity.async_write_ha_state = lambda: None
    return entity


def _charge_condition(**overrides):
    values = {
        "charge_plan_id": "plan-1",
        "charge_schedule_enabled": False,
        "charge_schedule_start": "2200",
        "charge_schedule_end": "0600",
        "charge_plan_type": 1,
        "charge_plan_time_format": 1,
        "charge_plan_time_zone": None,
        "charge_schedule_end_switch": 1,
    }
    values.update(overrides)
    return SimpleNamespace(battery=SimpleNamespace(**values))


@pytest.mark.asyncio
async def test_charge_schedule_switch_uses_validity():
    client = _FakeClient()
    coordinator = _FakeCoordinator(_charge_condition(), client)
    switch = _entity(MazdaChargeScheduleSwitch(coordinator, VEHICLE))

    await switch.async_turn_on()

    assert client.calls == [("validity", "car-1", "plan-1", True)]


@pytest.mark.asyncio
async def test_charge_schedule_time_preserves_end_switch_and_uses_local_offset():
    client = _FakeClient()
    condition = _charge_condition(
        charge_plan_time_zone=None, charge_schedule_end_switch=1
    )
    coordinator = _FakeCoordinator(condition, client)
    entity = _entity(MazdaChargeScheduleTime(coordinator, VEHICLE, "start", "start"))

    with patch(
        "custom_components.mazda_6e_cx6.time.local_gmt_offset",
        return_value="GMT+01:00",
    ):
        await entity.async_set_value(time(21, 30))

    assert client.calls == [
        (
            "schedule",
            "car-1",
            "plan-1",
            "2130",
            "0600",
            True,
            1,
            1,
            "GMT+01:00",
        )
    ]


@pytest.mark.asyncio
async def test_climate_command_uses_live_defaults():
    condition = SimpleNamespace(
        climate=SimpleNamespace(
            power_on=True,
            target_temperature_c=21.0,
            inside_temperature_c=20.0,
        )
    )
    client = _FakeClient()
    coordinator = _FakeCoordinator(condition, client)
    climate = _entity(MazdaCabinClimateEntity(coordinator, VEHICLE))

    await climate.async_turn_on()

    assert client.calls == [("climate", "car-1", True, 21.0, 15, None)]


@pytest.mark.asyncio
async def test_window_cover_reports_the_missing_pin_instead_of_disappearing():
    client = _FakeClient()
    client.raise_pin = True
    condition = SimpleNamespace(
        windows=SimpleNamespace(
            front_left_open=False,
            front_right_open=False,
            rear_left_open=False,
            rear_right_open=False,
        )
    )
    coordinator = _FakeCoordinator(condition, client)
    cover = _entity(MazdaWindowsCover(coordinator, VEHICLE))

    with pytest.raises(HomeAssistantError) as err:
        await cover.async_open_cover()

    assert err.value.translation_key == "pin_missing"


@pytest.mark.asyncio
async def test_refresh_button_schedules_a_follow_up():
    condition = SimpleNamespace()
    coordinator = _FakeCoordinator(condition)
    button = _entity(MazdaRefreshButton(coordinator, VEHICLE))
    button.hass = SimpleNamespace()

    with patch(
        "custom_components.mazda_6e_cx6.button.async_call_later",
        return_value=lambda: None,
    ) as call_later:
        await button.async_press()

    assert coordinator.inquiries == 1
    assert call_later.call_args.args[1] == STATUS_UPLOAD_DELAY
    assert call_later.call_args.args[1] == timedelta(seconds=30)


@pytest.mark.asyncio
async def test_diagnostics_redacts_vehicle_identifiers_and_plate():
    from custom_components.mazda_6e_cx6.const import CONF_ACCESS_TOKEN, CONF_EMAIL
    from custom_components.mazda_6e_cx6.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    vehicle = Vehicle(
        car_id="car-1",
        vin="TESTVIN0000000001",
        car_name="My car",
        license_plate="1234 ABC",
    )
    condition = VehicleCondition(car_id="car-1", vin=vehicle.vin)
    condition.raw_data = {
        "car_id": "car-1",
        "carId": "car-1",
        "vehicleId": "car-1",
        "license_plate": "1234 ABC",
        "licensePlate": "1234 ABC",
        "plateNumber": "1234 ABC",
        "vin": vehicle.vin,
    }
    condition.mqtt_raw_data = {
        "carId": "car-1",
        "carName": "My car",
        "plateNumber": "1234 ABC",
    }
    coordinator = SimpleNamespace(
        vehicles=[vehicle],
        data={"car-1": condition},
        vehicle_capabilities=lambda car_id: None,
        live_telemetry_diagnostics=lambda car_id: {"state": "disabled", "rest_fallback": False},
    )
    entry = SimpleNamespace(
        data={CONF_EMAIL: "user@example.com", CONF_ACCESS_TOKEN: "secret"},
        options={},
        runtime_data=SimpleNamespace(coordinator=coordinator),
    )

    report = await async_get_config_entry_diagnostics(SimpleNamespace(), entry)
    rendered = str(report)

    assert "1234 ABC" not in rendered
    assert "car-1" not in rendered
    assert "TESTVIN0000000001" not in rendered
    assert "My car" not in rendered
    assert "REDACTED" in rendered


def test_empty_rest_group_keeps_the_previous_values():
    from custom_components.mazda_6e_cx6.coordinator import _retain_unreported_groups
    from custom_components.mazda_6e_cx6.mazda import VehicleCondition

    previous = VehicleCondition(car_id="car-1", vin="VIN")
    previous.doors.locked = True
    previous.doors.driver_door_open = True
    previous.windows.front_left_open = False
    previous.battery.charging_status = "6"
    previous.charge_state_label = "charging"

    partial = VehicleCondition(car_id="car-1", vin="VIN", raw_data={"door": {}})
    _retain_unreported_groups(previous, partial)

    assert partial.doors.locked is True
    assert partial.doors.driver_door_open is True
    assert partial.windows.front_left_open is False
    assert partial.battery.charging_status == "6"
    assert partial.charge_state_label == "charging"


@pytest.mark.asyncio
async def test_non_off_hvac_modes_turn_the_climate_on():
    condition = SimpleNamespace(
        climate=SimpleNamespace(
            power_on=False,
            target_temperature_c=21.0,
            inside_temperature_c=20.0,
        )
    )
    client = _FakeClient()
    coordinator = _FakeCoordinator(condition, client)
    climate = _entity(MazdaCabinClimateEntity(coordinator, VEHICLE))
    assert HVACMode.HEAT in climate.hvac_modes
    assert HVACMode.COOL in climate.hvac_modes

    await climate.async_set_hvac_mode(HVACMode.HEAT)

    assert client.calls == [("climate", "car-1", True, 21.0, 15, None)]
