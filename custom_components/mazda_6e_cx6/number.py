"""Number platform (charge limit) for the Mazda integration."""

from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import MazdaDataUpdateCoordinator
from .entity import (
    MazdaDeparturePlanEntity,
    MazdaEntity,
    MazdaPreconditionEntity,
    async_setup_control_entities,
)
from .const import PLAN_FROST_BELOW, PLAN_TEMPERATURE, PLAN_VEHICLE, SUBENTRY_PLAN
from .runtime_data import MazdaConfigEntry
from .vehicle_model import seat_supported

# Coordinator is used to centralize the data updates
PARALLEL_UPDATES = 0


SEAT_LABELS = {"front_left": "Front Left", "front_right": "Front Right"}
SEAT_FUNCTIONS = {
    "heating": ("control_seats_heat", "heating_level", "mdi:car-seat-heater"),
    "ventilation": ("control_seats_wind", "ventilation_level", "mdi:car-seat-cooler"),
}

def supports_charge_limit(vehicle: Any) -> bool:
    """Return whether the vehicle supports setting the AC charge limit.

    No Mazda 6e / CX-6e exclusion is known yet, so every command-capable
    vehicle keeps the control. Live verification can add a capability gate
    here when the function configuration exposes a SOC-set code.
    """
    return True

def build_control_numbers(
    coordinator: MazdaDataUpdateCoordinator, vehicle: Any
) -> list[Any]:
    """Build the charge limit and seat level numbers for one vehicle."""
    entities: list[Any] = []
    if supports_charge_limit(vehicle):
        entities.append(MazdaChargeLimitNumber(coordinator, vehicle))
    capabilities = coordinator.vehicle_capabilities(vehicle.car_id)
    condition = coordinator.data.get(vehicle.car_id)
    for seat in SEAT_LABELS:
        for function in SEAT_FUNCTIONS:
            kind = "heating" if function == "heating" else "ventilation"
            if seat_supported(capabilities, condition, seat, kind) is False:
                continue
            entities.append(MazdaSeatLevelNumber(coordinator, vehicle, seat, function))
    return entities

def _set_charge_limit(condition: Any, percentage: int) -> Any:
    condition.battery.charge_limit_percent = percentage
    return condition

def _set_seat_level(condition: Any, seat: str, field: str, level: int) -> Any:
    setattr(getattr(condition.seats, seat), field, level)
    return condition

