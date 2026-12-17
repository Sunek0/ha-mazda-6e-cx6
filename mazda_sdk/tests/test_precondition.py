"""Unit tests for the Mazda preconditioner scheduler and profile execution."""

import asyncio
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.mazda_6e_cx6.mazda import BatteryPreheatPlan, MazdaError
from custom_components.mazda_6e_cx6.precondition import DeparturePlan, Preconditioner

VEHICLE_ID = "car-1"


class _FakeStore:
    """In-memory replacement for the Home Assistant Store."""

    def __init__(self, hass, version, key) -> None:
        self.hass = hass
        self.version = version
        self.key = key
        self.data = None

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data


class _FakeClient:
    """Signed-command fake recording the preconditioning steps."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.fail_on: str | None = None

    async def control_air_conditioner(
        self, vehicle_id, enabled, target_temp_c, run_time=30, wind_mode=1
    ):
        self.calls.append(("climate", enabled, target_temp_c, run_time))
        if self.fail_on == "climate":
            raise MazdaError("climate failed")
        return "cmd"

    async def control_seats_heat(
        self, vehicle_id, master_switch=None, master_level=None, **kwargs
    ):
        self.calls.append(("seat", master_switch, master_level))
        if self.fail_on == "seat":
            raise MazdaError("seat failed")
        return "cmd"

    async def control_steering_wheel_heat(self, vehicle_id, open_value):
        self.calls.append(("steering", open_value))
        return "cmd"

    async def control_defrost(self, vehicle_id, enabled):
        self.calls.append(("defrost", enabled))
        return "cmd"

    async def control_heating_plan_update(
        self, vehicle_id, plan_id, end_data, plan_type=0
    ):
        self.calls.append(("plan-update", plan_id, end_data, plan_type))
        return "cmd"

    async def control_heating_plan_availability(self, vehicle_id, plan_id, enabled):
        self.calls.append(("plan-enabled", plan_id, enabled))
        return "cmd"


class _FakeHass:
    """Minimal hass with the event bus and background tasks."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.tasks: list[asyncio.Task] = []
        self.bus = SimpleNamespace(async_fire=self._fire)

    def _fire(self, event: str, data: dict) -> None:
        self.events.append((event, data))

    def async_create_background_task(self, coro, name):
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task


class _FakeCoordinator:
    """Coordinator stub with a condition and a battery plan."""

    def __init__(self, condition=None, plan=None) -> None:
        self.entry = SimpleNamespace(entry_id="entry-1")
        self.client = _FakeClient()
        self.data = {VEHICLE_ID: condition} if condition is not None else {}
        self._plan = plan
        self.refreshes = 0

    def battery_preheat_plan(self, car_id):
        return self._plan if car_id == VEHICLE_ID else None

    async def async_request_refresh(self) -> None:
        self.refreshes += 1


def _plan(at: time = time(7, 30), weekdays=("mon",)) -> DeparturePlan:
    return DeparturePlan(
        plan_id="plan-1",
        name="Work",
        time=at,
        weekdays=frozenset(weekdays),
        temperature=21.0,
        enabled=True,
    )


def _preconditioner(
    plans=None, condition=None, plan=None
) -> tuple[Preconditioner, _FakeClient, _FakeHass, _FakeCoordinator]:
    coordinator = _FakeCoordinator(condition=condition, plan=plan)
    hass = _FakeHass()
    with patch("custom_components.mazda_6e_cx6.precondition.Store", _FakeStore):
        preconditioner = Preconditioner(
            hass, coordinator, VEHICLE_ID, lambda: plans or [_plan()]
        )
    preconditioner._schedule = lambda: None
    preconditioner._track_weather = lambda: None
    preconditioner._refresh_forecast = lambda: None
    return preconditioner, coordinator.client, hass, coordinator


def test_next_slot_and_start_use_the_lead_time():
    preconditioner, _, _, _ = _preconditioner()
    preconditioner.settings.update(enabled=True, lead=15)
    monday = datetime(2026, 11, 2, 7, 0)

    slot = preconditioner.next_slot(monday)

    assert slot is not None
    departure, plan = slot
    assert departure == monday.replace(hour=7, minute=30)
    assert plan.name == "Work"
    assert preconditioner.next_start(monday) == monday.replace(hour=7, minute=15)


