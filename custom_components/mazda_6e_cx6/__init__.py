"""Component for the Mazda 6e & CX-6e integration."""

import logging
import secrets
from contextlib import suppress
from datetime import timedelta
from typing import Any

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .charging import ChargingSessionManager
from .mazda import MazdaClient
from .precondition import Preconditioner, plans_from_entry
from .services import setup_preconditioning_services, setup_services
from .const import (
    DOMAIN,
    CONF_COUNTRY,
    CONF_EMAIL,
    CONF_ACCESS_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_CAC_TOKEN,
    CONF_PRIVATE_KEY,
    CONF_PUBLIC_KEY,
    CONF_CONTROL_PIN,
    CONF_DEVICE_ID,
    CONF_VEHICLE_ID,
    CONF_VEHICLE_IDS,
    CONF_USER_ID,
    CONF_OS_VERSION,
    CONF_ENVIRONMENT,
    CONF_SCAN_INTERVAL,
    CONF_ENABLE_API_LOGGING,
    CONF_CLIENT_PROFILE,
    CLIENT_PROFILE_REFERENCE,
    CONFIG_ENTRY_VERSION,
    SUBENTRY_PLAN,
    DEFAULT_COUNTRY,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    MIN_SCAN_INTERVAL,
    MAX_SCAN_INTERVAL,
    DEFAULT_OS_VERSION,
    DEFAULT_ENVIRONMENT,
)
from .coordinator import MazdaDataUpdateCoordinator
from .entity import mqtt_controls_enabled, vehicle_display_name
from .runtime_data import MazdaConfigEntry, MazdaRuntimeData

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration services once."""
    setup_services(hass)
    setup_preconditioning_services(hass)
    return True


def _charging_store(hass: HomeAssistant, entry: MazdaConfigEntry) -> Store:
    """Return the per-entry store of the charging-session tracker."""
    return Store(hass, 1, f"{DOMAIN}.charging.{entry.entry_id}")


def _build_client(hass: HomeAssistant, entry: MazdaConfigEntry) -> MazdaClient:
    """Build the Mazda API client for the entry.

    The client shares Home Assistant's HTTP session; the SDK keeps an injected
    client open and leaves closing it to Home Assistant.
    """
    client = MazdaClient(
        country=entry.data.get(CONF_COUNTRY) or DEFAULT_COUNTRY,
        os_version=entry.options.get(CONF_OS_VERSION, DEFAULT_OS_VERSION),
        environment=entry.options.get(CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT),
        enable_api_logging=bool(entry.options.get(CONF_ENABLE_API_LOGGING, False)),
        httpx_client=get_async_client(hass),
        client_profile=entry.options.get(
            CONF_CLIENT_PROFILE, CLIENT_PROFILE_REFERENCE
        ),
        device_name="Home Assistant",
    )
    access_token = entry.data.get(CONF_ACCESS_TOKEN)
    if not access_token:
        raise ConfigEntryAuthFailed(
            "The stored Mazda session has no access token; sign in again"
        )
    client.access_token = access_token
    client.refresh_token = entry.data.get(CONF_REFRESH_TOKEN) or None
    client.cac_token = entry.data.get(CONF_CAC_TOKEN) or None
    client.user_id = entry.data.get(CONF_USER_ID) or None
    private_key = entry.data.get(CONF_PRIVATE_KEY) or None
    if private_key:
        try:
            client.set_login_keypair(
                private_key, entry.data.get(CONF_PUBLIC_KEY) or None
            )
        except (ValueError, TypeError) as err:
            _LOGGER.warning(
                "Mazda entry %s stores an unusable login private key (%s); "
                "command signing stays disabled until the next login",
                entry.entry_id,
                err,
            )
            client.private_key_pem = private_key
    client.control_pin = (
        entry.options.get(CONF_CONTROL_PIN)
        or entry.data.get(CONF_CONTROL_PIN)
        or None
    )
    client.device_id = entry.data.get(CONF_DEVICE_ID) or client.device_id
    return client


def _platforms(entry: MazdaConfigEntry) -> list[Platform]:
    """Return the entity platforms for an entry."""
    platforms = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.IMAGE]
    if entry.data.get(CONF_PRIVATE_KEY):
        platforms.extend(
            [
                Platform.CLIMATE,
                Platform.LOCK,
                Platform.COVER,
                Platform.BUTTON,
                Platform.NUMBER,
                Platform.SWITCH,
                Platform.TIME,
                Platform.SELECT,
            ]
        )
    return platforms


async def async_migrate_entry(
    hass: HomeAssistant, entry: MazdaConfigEntry
) -> bool:
    """Migrate an entry from the car-id/seconds era to account-level identity."""
    if entry.version >= CONFIG_ENTRY_VERSION:
        return True
    if entry.version != 1:
        return False

    options = dict(entry.options)
    interval = options.get(CONF_SCAN_INTERVAL)
    if interval is not None:
        try:
            seconds = float(interval)
        except (TypeError, ValueError):
            seconds = float(DEFAULT_SCAN_INTERVAL_SECONDS)
        options[CONF_SCAN_INTERVAL] = max(
            MIN_SCAN_INTERVAL, min(MAX_SCAN_INTERVAL, round(seconds / 60))
        )

    unique_id = entry.unique_id
    email = str(entry.data.get(CONF_EMAIL) or "").strip().lower()
    if email and unique_id != email:
        taken = any(
            other.entry_id != entry.entry_id and other.unique_id == email
            for other in hass.config_entries.async_entries(DOMAIN)
        )
        if not taken:
            unique_id = email

    hass.config_entries.async_update_entry(
        entry,
        options=options,
        unique_id=unique_id,
        title=email or entry.title,
        version=CONFIG_ENTRY_VERSION,
    )
    _LOGGER.debug(
        "Migrated Mazda entry %s to version %s (unique id %s)",
        entry.entry_id,
        CONFIG_ENTRY_VERSION,
        unique_id,
    )
    return True


def _registry_devices(
    registry: Any, identifiers: set[tuple[str, str]]
) -> list[Any]:
    """Return devices for identifiers, preferring the plural registry lookup."""
    getter = getattr(registry, "async_get_devices", None)
    if getter is not None:
        return list(getter(identifiers=identifiers))
    device = registry.async_get_device(identifiers=identifiers)
    return [] if device is None else [device]


async def _async_migrate_registry(
    hass: HomeAssistant, entry: MazdaConfigEntry, vehicles: list[Any]
) -> None:
    """Move devices and entities from car-id identity to VIN identity in place."""
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    for vehicle in vehicles:
        old_id = vehicle.car_id
        new_id = vehicle.vin or old_id
        if not old_id:
            continue

        car_devices = _registry_devices(
            device_registry, {(DOMAIN, old_id)}
        )
        car_device = next(
            (
                device
                for device in car_devices
                if entry.entry_id in device.config_entries
            ),
            car_devices[0] if car_devices else None,
        )
        if car_device is not None:
            conflicts = [
                device
                for device in _registry_devices(
                    device_registry, {(DOMAIN, new_id)}
                )
                if device.id != car_device.id
            ]
            if not conflicts:
                device_registry.async_update_device(
                    car_device.id,
                    new_identifiers={(DOMAIN, new_id)},
                    name=vehicle_display_name(vehicle),
                    serial_number=vehicle.vin or None,
                )
            else:
                _LOGGER.warning(
                    "Could not migrate Mazda car device %s to VIN %s: identifier already in use",
                    car_device.id,
                    new_id,
                )

        prefix = f"{old_id}_"
        for device in dr.async_entries_for_config_entry(
            device_registry, entry.entry_id
        ):
            new_identifiers = set()
            changed = False
            for domain, identifier in device.identifiers:
                if domain == DOMAIN and identifier.startswith(prefix):
                    suffix = identifier[len(prefix) :]
                    new_identifiers.add((DOMAIN, f"{new_id}_{suffix}"))
                    changed = True
                else:
                    new_identifiers.add((domain, identifier))
            if not changed:
                continue
            new_domain_ids = {
                identifier
                for identifier in new_identifiers
                if identifier[0] == DOMAIN and identifier not in device.identifiers
            }
            conflicts = (
                [
                    candidate
                    for candidate in _registry_devices(
                        device_registry, new_domain_ids
                    )
                    if candidate.id != device.id
                ]
                if new_domain_ids
                else []
            )
            if conflicts:
                _LOGGER.warning(
                    "Could not migrate Mazda plan device %s to VIN %s: identifier already in use",
                    device.id,
                    new_id,
                )
                continue
            subentry_id = next(
                (
                    identifier[len(prefix) :]
                    for domain, identifier in device.identifiers
                    if domain == DOMAIN and identifier.startswith(prefix)
                ),
                None,
            )
            subentry = entry.subentries.get(subentry_id) if subentry_id else None
            name = (
                f"{vehicle_display_name(vehicle)} {subentry.title}"
                if subentry is not None
                else device.name
            )
            device_registry.async_update_device(
                device.id,
                new_identifiers=new_identifiers,
                name=name,
            )

        entity_prefix = f"mazda_{old_id}_"
        for entity in er.async_entries_for_config_entry(
            entity_registry, entry.entry_id
        ):
            if not entity.unique_id.startswith(entity_prefix):
                continue
            new_unique_id = f"{new_id}_{entity.unique_id[len(entity_prefix):]}"
            try:
                entity_registry.async_update_entity(
                    entity.entity_id, new_unique_id=new_unique_id
                )
            except ValueError:
                _LOGGER.warning(
                    "Could not migrate Mazda entity %s to unique id %s: already in use",
                    entity.entity_id,
                    new_unique_id,
                )


async def async_setup_entry(hass: HomeAssistant, entry: MazdaConfigEntry) -> bool:
    """Set up Mazda 6e & CX-6e from a config entry."""
    data_updates = dict(entry.data)
    if not data_updates.get(CONF_DEVICE_ID):
        data_updates[CONF_DEVICE_ID] = secrets.token_hex(16)
    if not data_updates.get(CONF_PUBLIC_KEY):
        private_key = data_updates.get(CONF_PRIVATE_KEY)
        if private_key:
            try:
                data_updates[CONF_PUBLIC_KEY] = (
                    MazdaClient.public_key_body_from_private(private_key)
                )
            except (ValueError, TypeError) as err:
                _LOGGER.warning(
                    "Could not derive the login public key stored in Mazda "
                    "entry %s: %s",
                    entry.entry_id,
                    err,
                )
    if data_updates != entry.data:
        hass.config_entries.async_update_entry(entry, data=data_updates)

    client = _build_client(hass, entry)
    coordinator = None
    runtime_attached = False
    platforms_started = False
    try:
        coordinator = MazdaDataUpdateCoordinator(
            hass,
            entry,
            client,
            update_interval=timedelta(
                minutes=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        )

        charging = ChargingSessionManager(_charging_store(hass, entry))
        await charging.async_load()
        coordinator.charging = charging

        # Fetch initial data
        await coordinator.async_config_entry_first_refresh()
        await _async_migrate_registry(hass, entry, coordinator.vehicles)
        vehicle_ids = [vehicle.car_id for vehicle in coordinator.vehicles]
        if list(entry.data.get(CONF_VEHICLE_IDS) or []) != vehicle_ids:
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_VEHICLE_IDS: vehicle_ids}
            )
        if entry.data.get(CONF_PRIVATE_KEY):
            for vehicle in coordinator.vehicles:
                if coordinator.vehicle_uses_mqtt(
                    vehicle.car_id
                ) and not mqtt_controls_enabled(coordinator):
                    continue
                preconditioner = Preconditioner(
                    hass,
                    coordinator,
                    vehicle.car_id,
                    lambda vid=vehicle.car_id: plans_from_entry(entry, vid),
                )
                coordinator.preconditioners[vehicle.car_id] = preconditioner
                await preconditioner.async_load()
        coordinator.plan_titles = _plan_titles(entry)

        entry.runtime_data = MazdaRuntimeData(
            client=client,
            coordinator=coordinator,
            charging=charging,
        )
        runtime_attached = True

        platforms = _platforms(entry)
        _LOGGER.debug(
            "Mazda setting up platforms: %s", [platform.value for platform in platforms]
        )
        platforms_started = True
        await hass.config_entries.async_forward_entry_setups(entry, platforms)
        coordinator.start_live_telemetry()
    except BaseException:
        if platforms_started:
            with suppress(Exception):
                await hass.config_entries.async_unload_platforms(entry, platforms)
        if coordinator is not None:
            await coordinator.async_shutdown()
            for preconditioner in coordinator.preconditioners.values():
                with suppress(Exception):
                    await preconditioner.async_unload()
        if runtime_attached:
            del entry.runtime_data
        await client.close()
        raise

    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))

    return True


def _plan_titles(entry: MazdaConfigEntry) -> dict[str, str]:
    """Return the departure-plan subentry titles."""
    return {
        subentry_id: subentry.title
        for subentry_id, subentry in entry.subentries.items()
        if subentry.subentry_type == SUBENTRY_PLAN
    }


async def _async_entry_updated(
    hass: HomeAssistant, entry: MazdaConfigEntry
) -> None:
    """Re-plan after a departure plan or profile change."""
    coordinator = entry.runtime_data.coordinator
    if _plan_titles(entry) != coordinator.plan_titles:
        # A plan was added, removed or renamed: its entities and device change.
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return
    for preconditioner in coordinator.preconditioners.values():
        preconditioner.async_plans_changed()


async def async_unload_entry(hass: HomeAssistant, entry: MazdaConfigEntry) -> bool:
    """Unload a config entry."""
    for preconditioner in entry.runtime_data.coordinator.preconditioners.values():
        await preconditioner.async_unload()
    unload_ok = await hass.config_entries.async_unload_platforms(entry, _platforms(entry))

    if unload_ok:
        await entry.runtime_data.coordinator.async_shutdown()
        await entry.runtime_data.client.close()

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: MazdaConfigEntry) -> None:
    """Log out the session before removing the entry.

    Best-effort: the logout and the client teardown are wrapped so a network
    or configuration failure is only logged and never blocks the removal.
    """
    await _charging_store(hass, entry).async_remove()
    runtime = getattr(entry, "runtime_data", None)
    vehicle_ids = list(entry.data.get(CONF_VEHICLE_IDS) or [])
    if not vehicle_ids and runtime is not None:
        vehicle_ids = [vehicle.car_id for vehicle in runtime.coordinator.vehicles]
    if not vehicle_ids and entry.data.get(CONF_VEHICLE_ID):
        vehicle_ids = [entry.data[CONF_VEHICLE_ID]]
    if not vehicle_ids and entry.data.get(CONF_ACCESS_TOKEN):
        client = None
        try:
            client = _build_client(hass, entry)
            vehicle_ids = [vehicle.car_id for vehicle in await client.get_vehicles()]
        except Exception as err:  # noqa: BLE001 - best-effort cleanup
            _LOGGER.debug(
                "Could not enumerate vehicles for Mazda store cleanup: %s", err
            )
        finally:
            if client is not None:
                try:
                    await client.close()
                except Exception:  # noqa: BLE001 - best-effort cleanup
                    pass
    for vehicle_id in vehicle_ids:
        await Store(
            hass, 1, f"{DOMAIN}.{entry.entry_id}.{vehicle_id}.precondition"
        ).async_remove()
    if not entry.data.get(CONF_ACCESS_TOKEN):
        return

    client = None
    try:
        client = _build_client(hass, entry)
        await client.logout()
    except Exception as err:
        _LOGGER.warning("Mazda logout on entry removal failed: %s", err)
    finally:
        if client is not None:
            try:
                await client.close()
            except Exception as err:
                _LOGGER.warning("Mazda client close on entry removal failed: %s", err)
