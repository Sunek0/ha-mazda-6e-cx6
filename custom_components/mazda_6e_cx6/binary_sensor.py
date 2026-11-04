"""Binary sensor platform for Mazda integration."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER, DEFAULT_MODEL
from .coordinator import MazdaDataUpdateCoordinator
from .entity import vehicle_device_info
from .mazda import MazdaClient
from .charging import charging_flag
from .runtime_data import MazdaConfigEntry
from .vehicle_model import seat_supported

# Coordinator is used to centralize the data updates
PARALLEL_UPDATES = 0


# Rear seat heating sensors map to a seat position, so they follow the
# capabilities reported by the vehicle.
REAR_SEAT_HEATING_KEYS = {
    "rear_left_seat_heating": "rear_left",
    "rear_right_seat_heating": "rear_right",
}

def build_binary_sensors(
    coordinator: MazdaDataUpdateCoordinator, vehicle: Any
) -> list[BinarySensorEntity]:
    """Build the binary sensors for one vehicle, skipping what its model lacks."""
    entities: list[BinarySensorEntity] = [
        MazdaChargerPluggedBinarySensor(coordinator, vehicle),
        MazdaDoorsLockedBinarySensor(coordinator, vehicle),
    ]

    capabilities = coordinator.vehicle_capabilities(vehicle.car_id)
    condition = coordinator.data.get(vehicle.car_id)

    if isinstance(coordinator.client, MazdaClient):
        for key in ("front_left", "front_right", "rear_left", "rear_right"):
            entities.append(MazdaTireAlarmBinarySensor(coordinator, vehicle, key))

        for key in (
            "front_left_open",
            "front_right_open",
            "rear_left_open",
            "rear_right_open",
        ):
            entities.append(MazdaWindowBinarySensor(coordinator, vehicle, key))

        entities.append(MazdaSteeringWheelHeaterBinarySensor(coordinator, vehicle))

        entities.extend(
            MazdaBinarySensor(coordinator, vehicle, description)
            for description in BINARY_SENSORS
            if not (
                description.key in REAR_SEAT_HEATING_KEYS
                and seat_supported(
                    capabilities,
                    condition,
                    REAR_SEAT_HEATING_KEYS[description.key],
                    "heating",
                )
                is False
            )
        )

    return entities

async def async_setup_entry(
    hass: HomeAssistant,
    entry: MazdaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Mazda binary sensors based on a config entry."""
    coordinator: MazdaDataUpdateCoordinator = entry.runtime_data.coordinator

    entities: list[BinarySensorEntity] = []

    for vehicle in coordinator.vehicles:
        entities.extend(build_binary_sensors(coordinator, vehicle))

    async_add_entities(entities)

class MazdaBaseBinarySensor(CoordinatorEntity[MazdaDataUpdateCoordinator], BinarySensorEntity):
    """Base binary sensor for Mazda."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator)
        self.vehicle = vehicle
        self._car_id = vehicle.car_id

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return vehicle_device_info(self.vehicle)

class MazdaChargerPluggedBinarySensor(MazdaBaseBinarySensor):
    """Charging cable plugged in binary sensor."""

    _attr_device_class = BinarySensorDeviceClass.PLUG
    _attr_icon = "mdi:ev-plug-ccs2"

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_charger_plugged"
        self._attr_translation_key = "charger_plugged"

    @property
    def is_on(self) -> bool | None:
        """Return True if charging cable is connected."""
        cond = self.coordinator.data.get(self._car_id)
        return cond.battery.charger_connected if cond else None

class MazdaDoorsLockedBinarySensor(MazdaBaseBinarySensor):
    """Doors lock binary sensor."""

    _attr_device_class = BinarySensorDeviceClass.LOCK
    _attr_icon = "mdi:car-door-lock"

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_doors_locked"
        self._attr_translation_key = "doors_lock_state"

    @property
    def is_on(self) -> bool | None:
        """Return True if unlocked (BinarySensorDeviceClass.LOCK is_on means UNLOCKED)."""
        cond = self.coordinator.data.get(self._car_id)
        if not cond or cond.doors.locked is None:
            return None
        return not cond.doors.locked

class MazdaTireAlarmBinarySensor(MazdaBaseBinarySensor):
    """Tire pressure alarm binary sensor for international vehicles."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_icon = "mdi:car-tire-alert"

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any, key: str) -> None:
        super().__init__(coordinator, vehicle)
        self._key = key
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_tire_{key}_alarm"
        self._attr_translation_key = f"tire_alarm_{key}"

    @property
    def is_on(self) -> bool | None:
        """Return True if the tire reports an alarm."""
        cond = self.coordinator.data.get(self._car_id)
        if not cond:
            return None
        return getattr(cond.tires, self._key).alarm

