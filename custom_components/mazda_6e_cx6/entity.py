"""Shared entity helpers for the Mazda integration."""

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_MODEL,
    DOMAIN,
    MANUFACTURER,
    CONF_ENABLE_MQTT_CONTROLS,
)
from .coordinator import MazdaDataUpdateCoordinator
from .mazda import (
    MazdaClient,
    MazdaCommandNotReady,
    MazdaError,
    MazdaPinError,
    MazdaRateLimitError,
)
from .runtime_data import MazdaConfigEntry


def vehicle_identity(vehicle: Any) -> str:
    """Return the stable identity of a vehicle: the VIN, or the car id as fallback."""
    return vehicle.vin or vehicle.car_id


def vehicle_display_name(vehicle: Any) -> str:
    """Return the user-facing name of a vehicle."""
    return (
        vehicle.car_name
        or vehicle.model_name
        or vehicle.series_name
        or DEFAULT_MODEL
    )


def vehicle_device_info(vehicle: Any) -> DeviceInfo:
    """Return the device information shared by the car entities."""
    return DeviceInfo(
        identifiers={(DOMAIN, vehicle_identity(vehicle))},
        name=vehicle_display_name(vehicle),
        manufacturer=MANUFACTURER,
        model=vehicle.series_name or vehicle.model_name or DEFAULT_MODEL,
        serial_number=vehicle.vin or None,
    )


def local_gmt_offset(when: Any = None) -> str:
    """Return the Home Assistant local UTC offset in the app's GMT+HH:MM shape."""
    offset = (when or dt_util.now()).utcoffset() or timedelta(0)
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"GMT{sign}{hours:02d}:{minutes:02d}"


def mqtt_controls_enabled(coordinator: MazdaDataUpdateCoordinator) -> bool:
    """Return whether the experimental MQTT remote controls are enabled."""
    return bool(
        coordinator.entry.options.get(CONF_ENABLE_MQTT_CONTROLS, False)
    )


class MazdaEntity(CoordinatorEntity[MazdaDataUpdateCoordinator]):
    """Base entity with device information and command helpers."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self.vehicle = vehicle
        self._car_id = vehicle.car_id

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return vehicle_device_info(self.vehicle)

    @property
    def condition(self):
        """Return the vehicle condition from the coordinator."""
        return self.coordinator.data.get(self._car_id)

    @property
    def client(self) -> MazdaClient:
        """Return the international client."""
        return self.coordinator.client

    async def async_send_command(
        self,
        send_command: Callable[[], Awaitable[str]],
        *,
        is_done: Callable[[], bool] | None = None,
        optimistic_update: Callable[[Any], Any] | None = None,
    ) -> None:
        """Send a signed command and wait for the vehicle to report the state."""
        try:
            await self.coordinator.async_execute_command(
                self._car_id,
                send_command,
                is_done=is_done,
                optimistic_update=optimistic_update,
            )
        except MazdaPinError as err:
            if err.attempts_left is not None:
                raise HomeAssistantError(
                    f"Mazda command failed: {err}",
                    translation_domain=DOMAIN,
                    translation_key="invalid_pin_attempts",
                    translation_placeholders={"attempts": str(err.attempts_left)},
                ) from err
            raise HomeAssistantError(
                f"Mazda command failed: {err}",
                translation_domain=DOMAIN,
                translation_key="invalid_pin",
            ) from err
        except MazdaCommandNotReady as err:
            raise HomeAssistantError(
                f"Mazda command failed: {err}",
                translation_domain=DOMAIN,
                translation_key="pin_missing",
            ) from err
        except MazdaRateLimitError as err:
            code = getattr(err, "code", None)
            if code == "HW_1_1_01_047" or "control-code attempts" in str(err).lower():
                raise HomeAssistantError(
                    f"Mazda command failed: {err}",
                    translation_domain=DOMAIN,
                    translation_key="pin_locked",
                ) from err
            raise HomeAssistantError(
                f"Mazda command failed: {err}",
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except MazdaError as err:
            raise HomeAssistantError(
                f"Mazda command failed: {err}",
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err


def async_setup_control_entities(
    hass: HomeAssistant,
    entry: MazdaConfigEntry,
    async_add_entities: AddEntitiesCallback,
    build_entities: Callable[[Any, Any], list],
    *,
    requires_control_pin: bool = False,
) -> None:
    """Set up control entities for international, command-capable vehicles.

    MQTT-backed vehicles stay read-only unless the experimental MQTT controls
    option is enabled. Platforms whose commands require an ``rcToken`` pass
    ``requires_control_pin`` so their entities are only created once the entry
    stores the control PIN.
    """
    coordinator: MazdaDataUpdateCoordinator = entry.runtime_data.coordinator
    client = coordinator.client
    if not isinstance(client, MazdaClient) or not client.private_key_pem:
        return
    if requires_control_pin and not client.control_pin:
        return

    entities = []
    allow_mqtt = mqtt_controls_enabled(coordinator)
    for vehicle in coordinator.vehicles:
        if not allow_mqtt and coordinator.vehicle_uses_mqtt(vehicle.car_id):
            continue
        entities.extend(build_entities(coordinator, vehicle))

    if entities:
        async_add_entities(entities)


class MazdaPreconditionEntity(MazdaEntity):
    """Base entity driven by the preconditioning profile, not only the car condition."""

    def __init__(
        self,
        coordinator: MazdaDataUpdateCoordinator,
        vehicle: Any,
        preconditioner: Any,
    ) -> None:
        """Initialize the preconditioning entity."""
        super().__init__(coordinator, vehicle)
        self.preconditioner = preconditioner

    @property
    def available(self) -> bool:
        """The profile lives in Home Assistant and works while the cloud is down."""
        return True

    async def async_added_to_hass(self) -> None:
        """Subscribe to profile/plan updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.preconditioner.async_add_listener(self.async_write_ha_state)
        )


class MazdaDeparturePlanEntity(MazdaPreconditionEntity):
    """Base entity attached to one departure-plan device."""

    def __init__(
        self,
        coordinator: MazdaDataUpdateCoordinator,
        vehicle: Any,
        preconditioner: Any,
        subentry_id: str,
    ) -> None:
        """Initialize the per-plan entity."""
        super().__init__(coordinator, vehicle, preconditioner)
        self._subentry_id = subentry_id
        subentry = coordinator.entry.subentries[subentry_id]
        self._plan_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{vehicle_identity(vehicle)}_{subentry_id}")},
            name=f"{vehicle_display_name(vehicle)} {subentry.title}",
            entry_type=DeviceEntryType.SERVICE,
            via_device=(DOMAIN, vehicle_identity(vehicle)),
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return the plan device, not the car device."""
        return self._plan_device_info

    @property
    def plan_data(self) -> dict[str, Any]:
        """Return the current subentry data."""
        return self.coordinator.entry.subentries[self._subentry_id].data

    @callback
    def update_plan(self, **changes: Any) -> None:
        """Store a plan change; the entry update listener re-plans."""
        entry = self.coordinator.entry
        subentry = entry.subentries[self._subentry_id]
        self.hass.config_entries.async_update_subentry(
            entry, subentry, data={**subentry.data, **changes}
        )
