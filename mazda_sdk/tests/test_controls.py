"""Unit tests for the Mazda control entities without a full Home Assistant."""

import asyncio
from datetime import datetime, time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.exceptions import HomeAssistantError

from custom_components.mazda_6e_cx6.climate import MazdaCabinClimateEntity
from custom_components.mazda_6e_cx6.lock import MazdaDoorsLock
from custom_components.mazda_6e_cx6.mazda import (
    BatteryPreheatPlan,
    MazdaAPIError,
    MazdaCommandNotReady,
    MazdaPinError,
    MazdaRateLimitError,
    Vehicle,
)
from custom_components.mazda_6e_cx6.switch import (
    MazdaBatteryPreheatSwitch,
    MazdaDefrostSwitch,
)
from custom_components.mazda_6e_cx6.time import MazdaBatteryPreheatTime

VEHICLE = Vehicle(car_id="car-1", vin="TESTVIN0000000001", series_name="Mazda 6e")


class _FakeClient:
    control_pin = None

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def control_doors(self, vehicle_id, open_value, pin=None):
        self.calls.append(("doors", vehicle_id, open_value, pin))
        return "cmd"

    async def control_air_conditioner(
        self, vehicle_id, enabled, target_temp_c, run_time=30, wind_mode=1
    ):
        self.calls.append(("climate", vehicle_id, enabled, target_temp_c))
        return "cmd"

    async def control_defrost(self, vehicle_id, enabled):
        self.calls.append(("defrost", vehicle_id, enabled))
        return "cmd"

    async def control_heating_plan_availability(self, vehicle_id, plan_id, enabled):
        self.calls.append(("plan", vehicle_id, plan_id, enabled))
        return "cmd"

    async def control_heating_plan_update(
        self, vehicle_id, plan_id, end_data, plan_type=0
    ):
        self.calls.append(("plan-time", vehicle_id, plan_id, end_data, plan_type))
        return "cmd"


class _FakeCoordinator:
    def __init__(self, condition, client, plan=None) -> None:
        self.data = {"car-1": condition}
        self.client = client
        self.entry = SimpleNamespace(options={})
        self._plan = plan

    async def async_execute_command(self, vehicle_id, send_command, **kwargs):
        return await send_command()

    def battery_preheat_plan(self, car_id):
        return self._plan if car_id == "car-1" else None


def _condition(
    *,
    locked=True,
    power_on=False,
    inside_temperature=21.5,
    target_temperature=None,
    defrost_on=False,
):
    return SimpleNamespace(
        doors=SimpleNamespace(locked=locked),
        climate=SimpleNamespace(
            power_on=power_on,
            inside_temperature_c=inside_temperature,
            target_temperature_c=target_temperature,
            defrost_on=defrost_on,
        ),
    )


def _entity_without_state(entity):
    entity.entity_id = "test.entity"
    entity.async_write_ha_state = lambda: None
    return entity


@pytest.mark.asyncio
async def test_lock_asks_for_a_code_only_without_a_stored_pin():
    client = _FakeClient()
    coordinator = _FakeCoordinator(_condition(), client)
    lock = MazdaDoorsLock(coordinator, VEHICLE)

    assert lock.code_format == r"^\d{6}$"
    client.control_pin = "123456"
    assert lock.code_format is None


@pytest.mark.asyncio
async def test_lock_passes_the_action_code_to_the_sdk():
    client = _FakeClient()
    coordinator = _FakeCoordinator(_condition(locked=True), client)
    lock = MazdaDoorsLock(coordinator, VEHICLE)

    await lock.async_unlock(code="654321")

    assert client.calls == [("doors", "car-1", True, "654321")]


@pytest.mark.asyncio
async def test_lock_with_a_stored_pin_sends_no_action_code():
    client = _FakeClient()
    client.control_pin = "123456"
    coordinator = _FakeCoordinator(_condition(locked=False), client)
    lock = MazdaDoorsLock(coordinator, VEHICLE)

    await lock.async_lock()

    assert client.calls == [("doors", "car-1", False, None)]


@pytest.mark.asyncio
async def test_lock_maps_a_wrong_pin_to_the_attempts_message():
    class _PinClient(_FakeClient):
        async def control_doors(self, vehicle_id, open_value, pin=None):
            raise MazdaPinError("rejected", attempts_left=2)

    coordinator = _FakeCoordinator(_condition(), _PinClient())
    lock = MazdaDoorsLock(coordinator, VEHICLE)

    with pytest.raises(HomeAssistantError) as err:
        await lock.async_unlock(code="000000")

    assert err.value.translation_key == "invalid_pin_attempts"
    assert err.value.translation_placeholders == {"attempts": "2"}