async def async_setup_entry(
    hass: HomeAssistant,
    entry: MazdaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the charge limit, seat level and preconditioning numbers."""
    async_setup_control_entities(hass, entry, async_add_entities, build_control_numbers)

    coordinator = entry.runtime_data.coordinator
    profile_entities = []
    for vehicle in coordinator.vehicles:
        preconditioner = coordinator.preconditioners.get(vehicle.car_id)
        if preconditioner is None:
            continue
        profile_entities.extend(
            [
                MazdaPreconditionNumber(
                    coordinator,
                    vehicle,
                    preconditioner,
                    "precondition_temperature",
                    "temperature",
                    16.0,
                    30.0,
                    0.5,
                    "°C",
                    "mdi:thermometer",
                ),
                MazdaPreconditionNumber(
                    coordinator,
                    vehicle,
                    preconditioner,
                    "precondition_lead",
                    "lead",
                    5,
                    30,
                    1,
                    "min",
                    "mdi:timer-outline",
                ),
                MazdaPreconditionNumber(
                    coordinator,
                    vehicle,
                    preconditioner,
                    "precondition_cold_below",
                    "cold_below",
                    -20.0,
                    30.0,
                    0.5,
                    "°C",
                    "mdi:snowflake-thermometer",
                ),
            ]
        )
    if profile_entities:
        async_add_entities(profile_entities)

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
                MazdaDeparturePlanNumber(
                    coordinator,
                    vehicle,
                    preconditioner,
                    subentry_id,
                    "departure_plan_temperature",
                    PLAN_TEMPERATURE,
                    16.0,
                    30.0,
                    0.5,
                    "°C",
                    "mdi:thermometer",
                ),
                MazdaDeparturePlanNumber(
                    coordinator,
                    vehicle,
                    preconditioner,
                    subentry_id,
                    "departure_plan_frost_below",
                    PLAN_FROST_BELOW,
                    -20.0,
                    15.0,
                    0.5,
                    "°C",
                    "mdi:snowflake-thermometer",
                ),
            ],
            config_subentry_id=subentry_id,
        )

class MazdaChargeLimitNumber(MazdaEntity, NumberEntity):
    """Maximum battery state of charge for AC charging."""

    _attr_native_min_value = 60
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:battery-heart"

    def __init__(
        self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any
    ) -> None:
        """Initialize the charge limit number."""
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_charge_limit"
        self._attr_translation_key = "charge_limit"

    @property
    def native_value(self) -> int | None:
        """Return the configured charge limit."""
        cond = self.condition
        return cond.battery.charge_limit_percent if cond else None

    async def async_set_native_value(self, value: float) -> None:
        """Set the charge limit."""
        await self.async_send_command(
            lambda: self.client.control_charge_limit(self._car_id, int(value)),
            optimistic_update=lambda cond: _set_charge_limit(cond, int(value)),
        )

class MazdaSeatLevelNumber(MazdaEntity, NumberEntity):
    """Front seat heating or ventilation level (0 = off, 1-3 = level)."""

    _attr_native_min_value = 0
    _attr_native_max_value = 3
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    def __init__(
        self,
        coordinator: MazdaDataUpdateCoordinator,
        vehicle: Any,
        seat: str,
        function: str,
    ) -> None:
        """Initialize the seat level number."""
        super().__init__(coordinator, vehicle)
        self._seat = seat
        self._function = function
        self._field = SEAT_FUNCTIONS[function][1]
        self._attr_unique_id = (
            f"{vehicle.vin or vehicle.car_id}_seat_{seat}_{function}_control"
        )
        self._attr_translation_key = f"seat_{function}_level_{seat}"
        self._attr_icon = SEAT_FUNCTIONS[function][2]

    @property
    def native_value(self) -> int | None:
        """Return the seat heating or ventilation level."""
        cond = self.condition
        if not cond:
            return None
        return getattr(getattr(cond.seats, self._seat), self._field)

    async def async_set_native_value(self, value: float) -> None:
        """Set the seat level (0 turns the function off)."""
        level = max(0, min(3, int(value)))
        switch = 1 if level > 0 else 0
        level_arg = level if level > 0 else None
        if self._seat == "front_left":
            kwargs: dict[str, int | None] = {
                "master_switch": switch,
                "master_level": level_arg,
            }
        else:
            kwargs = {"copilot_switch": switch, "copilot_level": level_arg}
        method = (
            self.client.control_seats_heat
            if self._function == "heating"
            else self.client.control_seats_wind
        )
        await self.async_send_command(
            lambda: method(self._car_id, **kwargs),
            optimistic_update=lambda cond: _set_seat_level(
                cond, self._seat, self._field, level
            ),
        )


class MazdaPreconditionNumber(MazdaPreconditionEntity, NumberEntity):
    """A numeric setting of the preconditioning profile."""

    _attr_mode = NumberMode.BOX
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator,
        vehicle,
        preconditioner,
        translation_key: str,
        setting: str,
        minimum: float,
        maximum: float,
        step: float,
        unit: str,
        icon: str,
    ) -> None:
        """Initialize the profile number."""
        super().__init__(coordinator, vehicle, preconditioner)
        self._setting = setting
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_{translation_key}"
        self._attr_translation_key = translation_key
        self._attr_native_min_value = minimum
        self._attr_native_max_value = maximum
        self._attr_native_step = step
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon

    @property
    def native_value(self) -> float:
        """Return the stored profile value."""
        return self.preconditioner.settings[self._setting]

    async def async_set_native_value(self, value: float) -> None:
        """Store the profile value."""
        await self.preconditioner.async_update(**{self._setting: value})


class MazdaDeparturePlanNumber(MazdaDeparturePlanEntity, NumberEntity):
    """A numeric setting of one departure plan."""

    _attr_mode = NumberMode.BOX
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator,
        vehicle,
        preconditioner,
        subentry_id: str,
        translation_key: str,
        plan_key: str,
        minimum: float,
        maximum: float,
        step: float,
        unit: str,
        icon: str,
    ) -> None:
        """Initialize the plan number."""
        super().__init__(coordinator, vehicle, preconditioner, subentry_id)
        self._plan_key = plan_key
        self._attr_unique_id = (
            f"{vehicle.vin or vehicle.car_id}_{subentry_id}_{translation_key}"
        )
        self._attr_translation_key = translation_key
        self._attr_native_min_value = minimum
        self._attr_native_max_value = maximum
        self._attr_native_step = step
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon

    @property
    def native_value(self) -> float:
        """Return the plan value."""
        return float(self.plan_data[self._plan_key])

    async def async_set_native_value(self, value: float) -> None:
        """Store the plan value."""
        self.update_plan(**{self._plan_key: value})
