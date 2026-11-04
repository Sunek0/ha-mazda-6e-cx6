"""Time platform (charge schedule) for the Mazda integration."""

from datetime import datetime, time, timedelta
from typing import Any

from homeassistant.components.time import TimeEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import MazdaDataUpdateCoordinator
from .entity import (
    MazdaDeparturePlanEntity,
    MazdaEntity,
    async_setup_control_entities,
    local_gmt_offset,
)
from .const import PLAN_TIME, PLAN_VEHICLE, SUBENTRY_PLAN
from .precondition import parse_time
from .runtime_data import MazdaConfigEntry

# Coordinator is used to centralize the data updates
PARALLEL_UPDATES = 0


def _build_times(coordinator, vehicle) -> list[TimeEntity]:
    """Build the schedule times, only when the car reports a charge plan."""
    entities: list[TimeEntity] = []
    condition = coordinator.data.get(vehicle.car_id)
    has_plan = bool(condition and condition.battery.charge_plan_id)
    if has_plan or coordinator.vehicle_uses_mqtt(vehicle.car_id):
        entities.extend(
            [
                MazdaChargeScheduleTime(
                    coordinator, vehicle, "charge_schedule_start", "start"
                ),
                MazdaChargeScheduleTime(
                    coordinator, vehicle, "charge_schedule_end", "end"
                ),
            ]
        )
    if coordinator.battery_preheat_plan(vehicle.car_id) is not None:
        entities.append(MazdaBatteryPreheatTime(coordinator, vehicle))
    return entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MazdaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the charge schedule time entities."""
    async_setup_control_entities(
        hass,
        entry,
        async_add_entities,
        lambda coordinator, vehicle: _build_times(coordinator, vehicle),
    )

    coordinator = entry.runtime_data.coordinator
    for subentry_id, subentry in entry.subentries.items():
        if subentry.subentry_type != SUBENTRY_PLAN:
            continue
        vehicle = next(
            (
                candidate
                for candidate in coordinator.vehicles
                if candidate.car_id == subentry.data.get(PLAN_VEHICLE)
            ),
            None,
        )
        preconditioner = (
            coordinator.preconditioners.get(vehicle.car_id) if vehicle else None
        )
        if vehicle is None or preconditioner is None:
            continue
        async_add_entities(
            [
                MazdaDeparturePlanTime(
                    coordinator, vehicle, preconditioner, subentry_id
                )
            ],
            config_subentry_id=subentry_id,
        )

BATTERY_PREHEAT_FORMAT = "%Y%m%d%H%M%S"

def _parse_hhmm(value: Any) -> time | None:
    if value is None:
        return None
    text = str(value).zfill(4)
    if len(text) != 4 or not text.isdigit():
        return None
    hour = int(text[:2])
    minute = int(text[2:])
    if hour > 23 or minute > 59:
        return None
    return time(hour, minute)

def _format_hhmm(value: time) -> str:
    return f"{value.hour:02d}{value.minute:02d}"

class MazdaChargeScheduleTime(MazdaEntity, TimeEntity):
    """Start or end time of the charging schedule."""

    _attr_icon = "mdi:clock-outline"

    def __init__(
        self,
        coordinator: MazdaDataUpdateCoordinator,
        vehicle: Any,
        key: str,
        field: str,
    ) -> None:
        """Initialize the schedule time entity."""
        super().__init__(coordinator, vehicle)
        self._field = field
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_{key}"
        self._attr_translation_key = key

    @property
    def native_value(self) -> time | None:
        """Return the configured time."""
        cond = self.condition
        if not cond:
            return None
        value = (
            cond.battery.charge_schedule_start
            if self._field == "start"
            else cond.battery.charge_schedule_end
        )
        return _parse_hhmm(value)

    async def async_set_value(self, value: time) -> None:
        """Update the schedule time."""
        cond = self.condition
        if not cond or not cond.battery.charge_plan_id:
            raise HomeAssistantError(
                "Mazda charge schedule plan is not available",
                translation_domain=DOMAIN,
                translation_key="charge_schedule_unavailable",
            )
        start = cond.battery.charge_schedule_start or "0000"
        end = cond.battery.charge_schedule_end or "0000"
        if self._field == "start":
            start = _format_hhmm(value)
        else:
            end = _format_hhmm(value)

        def _optimistic(condition: Any) -> Any:
            condition.battery.charge_schedule_start = start
            condition.battery.charge_schedule_end = end
            return condition

        end_switch = cond.battery.charge_schedule_end_switch
        enabled = (
            cond.battery.charge_schedule_enabled
            if end_switch is None
            else end_switch == 1
        )
        time_zone = cond.battery.charge_plan_time_zone or local_gmt_offset()
        await self.async_send_command(
            lambda: self.client.control_charge_schedule(
                self._car_id,
                cond.battery.charge_plan_id,
                start,
                end,
                enabled,
                cond.battery.charge_plan_type or 1,
                cond.battery.charge_plan_time_format or 1,
                time_zone,
            ),
            optimistic_update=_optimistic,
        )

class MazdaBatteryPreheatTime(MazdaEntity, TimeEntity):
    """Time the car's own battery preheating plan should be ready."""

    _attr_icon = "mdi:clock-outline"

    def __init__(
        self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any
    ) -> None:
        """Initialize the battery preheat time entity."""
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_battery_preheat_time"
        self._attr_translation_key = "battery_preheat_time"

    @property
    def _plan(self) -> Any:
        return self.coordinator.battery_preheat_plan(self._car_id)

    @property
    def native_value(self) -> time | None:
        """Return the plan's end time, or None when it is malformed."""
        plan = self._plan
        if plan is None or plan.end_data is None:
            return None
        try:
            return datetime.strptime(
                plan.end_data, BATTERY_PREHEAT_FORMAT
            ).time()
        except (TypeError, ValueError):
            return None

    async def async_set_value(self, value: time) -> None:
        """Move the plan to the next occurrence of the selected time."""
        plan = self._plan
        if plan is None or plan.plan_id is None:
            raise HomeAssistantError(
                "Mazda battery preheat plan is not available",
                translation_domain=DOMAIN,
                translation_key="battery_plan_unavailable",
            )
        now = dt_util.now()
        end_dt = now.replace(
            hour=value.hour, minute=value.minute, second=0, microsecond=0
        )
        if end_dt <= now:
            end_dt += timedelta(days=1)
        end_data = end_dt.strftime(BATTERY_PREHEAT_FORMAT)
        was_valid = plan.is_valid
        await self.async_send_command(
            lambda: self.client.control_heating_plan_update(
                self._car_id,
                plan.plan_id,
                end_data,
                plan_type=plan.plan_type,
            )
        )
        if not was_valid:
            await self.async_send_command(
                lambda: self.client.control_heating_plan_availability(
                    self._car_id, plan.plan_id, True
                )
            )
        plan.end_data = end_data
        plan.is_valid = True
        self.async_write_ha_state()


class MazdaDeparturePlanTime(MazdaDeparturePlanEntity, TimeEntity):
    """Departure time of one plan."""

    _attr_icon = "mdi:clock-outline"

    def __init__(self, coordinator, vehicle, preconditioner, subentry_id) -> None:
        """Initialize the plan time."""
        super().__init__(coordinator, vehicle, preconditioner, subentry_id)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_{subentry_id}_time"
        self._attr_translation_key = "departure_plan_time"

    @property
    def native_value(self) -> time:
        """Return the plan departure time."""
        return parse_time(self.plan_data[PLAN_TIME])

    async def async_set_value(self, value: time) -> None:
        """Store the plan departure time."""
        self.update_plan(**{PLAN_TIME: value.strftime("%H:%M")})
