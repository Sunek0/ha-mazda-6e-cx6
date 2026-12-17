"""Sensor platform for Mazda integration."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    UnitOfElectricCurrent,
    UnitOfLength,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DEFAULT_MODEL,
    DENSITY_MICROGRAMS_PER_CUBIC_METER,
    DOMAIN,
    MANUFACTURER,
)
from .coordinator import MazdaDataUpdateCoordinator
from .mazda import MazdaClient
from .entity import MazdaPreconditionEntity, vehicle_device_info
from .runtime_data import MazdaConfigEntry
from .vehicle_model import seat_supported, supports_fuel

# Coordinator is used to centralize the data updates
PARALLEL_UPDATES = 0


# Fuel sensors exist only for fuel vehicles (see supports_fuel).
FUEL_SENSOR_KEYS = frozenset({"fuel_level", "fuel_range", "fuel_tank_capacity"})


def format_hours_minutes(minutes: int | None) -> str | None:
    """Format reported minutes as ``H:MM``, or None when there is no estimate."""
    if minutes is None:
        return None
    total = max(0, int(minutes))
    return f"{total // 60}:{total % 60:02d}"


def _charge_mode(condition: Any, vehicle: Any) -> str | None:
    """Return ``ac``/``dc`` while connected or charging, else unknown."""
    label = condition.charge_state_label
    if label in ("ac_connected", "ac_charging"):
        return "ac"
    if label in ("dc_connected", "dc_charging"):
        return "dc"
    if condition.battery.ac_gun_connected:
        return "ac"
    if condition.battery.dc_gun_connected:
        return "dc"
    return None

def build_sensors(
    coordinator: MazdaDataUpdateCoordinator, vehicle: Any
) -> list[SensorEntity]:
    """Build the sensors for one vehicle, skipping what its capabilities lack."""
    entities: list[SensorEntity] = [
        MazdaBatterySocSensor(coordinator, vehicle),
        MazdaRemainingRangeSensor(coordinator, vehicle),
        MazdaOdometerSensor(coordinator, vehicle),
    ]

    if coordinator.vehicle_uses_mqtt(vehicle.car_id):
        entities.extend([
            MazdaMileageYesterdaySensor(coordinator, vehicle),
            MazdaTripMileageSensor(coordinator, vehicle),
        ])

    if isinstance(coordinator.client, MazdaClient):
        capabilities = coordinator.vehicle_capabilities(vehicle.car_id)
        condition = coordinator.data.get(vehicle.car_id)

        for key in ("front_left", "front_right", "rear_left", "rear_right"):
            entities.append(MazdaTirePressureSensor(coordinator, vehicle, key))

        for position in ("front_left", "front_right", "rear_left", "rear_right"):
            if seat_supported(capabilities, condition, position, "heating") is False:
                continue
            entities.append(
                MazdaSeatLevelSensor(coordinator, vehicle, position, "heating_level")
            )
        for position in ("front_left", "front_right"):
            if seat_supported(capabilities, condition, position, "ventilation") is False:
                continue
            entities.append(
                MazdaSeatLevelSensor(coordinator, vehicle, position, "ventilation_level")
            )

        entities.append(MazdaSteeringWheelHeaterLevelSensor(coordinator, vehicle))

        fuel = supports_fuel(vehicle, capabilities)

        entities.extend(
            MazdaSensor(coordinator, vehicle, description)
            for description in SENSORS
            if not (description.key in FUEL_SENSOR_KEYS and not fuel)
        )

    return entities

async def async_setup_entry(
    hass: HomeAssistant,
    entry: MazdaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Mazda sensors based on a config entry."""
    coordinator: MazdaDataUpdateCoordinator = entry.runtime_data.coordinator

    entities: list[SensorEntity] = []

    for vehicle in coordinator.vehicles:
        entities.extend(build_sensors(coordinator, vehicle))
        preconditioner = coordinator.preconditioners.get(vehicle.car_id)
        if preconditioner is not None:
            entities.extend(
                [
                    MazdaPreconditionNextDepartureSensor(
                        coordinator, vehicle, preconditioner
                    ),
                    MazdaPreconditionNextStartSensor(
                        coordinator, vehicle, preconditioner
                    ),
                    MazdaPreconditionForecastSensor(
                        coordinator, vehicle, preconditioner
                    ),
                ]
            )

    async_add_entities(entities)