class MazdaWindowBinarySensor(MazdaBaseBinarySensor):
    """Window open binary sensor for international vehicles."""

    _attr_device_class = BinarySensorDeviceClass.WINDOW
    _attr_icon = "mdi:window-closed-variant"

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any, key: str) -> None:
        super().__init__(coordinator, vehicle)
        self._key = key
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_window_{key}"
        self._attr_translation_key = f"window_open_{key.removesuffix('_open')}"

    @property
    def is_on(self) -> bool | None:
        """Return True if the window is open."""
        cond = self.coordinator.data.get(self._car_id)
        if not cond:
            return None
        return getattr(cond.windows, self._key)

class MazdaSteeringWheelHeaterBinarySensor(MazdaBaseBinarySensor):
    """Steering wheel heater binary sensor for international vehicles."""

    _attr_device_class = BinarySensorDeviceClass.HEAT
    _attr_icon = "mdi:steering"

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_steering_wheel_heater"
        self._attr_translation_key = "steering_wheel_heater"

    @property
    def is_on(self) -> bool | None:
        """Return True if the steering wheel heater is on."""
        cond = self.coordinator.data.get(self._car_id)
        return cond.climate.steering_wheel_heater_on if cond else None

@dataclass(frozen=True, kw_only=True)
class MazdaBinarySensorDescription(BinarySensorEntityDescription):
    """Description of an extended international binary sensor."""

    value_fn: Callable[[Any, Any], bool | None]

def _charging(condition: Any, vehicle: Any) -> bool | None:
    return charging_flag(condition)


def _seat_level_on(position: str, field: str) -> Callable[[Any, Any], bool | None]:
    """Return a value function for a seat function whose level may be unknown."""

    def _value(condition: Any, vehicle: Any) -> bool | None:
        level = getattr(getattr(condition.seats, position), field)
        if level is None or not 0 <= level <= 3:
            return None
        return level > 0

    return _value

def _not_locked(value: bool | None) -> bool | None:
    return None if value is None else not value


def _any_known(values: tuple[bool | None, ...]) -> bool | None:
    """Return True if any value is on, False if all are off, unknown otherwise."""
    if any(value is True for value in values):
        return True
    if all(value is False for value in values):
        return False
    return None

