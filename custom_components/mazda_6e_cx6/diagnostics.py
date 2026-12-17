"""Diagnostics support for the Mazda 6e & CX-6e integration.

The report is meant to make telemetry discovery possible from Home Assistant
alone: it contains the mapped telemetry, the raw payloads the vehicle sent and
the MQTT parameters no entity consumes yet. Credentials, personal identifiers
and location-like values are redacted.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import (
    CONF_ACCESS_TOKEN,
    CONF_CAC_TOKEN,
    CONF_CONTROL_PIN,
    CONF_DEVICE_ID,
    CONF_EMAIL,
    CONF_PRIVATE_KEY,
    CONF_REFRESH_TOKEN,
    CONF_USER_ID,
)
from .mazda import VehicleCondition
from .mazda.mqtt import unmapped_mqtt_keys
from .mazda.redact import redact_for_log
from .runtime_data import MazdaConfigEntry

TO_REDACT = {
    CONF_ACCESS_TOKEN,
    CONF_CAC_TOKEN,
    CONF_CONTROL_PIN,
    CONF_DEVICE_ID,
    CONF_EMAIL,
    CONF_PRIVATE_KEY,
    CONF_REFRESH_TOKEN,
    CONF_USER_ID,
    "vin",
    "car_id",
    "carId",
    "vehicleId",
    "car_name",
    "carName",
    "nickName",
    "license_plate",
    "licensePlate",
    "plate_number",
    "plateNumber",
    "thumbnail_url",
    "image_url",
    "imgUrl",
    "vehicle_id",
    "vehicle_ids",
    # Location-like keys that must never leave the installation raw.
    "latitude",
    "longitude",
    "lat",
    "lon",
    "lng",
    "gps",
    "position",
    "address",
}


def _vehicle_data(vehicle: Any) -> dict[str, Any]:
    """Serialize one vehicle summary."""
    return {
        "car_id": vehicle.car_id,
        "vin": vehicle.vin,
        "series_name": vehicle.series_name,
        "series_code": vehicle.series_code,
        "model_name": vehicle.model_name,
        "model_code": vehicle.model_code,
        "car_name": vehicle.car_name,
        "license_plate": vehicle.license_plate,
        "thumbnail_url": vehicle.thumbnail_url,
        "protocol_type": vehicle.protocol_type,
    }


def _condition_dump(condition: VehicleCondition) -> dict[str, Any]:
    """Serialize a condition without duplicating the raw payload sections."""
    return condition.model_dump(
        mode="json", exclude={"raw_data", "mqtt_raw_data"}
    )


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MazdaConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a Mazda config entry."""
    coordinator = entry.runtime_data.coordinator
    conditions: dict[str, VehicleCondition] = coordinator.data or {}
    labels = {
        vehicle.car_id: f"vehicle_{index}"
        for index, vehicle in enumerate(coordinator.vehicles)
    }

    capabilities: dict[str, Any] = {}
    for vehicle in coordinator.vehicles:
        vehicle_capabilities = coordinator.vehicle_capabilities(vehicle.car_id)
        capabilities[labels[vehicle.car_id]] = (
            vehicle_capabilities.model_dump(mode="json")
            if vehicle_capabilities is not None
            else None
        )

    def _label(car_id: str) -> str:
        return labels.get(car_id, "vehicle_unknown")

    report = {
        "vehicles": [_vehicle_data(vehicle) for vehicle in coordinator.vehicles],
        "config_entry_data": dict(entry.data),
        "config_entry_options": dict(entry.options),
        "capabilities": capabilities,
        "mapped_telemetry": {
            _label(car_id): _condition_dump(condition)
            for car_id, condition in conditions.items()
        },
        "raw_rest": {
            _label(car_id): redact_for_log(condition.raw_data)
            for car_id, condition in conditions.items()
        },
        "raw_mqtt": {
            _label(car_id): redact_for_log(condition.mqtt_raw_data)
            for car_id, condition in conditions.items()
        },
        "unmapped_mqtt_keys": {
            _label(car_id): sorted(unmapped_mqtt_keys(condition.mqtt_raw_data or {}))
            for car_id, condition in conditions.items()
            if condition.mqtt_raw_data
        },
    }
    report["live_telemetry"] = {
        label: coordinator.live_telemetry_diagnostics(car_id)
        for car_id, label in labels.items()
    }
    return async_redact_data(report, TO_REDACT)