class MazdaBaseSensor(CoordinatorEntity[MazdaDataUpdateCoordinator], SensorEntity):
    """Base class for Mazda sensors."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any) -> None:
        """Initialize base sensor."""
        super().__init__(coordinator)
        self.vehicle = vehicle
        self._car_id = vehicle.car_id

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information for Home Assistant."""
        return vehicle_device_info(self.vehicle)

class MazdaBatterySocSensor(MazdaBaseSensor):
    """Battery State of Charge (%) sensor."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_icon = "mdi:car-battery"

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_battery_soc"
        self._attr_translation_key = "battery_level"

    @property
    def native_value(self) -> int | None:
        """Return battery SoC %."""
        cond = self.coordinator.data.get(self._car_id)
        return cond.battery.soc_percentage if cond else None

class MazdaRemainingRangeSensor(MazdaBaseSensor):
    """Remaining range (km) sensor."""

    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfLength.KILOMETERS
    _attr_icon = "mdi:gauge"

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_remaining_range"
        self._attr_translation_key = "remaining_range"

    @property
    def native_value(self) -> int | None:
        """Return estimated range in km."""
        cond = self.coordinator.data.get(self._car_id)
        return cond.battery.remaining_range_km if cond else None

class MazdaOdometerSensor(MazdaBaseSensor):
    """Total mileage / odometer (km) sensor."""

    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfLength.KILOMETERS
    _attr_icon = "mdi:counter"

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_total_odometer"
        self._attr_translation_key = "total_odometer"

    @property
    def native_value(self) -> float | None:
        """Return the total odometer in km."""
        cond = self.coordinator.data.get(self._car_id)
        return cond.total_odometer_km if cond else None

class MazdaMileageYesterdaySensor(MazdaBaseSensor):
    """Mileage driven yesterday (km) sensor, MQTT-backed vehicles only."""

    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = UnitOfLength.KILOMETERS
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_mileage_yesterday"
        self._attr_translation_key = "mileage_yesterday"

    @property
    def native_value(self) -> float | None:
        """Return yesterday's mileage in km."""
        cond = self.coordinator.data.get(self._car_id)
        return cond.mileage_yesterday_km if cond else None

class MazdaTripMileageSensor(MazdaBaseSensor):
    """Mileage since the current ignition cycle (km), MQTT-backed vehicles only."""

    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = UnitOfLength.KILOMETERS
    _attr_icon = "mdi:map-marker-path"

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_trip_mileage"
        self._attr_translation_key = "trip_mileage"

    @property
    def native_value(self) -> float | None:
        """Return the trip mileage in km."""
        cond = self.coordinator.data.get(self._car_id)
        return cond.trip_mileage_km if cond else None

class MazdaTirePressureSensor(MazdaBaseSensor):
    """Tire pressure (bar) sensor for international vehicles."""

    _attr_device_class = SensorDeviceClass.PRESSURE
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "bar"
    _attr_icon = "mdi:tire"

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any, key: str) -> None:
        super().__init__(coordinator, vehicle)
        self._key = key
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_tire_{key}_pressure"
        self._attr_translation_key = f"tire_pressure_{key}"

    @property
    def native_value(self) -> float | None:
        """Return tire pressure in bar."""
        cond = self.coordinator.data.get(self._car_id)
        if not cond:
            return None
        return getattr(cond.tires, self._key).pressure_bar