@pytest.mark.asyncio
async def test_lock_maps_a_missing_pin_to_the_pin_missing_message():
    class _NoPinClient(_FakeClient):
        async def control_doors(self, vehicle_id, open_value, pin=None):
            raise MazdaCommandNotReady("Control PIN is required")

    coordinator = _FakeCoordinator(_condition(), _NoPinClient())
    lock = MazdaDoorsLock(coordinator, VEHICLE)

    with pytest.raises(HomeAssistantError) as err:
        await lock.async_lock()

    assert err.value.translation_key == "pin_missing"


@pytest.mark.asyncio
async def test_lock_maps_a_locked_pin_to_the_locked_message():
    class _LockedClient(_FakeClient):
        async def control_doors(self, vehicle_id, open_value, pin=None):
            raise MazdaRateLimitError(
                "No control-code attempts left", code="HW_1_1_01_047"
            )

    coordinator = _FakeCoordinator(_condition(), _LockedClient())
    lock = MazdaDoorsLock(coordinator, VEHICLE)

    with pytest.raises(HomeAssistantError) as err:
        await lock.async_unlock(code="000000")

    assert err.value.translation_key == "pin_locked"


@pytest.mark.asyncio
async def test_climate_exposes_current_temperature_and_on_off_features():
    client = _FakeClient()
    coordinator = _FakeCoordinator(
        _condition(power_on=True, inside_temperature=22.5, target_temperature=23.0),
        client,
    )
    climate = MazdaCabinClimateEntity(coordinator, VEHICLE)

    assert climate.current_temperature == 22.5
    assert climate.target_temperature == 23.0
    assert climate.supported_features & ClimateEntityFeature.TURN_ON
    assert climate.supported_features & ClimateEntityFeature.TURN_OFF


@pytest.mark.asyncio
async def test_climate_temperature_while_off_does_not_start_the_climate():
    client = _FakeClient()
    coordinator = _FakeCoordinator(_condition(power_on=False), client)
    climate = _entity_without_state(MazdaCabinClimateEntity(coordinator, VEHICLE))

    await climate.async_set_temperature(temperature=19.0)

    assert client.calls == []
    assert climate.target_temperature == 19.0

    await climate.async_turn_on()
    assert client.calls == [("climate", "car-1", True, 19.0)]


@pytest.mark.asyncio
async def test_climate_prefers_the_remembered_target_while_off():
    client = _FakeClient()
    coordinator = _FakeCoordinator(
        _condition(power_on=False, target_temperature=22.0), client
    )
    climate = _entity_without_state(MazdaCabinClimateEntity(coordinator, VEHICLE))

    await climate.async_set_temperature(temperature=19.0)

    assert climate.target_temperature == 19.0
    assert client.calls == []

    await climate.async_turn_on()
    assert client.calls == [("climate", "car-1", True, 19.0)]


@pytest.mark.asyncio
async def test_climate_explicit_off_while_off_sends_no_command():
    client = _FakeClient()
    coordinator = _FakeCoordinator(_condition(power_on=False), client)
    climate = _entity_without_state(MazdaCabinClimateEntity(coordinator, VEHICLE))

    await climate.async_set_temperature(temperature=19.0, hvac_mode="off")

    assert client.calls == []
    assert climate.target_temperature == 19.0


@pytest.mark.asyncio
async def test_climate_temperature_while_on_sends_the_command():
    client = _FakeClient()
    coordinator = _FakeCoordinator(
        _condition(power_on=True, target_temperature=21.0), client
    )
    climate = MazdaCabinClimateEntity(coordinator, VEHICLE)

    await climate.async_set_temperature(temperature=23.5)

    assert client.calls == [("climate", "car-1", True, 23.5)]


@pytest.mark.asyncio
async def test_defrost_switch_sends_the_command():
    client = _FakeClient()
    coordinator = _FakeCoordinator(_condition(defrost_on=False), client)
    switch = MazdaDefrostSwitch(coordinator, VEHICLE)

    await switch.async_turn_on()
    await switch.async_turn_off()

    assert client.calls == [
        ("defrost", "car-1", True),
        ("defrost", "car-1", False),
    ]


