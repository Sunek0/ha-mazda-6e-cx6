"""Unit tests for the Mazda preconditioning entities."""

from datetime import datetime, time, timezone
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.mazda_6e_cx6.button import (
    MazdaPreconditionStartButton,
    MazdaPreconditionStopButton,
)
from custom_components.mazda_6e_cx6.mazda import Vehicle
from custom_components.mazda_6e_cx6.number import MazdaPreconditionNumber
from custom_components.mazda_6e_cx6.select import MazdaPreconditionSeatHeatSelect
from custom_components.mazda_6e_cx6.sensor import (
    MazdaPreconditionForecastSensor,
    MazdaPreconditionNextDepartureSensor,
)
from custom_components.mazda_6e_cx6.switch import (
    MazdaDeparturePlanSwitch,
    MazdaPreconditionSwitch,
)
from custom_components.mazda_6e_cx6.time import MazdaDeparturePlanTime

VEHICLE = Vehicle(car_id="car-1", vin="VIN", series_name="Mazda 6e")
SUBENTRY_ID = "plan-1"


class _FakePreconditioner:
    def __init__(self) -> None:
        self.settings = {
            "enabled": True,
            "lead": 15,
            "temperature": 21.0,
            "seat_heat": 2,
            "steering_wheel": False,
            "defrost": False,
            "battery": False,
            "skip": None,
            "weather_entity": None,
            "cold_below": 10.0,
        }
        self.departure_forecast = 8.5
        self.departure_forecast_type = "hourly"
        self.last_run = {"action": "started"}
        self.updates: list[dict] = []
        self.starts = 0
        self.stops = 0
        self.skips = 0
        self.cleared: list[str | None] = []
        self.start_failure: list[str] = []
        self.stop_failure: list[str] = []

    def next_slot(self):
        departure = datetime(2026, 11, 2, 7, 30, tzinfo=timezone.utc)
        return departure, SimpleNamespace(name="Work")

    def next_departure(self):
        return self.next_slot()[0]

    def next_start(self):
        return datetime(2026, 11, 2, 7, 15, tzinfo=timezone.utc)

    def skipped_departure(self):
        return None

    async def async_update(self, **changes):
        self.settings.update(changes)
        self.updates.append(changes)

    async def async_start(self, **kwargs):
        self.starts += 1
        return list(self.start_failure)

    async def async_stop(self, **kwargs):
        self.stops += 1
        return list(self.stop_failure)

    async def async_skip_next(self):
        self.skips += 1

    async def async_clear_skip(self, plan_id=None, *, schedule=True):
        self.cleared.append(plan_id)
        self.clear_schedule = schedule

    def async_add_listener(self, update):
        return lambda: None


class _FakeCoordinator:
    def __init__(self) -> None:
        self.data = {"car-1": SimpleNamespace()}
        self.entry = SimpleNamespace(
            subentries={
                SUBENTRY_ID: SimpleNamespace(
                    title="Work",
                    subentry_type="departure_plan",
                    data={
                        "vehicle_id": "car-1",
                        "time": "07:30",
                        "weekdays": ["mon"],
                        "temperature": 21.0,
                        "enabled": True,
                        "frost": True,
                        "frost_below": 3.0,
                    },
                )
            }
        )


def _entity(entity):
    entity.entity_id = "test.entity"
    entity.async_write_ha_state = lambda: None
    return entity


def test_next_departure_sensor_uses_the_preconditioner():
    preconditioner = _FakePreconditioner()
    sensor = _entity(
        MazdaPreconditionNextDepartureSensor(
            _FakeCoordinator(), VEHICLE, preconditioner
        )
    )

    assert sensor.native_value == datetime(
        2026, 11, 2, 7, 30, tzinfo=timezone.utc
    )
    assert sensor.extra_state_attributes["plan"] == "Work"


def test_forecast_sensor_uses_the_preconditioner():
    preconditioner = _FakePreconditioner()
    sensor = _entity(
        MazdaPreconditionForecastSensor(
            _FakeCoordinator(), VEHICLE, preconditioner
        )
    )

    assert sensor.native_value == 8.5
    assert sensor.extra_state_attributes["forecast_type"] == "hourly"


@pytest.mark.asyncio
async def test_start_button_calls_the_preconditioner():
    preconditioner = _FakePreconditioner()
    button = _entity(
        MazdaPreconditionStartButton(
            _FakeCoordinator(), VEHICLE, preconditioner
        )
    )

    await button.async_press()

    assert preconditioner.starts == 1