def test_next_slot_moves_to_the_next_weekday_when_the_lead_has_passed():
    preconditioner, _, _, _ = _preconditioner()
    preconditioner.settings.update(enabled=True, lead=15)
    monday = datetime(2026, 11, 2, 7, 20)

    departure = preconditioner.next_departure(monday)

    assert departure == datetime(2026, 11, 9, 7, 30)


@pytest.mark.asyncio
async def test_skip_and_undo_round_trip(monkeypatch):
    preconditioner, _, _, _ = _preconditioner()
    fixed = datetime(2026, 11, 9, 7, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(
        "custom_components.mazda_6e_cx6.precondition.dt_util.now",
        lambda: fixed - timedelta(hours=1),
    )
    preconditioner.settings.update(enabled=True, lead=15)

    await preconditioner.async_skip_next()
    assert preconditioner.settings["skip"] == fixed.isoformat()
    assert preconditioner.skipped_departure(fixed - timedelta(minutes=1)) == fixed

    await preconditioner.async_clear_skip("plan-1")
    assert preconditioner.settings["skip"] is None


def test_weather_gate_and_frost():
    preconditioner, _, _, _ = _preconditioner()
    preconditioner.settings.update(
        weather_entity="weather.home", cold_below=10.0
    )
    assert preconditioner._should_preheat(5.0) is True
    assert preconditioner._should_preheat(12.0) is False
    assert preconditioner._should_preheat(None) is True

    preconditioner.settings.update(weather_entity=None)
    assert preconditioner._should_preheat(20.0) is True


@pytest.mark.asyncio
async def test_frost_protection_uses_the_forecast_and_defaults_to_off():
    preconditioner, _, _, _ = _preconditioner()
    preconditioner.settings.update(weather_entity="weather.home")
    plan = DeparturePlan(
        plan_id="plan-1",
        name="Work",
        time=time(7, 30),
        weekdays=frozenset({"mon"}),
        temperature=21.0,
        enabled=True,
        frost=True,
        frost_below=3.0,
    )
    departure = datetime(2026, 11, 2, 7, 30)

    with patch.object(
        preconditioner, "_async_forecast_temperature", AsyncMock(return_value=1.0)
    ):
        assert await preconditioner._frost_protection(plan, departure, 1.0) is True

    with patch.object(
        preconditioner, "_async_forecast_temperature", AsyncMock(return_value=5.0)
    ):
        assert await preconditioner._frost_protection(plan, departure, 5.0) is False

    with patch.object(
        preconditioner, "_async_forecast_temperature", AsyncMock(return_value=None)
    ), patch.object(
        preconditioner, "_async_daily_low", AsyncMock(return_value=None)
    ):
        assert await preconditioner._frost_protection(plan, departure, None) is True


@pytest.mark.asyncio
async def test_timer_uses_the_daily_low_beyond_the_hourly_forecast():
    plan = DeparturePlan(
        plan_id="plan-1",
        name="Work",
        time=time(7, 30),
        weekdays=frozenset({"mon"}),
        temperature=21.0,
        enabled=True,
    )
    preconditioner, _, _, _ = _preconditioner(plans=[plan])
    preconditioner.settings.update(
        enabled=True, lead=15, weather_entity="weather.home", cold_below=10.0
    )
    departure = datetime(2026, 11, 2, 7, 30, tzinfo=timezone.utc)
    preconditioner._scheduled = (departure, plan)

    with patch.object(
        preconditioner, "_async_forecast_temperature", AsyncMock(return_value=None)
    ), patch.object(
        preconditioner, "_async_daily_low", AsyncMock(return_value=20.0)
    ), patch.object(
        preconditioner, "async_start", AsyncMock()
    ) as start:
        await preconditioner._async_timer(departure)
        start.assert_not_called()

    assert preconditioner.last_run["action"] == "skipped"


@pytest.mark.asyncio
async def test_start_sends_the_profile_steps():
    preconditioner, client, hass, coordinator = _preconditioner()
    preconditioner.settings.update(
        enabled=True,
        lead=15,
        temperature=21.0,
        seat_heat=2,
        steering_wheel=True,
        defrost=True,
        battery=False,
    )

    failed = await preconditioner.async_start(source="test")

    assert failed == []
    assert client.calls == [
        ("climate", True, 21.0, 15),
        ("seat", 1, 2),
        ("steering", True),
        ("defrost", True),
    ]
    assert coordinator.refreshes == 1
    event = hass.events[-1][1]
    assert event["action"] == "started"
    assert event["source"] == "test"
    assert event["vehicle_id"] == VEHICLE_ID
    assert event["failed"] == []
    assert event["departure"] is not None
    assert event["plan"] is None
    assert event["frost_protection"] is None


@pytest.mark.asyncio
async def test_skip_fires_the_event_with_the_departure(monkeypatch):
    preconditioner, _, hass, _ = _preconditioner()
    fixed = datetime(2026, 11, 9, 7, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(
        "custom_components.mazda_6e_cx6.precondition.dt_util.now",
        lambda: fixed - timedelta(hours=1),
    )
    preconditioner.settings.update(enabled=True, lead=15)

    await preconditioner.async_skip_next(source="test")

    event = hass.events[-1][1]
    assert event["action"] == "skipped"
    assert event["source"] == "test"
    assert event["departure"] == fixed.isoformat()


@pytest.mark.asyncio
async def test_start_keeps_going_after_a_failed_step():
    preconditioner, client, _, _ = _preconditioner()
    client.fail_on = "seat"
    preconditioner.settings.update(
        enabled=True,
        lead=15,
        temperature=21.0,
        seat_heat=2,
        steering_wheel=True,
        defrost=True,
        battery=False,
    )

    failed = await preconditioner.async_start(source="test")

    assert failed == ["seat_heat"]
    assert ("climate", True, 21.0, 15) in client.calls
    assert ("steering", True) in client.calls
    assert ("defrost", True) in client.calls


@pytest.mark.asyncio
async def test_stop_turns_off_the_running_steps():
    condition = SimpleNamespace(
        climate=SimpleNamespace(
            target_temperature_c=22.0,
            steering_wheel_heater_on=True,
            defrost_on=True,
        ),
        seats=SimpleNamespace(
            front_left=SimpleNamespace(heating_level=2),
        ),
    )
    preconditioner, client, _, coordinator = _preconditioner(condition=condition)
    preconditioner.settings.update(seat_heat=2, steering_wheel=True, defrost=True)

    failed = await preconditioner.async_stop(source="test")

    assert failed == []
    assert ("climate", False, 22.0, 30) in client.calls
    assert ("seat", 0, None) in client.calls
    assert ("steering", False) in client.calls
    assert ("defrost", False) in client.calls
    assert coordinator.refreshes == 1


@pytest.mark.asyncio
async def test_battery_sync_moves_and_enables_the_plan():
    plan = BatteryPreheatPlan(
        plan_id="heat-1",
        plan_type=0,
        end_data="20261102120000",
        is_valid=False,
    )
    preconditioner, client, hass, _ = _preconditioner(plan=plan)
    preconditioner.settings.update(battery=True)
    departure = datetime(2026, 11, 3, 7, 30)

    preconditioner._sync_battery_plan(departure)
    await asyncio.gather(*hass.tasks)

    assert ("plan-update", "heat-1", "20261103073000", 0) in client.calls
    assert ("plan-enabled", "heat-1", True) in client.calls
    assert plan.end_data == "20261103073000"
    assert plan.is_valid is True


@pytest.mark.asyncio
async def test_entry_update_replans_or_reloads_without_crashing():
    from custom_components.mazda_6e_cx6 import _async_entry_updated

    class _Preconditioner:
        def __init__(self) -> None:
            self.called = 0

        def async_plans_changed(self) -> None:
            self.called += 1

    preconditioner = _Preconditioner()
    coordinator = SimpleNamespace(
        plan_titles={}, preconditioners={"car-1": preconditioner}
    )
    entry = SimpleNamespace(
        entry_id="entry-1",
        subentries={},
        runtime_data=SimpleNamespace(coordinator=coordinator),
    )
    reloads: list[str] = []
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_schedule_reload=lambda entry_id: reloads.append(entry_id)
        )
    )

    await _async_entry_updated(hass, entry)
    assert preconditioner.called == 1
    assert reloads == []

    coordinator.plan_titles = {"plan-1": "Work"}
    await _async_entry_updated(hass, entry)
    assert reloads == ["entry-1"]