@pytest.mark.asyncio
async def test_defrost_switch_maps_a_command_failure():
    class _FailingClient(_FakeClient):
        async def control_defrost(self, vehicle_id, enabled):
            raise MazdaAPIError("defrost rejected")

    coordinator = _FakeCoordinator(_condition(defrost_on=False), _FailingClient())
    switch = MazdaDefrostSwitch(coordinator, VEHICLE)

    with pytest.raises(HomeAssistantError) as err:
        await switch.async_turn_on()

    assert err.value.translation_key == "command_failed"


@pytest.mark.asyncio
async def test_battery_preheat_switch_toggles_the_plan():
    client = _FakeClient()
    plan = BatteryPreheatPlan(
        plan_id="h-1", plan_type=0, is_valid=False, end_data="20261103120000"
    )
    coordinator = _FakeCoordinator(_condition(), client, plan=plan)
    switch = _entity_without_state(MazdaBatteryPreheatSwitch(coordinator, VEHICLE))

    assert switch.is_on is False
    await switch.async_turn_on()

    assert client.calls == [
        ("plan-time", "car-1", "h-1", "20261103120000", 0),
        ("plan", "car-1", "h-1", True),
    ]
    assert plan.is_valid is True
    assert switch.is_on is True


@pytest.mark.asyncio
async def test_battery_preheat_switch_without_a_plan_is_unknown():
    client = _FakeClient()
    coordinator = _FakeCoordinator(_condition(), client, plan=None)
    switch = MazdaBatteryPreheatSwitch(coordinator, VEHICLE)

    assert switch.is_on is None


@pytest.mark.asyncio
async def test_battery_preheat_time_uses_the_next_occurrence():
    client = _FakeClient()
    plan = BatteryPreheatPlan(
        plan_id="h-1", plan_type=0, is_valid=False, end_data="20261103120000"
    )
    coordinator = _FakeCoordinator(_condition(), client, plan=plan)
    entity = _entity_without_state(MazdaBatteryPreheatTime(coordinator, VEHICLE))

    assert entity.native_value == time(12, 0)

    fixed_now = datetime(2026, 11, 3, 10, 0)
    with patch(
        "custom_components.mazda_6e_cx6.time.dt_util.now", return_value=fixed_now
    ):
        await entity.async_set_value(time(9, 30))

    assert client.calls == [
        ("plan-time", "car-1", "h-1", "20261104093000", 0),
        ("plan", "car-1", "h-1", True),
    ]
    assert plan.end_data == "20261104093000"
    assert plan.is_valid is True


@pytest.mark.asyncio
async def test_battery_preheat_time_without_a_plan_reports_none():
    client = _FakeClient()
    coordinator = _FakeCoordinator(_condition(), client, plan=None)
    entity = MazdaBatteryPreheatTime(coordinator, VEHICLE)

    assert entity.native_value is None


@pytest.mark.asyncio
async def test_battery_preheat_time_with_malformed_end_data_is_unknown():
    client = _FakeClient()
    plan = BatteryPreheatPlan(plan_id="h-1", plan_type=0, end_data="not-a-date")
    coordinator = _FakeCoordinator(_condition(), client, plan=plan)
    entity = MazdaBatteryPreheatTime(coordinator, VEHICLE)

    assert entity.native_value is None


async def test_climate_restores_only_selected_target_per_vehicle(monkeypatch):
    from homeassistant.helpers.restore_state import RestoreEntity

    target = {}
    sent = _FakeClient()
    coordinator = _FakeCoordinator(_condition(power_on=None, target_temperature=22.0), sent)
    first = _entity_without_state(MazdaCabinClimateEntity(coordinator, VEHICLE))
    await first.async_set_temperature(temperature=19.5)
    assert sent.calls == []
    target[first.unique_id] = first.extra_restore_state_data

    async def restore_extra_data(self):
        return target.get(self.unique_id)

    monkeypatch.setattr(RestoreEntity, "async_get_last_extra_data", restore_extra_data)
    monkeypatch.setattr(
        "homeassistant.helpers.update_coordinator.CoordinatorEntity.async_added_to_hass",
        lambda self: asyncio.sleep(0),
    )
    reloaded = _entity_without_state(MazdaCabinClimateEntity(coordinator, VEHICLE))
    other = MazdaCabinClimateEntity(
        coordinator, SimpleNamespace(car_id="car-2", vin="other-test-vin", protocol_type=None)
    )
    await reloaded.async_added_to_hass()
    await other.async_added_to_hass()

    assert reloaded.target_temperature == 19.5
    assert other.extra_restore_state_data.as_dict() == {"selected_target_temperature": None}
    assert sent.calls == []
    await reloaded.async_turn_on()
    assert sent.calls == [("climate", "car-1", True, 19.5)]