class MazdaSeatLevelSensor(MazdaBaseSensor):
    """Seat heating or ventilation level sensor for international vehicles."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:car-seat"

    def __init__(
        self,
        coordinator: MazdaDataUpdateCoordinator,
        vehicle: Any,
        position: str,
        kind: str,
    ) -> None:
        super().__init__(coordinator, vehicle)
        self._position = position
        self._kind = kind
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_seat_{position}_{kind}"
        self._attr_translation_key = f"seat_{kind}_{position}"

    @property
    def native_value(self) -> int | None:
        """Return the seat level."""
        cond = self.coordinator.data.get(self._car_id)
        if not cond:
            return None
        return getattr(getattr(cond.seats, self._position), self._kind)

class MazdaSteeringWheelHeaterLevelSensor(MazdaBaseSensor):
    """Steering wheel heater level sensor for international vehicles."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:steering"

    def __init__(self, coordinator: MazdaDataUpdateCoordinator, vehicle: Any) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_steering_wheel_heater_level"
        self._attr_translation_key = "steering_wheel_heater_level"

    @property
    def native_value(self) -> int | None:
        """Return the steering wheel heater level."""
        cond = self.coordinator.data.get(self._car_id)
        return cond.climate.steering_wheel_heater_level if cond else None

@dataclass(frozen=True, kw_only=True)
class MazdaSensorDescription(SensorEntityDescription):
    """Description of an extended international sensor."""

    value_fn: Callable[[Any, Any], Any]
    options: tuple[str, ...] | None = None

