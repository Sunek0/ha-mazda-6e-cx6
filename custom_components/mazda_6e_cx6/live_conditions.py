"""Reconcile live vehicle reports with the REST condition."""

from collections.abc import Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from .mazda import VehicleCondition
from .mazda.mqtt import observation_millis

FieldPath = tuple[str, ...]
_METADATA = {"car_id", "vin", "raw_data", "mqtt_raw_data", "last_updated_timestamp"}
_ODOMETER = ("total_odometer_km",)
_ODOMETER_RESET_RATIO = 0.9


def keep_previous_odometer(
    previous: float | None,
    current: float | None,
    previous_at: float | None,
    observed_at: float | None,
) -> bool:
    """Filter precision dips and reject stale drops while allowing a reset."""
    if previous is None:
        return False
    if current is None:
        return True
    if current >= previous:
        return False
    if observed_at is not None and previous_at is not None and observed_at < previous_at:
        return True
    return current >= _ODOMETER_RESET_RATIO * previous


def _observations(
    data: dict[str, Any], prefix: FieldPath = ()
) -> Iterator[tuple[FieldPath, Any]]:
    """Yield real values, including explicit zero and false."""
    for name, value in data.items():
        path = (*prefix, name)
        if isinstance(value, dict):
            yield from _observations(value, path)
        elif value is not None:
            yield path, value


def _set_field(data: dict[str, Any], path: FieldPath, value: Any) -> None:
    for name in path[:-1]:
        child = data.get(name)
        if child is None:
            child = data[name] = {}
        data = child
    data[path[-1]] = value


@dataclass(frozen=True)
class _LiveValue:
    value: Any
    observed_at: float | None
    received_at: float


class LiveConditions:
    """Hold observations independently of displayed and optimistic state."""

    def __init__(self) -> None:
        self._rest: dict[str, Any] | None = None
        self._rest_times: dict[FieldPath, float] = {}
        self._live: dict[FieldPath, _LiveValue] = {}
        self._undated: dict[FieldPath, _LiveValue] = {}
        self._live_times: dict[FieldPath, float] = {}
        self._last_updated: int | None = None

    def _note_telemetry_time(self, observed_at: float | None) -> None:
        if observed_at is not None:
            timestamp = int(observed_at)
            if self._last_updated is None or timestamp > self._last_updated:
                self._last_updated = timestamp

    def observe_rest(
        self, condition: VehicleCondition, requested_at: float
    ) -> set[FieldPath]:
        """Store REST observations and reconcile covered live fields."""
        raw = condition.raw_data or {}
        status = raw.get("vehicleStatus") or {}
        raw_time = raw.get("lastUpdatedAt")
        if raw_time is None and isinstance(status, dict):
            raw_time = status.get("lastUpdatedAt")
        millis = observation_millis(raw_time)
        observed_at = millis / 1000 if millis is not None else condition.last_updated_timestamp
        if self._rest is None:
            self._rest = condition.model_dump()
        else:
            for name in _METADATA:
                self._rest[name] = getattr(condition, name)

        values = condition.model_dump(exclude=_METADATA, exclude_unset=True)
        if (
            condition.raw_data is not None and condition.power_status is None
            and (not isinstance(status, dict) or status.get("engineSts") is None)
        ):
            values.pop("engine_on", None)
        accepted: set[FieldPath] = set()
        for path, value in _observations(values):
            last_rest = self._rest_times.get(path)
            if observed_at is not None and last_rest is not None and observed_at < last_rest:
                continue
            pending = self._live.get(path)
            if path == _ODOMETER:
                previous = pending.value if pending is not None else self._rest.get(path[0])
                previous_at = pending.observed_at if pending is not None else last_rest
                if keep_previous_odometer(previous, value, previous_at, observed_at):
                    continue
            if observed_at is not None:
                self._rest_times[path] = observed_at
            _set_field(self._rest, path, value)
            if (
                pending is not None and observed_at is not None
                and pending.observed_at is not None and observed_at >= pending.observed_at
            ):
                del self._live[path]
            undated = self._undated.get(path)
            if undated is not None and requested_at >= undated.received_at:
                del self._undated[path]
            if path not in self._live and path not in self._undated:
                accepted.add(path)
        self._note_telemetry_time(observed_at)
        return accepted

    def observe_live(
        self,
        fields: Mapping[FieldPath, Any],
        observed_at: float | None,
        received_at: float,
    ) -> set[FieldPath]:
        """Apply an incremental live report and return its accepted fields."""
        accepted: set[FieldPath] = set()
        for path, value in fields.items():
            if value is None or path[0] in _METADATA:
                continue
            last_rest = self._rest_times.get(path)
            if path == _ODOMETER:
                current = self._live.get(path)
                previous = current.value if current is not None else (self._rest or {}).get(path[0])
                previous_at = current.observed_at if current is not None else last_rest
                if keep_previous_odometer(previous, value, previous_at, observed_at):
                    continue
            field = _LiveValue(value, observed_at, received_at)
            if observed_at is not None:
                last_live = self._live_times.get(path)
                if (last_rest is not None and observed_at < last_rest) or (
                    last_live is not None and observed_at < last_live
                ):
                    continue
                self._live_times[path] = observed_at
                self._live[path] = field
                self._undated.pop(path, None)
            else:
                self._undated[path] = field
            accepted.add(path)
            if path != ("connected",):
                self._note_telemetry_time(observed_at)
        return accepted

    def expire(self, now: float, interval: float) -> bool:
        """Remove temporary values whose observation time is unknown."""
        remaining = {
            path: field
            for path, field in self._undated.items()
            if field.received_at + interval > now
        }
        changed = len(remaining) != len(self._undated)
        self._undated = remaining
        return changed

    @property
    def oldest_undated_receipt(self) -> float | None:
        return min(
            (field.received_at for field in self._undated.values()),
            default=None,
        )

    def condition(self) -> VehicleCondition | None:
        """Return a fresh condition to which the coordinator can apply holds."""
        if self._rest is None:
            return None
        values = deepcopy(self._rest)
        for observations in (self._live, self._undated):
            for path, field in observations.items():
                _set_field(values, path, field.value)
        values["last_updated_timestamp"] = self._last_updated
        return VehicleCondition.model_validate(values)
