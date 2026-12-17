"""Climate platform for Mazda integration."""

import math
from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import MazdaDataUpdateCoordinator
from .mazda import MazdaError, MazdaClient
from .entity import mqtt_controls_enabled, vehicle_device_info
from .runtime_data import MazdaConfigEntry

# Coordinator is used to centralize the data updates
PARALLEL_UPDATES = 0
_TARGET_KEY = "selected_target_temperature"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MazdaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Mazda climate entity for international entries."""
    coordinator: MazdaDataUpdateCoordinator = entry.runtime_data.coordinator

    if not isinstance(coordinator.client, MazdaClient):
        return
    if not coordinator.client.private_key_pem:
        return

    async_add_entities(
        MazdaCabinClimateEntity(coordinator, vehicle)
        for vehicle in coordinator.vehicles
    )

class MazdaCabinClimateEntity(
    CoordinatorEntity[MazdaDataUpdateCoordinator], ClimateEntity, RestoreEntity
):
    """Cabin climate control for international vehicles."""

    _attr_has_entity_name = True
    _attr_hvac_modes = [
        HVACMode.OFF,
        HVACMode.HEAT_COOL,
        HVACMode.HEAT,
        HVACMode.COOL,
        HVACMode.AUTO,
    ]
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 0.5
    _attr_min_temp = 16
    _attr_max_temp = 30
    _attr_icon = "mdi:air-conditioner"

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any) -> None:
        """Initialize the climate entity."""
        super().__init__(coordinator)
        self.vehicle = vehicle
        self._car_id = vehicle.car_id
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_cabin_climate"
        self._attr_translation_key = "cabin_climate"
        # The car reports no target temperature while the climate is off, so
        # remember the last value requested from Home Assistant.
        self._last_target: float | None = None

    async def async_added_to_hass(self) -> None:
        """Restore the selected target without sending a climate command."""
        await super().async_added_to_hass()
        previous = await self.async_get_last_extra_data()
        if previous is not None:
            value = previous.as_dict().get(_TARGET_KEY)
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
            ):
                self._last_target = float(value)

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        """Store the selected target independently of the reported state."""
        return RestoredExtraData({_TARGET_KEY: self._last_target})

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return vehicle_device_info(self.vehicle)

    @property
    def _condition(self):
        return self.coordinator.data.get(self._car_id)

    @property
    def _is_mqtt(self) -> bool:
        """Return whether the vehicle uses the MQTT telemetry backend."""
        return (self.vehicle.protocol_type or "").upper() == "MQTT"

    @property
    def _read_only(self) -> bool:
        """Return whether the entity rejects commands."""
        return self._is_mqtt and not mqtt_controls_enabled(self.coordinator)

    @property
    def supported_features(self) -> ClimateEntityFeature:
        """Return the features available for a writable vehicle."""
        if self._read_only:
            return ClimateEntityFeature(0)
        return (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Return the current HVAC mode."""
        cond = self._condition
        if not cond or cond.climate.power_on is None:
            return None
        return HVACMode.HEAT_COOL if cond.climate.power_on else HVACMode.OFF

    @property
    def current_temperature(self) -> float | None:
        """Return the interior temperature."""
        cond = self._condition
        return cond.climate.inside_temperature_c if cond else None

    @property
    def target_temperature(self) -> float | None:
        """Return the target temperature, preferring the remembered value while off."""
        cond = self._condition
        if self.hvac_mode != HVACMode.HEAT_COOL and self._last_target is not None:
            return self._last_target
        reported = cond.climate.target_temperature_c if cond else None
        if reported is not None:
            return reported
        return self._last_target or 21.0

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set the HVAC mode; every non-off mode starts the climate."""
        if hvac_mode == HVACMode.OFF:
            await self.async_turn_off()
            return
        await self.async_turn_on()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set the target temperature."""
        temperature = kwargs.get("temperature")
        if temperature is None:
            return
        temperature = float(temperature)
        mode = kwargs.get(ATTR_HVAC_MODE)
        self._last_target = temperature
        if self.hass is not None:
            self.async_write_ha_state()
        if mode == HVACMode.OFF:
            if self.hvac_mode != HVACMode.OFF:
                await self._async_send(False, temperature)
            return
        if mode is None and self.hvac_mode != HVACMode.HEAT_COOL:
            return
        await self._async_send(True, temperature)

    async def async_turn_on(self) -> None:
        """Turn the AC on, preferring the temperature requested while it was off."""
        await self._async_send(
            True, self._last_target or self.target_temperature or 21.0
        )

    async def async_turn_off(self) -> None:
        """Turn the AC off."""
        await self._async_send(False, self.target_temperature or 21.0)

    async def _async_send(self, enabled: bool, temperature: float) -> None:
        if self._read_only:
            raise HomeAssistantError(
                "MQTT vehicles are read-only; enable the experimental MQTT "
                "controls option first",
                translation_domain=DOMAIN,
                translation_key="mqtt_controls_read_only",
            )

        def _optimistic(condition: Any) -> Any:
            condition.climate.power_on = enabled
            if enabled:
                condition.climate.target_temperature_c = temperature
            return condition

        try:
            await self.coordinator.async_execute_command(
                self._car_id,
                lambda: self.coordinator.client.control_air_conditioner(
                    self._car_id,
                    enabled,
                    temperature,
                    run_time=15,
                    wind_mode=None,
                ),
                optimistic_update=_optimistic,
            )
        except HomeAssistantError:
            raise
        except MazdaError as err:
            raise HomeAssistantError(
                f"Mazda climate command failed: {err}",
                translation_domain=DOMAIN,
                translation_key="climate_command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
