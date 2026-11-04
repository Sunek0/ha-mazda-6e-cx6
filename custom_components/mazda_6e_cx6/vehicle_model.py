"""Vehicle model helpers shared by the Home Assistant entity platforms."""

from typing import Any

from .mazda import SEAT_HEAT_FUNCTION_CODES, SEAT_VENT_FUNCTION_CODES


def normalize_model(*values: str | None) -> str:
    """Upper-case alphanumerics of the given model fields, for containment checks."""
    return " ".join(
        "".join(
            character for character in (value or "").upper() if character.isalnum()
        )
        for value in values
    ).strip()


def is_bev(vehicle: Any) -> bool:
    """Return whether the vehicle is battery electric (BEV token in its model)."""
    model = normalize_model(
        vehicle.series_name,
        vehicle.series_code,
        vehicle.model_name,
        vehicle.model_code,
    )
    return "BEV" in model


def supports_fuel(vehicle: Any, capabilities: Any) -> bool:
    """Return whether the vehicle has a fuel tank the fuel entities should expose.

    The app requests the fuel section for every vehicle, so the gate is built
    from the function configuration (`#oilMileage`) plus a BEV model exclusion:
    a PHEV reports the code and a BEV carries the `BEV` token, so both known
    drivetrains resolve without knowing the PHEV model code. Missing
    capabilities or model data keeps the fuel entities away.
    """
    if capabilities is None or not getattr(capabilities, "has_fuel", False):
        return False
    return not is_bev(vehicle)


def capability_supports(capabilities: Any, *codes: str) -> bool | None:
    """Return whether a vehicle declares one of the function codes.

    ``None`` means the capabilities are unknown, so callers keep the entity
    instead of hiding it on a transient function-config failure.
    """
    if capabilities is None:
        return None
    raw_codes = getattr(capabilities, "raw_codes", None) or []
    return any(code in raw_codes for code in codes)


def seat_supported(
    capabilities: Any, status: Any, position: str, kind: str
) -> bool | None:
    """Return whether a seat position supports heating or ventilation.

    When the car declares any seat function code, the typed capability decides.
    Cars that declare no seat code at all fall back to the telemetry they report,
    like the live reference: a reported level means the seat exists. ``None``
    keeps the entity when the function configuration could not be fetched.
    """
    if capabilities is None:
        return None
    code_map = (
        SEAT_HEAT_FUNCTION_CODES if kind == "heating" else SEAT_VENT_FUNCTION_CODES
    )
    if any(code in (capabilities.raw_codes or []) for code in code_map.values()):
        seat = (getattr(capabilities, "seats", None) or {}).get(position)
        if seat is None:
            return None
        return bool(getattr(seat, kind, False))
    if status is None:
        return None
    field = "heating_level" if kind == "heating" else "ventilation_level"
    return getattr(getattr(status.seats, position), field) is not None
