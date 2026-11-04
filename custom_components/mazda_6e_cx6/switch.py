"""Switch platform (charge schedule) for the Mazda integration."""

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DOMAIN,
    PLAN_ENABLED,
    PLAN_FROST,
    PLAN_VEHICLE,
    SUBENTRY_PLAN,
)
from .coordinator import MazdaDataUpdateCoordinator
from .entity import (
    MazdaDeparturePlanEntity,
    MazdaEntity,
    MazdaPreconditionEntity,
    async_setup_control_entities,
)
from .runtime_data import MazdaConfigEntry

# Coordinator is used to centralize the data updates
PARALLEL_UPDATES = 0


def _set_schedule_enabled(condition: Any, enabled: bool) -> Any:
    condition.battery.charge_schedule_enabled = enabled
    return condition

def _set_steering_wheel_heat(condition: Any, enabled: bool) -> Any:
    condition.climate.steering_wheel_heater_on = enabled
    return condition

def _set_defrost(condition: Any, enabled: bool) -> Any:
    condition.climate.defrost_on = enabled
    return condition

def _build_control_switches(coordinator, vehicle) -> list[SwitchEntity]:
    """Build the car switches, only adding the schedule when a plan exists."""
    entities: list[SwitchEntity] = [
        MazdaSteeringWheelHeatSwitch(coordinator, vehicle),
        MazdaDefrostSwitch(coordinator, vehicle),
    ]
    condition = coordinator.data.get(vehicle.car_id)
    # MQTT snapshots do not carry the REST charge plan, so keep the entities
    # for MQTT vehicles and let the command report that the plan is missing.
    has_plan = bool(condition and condition.battery.charge_plan_id)
    if has_plan or coordinator.vehicle_uses_mqtt(vehicle.car_id):
        entities.insert(0, MazdaChargeScheduleSwitch(coordinator, vehicle))
    if coordinator.battery_preheat_plan(vehicle.car_id) is not None:
        entities.append(MazdaBatteryPreheatSwitch(coordinator, vehicle))
    return entities


