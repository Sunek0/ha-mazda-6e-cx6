"""Select entities for the Mazda preconditioning profile."""

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import MazdaPreconditionEntity
from .runtime_data import MazdaConfigEntry
from .vehicle_model import seat_supported

# Coordinator is used to centralize the data updates
PARALLEL_UPDATES = 0

LEVELS = ["off", "1", "2", "3"]
NO_WEATHER_ENTITY = "none"


def _level(option: str) -> int:
    return 0 if option == "off" else int(option)


def _option(level: int | None) -> str | None:
    if level is None:
        return None
    return "off" if level == 0 else str(min(level, 3))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MazdaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the preconditioning selects for every loaded car."""
    coordinator = entry.runtime_data.coordinator
    entities = []
    for vehicle in coordinator.vehicles:
        preconditioner = coordinator.preconditioners.get(vehicle.car_id)
        if preconditioner is None:
            continue
        capabilities = coordinator.vehicle_capabilities(vehicle.car_id)
        condition = coordinator.data.get(vehicle.car_id)
        if seat_supported(
            capabilities, condition, "front_left", "heating"
        ) is not False:
            entities.append(
                MazdaPreconditionSeatHeatSelect(coordinator, vehicle, preconditioner)
            )
        entities.append(
            MazdaPreconditionWeatherSelect(coordinator, vehicle, preconditioner)
        )
    if entities:
        async_add_entities(entities)


class MazdaPreconditionSeatHeatSelect(MazdaPreconditionEntity, SelectEntity):
    """Driver seat heating used by the preconditioning profile."""

    _attr_icon = "mdi:car-seat-heater"
    _attr_options = LEVELS
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, vehicle, preconditioner) -> None:
        """Initialize the seat select."""
        super().__init__(coordinator, vehicle, preconditioner)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_precondition_seat_heat"
        self._attr_translation_key = "precondition_seat_heat"

    @property
    def current_option(self) -> str | None:
        """Return the profile's seat level."""
        return _option(self.preconditioner.settings.get("seat_heat"))

    async def async_select_option(self, option: str) -> None:
        """Store the profile's seat level."""
        await self.preconditioner.async_update(seat_heat=_level(option))


class MazdaPreconditionWeatherSelect(MazdaPreconditionEntity, SelectEntity):
    """Weather entity used to gate the automatic runs."""

    _attr_icon = "mdi:weather-partly-cloudy"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, vehicle, preconditioner) -> None:
        """Initialize the weather select."""
        super().__init__(coordinator, vehicle, preconditioner)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_precondition_weather"
        self._attr_translation_key = "precondition_weather_entity"

    @property
    def options(self) -> list[str]:
        """Return the available weather entities."""
        return [NO_WEATHER_ENTITY, *sorted(self.hass.states.async_entity_ids("weather"))]

    @property
    def current_option(self) -> str | None:
        """Return the selected weather entity or none."""
        return self.preconditioner.settings.get("weather_entity") or NO_WEATHER_ENTITY

    async def async_select_option(self, option: str) -> None:
        """Store the weather entity."""
        value = None if option == NO_WEATHER_ENTITY else option
        await self.preconditioner.async_update(weather_entity=value)
