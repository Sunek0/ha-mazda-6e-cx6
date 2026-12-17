"""European live MQTT behavior at the Home Assistant boundary."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import frame

from custom_components.mazda_6e_cx6.charging import charging_flag
from custom_components.mazda_6e_cx6.const import CONF_ENVIRONMENT, CONF_LIVE_TELEMETRY
from custom_components.mazda_6e_cx6.coordinator import (
    MazdaDataUpdateCoordinator,
    _raise_command_failure,
)
from custom_components.mazda_6e_cx6.diagnostics import async_get_config_entry_diagnostics
from custom_components.mazda_6e_cx6.live_conditions import LiveConditions
from custom_components.mazda_6e_cx6.mazda import (
    BatteryCondition,
    CommandResult,
    CommandResultStatus,
    MazdaLiveReport,
    MazdaLiveStatus,
    MazdaRateLimitError,
    Vehicle,
    VehicleCondition,
)

_CAR = Vehicle(car_id="vehicle-test-id", vin="TESTVIN0000000001", protocol_type="MQTT")
_OTHER = Vehicle(car_id="other-test-id", vin="TESTVIN0000000002")


def _condition(vehicle=_CAR, *, at=100, soc=None, limit=None):
    return VehicleCondition(
        car_id=vehicle.car_id,
        vin=vehicle.vin,
        last_updated_timestamp=at,
        battery=BatteryCondition(soc_percentage=soc, charge_limit_percent=limit),
    )


def _report(fields, at=None):
    return MazdaLiveReport(_condition(at=at), fields, at)


def test_dated_live_fields_survive_older_rest_and_yield_when_rest_catches_up():
    live = LiveConditions()
    live.observe_rest(_condition(at=100, soc=45, limit=80), 0)

    assert live.observe_live({("battery", "soc_percentage"): 48}, 103, 1)
    live.observe_rest(_condition(at=102, soc=46, limit=90), 0)
    assert live.condition().battery.soc_percentage == 48
    assert live.condition().battery.charge_limit_percent == 90
    assert not live.observe_live({("battery", "soc_percentage"): 35}, 101, 2)

    live.observe_rest(_condition(at=103, soc=49), 2)
    assert live.condition().battery.soc_percentage == 49
    assert live.condition().battery.charge_limit_percent == 90


def test_undated_values_preserve_false_and_zero_until_expiry():
    live = LiveConditions()
    live.observe_rest(_condition(soc=45), 0)
    assert live.observe_live({
        ("battery", "soc_percentage"): 0,
        ("doors", "driver_door_open"): False,
    }, None, 2)
    live.observe_rest(_condition(soc=47), 1)
    assert live.condition().battery.soc_percentage == 0
    assert live.condition().doors.driver_door_open is False
    assert not live.expire(6.99, 5)
    assert live.expire(7, 5)
    assert live.condition().battery.soc_percentage == 47
    assert live.condition().doors.driver_door_open is None


def test_expiry_restores_the_latest_dated_reading():
    live = LiveConditions()
    live.observe_rest(_condition(at=100, soc=40), 0)
    live.observe_live({("battery", "soc_percentage"): 60}, 102, 1)
    live.observe_live({("battery", "soc_percentage"): 55}, None, 2)
    assert live.condition().battery.soc_percentage == 55
    assert live.expire(7, 5)
    assert live.condition().battery.soc_percentage == 60


def test_partial_odometer_precision_dip_is_ignored():
    live = LiveConditions()
    rest = _condition(at=100)
    rest.total_odometer_km = 102
    live.observe_rest(rest, 0)
    assert not live.observe_live({("total_odometer_km",): 101}, 100, 1)
    assert live.condition().total_odometer_km == 102


def test_rest_and_mqtt_observations_keep_subsecond_order():
    live = LiveConditions()
    rest = _condition(at=1_700_000_000, soc=42)
    rest.raw_data = {"lastUpdatedAt": 1_700_000_000_100}
    live.observe_rest(rest, 0)
    live.observe_live({("battery", "soc_percentage"): 45}, 1_700_000_000.9, 1)
    live.observe_rest(rest, 2)
    assert live.condition().battery.soc_percentage == 45
    assert live.condition().last_updated_timestamp == 1_700_000_000


def test_connectivity_has_a_separate_timestamp():
    live = LiveConditions()
    live.observe_rest(_condition(at=100), 0)
    assert live.observe_live({("connected",): False}, 110, 1)
    assert live.condition().connected is False
    assert live.condition().last_updated_timestamp == 100
    assert not live.observe_live({("connected",): True}, 109, 2)


class _Client:
    is_mqtt_vehicle = staticmethod(lambda car: car.protocol_type == "MQTT")
    user_id = "test-user"
    refresh_token = None

    def __init__(self) -> None:
        self.reads = []
        self.rate_limit = False
        self.rest_at = 100
        self.rest_lock = None
        self.rest_limit = 80
        self.second_vehicle_read = asyncio.Event()
        self.finish_second_vehicle = asyncio.Event()
        self.finish_second_vehicle.set()
        self.listening = asyncio.Event()
        self.stopped = asyncio.Event()
        self.live_calls = 0

    async def get_vehicles(self):
        return [_CAR, _OTHER]

    async def get_vehicle_capabilities(self, *_args, **_kwargs):
        return None

    async def get_battery_preheat_plan(self, *_args):
        return None

    async def mqtt_condition(self, *_args, **_kwargs):
        pytest.fail("A live European entry opened a competing one-shot connection")

    async def get_vehicle_condition(self, vehicle_id, *, vin):
        self.reads.append(vehicle_id)
        if self.rate_limit:
            raise MazdaRateLimitError("test rate limit", retry_after=600)
        if vehicle_id == _OTHER.car_id:
            self.second_vehicle_read.set()
            await self.finish_second_vehicle.wait()
        condition = VehicleCondition(
            car_id=vehicle_id, vin=vin, last_updated_timestamp=self.rest_at,
            battery=BatteryCondition(soc_percentage=40, charge_limit_percent=self.rest_limit),
            raw_data={"lastUpdatedAt": self.rest_at},
        )
        condition.doors.locked = self.rest_lock
        return condition

    def live_telemetry(self, vehicles, on_report, on_status):
        assert [car.car_id for car in vehicles] == [_CAR.car_id, _OTHER.car_id]
        self.live_calls += 1
        self.report = on_report
        self.status = on_status

        async def run():
            on_status(_CAR.car_id, MazdaLiveStatus("connected"))
            on_status(_OTHER.car_id, MazdaLiveStatus("unsupported", "configuration"))
            self.listening.set()
            try:
                await asyncio.Future()
            finally:
                self.stopped.set()

        return SimpleNamespace(run=run)


def _coordinator(hass, client, options):
    entry = SimpleNamespace(
        options=options,
        data={},
        title="Test Mazda",
        pref_disable_polling=False,
        async_on_unload=Mock(),
        async_create_background_task=lambda hass, coro, name: asyncio.create_task(coro),
    )
    coordinator = MazdaDataUpdateCoordinator(hass, entry, client)
    entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    return coordinator


@pytest.mark.asyncio
async def test_live_entry_keeps_polls_and_fallback_while_reports_arrive(tmp_path, monkeypatch):
    hass = HomeAssistant(str(tmp_path))
    monkeypatch.setattr(frame._hass, 'hass', hass)
    client = _Client()
    coordinator = _coordinator(hass, client, {CONF_LIVE_TELEMETRY: True})
    updates = Mock()
    unsubscribe = coordinator.async_add_listener(updates)

    try:
        # The initial refresh always precedes the listener.
        await coordinator.async_refresh()
        assert client.live_calls == 0
        coordinator.start_live_telemetry()
        await client.listening.wait()
        assert coordinator.vehicle_uses_mqtt(_CAR.car_id)
        assert not coordinator.vehicle_uses_mqtt(_OTHER.car_id)

        client.finish_second_vehicle.clear()
        client.second_vehicle_read.clear()
        refresh = asyncio.create_task(coordinator.async_refresh())
        await client.second_vehicle_read.wait()
        client.report(_CAR.car_id, _report({("battery", "soc_percentage"): 46}, 102))
        client.finish_second_vehicle.set()
        await refresh
        assert coordinator.data[_CAR.car_id].battery.soc_percentage == 46
        assert coordinator.data[_OTHER.car_id].battery.charge_limit_percent == 80

        client.rate_limit = True
        await coordinator.async_refresh()
        delayed_refresh = coordinator._unsub_refresh
        assert delayed_refresh is not None
        client.report(_CAR.car_id, _report({("battery", "soc_percentage"): 47}, 103))
        assert coordinator._unsub_refresh is delayed_refresh

        coordinator.charging = Mock()
        client.report(_CAR.car_id, _report({
            ("battery", "charging_status"): "1",
            ("charge_state_label",): "charging",
        }, 104))
        assert charging_flag(coordinator.data[_CAR.car_id]) is True
        assert coordinator.charging.apply.call_args.args[:3] == (_CAR.car_id, True, 47)
        assert client.reads.count(_OTHER.car_id) == 2

        report = await async_get_config_entry_diagnostics(hass, coordinator.entry)
        assert list(report["live_telemetry"].values()) == [
            {"state": "connected", "failure": None, "reports": 0, "last_report_at": None, "rest_fallback": False},
            {"state": "unsupported", "failure": "configuration", "reports": 0, "last_report_at": None, "rest_fallback": True},
        ]
        assert _CAR.car_id not in str(report)
        assert _CAR.vin not in str(report)
        assert updates.call_count >= 4
        client.status(_CAR.car_id, MazdaLiveStatus("reconnecting", "timeout"))
        assert coordinator.live_telemetry_diagnostics(_CAR.car_id)["rest_fallback"]
    finally:
        unsubscribe()
        if coordinator._charging_read_task:
            coordinator._charging_read_task.cancel()
            await asyncio.gather(coordinator._charging_read_task, return_exceptions=True)
        await coordinator.async_stop_live_telemetry()
        await coordinator.async_shutdown()
    assert client.stopped.is_set()
    assert coordinator._live_task is None


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {CONF_ENVIRONMENT: "asia", CONF_LIVE_TELEMETRY: True}])
async def test_live_telemetry_requires_european_opt_in(tmp_path, options, monkeypatch):
    client = _Client()
    hass = HomeAssistant(str(tmp_path))
    monkeypatch.setattr(frame._hass, 'hass', hass)
    coordinator = _coordinator(hass, client, options)
    coordinator.vehicles = [_CAR, _OTHER]
    coordinator.start_live_telemetry()
    assert client.live_calls == 0
    assert coordinator.live_telemetry_diagnostics(_CAR.car_id)["state"] == "disabled"
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_live_deltas_survive_command_submission_and_rollback(tmp_path, monkeypatch):
    hass = HomeAssistant(str(tmp_path))
    monkeypatch.setattr(frame._hass, "hass", hass)
    client = _Client()
    coordinator = _coordinator(hass, client, {CONF_LIVE_TELEMETRY: True})
    await coordinator.async_refresh()
    coordinator.start_live_telemetry()
    await client.listening.wait()

    async def send():
        client.report(_CAR.car_id, _report({("battery", "soc_percentage"): 44}))
        return "test-command"

    def update(condition):
        condition.doors.locked = True
        return condition

    async def poll(*args, **kwargs):
        assert coordinator.data[_CAR.car_id].battery.soc_percentage == 44
        assert coordinator.data[_CAR.car_id].doors.locked is True
        client.report(_CAR.car_id, _report({("battery", "soc_percentage"): 45}))
        _raise_command_failure(CommandResult(
            status=CommandResultStatus.FAILED, error_message="test rejection"
        ))

    coordinator._schedule_condition_inquiry = Mock()
    coordinator._async_poll_command = poll
    try:
        with pytest.raises(HomeAssistantError, match="test rejection"):
            await coordinator._async_execute_command(
                _CAR.car_id, send, is_done=None, optimistic_update=update,
                timeout=1, interval=0.1,
            )
        assert coordinator.data[_CAR.car_id].battery.soc_percentage == 45
        assert coordinator.data[_CAR.car_id].doors.locked is None
    finally:
        await coordinator.async_stop_live_telemetry()
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_concurrent_unload_waits_for_live_connection_cleanup(tmp_path, monkeypatch):
    hass = HomeAssistant(str(tmp_path))
    monkeypatch.setattr(frame._hass, "hass", hass)
    coordinator = _coordinator(hass, _Client(), {CONF_LIVE_TELEMETRY: True})
    listening = asyncio.Event()
    stopping = asyncio.Event()
    allow_close = asyncio.Event()

    async def run():
        listening.set()
        try:
            await asyncio.Future()
        finally:
            stopping.set()
            await allow_close.wait()

    coordinator._live_task = asyncio.create_task(run())
    await listening.wait()
    first = asyncio.create_task(coordinator.async_stop_live_telemetry())
    await stopping.wait()
    second = asyncio.create_task(coordinator.async_stop_live_telemetry())
    await asyncio.sleep(0)
    assert not first.done()
    assert not second.done()
    allow_close.set()
    await asyncio.gather(first, second)
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_auxiliary_partial_rest_does_not_confirm_a_pending_command(tmp_path, monkeypatch):
    hass = HomeAssistant(str(tmp_path))
    monkeypatch.setattr(frame._hass, "hass", hass)
    client = _Client()
    client.rest_lock = False
    coordinator = _coordinator(hass, client, {CONF_LIVE_TELEMETRY: True})
    await coordinator.async_refresh()

    async def send_lock():
        return "test-lock"

    async def send_unlock():
        return "test-unlock"

    def lock(condition):
        condition.doors.locked = True
        return condition

    def unlock(condition):
        condition.doors.locked = False
        return condition

    async def confirm(vehicle_id, command_id, *args, **kwargs):
        if command_id == "test-lock":
            return
        client.rest_lock = None
        client.rest_at += 1
        await coordinator._async_apply_condition(
            vehicle_id, await coordinator._async_fetch_condition(vehicle_id)
        )
        _raise_command_failure(CommandResult(
            status=CommandResultStatus.FAILED, error_message="test rejection"
        ))

    coordinator._schedule_condition_inquiry = Mock()
    coordinator._async_poll_command = confirm
    try:
        await coordinator._async_execute_command(
            _CAR.car_id, send_lock, is_done=None, optimistic_update=lock,
            timeout=1, interval=0.1,
        )
        with pytest.raises(HomeAssistantError, match="test rejection"):
            await coordinator._async_execute_command(
                _CAR.car_id, send_unlock, is_done=None, optimistic_update=unlock,
                timeout=1, interval=0.1,
            )
        assert coordinator.data[_CAR.car_id].doors.locked is True
    finally:
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_rest_only_field_publishes_alongside_newer_live_telemetry(tmp_path, monkeypatch):
    hass = HomeAssistant(str(tmp_path))
    monkeypatch.setattr(frame._hass, "hass", hass)
    client = _Client()
    client.rest_limit = None
    coordinator = _coordinator(hass, client, {CONF_LIVE_TELEMETRY: True})
    await coordinator.async_refresh()
    coordinator.start_live_telemetry()
    await client.listening.wait()
    try:
        # The first snapshot's REST source time is 100; a newer push updates
        # only SOC. The earlier REST report supplies the first valid limit.
        client.report(_CAR.car_id, _report({("battery", "soc_percentage"): 44}, 101))
        client.rest_limit = 90
        client.rest_at = 99
        await coordinator.async_refresh()
        condition = coordinator.data[_CAR.car_id]
        assert condition.battery.soc_percentage == 44
        assert condition.battery.charge_limit_percent == 90
    finally:
        await coordinator.async_stop_live_telemetry()
        await coordinator.async_shutdown()
