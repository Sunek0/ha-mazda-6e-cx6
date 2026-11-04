"""Diagnostics services for the Mazda 6e & CX-6e integration."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_DEVICE_ID, ATTR_TEMPERATURE
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN
from .mazda import MazdaError, Vehicle
from .mazda.redact import redact_for_log
from .entity import vehicle_identity
from .precondition import LEAD_MAX, LEAD_MIN, Preconditioner
from .runtime_data import MazdaConfigEntry

SERVICE_SEND_RAW_COMMAND = "send_raw_command"

ATTR_CONTROL = "control"
ATTR_PARAMS = "params"
ATTR_NEEDS_PIN = "needs_pin"

TARGET = {vol.Optional(ATTR_DEVICE_ID): cv.string}
RAW_COMMAND_SCHEMA = vol.Schema(
    {
        **TARGET,
        vol.Required(ATTR_CONTROL): cv.string,
        vol.Optional(ATTR_PARAMS, default={}): vol.Schema({cv.string: object}),
        vol.Optional(ATTR_NEEDS_PIN, default=True): cv.boolean,
    }
)

def _valid_control(control: str) -> bool:
    """Return whether a control name stays inside the control family."""
    control = control.strip("/")
    return bool(control) and all(
        part.isascii()
        and part.replace("-", "").replace("_", "").isalnum()
        for part in control.split("/")
    )


def _loaded_vehicles(
    hass: HomeAssistant,
) -> list[tuple[MazdaConfigEntry, Vehicle]]:
    """Return the (entry, vehicle) pairs of every loaded Mazda entry."""
    result: list[tuple[MazdaConfigEntry, Vehicle]] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        coordinator = entry.runtime_data.coordinator
        result.extend((entry, vehicle) for vehicle in coordinator.vehicles)
    return result


def _identity_for_device(
    hass: HomeAssistant, device_id: str, known_ids: set[str]
) -> str | None:
    """Resolve a vehicle identity from a car device or one of its plan devices."""
    registry = dr.async_get(hass)
    device = registry.async_get(device_id)
    if device is None:
        return None
    for domain, identifier in device.identifiers:
        if domain == DOMAIN and identifier in known_ids:
            return identifier
    parent_id = getattr(device, "via_device_id", None)
    if parent_id:
        parent = registry.async_get(parent_id)
        if parent is not None:
            for domain, identifier in parent.identifiers:
                if domain == DOMAIN and identifier in known_ids:
                    return identifier
    return None


def _resolve_vehicle(
    hass: HomeAssistant, call: ServiceCall
) -> tuple[MazdaConfigEntry, Vehicle]:
    """Resolve the target vehicle by device id or by the only loaded vehicle."""
    vehicles = _loaded_vehicles(hass)
    device_id = call.data.get(ATTR_DEVICE_ID)
    if device_id is None:
        if len(vehicles) == 1:
            return vehicles[0]
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="device_required" if vehicles else "no_vehicle",
        )

    by_identity = {}
    for entry, vehicle in vehicles:
        by_identity[vehicle_identity(vehicle)] = (entry, vehicle)
        by_identity.setdefault(vehicle.car_id, (entry, vehicle))
    identity = _identity_for_device(hass, device_id, set(by_identity))
    if identity in by_identity:
        return by_identity[identity]
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="unknown_device",
    )


async def async_send_raw_command(
    hass: HomeAssistant, call: ServiceCall
) -> dict[str, Any]:
    """Send one signed control command and return the car's answer."""
    entry, vehicle = _resolve_vehicle(hass, call)
    coordinator = entry.runtime_data.coordinator
    if not coordinator.client.private_key_pem:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="no_control",
        )
    if not _valid_control(call.data[ATTR_CONTROL]):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_control",
        )

    try:
        result = await coordinator.client.send_raw_command(
            vehicle.car_id,
            call.data[ATTR_CONTROL],
            dict(call.data.get(ATTR_PARAMS) or {}),
            needs_pin=call.data.get(ATTR_NEEDS_PIN, True),
        )
    except (MazdaError, ValueError) as err:
        return {
            "success": False,
            "error": redact_for_log(str(err)),
            "code": getattr(err, "code", None),
        }

    await coordinator.async_request_refresh()
    payload = result.model_dump(mode="json")
    command_result = payload.get("result") or {}
    status = command_result.get("status")
    success = status in ("success", "already_done")
    response: dict[str, Any] = {
        "success": success,
        "command_id": payload["command_id"],
        "result": redact_for_log(command_result),
    }
    if not success:
        response["error"] = command_result.get("error_message") or f"Command status {status}"
        response["code"] = command_result.get("code")
    return response