BINARY_SENSORS: tuple[MazdaBinarySensorDescription, ...] = (
    MazdaBinarySensorDescription(
        key="engine",
        name="Engine",
        value_fn=lambda cond, vehicle: cond.engine_on,
        device_class=BinarySensorDeviceClass.RUNNING,
        icon="mdi:engine",
    ),
    MazdaBinarySensorDescription(
        key="defrost",
        name="Front Defrost",
        value_fn=lambda cond, vehicle: cond.climate.defrost_on,
        device_class=None,
        icon="mdi:car-defrost-front",
    ),
    MazdaBinarySensorDescription(
        key="connected",
        name="Cloud Connection",
        value_fn=lambda cond, vehicle: cond.connected,
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        icon="mdi:cloud-check",
    ),
    MazdaBinarySensorDescription(
        key="high_beam",
        name="High Beam",
        value_fn=lambda cond, vehicle: cond.lamps.high_beam,
        device_class=BinarySensorDeviceClass.LIGHT,
        icon="mdi:car-high-beam",
        entity_registry_enabled_default=False,
    ),
    MazdaBinarySensorDescription(
        key="low_beam",
        name="Low Beam",
        value_fn=lambda cond, vehicle: cond.lamps.low_beam,
        device_class=BinarySensorDeviceClass.LIGHT,
        icon="mdi:car-low-beam",
        entity_registry_enabled_default=False,
    ),
    MazdaBinarySensorDescription(
        key="position_lamp",
        name="Position Lamp",
        value_fn=lambda cond, vehicle: cond.lamps.position_lamp,
        device_class=BinarySensorDeviceClass.LIGHT,
        icon="mdi:car-parking-lights",
        entity_registry_enabled_default=False,
    ),
    MazdaBinarySensorDescription(
        key="left_turn_signal",
        name="Left Turn Signal",
        value_fn=lambda cond, vehicle: cond.lamps.left_turn,
        device_class=BinarySensorDeviceClass.LIGHT,
        icon="mdi:arrow-left",
        entity_registry_enabled_default=False,
    ),
    MazdaBinarySensorDescription(
        key="right_turn_signal",
        name="Right Turn Signal",
        value_fn=lambda cond, vehicle: cond.lamps.right_turn,
        device_class=BinarySensorDeviceClass.LIGHT,
        icon="mdi:arrow-right",
        entity_registry_enabled_default=False,
    ),
    MazdaBinarySensorDescription(
        key="any_door_open",
        name="Any Door Open",
        value_fn=lambda cond, vehicle: _any_known(
            (
                cond.doors.driver_door_open,
                cond.doors.passenger_door_open,
                cond.doors.rear_left_door_open,
                cond.doors.rear_right_door_open,
                cond.doors.trunk_open,
            )
        ),
        device_class=BinarySensorDeviceClass.DOOR,
        icon="mdi:car-door",
    ),
    MazdaBinarySensorDescription(
        key="door_front_left",
        name="Front Left Door",
        value_fn=lambda cond, vehicle: cond.doors.driver_door_open,
        device_class=BinarySensorDeviceClass.DOOR,
        icon="mdi:car-door",
    ),
    MazdaBinarySensorDescription(
        key="door_front_right",
        name="Front Right Door",
        value_fn=lambda cond, vehicle: cond.doors.passenger_door_open,
        device_class=BinarySensorDeviceClass.DOOR,
        icon="mdi:car-door",
    ),
    MazdaBinarySensorDescription(
        key="door_rear_left",
        name="Rear Left Door",
        value_fn=lambda cond, vehicle: cond.doors.rear_left_door_open,
        device_class=BinarySensorDeviceClass.DOOR,
        icon="mdi:car-door",
    ),
    MazdaBinarySensorDescription(
        key="door_rear_right",
        name="Rear Right Door",
        value_fn=lambda cond, vehicle: cond.doors.rear_right_door_open,
        device_class=BinarySensorDeviceClass.DOOR,
        icon="mdi:car-door",
    ),
    MazdaBinarySensorDescription(
        key="trunk",
        name="Trunk",
        value_fn=lambda cond, vehicle: cond.doors.trunk_open,
        device_class=BinarySensorDeviceClass.DOOR,
        icon="mdi:car-select",
    ),
    MazdaBinarySensorDescription(
        key="hood",
        name="Hood",
        value_fn=lambda cond, vehicle: cond.doors.hood_open,
        device_class=BinarySensorDeviceClass.DOOR,
        icon="mdi:car-cowl",
    ),
    MazdaBinarySensorDescription(
        key="driver_door_unlocked",
        name="Driver Door Unlocked",
        value_fn=lambda cond, vehicle: _not_locked(cond.doors.driver_locked),
        device_class=BinarySensorDeviceClass.LOCK,
        icon="mdi:car-door-lock",
    ),
    MazdaBinarySensorDescription(
        key="passenger_door_unlocked",
        name="Passenger Door Unlocked",
        value_fn=lambda cond, vehicle: _not_locked(cond.doors.passenger_locked),
        device_class=BinarySensorDeviceClass.LOCK,
        icon="mdi:car-door-lock",
    ),
    MazdaBinarySensorDescription(
        key="ac_gun_connected",
        name="AC Gun Connected",
        value_fn=lambda cond, vehicle: cond.battery.ac_gun_connected,
        device_class=BinarySensorDeviceClass.PLUG,
        icon="mdi:ev-plug-type2",
    ),
    MazdaBinarySensorDescription(
        key="dc_gun_connected",
        name="DC Gun Connected",
        value_fn=lambda cond, vehicle: cond.battery.dc_gun_connected,
        device_class=BinarySensorDeviceClass.PLUG,
        icon="mdi:ev-plug-ccs2",
    ),
    MazdaBinarySensorDescription(
        key="charging",
        name="Charging",
        value_fn=_charging,
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        icon="mdi:battery-charging",
    ),
    MazdaBinarySensorDescription(
        key="charge_schedule_enabled",
        name="Charge Schedule Enabled",
        value_fn=lambda cond, vehicle: cond.battery.charge_schedule_enabled,
        device_class=None,
        icon="mdi:calendar-clock",
    ),
    MazdaBinarySensorDescription(
        key="front_left_seat_heating",
        name="Front Left Seat Heating",
        value_fn=_seat_level_on("front_left", "heating_level"),
        device_class=BinarySensorDeviceClass.HEAT,
        icon="mdi:car-seat-heater",
    ),
    MazdaBinarySensorDescription(
        key="front_right_seat_heating",
        name="Front Right Seat Heating",
        value_fn=_seat_level_on("front_right", "heating_level"),
        device_class=BinarySensorDeviceClass.HEAT,
        icon="mdi:car-seat-heater",
    ),
    MazdaBinarySensorDescription(
        key="rear_left_seat_heating",
        name="Rear Left Seat Heating",
        value_fn=_seat_level_on("rear_left", "heating_level"),
        device_class=BinarySensorDeviceClass.HEAT,
        icon="mdi:car-seat-heater",
    ),
    MazdaBinarySensorDescription(
        key="rear_right_seat_heating",
        name="Rear Right Seat Heating",
        value_fn=_seat_level_on("rear_right", "heating_level"),
        device_class=BinarySensorDeviceClass.HEAT,
        icon="mdi:car-seat-heater",
    ),
    MazdaBinarySensorDescription(
        key="front_left_seat_ventilation",
        name="Front Left Seat Ventilation",
        value_fn=_seat_level_on("front_left", "ventilation_level"),
        device_class=None,
        icon="mdi:car-seat-cooler",
    ),
    MazdaBinarySensorDescription(
        key="front_right_seat_ventilation",
        name="Front Right Seat Ventilation",
        value_fn=_seat_level_on("front_right", "ventilation_level"),
        device_class=None,
        icon="mdi:car-seat-cooler",
    ),
)

class MazdaBinarySensor(MazdaBaseBinarySensor):
    """Extended international binary sensor driven by a description."""

    entity_description: MazdaBinarySensorDescription

    def __init__(
        self,
        coordinator: MazdaDataUpdateCoordinator,
        vehicle: Any,
        description: MazdaBinarySensorDescription,
    ) -> None:
        super().__init__(coordinator, vehicle)
        self.entity_description = description
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_{description.key}"
        self._attr_translation_key = description.key
        if description.device_class is not None:
            self._attr_device_class = description.device_class
        if description.icon is not None:
            self._attr_icon = description.icon

    @property
    def is_on(self) -> bool | None:
        """Return the described state."""
        cond = self.coordinator.data.get(self._car_id)
        if not cond:
            return None
        return self.entity_description.value_fn(cond, self.vehicle)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the tracked charging sessions on the charging sensor."""
        if self.entity_description.key != "charging":
            return None
        manager = getattr(self.coordinator, "charging", None)
        if manager is None:
            return None
        return manager.attributes(self._car_id) or None
