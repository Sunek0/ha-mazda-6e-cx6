"""DataUpdateCoordinator for the Mazda 6e & CX-6e integration."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, NoReturn

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .charging import ChargingSessionManager, charging_flag
from .live_conditions import LiveConditions, keep_previous_odometer
from .mazda import (
    BatteryPreheatPlan,
    CommandResult,
    CommandResultStatus,
    MazdaAPIError,
    MazdaAuthError,
    MazdaClient,
    MazdaCommandAuthError,
    MazdaCommandNotReady,
    MazdaConnectionError,
    MazdaError,
    MazdaRateLimitError,
    Vehicle,
    VehicleCapabilities,
    VehicleCondition,
)
from .mazda.mqtt import observation_millis as _to_millis
from .mazda.redact import redact_text
from .const import (
    DOMAIN,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    CONF_ACCESS_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_CAC_TOKEN,
    CONF_ENVIRONMENT,
    CONF_LIVE_TELEMETRY,
    DEFAULT_ENVIRONMENT,
)

if TYPE_CHECKING:
    from .mazda import MazdaLiveReport, MazdaLiveStatus

_LOGGER = logging.getLogger(__name__)


@dataclass
class _OptimisticFieldHold:
    """One optimistic field waiting for the vehicle to confirm it."""

    expires: float
    value: Any
    owner: str | None
    started: float
    observed: Any
    observed_at: int | None
    previous_hold: "_OptimisticFieldHold | None"
    received_observation: bool = False

_COMMAND_RESULT_INTERVAL = 1.0
_COMMAND_TIMEOUT = 60.0
_COMMAND_LOCK_TIMEOUT = 30.0
_STATELESS_COMMAND_TIMEOUT = 15.0
_OPTIMISTIC_CONFIRM_TIMEOUT = 15.0
_CONDITION_FETCH_INTERVAL = 5.0
_OPTIMISTIC_HOLD_SECONDS = 120.0
_VEHICLE_REFRESH_INTERVAL = 600.0
_CHARGING_READ_INTERVAL = 600.0
_CA_TOKEN_ERROR_CODES = {"APIGW_-1_7_01_004", "APIGW_1_7_02_001"}


class _CommandRejected(HomeAssistantError):
    """The vehicle explicitly rejected a submitted command."""


def _is_temporary_error(error: MazdaError) -> bool:
    return (
        isinstance(error, (MazdaConnectionError, MazdaRateLimitError))
        or isinstance(error, MazdaAPIError)
        and error.status_code is not None
        and error.status_code >= 500
    )


def _raise_command_failure(result: CommandResult) -> NoReturn:
    """Raise the translated error for a failed command result."""
    error_message = redact_text(result.error_message or "")
    unreachable = "TBOX_" in error_message
    message = (
        f"Mazda command failed with result code {result.code}: "
        f"{error_message}"
    )
    if unreachable:
        message += (
            " (the vehicle did not accept the command; it may be "
            "offline or busy, try again when it is awake)"
        )
    raise _CommandRejected(
        message,
        translation_domain=DOMAIN,
        translation_key=(
            "command_result_failed_unreachable"
            if unreachable
            else "command_result_failed"
        ),
        translation_placeholders={
            "code": str(result.code),
            "message": error_message,
        },
    )


def _diff_paths(before: Any, after: Any, prefix: str = "") -> dict[str, Any]:
    """Return the dotted paths whose value differs between two model dumps."""
    changes: dict[str, Any] = {}
    if isinstance(after, dict):
        before_dict = before if isinstance(before, dict) else {}
        for key, value in after.items():
            path = f"{prefix}.{key}" if prefix else key
            changes.update(_diff_paths(before_dict.get(key), value, path))
    elif before != after:
        changes[prefix] = after
    return changes


def _observation_millis(condition: VehicleCondition) -> int | None:
    """Prefer the original report time to the public whole-second timestamp."""
    mqtt = condition.mqtt_raw_data
    if mqtt is not None:
        for key in ("lastUpdatedTime", "lastUpdatedAt", "latestDate"):
            if (stamp := _to_millis(mqtt.get(key))) is not None:
                return stamp
        return None

    raw = condition.raw_data or {}
    status = raw.get("vehicleStatus")
    for value in (raw.get("lastUpdatedAt"), status.get("lastUpdatedAt") if isinstance(status, dict) else None):
        if (stamp := _to_millis(value)) is not None:
            return stamp
    if condition.last_updated_timestamp is not None:
        return condition.last_updated_timestamp * 1000
    return None


def _path_get(obj: Any, path: str) -> Any:
    for part in path.split("."):
        obj = getattr(obj, part)
    return obj


def _path_set(obj: Any, path: str, value: Any) -> None:
    parts = path.split(".")
    for part in parts[:-1]:
        obj = getattr(obj, part)
    setattr(obj, parts[-1], value)


_GROUP_KEYS: dict[str, frozenset[str]] = {
    "doors": frozenset(
        {
            "driverDoor",
            "passengerDoor",
            "leftRearDoor",
            "rightRearDoor",
            "trunk",
            "hood",
            "hoodStatus",
            "driverDoorLock",
            "passengerDoorLock",
        }
    ),
    "windows": frozenset(
        {
            "diverWindow",
            "passengerWindow",
            "leftRearWindow",
            "rightRearWindow",
        }
    ),
    "lamps": frozenset(
        {
            "highBeam",
            "lowBeam",
            "positionLamp",
            "frontFoglamp",
            "rearFoglamp",
            "turnLndicatorLeft",
            "turnLndicatorRight",
        }
    ),
    "tires": frozenset(
        {
            "lfTyrePressure",
            "leftFrontTireTemperature",
            "lfPressureWarning",
            "rfTyrePressure",
            "rightFrontTireTemperature",
            "rfPressureWarning",
            "lrTyrePressure",
            "leftRearTireTemperature",
            "lrPressureWarning",
            "rrTyrePressure",
            "rightRearTireTemperature",
            "rrPressureWarning",
        }
    ),
    "charge": frozenset(
        {
            "ChrgSts",
            "acChargeGunConnectionState",
            "dcDhargeGunConnectionState",
            "dcChargeGunConnectionState",
        }
    ),
}

_REST_GROUP_KEYS = {
    "doors": "door",
    "windows": "window",
    "lamps": "lamp",
    "tires": "tire",
    "charge": "charge",
}


def _retain_odometer(previous: Any, condition: Any) -> None:
    """Keep the last odometer when a report would move it backwards."""
    if keep_previous_odometer(
        previous.total_odometer_km,
        condition.total_odometer_km,
        previous.last_updated_timestamp,
        condition.last_updated_timestamp,
    ):
        condition.total_odometer_km = previous.total_odometer_km


def _group_was_reported(condition: VehicleCondition, group: str) -> bool:
    """Return whether the source payload carried one telemetry group."""
    mqtt_raw = condition.mqtt_raw_data
    if mqtt_raw:
        keys = _GROUP_KEYS.get(group, frozenset())
        return bool(keys) and any(key in mqtt_raw for key in keys)
    raw = condition.raw_data or {}
    value = raw.get(_REST_GROUP_KEYS[group])
    if isinstance(value, dict):
        return bool(value)
    return value is not None


def _retain_unreported_groups(
    previous: VehicleCondition,
    condition: VehicleCondition,
    pending: set[str] | None = None,
) -> None:
    """Keep the last known groups a partial payload did not carry."""
    group_prefixes = {
        "doors": "doors.",
        "windows": "windows.",
        "lamps": "lamps.",
        "tires": "tires.",
    }
    for group, prefix in group_prefixes.items():
        if pending and any(path.startswith(prefix) for path in pending):
            continue
        if not _group_was_reported(condition, group):
            setattr(
                condition,
                group,
                getattr(previous, group).model_copy(deep=True),
            )
    charge_paths = {
        "battery.charging_status",
        "battery.charger_connected",
        "battery.dc_gun_connected",
        "battery.ac_gun_connected",
    }
    if pending and charge_paths & pending:
        return
    if not _group_was_reported(condition, "charge"):
        for field in (
            "charging_status",
            "charger_connected",
            "dc_gun_connected",
            "ac_gun_connected",
            "charge_schedule_enabled",
            "charge_schedule_start",
            "charge_schedule_end",
            "charge_plan_id",
            "charge_plan_type",
            "charge_plan_time_format",
            "charge_plan_time_zone",
            "charge_schedule_end_switch",
        ):
            setattr(condition.battery, field, getattr(previous.battery, field))
        condition.charge_state_label = previous.charge_state_label


def _retain_seat_levels(
    previous: Any, condition: Any, pending: set[str] | None = None
) -> None:
    """Keep the last valid seat levels when a report comes back unknown."""
    for position in ("front_left", "front_right", "rear_left", "rear_right"):
        previous_seat = getattr(previous, position)
        seat = getattr(condition, position)
        for field in ("heating_level", "ventilation_level"):
            if pending and f"seats.{position}.{field}" in pending:
                continue
            if getattr(seat, field) is None:
                setattr(seat, field, getattr(previous_seat, field))


class MazdaDataUpdateCoordinator(DataUpdateCoordinator[dict[str, VehicleCondition]]):
    """Class to manage fetching Mazda data from the API."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: MazdaClient,
        update_interval: timedelta = timedelta(minutes=DEFAULT_SCAN_INTERVAL),
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=update_interval,
        )
        self.entry = entry
        self.client = client
        self.vehicles: list[Vehicle] = []
        self._last_vehicle_refresh: float | None = None
        self._command_locks: dict[str, asyncio.Lock] = {}
        self._optimistic_holds: dict[str, dict[str, _OptimisticFieldHold]] = {}
        self._optimistic_pending: dict[str, set[str]] = {}
        self._background_tasks: set[asyncio.Task] = set()
        self._capabilities: dict[str, VehicleCapabilities | None] = {}
        self._battery_preheat_plans: dict[str, BatteryPreheatPlan | None] = {}
        self.preconditioners: dict[str, Any] = {}
        self.plan_titles: dict[str, str] = {}
        self.charging: ChargingSessionManager | None = None
        self._charging_read_task: asyncio.Task | None = None
        self._charging_read_stop: asyncio.Event | None = None
        self._live_opt_in = bool(
            entry.options.get(CONF_LIVE_TELEMETRY)
            and entry.options.get(CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT) == DEFAULT_ENVIRONMENT
        )
        self._live_conditions: dict[str, LiveConditions] = {}
        self._live_status: dict[str, MazdaLiveStatus] = {}
        self._live_expiry: dict[str, asyncio.TimerHandle] = {}
        self._live_task: asyncio.Task | None = None
        self._live_stopping = False

    @property
    def _live_enabled(self) -> bool:
        return getattr(self, "_live_opt_in", False)

    @callback
    def start_live_telemetry(self) -> None:
        """Start the opted-in listener after the initial REST snapshot."""
        if not self._live_enabled or not self.vehicles or self._live_task is not None:
            return
        self._live_stopping = False
        session = self.client.live_telemetry(
            self.vehicles, self._async_live_report, self._async_live_status
        )
        self._live_task = self.entry.async_create_background_task(
            self.hass, session.run(), "Mazda live telemetry"
        )
        self.entry.async_on_unload(
            self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP, self._async_stop_live_on_shutdown
            )
        )

    async def _async_stop_live_on_shutdown(self, _event: Event) -> None:
        await self.async_stop_live_telemetry()

    async def async_stop_live_telemetry(self) -> None:
        """Stop the listener and cancel any pending overlay expirations."""
        stopping = self._live_stopping
        self._live_stopping = True
        for timer in self._live_expiry.values():
            timer.cancel()
        self._live_expiry.clear()
        if (task := self._live_task) is None:
            return
        if not stopping and not task.done():
            task.cancel()
        await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        if self._live_task is task:
            self._live_task = None

    @callback
    def _async_live_status(self, car_id: str, status: MazdaLiveStatus) -> None:
        self._live_status[car_id] = status

    @callback
    def _async_live_report(self, car_id: str, report: MazdaLiveReport) -> None:
        if self._live_stopping or car_id not in self._live_conditions:
            return
        state = self._live_conditions[car_id]
        accepted = state.observe_live(report.fields, report.observed_at, self.hass.loop.time())
        if accepted:
            self._schedule_live_expiry(car_id)
            self._publish_live_condition(car_id, {".".join(path) for path in accepted})

    @callback
    def _schedule_live_expiry(self, car_id: str) -> None:
        timer = self._live_expiry.pop(car_id, None)
        if timer is not None:
            timer.cancel()
        oldest = self._live_conditions[car_id].oldest_undated_receipt
        if oldest is not None:
            interval = self.update_interval or timedelta(minutes=DEFAULT_SCAN_INTERVAL)
            self._live_expiry[car_id] = self.hass.loop.call_at(
                oldest + interval.total_seconds(), self._async_expire_live, car_id
            )

    @callback
    def _async_expire_live(self, car_id: str) -> None:
        self._live_expiry.pop(car_id, None)
        interval = self.update_interval or timedelta(minutes=DEFAULT_SCAN_INTERVAL)
        if self._live_conditions[car_id].expire(
            self.hass.loop.time(), interval.total_seconds()
        ):
            self._publish_live_condition(car_id)
        self._schedule_live_expiry(car_id)

    @callback
    def _publish_live_condition(
        self, car_id: str, observed_fields: set[str] | None = None
    ) -> None:
        condition = self._live_conditions[car_id].condition()
        if condition is None:
            return
        data = dict(self.data or {})
        data[car_id] = self._apply_optimistic_hold(
            car_id, condition, observed_fields=observed_fields or set()
        )
        self._track_charging({car_id: data[car_id]})
        self._sync_charging_read(data)
        self._publish_observation(data)

    @callback
    def _publish_observation(self, data: dict[str, VehicleCondition]) -> None:
        """Publish between polls without resetting the schedule on live entries."""
        if not self._live_enabled:
            self.async_set_updated_data(data)
            return
        self.data = data
        if not isinstance(self.last_exception, ConfigEntryAuthFailed):
            self.last_update_success = True
        self.async_update_listeners()

    def live_telemetry_diagnostics(self, car_id: str) -> dict[str, Any]:
        """Return the public connection state for diagnostics."""
        if not self._live_enabled:
            return {"state": "disabled", "rest_fallback": False}
        status = self._live_status.get(car_id)
        if status is None:
            return {"state": "connecting", "rest_fallback": True}
        return {
            "state": status.state,
            "rest_fallback": status.state != "connected",
            "failure": status.failure,
            "reports": status.reports,
            "last_report_at": status.last_report_at,
        }

    async def async_shutdown(self) -> None:
        """Stop polling and wait for integration-owned background tasks."""
        await super().async_shutdown()
        await self.async_stop_live_telemetry()
        tasks = set(self._background_tasks)
        if self._charging_read_task is not None:
            tasks.add(self._charging_read_task)
        self._sync_charging_read({})
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _async_maybe_refresh_vehicles(self) -> None:
        """Refresh the account vehicle list and reload when it changed.

        The list changes rarely and the account is rate limited, so it is
        re-checked at most every ten minutes. A failed or empty refresh keeps
        the current list; a different vehicle set triggers a config entry
        reload so the platforms are rebuilt for the new set.
        """
        now = time.monotonic()
        first_fetch = not self.vehicles
        if (
            not first_fetch
            and self._last_vehicle_refresh is not None
            and now - self._last_vehicle_refresh < _VEHICLE_REFRESH_INTERVAL
        ):
            return
        self._last_vehicle_refresh = now
        try:
            vehicles = await self.client.get_vehicles()
        except MazdaError as err:
            if first_fetch:
                raise
            _LOGGER.debug("Mazda vehicle list refresh failed: %s", err)
            return
        if not vehicles:
            if first_fetch:
                raise UpdateFailed("The Mazda account temporarily returned no vehicles")
            _LOGGER.warning("Mazda account reported no vehicles; keeping the current list")
            return
        current = {vehicle.car_id for vehicle in self.vehicles}
        if first_fetch or {vehicle.car_id for vehicle in vehicles} == current:
            self.vehicles = vehicles
            return
        _LOGGER.info("Mazda vehicle list changed; reloading the config entry")
        self.vehicles = vehicles
        self.hass.config_entries.async_schedule_reload(self.entry.entry_id)

    async def _async_fetch(self) -> dict[str, VehicleCondition]:
        """Fetch vehicles and their conditions."""
        await self._async_maybe_refresh_vehicles()

        data: dict[str, VehicleCondition] = {}
        fetch_starts: dict[str, float] = {}
        failures: list[tuple[str, MazdaError]] = []
        for vehicle in self.vehicles:
            try:
                await self._async_maybe_fetch_capabilities(vehicle)
                await self._async_maybe_fetch_battery_plan(vehicle)
                fetch_started = time.monotonic()
                condition = await self._async_fetch_condition(vehicle.car_id)
                data[vehicle.car_id] = await self._overlay_app_comfort(vehicle, condition)
                fetch_starts[vehicle.car_id] = fetch_started
            except (MazdaRateLimitError, MazdaAuthError):
                raise
            except MazdaError as err:
                failures.append((vehicle.car_id, err))
                _LOGGER.warning(
                    "Mazda condition fetch failed for %s: %s",
                    vehicle.car_id,
                    err,
                )

        # A command or another update can publish while a later vehicle is
        # fetched. Fall back to the currently published state at this point.
        for vehicle_id, _ in failures:
            previous = (self.data or {}).get(vehicle_id)
            if previous is not None:
                data[vehicle_id] = previous
        if not data and failures:
            raise failures[-1][1]
        for vehicle_id, fetch_started in fetch_starts.items():
            condition = data[vehicle_id]
            live = self._live_conditions.get(vehicle_id) if self._live_enabled else None
            if live is not None:
                condition = live.condition() or condition
            current = (self.data or {}).get(vehicle_id)
            observed = _observation_millis(condition)
            displayed = _observation_millis(current) if current is not None else None
            if (
                not self._live_enabled and observed is not None
                and displayed is not None and observed < displayed
            ):
                data[vehicle_id] = current
                continue
            data[vehicle_id] = self._apply_optimistic_hold(
                vehicle_id, condition, fetch_started=fetch_started,
                observed_fields=set() if self._live_enabled else None,
            )
        return data

    async def _async_maybe_fetch_capabilities(self, vehicle: Vehicle) -> None:
        """Fetch the vehicle function configuration once per entry setup.

        The capability list changes with the vehicle, not with telemetry, so it
        is fetched once and cached until the entry reloads; failures are cached
        as well because the endpoint is optional and must never affect polling.
        """
        if vehicle.car_id in self._capabilities:
            return
        try:
            capabilities = await self.client.get_vehicle_capabilities(
                vehicle.car_id, vin=vehicle.vin
            )
        except MazdaError as err:
            _LOGGER.debug(
                "Mazda capabilities fetch failed for %s: %s", vehicle.car_id, err
            )
            capabilities = None
        self._capabilities[vehicle.car_id] = capabilities

    def vehicle_capabilities(self, car_id: str) -> VehicleCapabilities | None:
        """Return the cached capabilities of a vehicle, if they were fetched."""
        return self._capabilities.get(car_id)

    async def _async_maybe_fetch_battery_plan(self, vehicle: Vehicle) -> None:
        """Fetch the car's battery preheat plan on every refresh."""
        capabilities = self._capabilities.get(vehicle.car_id)
        if (
            capabilities is not None
            and "#batteryScheduleHeating" not in capabilities.raw_codes
        ):
            self._battery_preheat_plans[vehicle.car_id] = None
            return
        try:
            plan = await self.client.get_battery_preheat_plan(vehicle.car_id)
        except (MazdaError, ValueError, TypeError) as err:
            _LOGGER.debug(
                "Mazda battery preheat plan fetch failed for %s: %s",
                vehicle.car_id,
                err,
            )
            plan = None
        self._battery_preheat_plans[vehicle.car_id] = plan

    def battery_preheat_plan(self, car_id: str) -> BatteryPreheatPlan | None:
        """Return the latest battery preheat plan of a vehicle, if any."""
        return self._battery_preheat_plans.get(car_id)

    async def _overlay_app_comfort(
        self, vehicle: Vehicle, condition: VehicleCondition
    ) -> VehicleCondition:
        """Overlay the app's seat and steering state onto an MQTT snapshot.

        The seat modules report sentinel values over MQTT while they are
        asleep, and the MQTT ``steeringWheelHeating`` field does not follow the
        switch the app shows. The server condition endpoint returns the same
        report already normalized the way the app displays it.
        """
        if self._live_enabled or not self._uses_mqtt(vehicle):
            return condition
        try:
            app_condition = await self.client.get_vehicle_condition(
                vehicle.car_id, vin=vehicle.vin
            )
        except MazdaError as err:
            _LOGGER.debug(
                "Mazda app condition overlay failed for %s: %s", vehicle.car_id, err
            )
            return condition
        mqtt_ts = condition.last_updated_timestamp
        app_ts = app_condition.last_updated_timestamp
        if mqtt_ts is not None and app_ts is not None and app_ts < mqtt_ts:
            return condition
        raw = app_condition.raw_data or {}
        if raw.get("seat"):
            condition.seats = app_condition.seats
        if (raw.get("vehicleStatus") or {}).get("steeringWheelHeater") is not None:
            condition.climate.steering_wheel_heater_on = (
                app_condition.climate.steering_wheel_heater_on
            )
            condition.climate.steering_wheel_heater_level = (
                app_condition.climate.steering_wheel_heater_level
            )
        if raw.get("fuel") and all(
            value is None for value in condition.fuel.model_dump().values()
        ):
            condition.fuel = app_condition.fuel
        app_charge = raw.get("charge") or {}
        mqtt_raw = condition.mqtt_raw_data or {}
        if (
            not any(
                key in mqtt_raw
                for key in (
                    "acChargeGunConnectionState",
                    "dcDhargeGunConnectionState",
                    "dcChargeGunConnectionState",
                )
            )
            and condition.battery.charging_status in (None, "0")
            and app_charge.get("chargeConStatus") is not None
        ):
            condition.battery.charger_connected = (
                app_condition.battery.charger_connected
            )
        if (
            not any(
                key in mqtt_raw
                for key in (
                    "dcDhargeGunConnectionState",
                    "dcChargeGunConnectionState",
                )
            )
            and app_charge.get("dcChargeGunConnectStatus") is not None
        ):
            condition.battery.dc_gun_connected = (
                app_condition.battery.dc_gun_connected
            )
        return condition

    def _register_optimistic_hold(
        self,
        vehicle_id: str,
        before: dict[str, Any],
        after: dict[str, Any],
        owner: str | None = None,
        *,
        observed_at: int | None = None,
    ) -> None:
        """Remember each field modified by a submitted command."""
        changes = _diff_paths(before, after)
        if not changes:
            return
        started = time.monotonic()
        if observed_at is None and (timestamp := before["last_updated_timestamp"]) is not None:
            observed_at = timestamp * 1000
        hold = self._optimistic_holds.setdefault(vehicle_id, {})
        for path, value in changes.items():
            previous = hold.get(path)
            observed = before
            for part in path.split("."):
                observed = observed.get(part) if isinstance(observed, dict) else None
            hold[path] = _OptimisticFieldHold(
                expires=started + _OPTIMISTIC_HOLD_SECONDS,
                value=value,
                owner=owner,
                started=started,
                observed=previous.observed if previous else observed,
                observed_at=observed_at,
                previous_hold=previous,
            )
        self._optimistic_pending.setdefault(vehicle_id, set()).update(changes)

    def _apply_optimistic_hold(
        self,
        vehicle_id: str,
        condition: VehicleCondition,
        *,
        fetch_started: float | None = None,
        observed_fields: set[str] | None = None,
    ) -> VehicleCondition:
        """Preserve held fields and remember real observations for rollback."""
        hold = self._optimistic_holds.get(vehicle_id)
        masked: set[str] = set()
        if hold:
            condition = condition.model_copy(deep=True)
            now = time.monotonic()
            timestamp = _observation_millis(condition)
            for path, entry in tuple(hold.items()):
                if now >= entry.expires:
                    del hold[path]
                    continue
                try:
                    value = _path_get(condition, path)
                    began_after_hold = fetch_started is None or fetch_started >= entry.started
                    advances_report = (
                        timestamp is None
                        or entry.observed_at is None
                        or timestamp > entry.observed_at
                    )
                    reported = (
                        began_after_hold and advances_report
                        if observed_fields is None
                        else began_after_hold and path in observed_fields
                    )
                    if value is not None and reported:
                        entry.observed = value
                        entry.observed_at = timestamp
                        entry.received_observation = True
                        if value == entry.value:
                            del hold[path]
                            continue
                    _path_set(condition, path, entry.value)
                except AttributeError:
                    del hold[path]
                    continue
                masked.add(path)
            if not hold:
                self._optimistic_holds.pop(vehicle_id, None)

        pending = self._optimistic_pending.get(vehicle_id)
        if pending:
            for path in pending - masked:
                try:
                    if _path_get(condition, path) is not None:
                        pending.discard(path)
                except AttributeError:
                    pending.discard(path)
            if not pending:
                self._optimistic_pending.pop(vehicle_id, None)
        return condition

    async def _async_fetch_condition(self, vehicle_id: str) -> VehicleCondition:
        """Fetch one condition through MQTT when available, REST otherwise."""
        vehicle = next(
            (item for item in self.vehicles if item.car_id == vehicle_id), None
        )
        if self._live_enabled:
            requested_at = self.hass.loop.time()
            condition = await self.client.get_vehicle_condition(
                vehicle_id, vin=vehicle.vin if vehicle is not None else None
            )
            state = self._live_conditions.setdefault(vehicle_id, LiveConditions())
            accepted = state.observe_rest(condition, requested_at)
            merged = state.condition() or condition
            self._apply_optimistic_hold(
                vehicle_id, merged, fetch_started=requested_at,
                observed_fields={".".join(path) for path in accepted},
            )
            return merged
        if vehicle is not None and self._uses_mqtt(vehicle):
            try:
                condition = await self.client.mqtt_condition(vehicle_id, vin=vehicle.vin)
            except (MazdaRateLimitError, MazdaAuthError):
                raise
            except MazdaAPIError as err:
                if (
                    err.code in _CA_TOKEN_ERROR_CODES
                    and (err.status_code is None or err.status_code < 500)
                ):
                    error = MazdaAuthError(str(err), status_code=err.status_code, code=err.code)
                    error._request_session = err._request_session
                    raise error from err
                _LOGGER.warning("Mazda MQTT unavailable (%s); using REST", err)
            except MazdaError as err:
                _LOGGER.warning("Mazda MQTT unavailable (%s); using REST", err)
            else:
                return self._merge_condition(vehicle_id, condition)
        condition = await self.client.get_vehicle_condition(
            vehicle_id, vin=vehicle.vin if vehicle is not None else None
        )
        return self._merge_condition(vehicle_id, condition)

    def _merge_condition(
        self, vehicle_id: str, condition: VehicleCondition
    ) -> VehicleCondition:
        """Keep the last known AC state when the vehicle omits it.

        MQTT condition payloads may have no ``hvac.acStatus``; overwriting the state
        with the parser default would turn the climate entity off after every
        poll, discarding optimistic command feedback.
        """
        previous = (self.data or {}).get(vehicle_id)
        if previous is not None:
            pending = self._optimistic_pending.get(vehicle_id)

            def keep(path: str) -> bool:
                return pending is None or path not in pending

            if condition.climate.power_on is None and keep("climate.power_on"):
                condition.climate.power_on = previous.climate.power_on
            if condition.climate.steering_wheel_heater_on is None and keep(
                "climate.steering_wheel_heater_on"
            ):
                condition.climate.steering_wheel_heater_on = (
                    previous.climate.steering_wheel_heater_on
                )
            if condition.climate.steering_wheel_heater_level is None and keep(
                "climate.steering_wheel_heater_level"
            ):
                condition.climate.steering_wheel_heater_level = (
                    previous.climate.steering_wheel_heater_level
                )
            if condition.climate.defrost_on is None and keep("climate.defrost_on"):
                condition.climate.defrost_on = previous.climate.defrost_on
            _retain_unreported_groups(previous, condition, pending)
            _retain_odometer(previous, condition)
            _retain_seat_levels(previous.seats, condition.seats, pending)
        return condition

    @staticmethod
    def _condition_is_fresh(
        condition: VehicleCondition, current: VehicleCondition | None
    ) -> bool:
        """Return whether a fetched condition may replace the current state.

        MQTT snapshots can be stale (the car reports only when it is awake), so
        a condition whose report timestamp did not advance must not overwrite
        the optimistic state applied by a command.
        """
        if current is None:
            return True
        old = _observation_millis(current)
        new = _observation_millis(condition)
        return old is None or new is None or new > old

    def _uses_mqtt(self, vehicle: Vehicle) -> bool:
        """Return whether this vehicle should use the MQTT telemetry path.

        MQTT needs the account user id returned by login; without it (today,
        entries configured with pasted tokens) the REST condition is used so the
        integration keeps working until the entry is re-authenticated.
        """
        if not self.client.is_mqtt_vehicle(vehicle):
            return False
        if not self.client.user_id:
            _LOGGER.warning(
                "Mazda vehicle %s is MQTT-backed but the entry has no user id; "
                "using the REST condition endpoint (stale data). Re-authenticate "
                "to enable MQTT telemetry.",
                vehicle.car_id,
            )
            return False
        return True

    async def _async_maybe_refresh_tokens(self) -> None:
        """Refresh proactively when the token is close to expiry.

        The coordinator only decides that a refresh is justified; the SDK owns
        the refresh window and may return the current session unchanged.
        """
        client = self.client
        if not getattr(client, "refresh_token", None):
            return
        expires_soon = getattr(client, "access_token_expires_soon", None)
        if not callable(expires_soon) or not expires_soon():
            return
        _LOGGER.debug("Mazda access token close to expiry; refreshing proactively")
        await self._async_refresh_tokens()

    async def _async_refresh_tokens(
        self,
        force: bool = False,
        *,
        rejected_session: tuple[str | None, str | None] | None = None,
    ) -> bool:
        """Recover the session and persist a changed token or companion credential."""
        refresh = getattr(self.client, "refresh_tokens", None)
        if refresh is None or not getattr(self.client, "refresh_token", None):
            return False

        previous_session = (
            getattr(self.client, "access_token", None),
            getattr(self.client, "cac_token", None),
        )
        if rejected_session is None:
            token = await refresh(force=force)
        else:
            token = await refresh(force=force, rejected_session=rejected_session)

        updates = {
            CONF_ACCESS_TOKEN: token.access_token,
            CONF_REFRESH_TOKEN: token.refresh_token
            or self.entry.data.get(CONF_REFRESH_TOKEN, ""),
            CONF_CAC_TOKEN: token.cac_token or self.entry.data.get(CONF_CAC_TOKEN, ""),
        }
        if any(self.entry.data.get(key) != value for key, value in updates.items()):
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, **updates}
            )
        return (token.access_token, token.cac_token) != (rejected_session or previous_session)

    def _raise_rate_limited(self, err: MazdaRateLimitError) -> NoReturn:
        """Raise UpdateFailed, deferring the next refresh past the normal cadence.

        The gateway value wins when it asks for a longer wait; the configured
        scan interval and the default interval are the floor, so a rate-limited
        entry is never polled sooner than its normal cadence.
        """
        interval = (
            self.update_interval.total_seconds()
            if self.update_interval is not None
            else float(DEFAULT_SCAN_INTERVAL_SECONDS)
        )
        retry_after = max(
            err.retry_after or 0.0,
            interval,
            float(DEFAULT_SCAN_INTERVAL_SECONDS),
        )
        _LOGGER.warning(
            "Mazda rate limited; deferring the next update by %.0f s: %s",
            retry_after,
            err,
        )
        raise UpdateFailed(
            f"Mazda rate limited: {err}", retry_after=retry_after
        ) from err

    async def _async_with_session_retry(
        self, action: Callable[[], Awaitable[Any]]
    ) -> Any:
        """Run an action, refreshing the session once when it fails on auth.

        Interactive commands (climate, seats, locks...) are not retried by the
        periodic update, so an expired session used to surface the gateway
        kick-out error until the next poll. Mirrors the update path: refresh
        with the stored refresh token, persist the new tokens and retry the
        failed call once. Re-raises the original error when the session cannot
        be refreshed.
        """
        started_session = (
            getattr(self.client, "access_token", None),
            getattr(self.client, "cac_token", None),
        )
        try:
            return await action()
        except (MazdaCommandAuthError, MazdaCommandNotReady):
            # A command PIN rejection or a not-ready command is not a session
            # problem: replaying it can consume a second PIN attempt.
            raise
        except MazdaAuthError as original:
            try:
                renewed = await self._async_refresh_tokens(
                    force=True, rejected_session=original._request_session or started_session
                )
            except MazdaError as error:
                if _is_temporary_error(error):
                    raise
                raise original from error
            if not renewed:
                raise
            return await action()

    async def async_condition_inquiry(self, vehicle_id: str) -> None:
        """Ask the vehicle for fresh data, recovering an expired session."""
        if not isinstance(self.client, MazdaClient):
            raise HomeAssistantError(
                "Remote commands require the Mazda client",
                translation_domain=DOMAIN,
                translation_key="commands_require_client",
            )
        await self._async_with_session_retry(
            lambda: self.client.control_condition_inquiry(vehicle_id)
        )

    def _schedule_condition_inquiry(self, vehicle_id: str) -> None:
        """Nudge the vehicle for fresh data without delaying the command.

        The request forces the car to report, but awaiting it (up to the 15 s
        HTTP timeout) would delay the result polling on a busy vehicle. It is
        best-effort, so it runs as a tracked background task.
        """
        task = asyncio.create_task(self._async_nudge_condition(vehicle_id))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _async_nudge_condition(self, vehicle_id: str) -> None:
        """Run the best-effort condition inquiry and never raise."""
        try:
            await self._async_with_session_retry(
                lambda: self.client.control_condition_inquiry(vehicle_id)
            )
        except MazdaError as err:
            _LOGGER.warning("Mazda condition inquiry failed: %s", err)
        except Exception:  # noqa: BLE001 - background task must not raise
            _LOGGER.exception("Mazda condition inquiry failed unexpectedly")

    async def _async_update_data(self) -> dict[str, VehicleCondition]:
        """Fetch data from the Mazda API."""
        try:
            await self._async_maybe_refresh_tokens()
            data = await self._async_with_session_retry(self._async_fetch)
        except MazdaRateLimitError as err:
            self._raise_rate_limited(err)
        except (MazdaCommandAuthError, MazdaCommandNotReady) as err:
            raise UpdateFailed(f"Error fetching Mazda data: {err}") from err
        except MazdaAuthError as err:
            raise ConfigEntryAuthFailed("Authentication token expired") from err
        except MazdaError as err:
            _LOGGER.error("Error communicating with Mazda API: %s", err)
            raise UpdateFailed(f"Error fetching Mazda data: {err}") from err
        self._track_charging(data)
        self._sync_charging_read(data)
        return data

    def _track_charging(self, data: dict[str, VehicleCondition]) -> None:
        """Feed one telemetry snapshot into the charging-session tracker."""
        if self.charging is None:
            return
        now = datetime.now(UTC)
        for car_id, condition in data.items():
            self.charging.apply(
                car_id,
                charging_flag(condition),
                condition.battery.soc_percentage,
                condition.battery.remaining_range_km,
                now,
            )

    @staticmethod
    def _charging_vehicle_ids(
        data: dict[str, VehicleCondition],
    ) -> list[str]:
        """Return the vehicles that currently report an active charge."""
        return [
            car_id
            for car_id, condition in data.items()
            if charging_flag(condition) is True
        ]

    def _sync_charging_read(
        self, data: dict[str, VehicleCondition], *, start: bool = True
    ) -> None:
        """Start, keep or stop the charging refresh loop."""
        charging = self._charging_vehicle_ids(data)
        current = asyncio.current_task()
        if not charging:
            stop = self._charging_read_stop
            if stop is not None:
                stop.set()
            task = self._charging_read_task
            if task is not None and task is not current and not task.done():
                task.cancel()
            if task is not current:
                self._charging_read_task = None
                self._charging_read_stop = None
            return

        task = self._charging_read_task
        if not start or (task is not None and not task.done()):
            return
        self._charging_read_stop = asyncio.Event()
        self._charging_read_task = self.entry.async_create_background_task(
            self.hass,
            self._async_charging_read_loop(),
            "mazda charging read",
        )
        _LOGGER.debug(
            "Mazda charging read loop started for %s",
            ", ".join(charging),
        )

    async def _async_charging_read_loop(self) -> None:
        """Read the charging vehicles every 10 minutes until charging ends."""
        stop = self._charging_read_stop
        if stop is None:
            return
        try:
            while not stop.is_set():
                try:
                    await asyncio.wait_for(
                        stop.wait(), timeout=_CHARGING_READ_INTERVAL
                    )
                    return
                except asyncio.TimeoutError:
                    pass

                charging = self._charging_vehicle_ids(self.data or {})
                if not charging:
                    return
                for vehicle_id in charging:
                    try:
                        fetch_started = time.monotonic()
                        condition = await self._async_fetch_condition(vehicle_id)
                        await self._async_apply_condition(
                            vehicle_id, condition, fetch_started=fetch_started
                        )
                    except (MazdaError, HomeAssistantError) as err:
                        _LOGGER.warning(
                            "Mazda charging read failed for %s: %s",
                            vehicle_id,
                            err,
                        )
                    except Exception:  # noqa: BLE001 - one read must not kill the loop
                        _LOGGER.exception(
                            "Mazda charging read failed unexpectedly for %s",
                            vehicle_id,
                        )
                    if stop.is_set():
                        return
        finally:
            if self._charging_read_task is asyncio.current_task():
                self._charging_read_task = None
                self._charging_read_stop = None

    async def _async_apply_condition(
        self, vehicle_id: str, condition: VehicleCondition, *, fetch_started: float | None = None
    ) -> None:
        """Merge and publish one fresh vehicle condition."""
        if not self._live_enabled:
            condition = self._merge_condition(vehicle_id, condition)
        vehicle = next(
            (item for item in self.vehicles if item.car_id == vehicle_id), None
        )
        if vehicle is not None:
            condition = await self._overlay_app_comfort(vehicle, condition)
        condition = self._apply_optimistic_hold(
            vehicle_id, condition, fetch_started=fetch_started,
            observed_fields=set() if self._live_enabled else None,
        )
        data = dict(self.data or {})
        data[vehicle_id] = condition
        self._track_charging(data)
        self._sync_charging_read(data, start=False)
        self._publish_observation(data)

    def _vehicle_command_lock(self, vehicle_id: str) -> asyncio.Lock:
        """Return the per-vehicle command lock, creating it on first use."""
        lock = self._command_locks.get(vehicle_id)
        if lock is None:
            lock = asyncio.Lock()
            self._command_locks[vehicle_id] = lock
        return lock

    async def async_execute_command(
        self,
        vehicle_id: str,
        send_command: Callable[[], Awaitable[str]],
        *,
        is_done: Callable[[], bool] | None = None,
        optimistic_update: Callable[[VehicleCondition], VehicleCondition] | None = None,
        serialize: bool | None = None,
        timeout: float = _COMMAND_TIMEOUT,
        interval: float = _COMMAND_RESULT_INTERVAL,
    ) -> None:
        """Send a remote command and poll until the vehicle reports new data.

        Commands that share the vehicle state (an optimistic update is given, or
        serialize=True) run one at a time per vehicle: a second one waits up to
        _COMMAND_LOCK_TIMEOUT seconds for its turn and then runs, instead of
        failing. Stateless commands (lights, horn) never wait, and commands for
        different vehicles are independent.
        """
        if not isinstance(self.client, MazdaClient):
            raise HomeAssistantError(
                "Remote commands require the Mazda client",
                translation_domain=DOMAIN,
                translation_key="commands_require_client",
            )

        if serialize is None:
            serialize = optimistic_update is not None

        if not serialize:
            await self._async_execute_command(
                vehicle_id,
                send_command,
                is_done=is_done,
                optimistic_update=optimistic_update,
                timeout=timeout,
                interval=interval,
            )
            return

        lock = self._vehicle_command_lock(vehicle_id)
        try:
            async with asyncio.timeout(_COMMAND_LOCK_TIMEOUT):
                await lock.acquire()
        except TimeoutError as error:
            raise HomeAssistantError(
                "Another Mazda command for this vehicle is taking too long; "
                "try again in a few seconds",
                translation_domain=DOMAIN,
                translation_key="command_queue_busy",
            ) from error

        try:
            await self._async_execute_command(
                vehicle_id,
                send_command,
                is_done=is_done,
                optimistic_update=optimistic_update,
                timeout=timeout,
                interval=interval,
            )
        finally:
            lock.release()

    async def _async_execute_command(
        self,
        vehicle_id: str,
        send_command: Callable[[], Awaitable[str]],
        *,
        is_done: Callable[[], bool] | None,
        optimistic_update: Callable[[VehicleCondition], VehicleCondition] | None,
        timeout: float,
        interval: float,
    ) -> None:
        """Run one command and poll until the vehicle reports new data."""
        current = (self.data or {}).get(vehicle_id)
        previous_last_updated = current.last_updated_timestamp if current else None

        command_id = await self._async_with_session_retry(send_command)

        if optimistic_update is None and is_done is None:
            await self._async_confirm_stateless_command(
                vehicle_id, command_id, timeout, interval
            )
            return

        applied_optimistic = False

        current = (self.data or {}).get(vehicle_id)
        if optimistic_update is not None and current is not None:
            try:
                before = current.model_dump()
                updated = optimistic_update(current.model_copy(deep=True))
                data = dict(self.data or {})
                data[vehicle_id] = updated
                self._register_optimistic_hold(
                    vehicle_id, before, updated.model_dump(), command_id,
                    observed_at=_observation_millis(current),
                )
                self._publish_observation(data)
                applied_optimistic = True
            except Exception:  # noqa: BLE001 - never break the command
                _LOGGER.exception("Mazda optimistic state update failed")

        self._schedule_condition_inquiry(vehicle_id)

        try:
            await self._async_poll_command(
                vehicle_id,
                command_id,
                previous_last_updated,
                timeout,
                interval,
                is_done,
                applied_optimistic=applied_optimistic,
            )
        except _CommandRejected:
            if applied_optimistic:
                self._restore_condition(vehicle_id, command_id)
            raise

    async def _async_confirm_stateless_command(
        self,
        vehicle_id: str,
        command_id: str,
        timeout: float,
        interval: float,
    ) -> None:
        """Confirm a stateless command without waiting for telemetry.

        Lights and horn do not change any telemetry field, so waiting for a
        fresh condition would hold the caller for the whole command timeout and
        surface the vehicle's late result for a command the gateway already
        accepted. Poll the result for a short window instead: a reported failure
        raises, acceptance or an inconclusive result returns.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + min(timeout, _STATELESS_COMMAND_TIMEOUT)

        while loop.time() < deadline:
            result = await self._async_read_command_result(vehicle_id, command_id, deadline)
            if result is None or result.status in (
                CommandResultStatus.SUCCESS,
                CommandResultStatus.ALREADY_DONE,
            ):
                return
            await asyncio.sleep(min(interval, max(0.0, deadline - loop.time())))

    async def _async_read_command_result(
        self, vehicle_id: str, command_id: str, deadline: float
    ) -> CommandResult | None:
        """Query a submitted command within its confirmation budget."""
        loop = asyncio.get_running_loop()
        while loop.time() < deadline:
            try:
                async with asyncio.timeout_at(deadline):
                    result = await self._async_with_session_retry(
                        lambda: self.client.control_result_status(vehicle_id, command_id)
                    )
            except TimeoutError:
                return None
            except MazdaRateLimitError as error:
                delay = error.retry_after
                if delay is None or delay <= 0 or loop.time() + delay >= deadline:
                    return None
                await asyncio.sleep(delay)
            except MazdaError as error:
                if _is_temporary_error(error):
                    return CommandResult(status=CommandResultStatus.PENDING)
                raise
            else:
                if result.status is CommandResultStatus.FAILED:
                    _raise_command_failure(result)
                return result
        return None

    def _restore_condition(self, vehicle_id: str, command_id: str) -> None:
        """Revert fields still held by the rejected command."""
        hold = self._optimistic_holds.get(vehicle_id)
        data = dict(self.data or {})
        current = data.get(vehicle_id)
        if not hold or current is None:
            return
        restored = current.model_copy(deep=True)
        changed = False
        now = time.monotonic()
        pending = self._optimistic_pending.get(vehicle_id, set())
        for path, entry in tuple(hold.items()):
            if entry.owner != command_id:
                continue
            if (
                entry.previous_hold is not None
                and now < entry.previous_hold.expires
                and not entry.received_observation
            ):
                hold[path] = entry.previous_hold
                value = entry.previous_hold.value
            else:
                del hold[path]
                value = entry.observed
                pending.discard(path)
            _path_set(restored, path, value)
            changed = True
        if not hold:
            self._optimistic_holds.pop(vehicle_id, None)
        if not pending:
            self._optimistic_pending.pop(vehicle_id, None)
        if changed:
            data[vehicle_id] = restored
            self._publish_observation(data)

    def vehicle_uses_mqtt(self, car_id: str) -> bool:
        """Return whether a vehicle reports telemetry over MQTT."""
        vehicle = next((item for item in self.vehicles if item.car_id == car_id), None)
        return bool(vehicle and self.client.is_mqtt_vehicle(vehicle))

    async def _async_poll_command(
        self,
        vehicle_id: str,
        command_id: str,
        previous_last_updated: int | None,
        timeout: float,
        interval: float,
        is_done: Callable[[], bool] | None = None,
        condition_interval: float = _CONDITION_FETCH_INTERVAL,
        applied_optimistic: bool = False,
    ) -> None:
        """Poll the command result while bounding the condition request rate.

        Optimistic commands already show their requested state and hold it for
        two minutes, so they stop after a short confirmation window instead of
        keeping the vehicle lock for the full command timeout; a slow gateway
        then no longer blocks every queued command.
        """
        loop = asyncio.get_running_loop()
        effective_timeout = (
            min(timeout, _OPTIMISTIC_CONFIRM_TIMEOUT)
            if applied_optimistic
            else timeout
        )
        deadline = loop.time() + effective_timeout
        next_condition_at = 0.0
        condition_changed = False

        while loop.time() < deadline:
            result = await self._async_read_command_result(vehicle_id, command_id, deadline)
            if result is None:
                return

            now = loop.time()
            if now >= next_condition_at:
                next_condition_at = now + condition_interval
                fetch_started = time.monotonic()
                try:
                    async with asyncio.timeout_at(deadline):
                        condition = await self._async_with_session_retry(
                            lambda: self._async_fetch_condition(vehicle_id)
                        )
                except (TimeoutError, MazdaRateLimitError):
                    return
                except MazdaError as err:
                    if not _is_temporary_error(err):
                        raise
                else:
                    current = (self.data or {}).get(vehicle_id)
                    if (
                        condition != current if self._live_enabled
                        else self._condition_is_fresh(condition, current)
                    ):
                        condition = self._apply_optimistic_hold(
                            vehicle_id, condition, fetch_started=fetch_started,
                            observed_fields=set() if self._live_enabled else None,
                        )
                        data = dict(self.data or {})
                        data[vehicle_id] = condition
                        self._publish_observation(data)
                        condition_changed = condition_changed or (
                            condition.last_updated_timestamp is not None
                            and condition.last_updated_timestamp != previous_last_updated
                        )

            if result.status in (
                CommandResultStatus.SUCCESS,
                CommandResultStatus.ALREADY_DONE,
            ):
                state_done = is_done() if is_done is not None else True
                confirmed = (
                    is_done is not None or applied_optimistic or condition_changed
                )
                if state_done and confirmed:
                    return

            await asyncio.sleep(min(interval, max(0.0, deadline - loop.time())))