def setup_services(hass: HomeAssistant) -> None:
    """Register the integration services once."""

    async def _handle_send_raw_command(call: ServiceCall) -> dict[str, Any]:
        return await async_send_raw_command(hass, call)

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SEND_RAW_COMMAND,
        _handle_send_raw_command,
        schema=RAW_COMMAND_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

SERVICE_START_PRECONDITIONING = "start_preconditioning"
SERVICE_STOP_PRECONDITIONING = "stop_preconditioning"
SERVICE_SKIP_NEXT_DEPARTURE = "skip_next_departure"

ATTR_DURATION = "duration"
ATTR_SEAT_HEAT = "seat_heat"
ATTR_STEERING_WHEEL = "steering_wheel"
ATTR_DEFROST = "defrost"
ATTR_BATTERY = "battery"

START_SCHEMA = vol.Schema(
    {
        **TARGET,
        vol.Optional(ATTR_TEMPERATURE): vol.All(
            vol.Coerce(float), vol.Range(min=16.0, max=30.0)
        ),
        vol.Optional(ATTR_DURATION): vol.All(
            vol.Coerce(int), vol.Range(min=LEAD_MIN, max=LEAD_MAX)
        ),
        vol.Optional(ATTR_SEAT_HEAT): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=3)
        ),
        vol.Optional(ATTR_STEERING_WHEEL): cv.boolean,
        vol.Optional(ATTR_DEFROST): cv.boolean,
        vol.Optional(ATTR_BATTERY): cv.boolean,
    }
)


def _preconditioners(
    hass: HomeAssistant,
) -> dict[str, Preconditioner]:
    """Return the loaded preconditioners keyed by vehicle id."""
    result: dict[str, Preconditioner] = {}
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        coordinator = entry.runtime_data.coordinator
        result.update(coordinator.preconditioners)
    return result


def _resolve_preconditioner(
    hass: HomeAssistant, call: ServiceCall
) -> Preconditioner:
    """Resolve the target preconditioner by device id or the only loaded car."""
    preconditioners = _preconditioners(hass)
    device_id = call.data.get(ATTR_DEVICE_ID)
    if device_id is None:
        if len(preconditioners) == 1:
            return next(iter(preconditioners.values()))
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="device_required" if preconditioners else "no_vehicle",
        )

    identities = {}
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        for vehicle in entry.runtime_data.coordinator.vehicles:
            identities[vehicle_identity(vehicle)] = vehicle.car_id
            identities.setdefault(vehicle.car_id, vehicle.car_id)
    identity = _identity_for_device(hass, device_id, set(identities))
    car_id = identities.get(identity)
    if car_id not in preconditioners:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="unknown_device",
        )
    return preconditioners[car_id]


def setup_preconditioning_services(hass: HomeAssistant) -> None:
    """Register the preconditioning services once."""

    async def _async_start(call: ServiceCall) -> dict[str, Any]:
        preconditioner = _resolve_preconditioner(hass, call)
        failed = await preconditioner.async_start(
            source="service",
            temperature=call.data.get(ATTR_TEMPERATURE),
            duration=call.data.get(ATTR_DURATION),
            seat_heat=call.data.get(ATTR_SEAT_HEAT),
            steering_wheel=call.data.get(ATTR_STEERING_WHEEL),
            defrost=call.data.get(ATTR_DEFROST),
            battery=call.data.get(ATTR_BATTERY),
        )
        return {"failed": failed}

    async def _async_stop(call: ServiceCall) -> dict[str, Any]:
        failed = await _resolve_preconditioner(hass, call).async_stop(
            source="service"
        )
        return {"failed": failed}

    async def _async_skip(call: ServiceCall) -> None:
        await _resolve_preconditioner(hass, call).async_skip_next(
            source="service"
        )

    hass.services.async_register(
        DOMAIN,
        SERVICE_START_PRECONDITIONING,
        _async_start,
        schema=START_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_STOP_PRECONDITIONING,
        _async_stop,
        schema=vol.Schema(TARGET),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SKIP_NEXT_DEPARTURE,
        _async_skip,
        schema=vol.Schema(TARGET),
    )
