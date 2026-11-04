"""Button platform for the Mazda integration."""

from datetime import timedelta
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .const import DOMAIN
from .coordinator import MazdaDataUpdateCoordinator
from .mazda import MazdaError, FLASH_HONK_BEE, FLASH_HONK_FLASH
from .entity import MazdaEntity, MazdaPreconditionEntity, async_setup_control_entities
from .runtime_data import MazdaConfigEntry
from .vehicle_model import capability_supports

# Coordinator is used to centralize the data updates
PARALLEL_UPDATES = 0

# The car needs a moment to upload its status after being asked.
STATUS_UPLOAD_DELAY = timedelta(seconds=30)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MazdaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the control buttons."""
    async_setup_control_entities(
        hass,
        entry,
        async_add_entities,
        lambda coordinator, vehicle: _build_buttons(coordinator, vehicle),
    )
    coordinator = entry.runtime_data.coordinator
    preconditioning_buttons: list[ButtonEntity] = []
    for vehicle in coordinator.vehicles:
        preconditioner = coordinator.preconditioners.get(vehicle.car_id)
        if preconditioner is None:
            continue
        preconditioning_buttons.extend(
            [
                MazdaPreconditionStartButton(
                    coordinator, vehicle, preconditioner
                ),
                MazdaPreconditionStopButton(
                    coordinator, vehicle, preconditioner
                ),
                MazdaPreconditionSkipButton(
                    coordinator, vehicle, preconditioner
                ),
                MazdaPreconditionUndoSkipButton(
                    coordinator, vehicle, preconditioner
                ),
            ]
        )
    if preconditioning_buttons:
        async_add_entities(preconditioning_buttons)

def _build_buttons(coordinator, vehicle) -> list[ButtonEntity]:
    """Build the command buttons, skipping find-car when the car lacks it."""
    entities: list[ButtonEntity] = [MazdaRefreshButton(coordinator, vehicle)]
    capabilities = coordinator.vehicle_capabilities(vehicle.car_id)
    if capability_supports(capabilities, "#findCar") is not False:
        entities.extend(
            [
                MazdaFlashLightsButton(coordinator, vehicle),
                MazdaHonkHornButton(coordinator, vehicle),
            ]
        )
    return entities


class MazdaRefreshButton(MazdaEntity, ButtonEntity):
    """Ask the vehicle to report fresh condition data."""

    _attr_icon = "mdi:refresh"

    def __init__(
        self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any
    ) -> None:
        """Initialize the refresh button."""
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_refresh"
        self._attr_translation_key = "refresh_vehicle_data"

    async def async_press(self) -> None:
        """Request fresh data and refresh once the car has had time to upload it."""
        try:
            await self.coordinator.async_condition_inquiry(self._car_id)
        except MazdaError as err:
            raise HomeAssistantError(
                f"Mazda refresh command failed: {err}",
                translation_domain=DOMAIN,
                translation_key="refresh_command_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        async def _refresh(_now: Any) -> None:
            await self.coordinator.async_request_refresh()

        self.async_on_remove(
            async_call_later(self.hass, STATUS_UPLOAD_DELAY, _refresh)
        )

class MazdaFlashLightsButton(MazdaEntity, ButtonEntity):
    """Flash the vehicle lights."""

    _attr_icon = "mdi:car-light-high"

    def __init__(
        self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any
    ) -> None:
        """Initialize the flash lights button."""
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_flash_lights"
        self._attr_translation_key = "flash_lights"

    async def async_press(self) -> None:
        """Flash the lights."""
        await self.async_send_command(
            lambda: self.client.control_flashing_honking(
                self._car_id, FLASH_HONK_FLASH
            )
        )

class MazdaHonkHornButton(MazdaEntity, ButtonEntity):
    """Sound the vehicle horn."""

    _attr_icon = "mdi:bullhorn"

    def __init__(
        self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any
    ) -> None:
        """Initialize the horn button."""
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_honk_horn"
        self._attr_translation_key = "honk_horn"

    async def async_press(self) -> None:
        """Sound the horn."""
        await self.async_send_command(
            lambda: self.client.control_flashing_honking(
                self._car_id, FLASH_HONK_BEE
            )
        )


def _raise_precondition_failure(failed: list[str]) -> None:
    """Raise the translated error for a preconditioning run with failed steps."""
    if not failed:
        return
    raise HomeAssistantError(
        f"Mazda preconditioning failed: {', '.join(failed)}",
        translation_domain=DOMAIN,
        translation_key="precondition_failed",
        translation_placeholders={"steps": ", ".join(failed)},
    )


class MazdaPreconditionStartButton(MazdaPreconditionEntity, ButtonEntity):
    """Start the preconditioning profile immediately."""

    _attr_icon = "mdi:car-defrost-front"

    def __init__(self, coordinator, vehicle, preconditioner) -> None:
        """Initialize the start button."""
        super().__init__(coordinator, vehicle, preconditioner)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_precondition_start"
        self._attr_translation_key = "precondition_start"

    async def async_press(self) -> None:
        """Run the profile and surface any failed step."""
        failed = await self.preconditioner.async_start(source="button")
        _raise_precondition_failure(failed)


class MazdaPreconditionStopButton(MazdaPreconditionEntity, ButtonEntity):
    """Stop the preconditioning profile."""

    _attr_icon = "mdi:stop-circle-outline"

    def __init__(self, coordinator, vehicle, preconditioner) -> None:
        """Initialize the stop button."""
        super().__init__(coordinator, vehicle, preconditioner)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_precondition_stop"
        self._attr_translation_key = "precondition_stop"

    async def async_press(self) -> None:
        """Stop the profile and surface any failed step."""
        failed = await self.preconditioner.async_stop(source="button")
        _raise_precondition_failure(failed)


class MazdaPreconditionSkipButton(MazdaPreconditionEntity, ButtonEntity):
    """Skip the next scheduled departure."""

    _attr_icon = "mdi:calendar-remove"

    def __init__(self, coordinator, vehicle, preconditioner) -> None:
        """Initialize the skip button."""
        super().__init__(coordinator, vehicle, preconditioner)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_precondition_skip"
        self._attr_translation_key = "precondition_skip"

    async def async_press(self) -> None:
        """Skip the next departure."""
        await self.preconditioner.async_skip_next(source="button")


class MazdaPreconditionUndoSkipButton(MazdaPreconditionEntity, ButtonEntity):
    """Undo the skip of the next departure."""

    _attr_icon = "mdi:calendar-check"

    def __init__(self, coordinator, vehicle, preconditioner) -> None:
        """Initialize the undo-skip button."""
        super().__init__(coordinator, vehicle, preconditioner)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_precondition_unskip"
        self._attr_translation_key = "precondition_unskip"

    @property
    def available(self) -> bool:
        """Only offer undo while a departure is skipped."""
        return self.preconditioner.skipped_departure() is not None

    async def async_press(self) -> None:
        """Undo the skip."""
        await self.preconditioner.async_clear_skip()