def _build_profile_switches(coordinator, vehicle, preconditioner) -> list[SwitchEntity]:
    """Build the profile switches, adding the battery flag only with a plan."""
    switches: list[SwitchEntity] = [
        MazdaPreconditionSwitch(
            coordinator,
            vehicle,
            preconditioner,
            "precondition_schedule",
            "enabled",
            "mdi:calendar-week",
        ),
        MazdaPreconditionSwitch(
            coordinator,
            vehicle,
            preconditioner,
            "precondition_steering_wheel",
            "steering_wheel",
            "mdi:steering",
        ),
        MazdaPreconditionSwitch(
            coordinator,
            vehicle,
            preconditioner,
            "precondition_defrost",
            "defrost",
            "mdi:car-defrost-front",
        ),
    ]
    if coordinator.battery_preheat_plan(vehicle.car_id) is not None:
        switches.append(
            MazdaPreconditionSwitch(
                coordinator,
                vehicle,
                preconditioner,
                "precondition_battery",
                "battery",
                "mdi:battery-heart-variant",
            )
        )
    return switches


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MazdaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the charge schedule, steering wheel and defrost switches."""
    async_setup_control_entities(
        hass,
        entry,
        async_add_entities,
        lambda coordinator, vehicle: _build_control_switches(coordinator, vehicle),
    )

    coordinator = entry.runtime_data.coordinator
    profile_switches = []
    for vehicle in coordinator.vehicles:
        preconditioner = coordinator.preconditioners.get(vehicle.car_id)
        if preconditioner is None:
            continue
        profile_switches.extend(
            _build_profile_switches(coordinator, vehicle, preconditioner)
        )
    if profile_switches:
        async_add_entities(profile_switches)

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
                MazdaDeparturePlanSwitch(
                    coordinator, vehicle, preconditioner, subentry_id
                ),
                MazdaDeparturePlanFrostSwitch(
                    coordinator, vehicle, preconditioner, subentry_id
                ),
            ],
            config_subentry_id=subentry_id,
        )

class MazdaChargeScheduleSwitch(MazdaEntity, SwitchEntity):
    """Enable or disable the charging schedule."""

    _attr_icon = "mdi:calendar-clock"

    def __init__(
        self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any
    ) -> None:
        """Initialize the charge schedule switch."""
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_charge_schedule"
        self._attr_translation_key = "charge_schedule"

    @property
    def is_on(self) -> bool | None:
        """Return True when the schedule is enabled."""
        cond = self.condition
        return cond.battery.charge_schedule_enabled if cond else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the schedule."""
        await self._async_update(enabled=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the schedule."""
        await self._async_update(enabled=False)

    async def _async_update(self, *, enabled: bool) -> None:
        cond = self.condition
        if not cond or not cond.battery.charge_plan_id:
            raise HomeAssistantError(
                "Mazda charge schedule plan is not available",
                translation_domain=DOMAIN,
                translation_key="charge_schedule_unavailable",
            )
        await self.async_send_command(
            lambda: self.client.control_charge_plan_validity(
                self._car_id,
                cond.battery.charge_plan_id,
                enabled,
            ),
            optimistic_update=lambda new: _set_schedule_enabled(new, enabled),
        )

class MazdaSteeringWheelHeatSwitch(MazdaEntity, SwitchEntity):
    """Turn the steering wheel heating on or off."""

    _attr_icon = "mdi:steering"

    def __init__(
        self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any
    ) -> None:
        """Initialize the steering wheel heating switch."""
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_steering_wheel_heating"
        self._attr_translation_key = "steering_wheel_heating"

    @property
    def is_on(self) -> bool | None:
        """Return True when the steering wheel heating is on."""
        cond = self.condition
        return cond.climate.steering_wheel_heater_on if cond else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the steering wheel heating on."""
        await self._async_update(enabled=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the steering wheel heating off."""
        await self._async_update(enabled=False)

    async def _async_update(self, *, enabled: bool) -> None:
        await self.async_send_command(
            lambda: self.client.control_steering_wheel_heat(
                self._car_id, enabled
            ),
            optimistic_update=lambda cond: _set_steering_wheel_heat(cond, enabled),
        )

class MazdaDefrostSwitch(MazdaEntity, SwitchEntity):
    """Turn the front windscreen defrost on or off."""

    _attr_icon = "mdi:car-defrost-front"

    def __init__(
        self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any
    ) -> None:
        """Initialize the defrost switch."""
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_defrost"
        self._attr_translation_key = "defrost"

    @property
    def is_on(self) -> bool | None:
        """Return True when the front defrost is on."""
        cond = self.condition
        return cond.climate.defrost_on if cond else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the front defrost on."""
        await self._async_update(enabled=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the front defrost off."""
        await self._async_update(enabled=False)

    async def _async_update(self, *, enabled: bool) -> None:
        await self.async_send_command(
            lambda: self.client.control_defrost(self._car_id, enabled),
            optimistic_update=lambda cond: _set_defrost(cond, enabled),
        )

class MazdaBatteryPreheatSwitch(MazdaEntity, SwitchEntity):
    """Enable or disable the car's own battery preheating plan."""

    _attr_icon = "mdi:battery-heart-variant"

    def __init__(
        self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any
    ) -> None:
        """Initialize the battery preheat switch."""
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_battery_preheat"
        self._attr_translation_key = "battery_preheat"

    @property
    def _plan(self) -> Any:
        return self.coordinator.battery_preheat_plan(self._car_id)

    @property
    def is_on(self) -> bool | None:
        """Return True when the car's preheat plan is enabled."""
        plan = self._plan
        return None if plan is None else plan.is_valid

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the car's preheat plan."""
        await self._async_update(enabled=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the car's preheat plan."""
        await self._async_update(enabled=False)

    async def _async_update(self, *, enabled: bool) -> None:
        plan = self._plan
        if plan is None or plan.plan_id is None:
            raise HomeAssistantError(
                "Mazda battery preheat plan is not available",
                translation_domain=DOMAIN,
                translation_key="battery_plan_unavailable",
            )
        if enabled and plan.end_data is None:
            raise HomeAssistantError(
                "Mazda battery preheat plan has no end time",
                translation_domain=DOMAIN,
                translation_key="battery_plan_unavailable",
            )
        previous = plan.is_valid
        plan.is_valid = enabled
        self.async_write_ha_state()
        try:
            if enabled:
                await self.async_send_command(
                    lambda: self.client.control_heating_plan_update(
                        self._car_id,
                        plan.plan_id,
                        plan.end_data,
                        plan_type=plan.plan_type,
                    )
                )
                if not previous:
                    await self.async_send_command(
                        lambda: self.client.control_heating_plan_availability(
                            self._car_id, plan.plan_id, True
                        )
                    )
            else:
                await self.async_send_command(
                    lambda: self.client.control_heating_plan_availability(
                        self._car_id, plan.plan_id, False
                    )
                )
        except Exception:
            plan.is_valid = previous
            self.async_write_ha_state()
            raise


class MazdaPreconditionSwitch(MazdaPreconditionEntity, SwitchEntity):
    """A boolean setting of the preconditioning profile."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator,
        vehicle,
        preconditioner,
        translation_key: str,
        setting: str,
        icon: str,
    ) -> None:
        """Initialize the profile switch."""
        super().__init__(coordinator, vehicle, preconditioner)
        self._setting = setting
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_{translation_key}"
        self._attr_translation_key = translation_key
        self._attr_icon = icon

    @property
    def is_on(self) -> bool:
        """Return the stored profile flag."""
        return bool(self.preconditioner.settings[self._setting])

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the profile flag and clear a pending schedule skip."""
        changes: dict[str, Any] = {self._setting: True}
        if self._setting == "enabled":
            changes["skip"] = None
        await self.preconditioner.async_update(**changes)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the profile flag."""
        await self.preconditioner.async_update(**{self._setting: False})


class MazdaDeparturePlanSwitch(MazdaDeparturePlanEntity, SwitchEntity):
    """Enable or disable one departure plan."""

    _attr_icon = "mdi:car-clock"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, vehicle, preconditioner, subentry_id) -> None:
        """Initialize the plan switch."""
        super().__init__(coordinator, vehicle, preconditioner, subentry_id)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_{subentry_id}_plan"
        self._attr_translation_key = "departure_plan"

    @property
    def is_on(self) -> bool:
        """Return whether the plan is enabled."""
        return bool(self.plan_data.get(PLAN_ENABLED, False))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the plan and clear a skip of one of its departures."""
        await self.preconditioner.async_clear_skip(
            self._subentry_id, schedule=False
        )
        self.update_plan(**{PLAN_ENABLED: True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the plan."""
        self.update_plan(**{PLAN_ENABLED: False})


class MazdaDeparturePlanFrostSwitch(MazdaDeparturePlanEntity, SwitchEntity):
    """Enable frost protection for one departure plan."""

    _attr_icon = "mdi:snowflake-alert"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, vehicle, preconditioner, subentry_id) -> None:
        """Initialize the frost switch."""
        super().__init__(coordinator, vehicle, preconditioner, subentry_id)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_{subentry_id}_frost"
        self._attr_translation_key = "departure_plan_frost"

    @property
    def is_on(self) -> bool:
        """Return whether frost protection is enabled."""
        return bool(self.plan_data.get(PLAN_FROST, False))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable frost protection."""
        self.update_plan(**{PLAN_FROST: True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable frost protection."""
        self.update_plan(**{PLAN_FROST: False})
