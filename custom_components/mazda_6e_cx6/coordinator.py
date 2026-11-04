"""DataUpdateCoordinator for the Mazda 6e & CX-6e integration."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .charging import ChargingSessionManager, charging_flag
from .mazda import (
    BatteryPreheatPlan,
    CommandResult,
    CommandResultStatus,
    MazdaAPIError,
    MazdaAuthError,
    MazdaClient,
    MazdaCommandAuthError,
    MazdaCommandNotReady,
    MazdaError,
    MazdaRateLimitError,
    Vehicle,
    VehicleCapabilities,
    VehicleCondition,
)
from .const import (
    DOMAIN,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    CONF_ACCESS_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_CAC_TOKEN,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class _OptimisticFieldHold:
    """One optimistic field waiting for the vehicle to confirm it."""

    expires: float
    value: Any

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


def _raise_command_failure(result: CommandResult) -> NoReturn:
    """Raise the translated error for a failed command result."""
    unreachable = "TBOX_" in (result.error_message or "")
    message = (
        f"Mazda command failed with result code {result.code}: "
        f"{result.error_message}"
    )
    if unreachable:
        message += (
            " (the vehicle did not accept the command; it may be "
            "offline or busy, try again when it is awake)"
        )
    raise HomeAssistantError(
        message,
        translation_domain=DOMAIN,
        translation_key=(
            "command_result_failed_unreachable"
            if unreachable
            else "command_result_failed"
        ),
        translation_placeholders={
            "code": str(result.code),
            "message": str(result.error_message),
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


def _path_get(obj: Any, path: str) -> Any:
    for part in path.split("."):
        obj = getattr(obj, part)
    return obj


def _path_set(obj: Any, path: str, value: Any) -> None:
    parts = path.split(".")
    for part in parts[:-1]:
        obj = getattr(obj, part)
    setattr(obj, parts[-1], value)


_ODOMETER_RESET_RATIO = 0.9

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
    previous_value = previous.total_odometer_km
    value = condition.total_odometer_km
    if previous_value is None:
        return
    if value is None:
        condition.total_odometer_km = previous_value
        return
    if value >= previous_value:
        return
    previous_timestamp = previous.last_updated_timestamp
    current_timestamp = condition.last_updated_timestamp
    if (
        previous_timestamp is not None
        and current_timestamp is not None
        and current_timestamp < previous_timestamp
    ):
        condition.total_odometer_km = previous_value
        return
    if value >= _ODOMETER_RESET_RATIO * previous_value:
        condition.total_odometer_km = previous_value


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
            self._last_vehicle_refresh is not None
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
                self.vehicles = []
            else:
                _LOGGER.warning(
                    "Mazda account reported no vehicles; keeping the current list"
                )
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
        failures: list[tuple[str, MazdaError]] = []
        for vehicle in self.vehicles:
            try:
                await self._async_maybe_fetch_capabilities(vehicle)
                await self._async_maybe_fetch_battery_plan(vehicle)
                condition = await self._async_fetch_condition(vehicle.car_id)
                condition = await self._overlay_app_comfort(vehicle, condition)
                data[vehicle.car_id] = self._apply_optimistic_hold(
                    vehicle.car_id, condition
                )
            except (MazdaRateLimitError, MazdaAuthError):
                raise
            except MazdaError as err:
                failures.append((vehicle.car_id, err))
                previous = (self.data or {}).get(vehicle.car_id)
                if previous is not None:
                    data[vehicle.car_id] = previous
                _LOGGER.warning(
                    "Mazda condition fetch failed for %s: %s",
                    vehicle.car_id,
                    err,
                )

        if not data and failures:
            raise failures[-1][1]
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
        if not self._uses_mqtt(vehicle):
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
        self, vehicle_id: str, before: dict[str, Any], after: dict[str, Any]
    ) -> None:
        """Remember the fields a command changed so reports cannot revert them."""
        changes = _diff_paths(before, after)
        if not changes:
            return
        expires = time.monotonic() + _OPTIMISTIC_HOLD_SECONDS
        hold = self._optimistic_holds.setdefault(vehicle_id, {})
        for path, value in changes.items():
            hold[path] = _OptimisticFieldHold(expires, value)
        self._optimistic_pending.setdefault(vehicle_id, set()).update(changes)

    def _apply_optimistic_hold(
        self, vehicle_id: str, condition: VehicleCondition
    ) -> VehicleCondition:
        """Keep the optimistic values until the vehicle confirms them.

        Each field has its own window: a value the vehicle never confirms
        expires when that window closes, and its unconfirmed mark keeps the
        previous-condition merge from restoring it. A report that carries the
        field clears the mark.
        """
        hold = self._optimistic_holds.get(vehicle_id)
        masked: set[str] = set()
        if hold is not None:
            now = time.monotonic()
            remaining: dict[str, _OptimisticFieldHold] = {}
            for path, entry in hold.items():
                if now >= entry.expires:
                    continue
                try:
                    if _path_get(condition, path) == entry.value:
                        continue
                    _path_set(condition, path, entry.value)
                except AttributeError:
                    self._optimistic_pending.get(vehicle_id, set()).discard(path)
                    continue
                self._optimistic_pending.setdefault(vehicle_id, set()).add(path)
                remaining[path] = entry
                masked.add(path)
            if remaining:
                self._optimistic_holds[vehicle_id] = remaining
            else:
                self._optimistic_holds.pop(vehicle_id, None)
        pending = self._optimistic_pending.get(vehicle_id)
        if pending:
            for path in list(pending):
                if path in masked:
                    continue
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
        if vehicle is not None and self._uses_mqtt(vehicle):
            try:
                condition = await self.client.mqtt_condition(
                    vehicle_id, vin=vehicle.vin
                )
                return self._merge_condition(vehicle_id, condition)
            except (MazdaRateLimitError, MazdaAuthError):
                raise
            except MazdaError as err:
                if getattr(err, "code", None) in _CA_TOKEN_ERROR_CODES and (
                    await self._async_refresh_session_for_mqtt(err)
                ):
                    try:
                        condition = await self.client.mqtt_condition(
                            vehicle_id, vin=vehicle.vin
                        )
                        return self._merge_condition(vehicle_id, condition)
                    except (MazdaRateLimitError, MazdaAuthError):
                        raise
                    except MazdaError as retry_err:
                        err = retry_err
                _LOGGER.warning(
                    "Mazda MQTT telemetry unavailable for %s (%s); using the "
                    "REST condition endpoint",
                    vehicle_id,
                    err,
                )
        condition = await self.client.get_vehicle_condition(
            vehicle_id, vin=vehicle.vin if vehicle is not None else None
        )
        return self._merge_condition(vehicle_id, condition)

    async def _async_refresh_session_for_mqtt(self, err: Exception) -> bool:
        """Refresh the session when the CA gateway rejects it.

        The coordinator only decides that a refresh is justified here; the SDK
        owns the per-client refresh window and single-flight behavior.
        """
        if not getattr(self.client, "refresh_token", None):
            return False
        _LOGGER.warning(
            "Mazda MQTT token rejected (%s); refreshing the session and retrying",
            err,
        )
        return await self._async_refresh_tokens(force=True)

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
        if condition.last_updated_timestamp is None:
            return True
        if current.last_updated_timestamp is None:
            return True
        return condition.last_updated_timestamp > current.last_updated_timestamp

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

    async def _async_refresh_tokens(self, force: bool = False) -> bool:
        """Refresh the international session and persist the new tokens.

        The SDK decides whether a request actually happens (its throttle may
        return the current session); success is reported only when the access
        token changed, so callers never retry an unchanged session.
        """
        refresh = getattr(self.client, "refresh_tokens", None)
        if refresh is None or not getattr(self.client, "refresh_token", None):
            return False

        previous_access_token = getattr(self.client, "access_token", None)
        try:
            token = await refresh(force=force)
        except MazdaError as err:
            _LOGGER.error("Mazda token refresh failed: %s", err)
            return False

        if token.access_token == previous_access_token:
            _LOGGER.debug(
                "Mazda token refresh kept the current access token; treating it "
                "as not refreshed"
            )
            return False

        self.hass.config_entries.async_update_entry(
            self.entry,
            data={
                **self.entry.data,
                CONF_ACCESS_TOKEN: token.access_token,
                CONF_REFRESH_TOKEN: token.refresh_token
                or self.entry.data.get(CONF_REFRESH_TOKEN, ""),
                CONF_CAC_TOKEN: token.cac_token or self.entry.data.get(CONF_CAC_TOKEN, ""),
            },
        )
        return True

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
        try:
            return await action()
        except (MazdaCommandAuthError, MazdaCommandNotReady):
            # A command PIN rejection or a not-ready command is not a session
            # problem: replaying it can consume a second PIN attempt.
            raise
        except MazdaAuthError:
            if not await self._async_refresh_tokens(force=True):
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
        await self._async_maybe_refresh_tokens()
        try:
            data = await self._async_fetch()
        except MazdaRateLimitError as err:
            self._raise_rate_limited(err)
        except MazdaAuthError as err:
            _LOGGER.warning("Mazda authentication failed, attempting token refresh")
            if await self._async_refresh_tokens(force=True):
                try:
                    data = await self._async_fetch()
                except MazdaRateLimitError as retry_err:
                    self._raise_rate_limited(retry_err)
                except MazdaAuthError as retry_err:
                    raise ConfigEntryAuthFailed(
                        "Authentication token expired"
                    ) from retry_err
                except MazdaError as retry_err:
                    raise UpdateFailed(
                        f"Error fetching Mazda data after token refresh: {retry_err}"
                    ) from retry_err
            else:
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
                        condition = await self._async_fetch_condition(vehicle_id)
                        await self._async_apply_condition(vehicle_id, condition)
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
        self, vehicle_id: str, condition: VehicleCondition
    ) -> None:
        """Merge and publish one fresh vehicle condition."""
        condition = self._merge_condition(vehicle_id, condition)
        vehicle = next(
            (item for item in self.vehicles if item.car_id == vehicle_id), None
        )
        if vehicle is not None:
            condition = await self._overlay_app_comfort(vehicle, condition)
        condition = self._apply_optimistic_hold(vehicle_id, condition)
        data = dict(self.data or {})
        data[vehicle_id] = condition
        self._track_charging(data)
        self._sync_charging_read(data, start=False)
        self.async_set_updated_data(data)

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

        if optimistic_update is not None and current is not None:
            try:
                before = current.model_dump()
                updated = optimistic_update(current.model_copy(deep=True))
                data = dict(self.data or {})
                data[vehicle_id] = updated
                self.async_set_updated_data(data)
                applied_optimistic = True
                self._register_optimistic_hold(
                    vehicle_id, before, updated.model_dump()
                )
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
        except HomeAssistantError:
            if applied_optimistic and current is not None:
                self._restore_condition(vehicle_id, current)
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

        while True:
            result = await self._async_with_session_retry(
                lambda: self.client.control_result_status(vehicle_id, command_id)
            )

            if result.status is CommandResultStatus.FAILED:
                _raise_command_failure(result)

            if result.status in (
                CommandResultStatus.SUCCESS,
                CommandResultStatus.ALREADY_DONE,
            ):
                return

            if loop.time() >= deadline:
                _LOGGER.debug(
                    "Mazda stateless command %s still pending after %.0fs; "
                    "returning",
                    command_id,
                    min(timeout, _STATELESS_COMMAND_TIMEOUT),
                )
                return

            await asyncio.sleep(interval)

    def _restore_condition(
        self, vehicle_id: str, condition: VehicleCondition
    ) -> None:
        """Undo an optimistic update after a command failure.

        The snapshot is only restored when no newer report has replaced it, so
        a fresh condition that arrived while polling is never discarded.
        """
        self._optimistic_holds.pop(vehicle_id, None)
        data = dict(self.data or {})
        current = data.get(vehicle_id)
        if current is None:
            return
        if (
            current.last_updated_timestamp is not None
            and condition.last_updated_timestamp is not None
            and current.last_updated_timestamp != condition.last_updated_timestamp
        ):
            return
        data[vehicle_id] = condition
        self.async_set_updated_data(data)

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

        while True:
            result = await self._async_with_session_retry(
                lambda: self.client.control_result_status(vehicle_id, command_id)
            )
            if result.status is CommandResultStatus.FAILED:
                _raise_command_failure(result)

            now = loop.time()
            if now >= next_condition_at:
                condition = await self._async_fetch_condition(vehicle_id)
                condition = self._apply_optimistic_hold(vehicle_id, condition)
                next_condition_at = now + condition_interval
                current = (self.data or {}).get(vehicle_id)
                if self._condition_is_fresh(condition, current):
                    data = dict(self.data or {})
                    data[vehicle_id] = condition
                    self.async_set_updated_data(data)
                if (
                    condition.last_updated_timestamp is not None
                    and condition.last_updated_timestamp != previous_last_updated
                ):
                    condition_changed = True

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

            if loop.time() >= deadline:
                if applied_optimistic:
                    _LOGGER.debug(
                        "Mazda command %s is still pending after %.0fs; keeping "
                        "the optimistic state until the next poll",
                        command_id,
                        effective_timeout,
                    )
                else:
                    _LOGGER.warning(
                        "Mazda command %s timed out before the vehicle reported "
                        "new data",
                        command_id,
                    )
                return

            await asyncio.sleep(interval)