@pytest.mark.asyncio
async def test_profile_number_reads_and_updates_the_profile():
    preconditioner = _FakePreconditioner()
    number = _entity(
        MazdaPreconditionNumber(
            _FakeCoordinator(),
            VEHICLE,
            preconditioner,
            "precondition_lead",
            "lead",
            5,
            30,
            1,
            "min",
            "mdi:timer",
        )
    )

    assert number.native_value == 15
    await number.async_set_native_value(20)
    assert preconditioner.settings["lead"] == 20


@pytest.mark.asyncio
async def test_seat_select_reads_and_updates_the_profile():
    preconditioner = _FakePreconditioner()
    select = _entity(
        MazdaPreconditionSeatHeatSelect(
            _FakeCoordinator(), VEHICLE, preconditioner
        )
    )

    assert select.current_option == "2"
    await select.async_select_option("3")
    assert preconditioner.settings["seat_heat"] == 3


@pytest.mark.asyncio
async def test_departure_plan_switch_updates_the_plan():
    preconditioner = _FakePreconditioner()
    switch = _entity(
        MazdaDeparturePlanSwitch(
            _FakeCoordinator(), VEHICLE, preconditioner, SUBENTRY_ID
        )
    )
    changes: list[dict] = []
    switch.update_plan = lambda **kwargs: changes.append(kwargs)

    assert switch.is_on is True
    await switch.async_turn_off()

    assert changes == [{"enabled": False}]


def test_departure_plan_time_reads_the_subentry():
    preconditioner = _FakePreconditioner()
    entity = MazdaDeparturePlanTime(
        _FakeCoordinator(), VEHICLE, preconditioner, SUBENTRY_ID
    )

    assert entity.native_value == time(7, 30)


def test_departure_plan_entities_use_the_plan_device():
    preconditioner = _FakePreconditioner()
    entity = MazdaDeparturePlanTime(
        _FakeCoordinator(), VEHICLE, preconditioner, SUBENTRY_ID
    )

    identifiers = entity.device_info["identifiers"]
    assert ("mazda_6e_cx6", "VIN_plan-1") in identifiers
    assert ("mazda_6e_cx6", "car-1") not in identifiers


@pytest.mark.asyncio
async def test_time_platform_adds_the_per_plan_time_entity():
    from custom_components.mazda_6e_cx6.time import async_setup_entry

    coordinator = _FakeCoordinator()
    coordinator.vehicles = [VEHICLE]
    coordinator.preconditioners = {"car-1": _FakePreconditioner()}
    coordinator.client = object()
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(coordinator=coordinator),
        subentries=coordinator.entry.subentries,
    )
    added = []

    def _add(entities, **kwargs):
        added.extend(entities)

    await async_setup_entry(SimpleNamespace(), entry, _add)

    assert any(isinstance(entity, MazdaDeparturePlanTime) for entity in added)


@pytest.mark.asyncio
async def test_turning_a_plan_on_clears_its_skip():
    preconditioner = _FakePreconditioner()
    switch = _entity(
        MazdaDeparturePlanSwitch(
            _FakeCoordinator(), VEHICLE, preconditioner, SUBENTRY_ID
        )
    )
    changes: list[dict] = []
    switch.update_plan = lambda **kwargs: changes.append(kwargs)

    await switch.async_turn_on()

    assert preconditioner.cleared == [SUBENTRY_ID]
    assert preconditioner.clear_schedule is False
    assert changes == [{"enabled": True}]


@pytest.mark.asyncio
async def test_turning_the_schedule_on_clears_the_skip():
    preconditioner = _FakePreconditioner()
    switch = _entity(
        MazdaPreconditionSwitch(
            _FakeCoordinator(),
            VEHICLE,
            preconditioner,
            "precondition_schedule",
            "enabled",
            "mdi:calendar-week",
        )
    )

    await switch.async_turn_on()

    assert preconditioner.updates[-1] == {"enabled": True, "skip": None}


@pytest.mark.asyncio
async def test_start_button_reports_failed_steps():
    preconditioner = _FakePreconditioner()
    preconditioner.start_failure = ["climate"]
    button = _entity(
        MazdaPreconditionStartButton(
            _FakeCoordinator(), VEHICLE, preconditioner
        )
    )

    with pytest.raises(HomeAssistantError) as err:
        await button.async_press()

    assert err.value.translation_key == "precondition_failed"
    assert err.value.translation_placeholders == {"steps": "climate"}


@pytest.mark.asyncio
async def test_stop_button_reports_failed_steps():
    preconditioner = _FakePreconditioner()
    preconditioner.stop_failure = ["defrost"]
    button = _entity(
        MazdaPreconditionStopButton(
            _FakeCoordinator(), VEHICLE, preconditioner
        )
    )

    with pytest.raises(HomeAssistantError) as err:
        await button.async_press()

    assert err.value.translation_key == "precondition_failed"
    assert err.value.translation_placeholders == {"steps": "defrost"}