SENSORS: tuple[MazdaSensorDescription, ...] = (
    MazdaSensorDescription(
        key="speed",
        name="Speed",
        value_fn=lambda cond, vehicle: cond.speed_kmh,
        device_class=SensorDeviceClass.SPEED,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
        icon="mdi:speedometer",
        entity_registry_enabled_default=False,
    ),
    MazdaSensorDescription(
        key="inside_temperature",
        name="Inside Temperature",
        value_fn=lambda cond, vehicle: cond.climate.inside_temperature_c,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer",
    ),
    MazdaSensorDescription(
        key="outside_temperature",
        name="Outside Temperature",
        value_fn=lambda cond, vehicle: cond.climate.outside_temperature_c,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer-lines",
    ),
    MazdaSensorDescription(
        key="cabin_humidity",
        name="Cabin Humidity",
        value_fn=lambda cond, vehicle: cond.climate.humidity,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        icon="mdi:water-percent",
    ),
    MazdaSensorDescription(
        key="inside_pm25",
        name="Inside PM2.5",
        value_fn=lambda cond, vehicle: cond.climate.inside_pm25,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=DENSITY_MICROGRAMS_PER_CUBIC_METER,
        icon="mdi:blur",
        entity_registry_enabled_default=False,
    ),
    MazdaSensorDescription(
        key="air_quality_level",
        name="Air Quality Level",
        value_fn=lambda cond, vehicle: cond.climate.air_quality_level,
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
        icon="mdi:air-filter",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MazdaSensorDescription(
        key="charge_status",
        name="Charge Status",
        value_fn=lambda cond, vehicle: cond.charge_state_label,
        device_class=SensorDeviceClass.ENUM,
        state_class=None,
        native_unit_of_measurement=None,
        icon="mdi:battery-charging",
        entity_category=EntityCategory.DIAGNOSTIC,
        options=(
            "not_charging",
            "ac_connected",
            "dc_connected",
            "ac_charging",
            "dc_charging",
            "charge_stopped",
            "completed",
            "charging",
            "paused",
            "waiting",
        ),
    ),
    MazdaSensorDescription(
        key="charge_current",
        name="Charge Current",
        value_fn=lambda cond, vehicle: cond.battery.charge_current_a,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        icon="mdi:current-ac",
    ),
    MazdaSensorDescription(
        key="ac_charge_current",
        name="AC Charge Current",
        value_fn=lambda cond, vehicle: cond.battery.ac_charge_current_a,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        icon="mdi:current-ac",
        entity_registry_enabled_default=False,
    ),
    MazdaSensorDescription(
        key="dc_charge_current",
        name="DC Charge Current",
        value_fn=lambda cond, vehicle: cond.battery.dc_charge_current_a,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        icon="mdi:current-dc",
        entity_registry_enabled_default=False,
    ),
    MazdaSensorDescription(
        key="remaining_charge_time",
        name="Remaining Charge Time",
        value_fn=lambda cond, vehicle: cond.battery.remaining_charge_time_min,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        icon="mdi:timer-sand",
    ),
    MazdaSensorDescription(
        key="remaining_charge_time_formatted",
        name="Remaining Charge Time (H:MM)",
        value_fn=lambda cond, vehicle: format_hours_minutes(
            cond.battery.remaining_charge_time_min
        ),
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
        icon="mdi:timer-sand",
    ),
    MazdaSensorDescription(
        key="charge_mode",
        name="Charge Mode",
        value_fn=_charge_mode,
        device_class=SensorDeviceClass.ENUM,
        state_class=None,
        native_unit_of_measurement=None,
        icon="mdi:ev-station",
        entity_category=EntityCategory.DIAGNOSTIC,
        options=("ac", "dc"),
    ),
    MazdaSensorDescription(
        key="charge_limit",
        name="Charge Limit",
        value_fn=lambda cond, vehicle: cond.battery.charge_limit_percent,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        icon="mdi:battery-lock",
    ),
    MazdaSensorDescription(
        key="charge_schedule_start",
        name="Charge Schedule Start",
        value_fn=lambda cond, vehicle: cond.battery.charge_schedule_start,
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
        icon="mdi:clock-start",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MazdaSensorDescription(
        key="charge_schedule_end",
        name="Charge Schedule End",
        value_fn=lambda cond, vehicle: cond.battery.charge_schedule_end,
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
        icon="mdi:clock-end",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MazdaSensorDescription(
        key="fuel_level",
        name="Fuel Level",
        value_fn=lambda cond, vehicle: cond.fuel.level_percent,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        icon="mdi:gas-station",
    ),
    MazdaSensorDescription(
        key="fuel_range",
        name="Fuel Range",
        value_fn=lambda cond, vehicle: cond.fuel.remaining_range_km,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        icon="mdi:gas-station-outline",
    ),
    MazdaSensorDescription(
        key="fuel_tank_capacity",
        name="Fuel Tank Capacity",
        value_fn=lambda cond, vehicle: cond.fuel.tank_capacity_l,
        device_class=SensorDeviceClass.VOLUME,
        state_class=None,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        icon="mdi:fuel",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MazdaSensorDescription(
        key="vehicle_status",
        name="Vehicle Status",
        value_fn=lambda cond, vehicle: cond.vehicle_state_label,
        device_class=SensorDeviceClass.ENUM,
        state_class=None,
        native_unit_of_measurement=None,
        icon="mdi:car-info",
        entity_category=EntityCategory.DIAGNOSTIC,
        options=("driving", "parked"),
    ),
    MazdaSensorDescription(
        key="power_status",
        name="Power Status",
        value_fn=lambda cond, vehicle: cond.power_state_label,
        device_class=SensorDeviceClass.ENUM,
        state_class=None,
        native_unit_of_measurement=None,
        icon="mdi:power",
        entity_category=EntityCategory.DIAGNOSTIC,
        options=("off", "accessory", "on"),
    ),
    MazdaSensorDescription(
        key="gear",
        name="Gear",
        value_fn=lambda cond, vehicle: cond.gear,
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
        icon="mdi:car-shift-pattern",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MazdaSensorDescription(
        key="epb_status",
        name="Electronic Parking Brake",
        value_fn=lambda cond, vehicle: cond.epb_status,
        device_class=None,
        state_class=None,
        native_unit_of_measurement=None,
        icon="mdi:car-brake-parking",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MazdaSensorDescription(
        key="last_updated",
        name="Last Updated",
        value_fn=lambda cond, vehicle: (
            datetime.fromtimestamp(cond.last_updated_timestamp, tz=UTC)
            if cond.last_updated_timestamp is not None
            else None
        ),
        device_class=SensorDeviceClass.TIMESTAMP,
        state_class=None,
        native_unit_of_measurement=None,
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)

class MazdaSensor(MazdaBaseSensor):
    """Extended international sensor driven by a description."""

    entity_description: MazdaSensorDescription

    def __init__(
        self,
        coordinator: MazdaDataUpdateCoordinator,
        vehicle: Any,
        description: MazdaSensorDescription,
    ) -> None:
        super().__init__(coordinator, vehicle)
        self.entity_description = description
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_{description.key}"
        self._attr_translation_key = description.key
        if description.device_class is not None:
            self._attr_device_class = description.device_class
        if description.state_class is not None:
            self._attr_state_class = description.state_class
        if description.native_unit_of_measurement is not None:
            self._attr_native_unit_of_measurement = (
                description.native_unit_of_measurement
            )
        if description.icon is not None:
            self._attr_icon = description.icon
        if description.entity_category is not None:
            self._attr_entity_category = description.entity_category
        if description.options is not None:
            self._attr_options = list(description.options)

    @property
    def native_value(self) -> Any:
        """Return the described value."""
        cond = self.coordinator.data.get(self._car_id)
        if not cond:
            return None
        return self.entity_description.value_fn(cond, self.vehicle)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the raw protocol code next to a human-readable state."""
        cond = self.coordinator.data.get(self._car_id)
        if not cond:
            return None
        key = self.entity_description.key
        if key == "charge_status":
            return {"raw_code": cond.battery.charging_status}
        if key == "vehicle_status":
            return {"raw_code": cond.vehicle_status}
        if key == "power_status":
            return {"raw_code": cond.power_status}
        return None


class MazdaPreconditionNextDepartureSensor(MazdaPreconditionEntity, SensorEntity):
    """Next departure of the enabled departure plans."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:car-clock"

    def __init__(self, coordinator, vehicle, preconditioner) -> None:
        """Initialize the next-departure sensor."""
        super().__init__(coordinator, vehicle, preconditioner)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_precondition_next_departure"
        self._attr_translation_key = "precondition_next_departure"

    @property
    def native_value(self) -> datetime | None:
        """Return the next departure."""
        return self.preconditioner.next_departure()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the plan and the last run."""
        slot = self.preconditioner.next_slot()
        return {
            "plan": slot[1].name if slot else None,
            "last_run": self.preconditioner.last_run,
        }


class MazdaPreconditionNextStartSensor(MazdaPreconditionEntity, SensorEntity):
    """Start time of the next automatic preconditioning run."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-start"

    def __init__(self, coordinator, vehicle, preconditioner) -> None:
        """Initialize the next-start sensor."""
        super().__init__(coordinator, vehicle, preconditioner)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_precondition_next_start"
        self._attr_translation_key = "precondition_next_start"

    @property
    def native_value(self) -> datetime | None:
        """Return the next start."""
        return self.preconditioner.next_start()


class MazdaPreconditionForecastSensor(MazdaPreconditionEntity, SensorEntity):
    """Forecast temperature at the next departure."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_icon = "mdi:thermometer"

    def __init__(self, coordinator, vehicle, preconditioner) -> None:
        """Initialize the forecast sensor."""
        super().__init__(coordinator, vehicle, preconditioner)
        self._attr_unique_id = f"{vehicle.vin or vehicle.car_id}_precondition_forecast"
        self._attr_translation_key = "precondition_departure_temperature"

    @property
    def native_value(self) -> float | None:
        """Return the forecast temperature."""
        return self.preconditioner.departure_forecast

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose where the forecast came from."""
        slot = self.preconditioner.next_slot()
        return {
            "forecast_type": self.preconditioner.departure_forecast_type,
            "departure": slot[0].isoformat() if slot else None,
        }
