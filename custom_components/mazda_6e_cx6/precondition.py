# Copyright (c) 2025-2026 the mazda6e_homeassistant contributors.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Pre-conditioning: heat or cool the car before departure.

One ``Preconditioner`` per car keeps a profile (seat heating, steering wheel
heating, defrost, battery preheating, lead time) and runs it ``lead``
minutes before the next departure of its departure plans. Departure plans
are config subentries (name, time, weekdays, temperature, on/off, frost
protection), so users add as many as they need from the integration page.
The same profile can be started from outside through the
``mazda_6e_cx6.start_preconditioning`` service.

Settings are kept in Home Assistant, not on the car, so the plans work
without any app-side schedule.

Based on ``custom_components/mazda6e/precondition.py`` from
https://github.com/ghostsailorgit/mazda6e_homeassistant 0.9.3
(Apache-2.0). Modified for this integration: Mazda SDK command calls,
``BatteryPreheatPlan``, the integration domain and the event name.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import (
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .mazda import BatteryPreheatPlan, MazdaError
from .const import (
    DOMAIN,
    FROST_BELOW_DEFAULT,
    PLAN_ENABLED,
    PLAN_FROST,
    PLAN_FROST_BELOW,
    PLAN_TEMPERATURE,
    PLAN_TIME,
    PLAN_VEHICLE,
    PLAN_WEEKDAYS,
    SUBENTRY_PLAN,
)

if TYPE_CHECKING:
    from .coordinator import MazdaDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

EVENT_PRECONDITIONING = "mazda_preconditioning"

LEAD_MIN, LEAD_MAX = 5, 30
CLIMATE_MIN_TEMP, CLIMATE_MAX_TEMP = 16.0, 30.0

# How often the forecast for the next departure is fetched again, and how far
# the closest forecast hour may lie from the departure to still count.
FORECAST_REFRESH = timedelta(minutes=30)
FORECAST_MAX_GAP = timedelta(minutes=90)
STORAGE_VERSION = 1

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "lead": 15,
    "temperature": 21.0,
    "seat_heat": 0,
    "steering_wheel": False,
    "defrost": False,
    "battery": False,
    "skip": None,  # ISO departure the user chose to skip
    "weather_entity": None,  # weather.* entity used to gate the schedule; None = always run
    "cold_below": 10.0,  # only auto-run if the forecast at departure is below this (°C)
}

NO_WEATHER_ENTITY = "none"


def parse_time(value: str) -> time:
    hour, minute = value.split(":")[:2]
    return time(int(hour), int(minute))


@dataclass(frozen=True)
class DeparturePlan:
    """One departure plan of a car, from a config subentry."""

    plan_id: str
    name: str
    time: time
    weekdays: frozenset[str]
    temperature: float
    enabled: bool
    frost: bool = False
    frost_below: float = FROST_BELOW_DEFAULT


def plans_from_entry(entry: ConfigEntry, vehicle_id: str) -> list[DeparturePlan]:
    """The departure plans of one car, earliest departure time first."""
    plans = [
        DeparturePlan(
            plan_id=subentry.subentry_id,
            name=subentry.title,
            time=parse_time(subentry.data[PLAN_TIME]),
            weekdays=frozenset(subentry.data[PLAN_WEEKDAYS]),
            temperature=float(subentry.data[PLAN_TEMPERATURE]),
            enabled=bool(subentry.data[PLAN_ENABLED]),
            frost=bool(subentry.data.get(PLAN_FROST, False)),
            frost_below=float(subentry.data.get(PLAN_FROST_BELOW, FROST_BELOW_DEFAULT)),
        )
        for subentry in entry.subentries.values()
        if subentry.subentry_type == SUBENTRY_PLAN and subentry.data.get(PLAN_VEHICLE) == vehicle_id
    ]
    return sorted(plans, key=lambda plan: plan.time)


class Preconditioner:
    """Profile, departure plans and execution for one car."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: MazdaDataUpdateCoordinator,
        vehicle_id: str,
        plans: Callable[[], list[DeparturePlan]],
    ) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.vehicle_id = vehicle_id
        self._plans = plans
        entry_id = coordinator.entry.entry_id
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.{vehicle_id}.precondition"
        )
        self.settings: dict[str, Any] = deepcopy(DEFAULTS)
        self._unsub_timer: CALLBACK_TYPE | None = None
        self._listeners: list[Callable[[], None]] = []
        self.last_run: dict[str, Any] | None = None
        self._running = asyncio.Lock()
        self._scheduled: tuple[datetime, DeparturePlan] | None = None
        self._unsub_forecast: CALLBACK_TYPE | None = None
        self._unsub_weather: CALLBACK_TYPE | None = None
        self._weather_tracked: str | None = None
        # Forecast temperature (°C) at the next departure and whether it came from
        # the "hourly" forecast or, for departures beyond it, the "daily" low.
        self.departure_forecast: float | None = None
        self.departure_forecast_type: str | None = None

    # ------------------------------------------------------------ settings

    def _normalize_settings(self) -> None:
        """Clamp persisted values to the ranges the entities expose."""
        try:
            lead = int(self.settings["lead"])
        except (TypeError, ValueError):
            lead = DEFAULTS["lead"]
        self.settings["lead"] = max(LEAD_MIN, min(LEAD_MAX, lead))
        try:
            temperature = float(self.settings["temperature"])
        except (TypeError, ValueError):
            temperature = DEFAULTS["temperature"]
        self.settings["temperature"] = max(
            CLIMATE_MIN_TEMP, min(CLIMATE_MAX_TEMP, temperature)
        )
        try:
            seat_heat = int(self.settings["seat_heat"])
        except (TypeError, ValueError):
            seat_heat = DEFAULTS["seat_heat"]
        self.settings["seat_heat"] = max(0, min(3, seat_heat))

    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        for key, value in stored.items():
            if key in DEFAULTS:
                self.settings[key] = value
        self._normalize_settings()
        self._unsub_forecast = async_track_time_interval(
            self.hass, self._async_forecast_interval, FORECAST_REFRESH
        )
        self._schedule()

    async def async_update(
        self, *, schedule: bool = True, **changes: Any
    ) -> None:
        for key, value in changes.items():
            if key not in DEFAULTS:
                raise ValueError(f"Unknown setting {key}")
            self.settings[key] = value
        self._normalize_settings()
        await self._store.async_save(self.settings)
        if schedule:
            self._schedule()

    @callback
    def async_plans_changed(self) -> None:
        """A departure plan was switched or edited; plan again."""
        self._schedule()

    @callback
    def async_add_listener(self, update: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(update)

        def remove() -> None:
            self._listeners.remove(update)

        return remove

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    # ------------------------------------------------------------ planning

    def next_slot(
        self, now: datetime | None = None, *, include_skipped: bool = False
    ) -> tuple[datetime, DeparturePlan] | None:
        """Next departure (and its plan) whose start time still lies in the future."""
        if not self.settings["enabled"]:
            return None
        now = now or dt_util.now()
        lead = timedelta(minutes=self.settings["lead"])
        plans = [plan for plan in self._plans() if plan.enabled]
        for offset in range(8):
            date = (now + timedelta(days=offset)).date()
            weekday = WEEKDAYS[date.weekday()]
            for plan in plans:  # earliest time first
                if weekday not in plan.weekdays:
                    continue
                departure = datetime.combine(date, plan.time, tzinfo=now.tzinfo)
                if departure - lead <= now:
                    continue
                if not include_skipped and self.settings["skip"] == departure.isoformat():
                    continue
                return departure, plan
        return None

    def next_departure(self, now: datetime | None = None, *, include_skipped: bool = False) -> datetime | None:
        slot = self.next_slot(now, include_skipped=include_skipped)
        return slot[0] if slot else None

    def next_start(self, now: datetime | None = None) -> datetime | None:
        departure = self.next_departure(now)
        if departure is None:
            return None
        return departure - timedelta(minutes=self.settings["lead"])

    @callback
    def _schedule(self) -> None:
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None
        self._scheduled = self.next_slot()
        departure = self._scheduled[0] if self._scheduled else None
        if departure is not None:
            start = departure - timedelta(minutes=self.settings["lead"])
            self._unsub_timer = async_track_point_in_time(self.hass, self._async_timer, start)
        self._sync_battery_plan(departure)
        self._track_weather()
        self._refresh_forecast()
        self._notify()

    @callback
    def _track_weather(self) -> None:
        """Fetch the forecast again whenever the weather entity changes.

        Covers a weather integration that is set up after this one (forecast
        not yet available at start) and picks up new forecasts right away.
        """
        entity_id = self.settings.get("weather_entity") or None
        if entity_id == self._weather_tracked:
            return
        if self._unsub_weather:
            self._unsub_weather()
            self._unsub_weather = None
        self._weather_tracked = entity_id
        if entity_id:
            self._unsub_weather = async_track_state_change_event(
                self.hass, entity_id, self._async_weather_changed
            )

    @callback
    def _async_weather_changed(self, _event: Event[EventStateChangedData]) -> None:
        self._refresh_forecast()

    @callback
    def _async_forecast_interval(self, _now: datetime) -> None:
        self._refresh_forecast()

    @callback
    def _refresh_forecast(self) -> None:
        """Fetch the forecast temperature for the next departure in the background."""
        departure = self._scheduled[0] if self._scheduled else None
        entity_id = self.settings.get("weather_entity")
        if departure is None or not entity_id or self.hass.states.get(entity_id) is None:
            # No weather entity (yet): _track_weather fetches once it appears.
            self._set_departure_forecast(None, None)
            return

        async def refresh() -> None:
            forecast_type = "hourly"
            temperature = await self._async_forecast_temperature(entity_id, departure)
            if temperature is None:
                forecast_type = "daily"
                temperature = await self._async_daily_low(entity_id, departure)
            current = self._scheduled[0] if self._scheduled else None
            if current != departure or self.settings.get("weather_entity") != entity_id:
                return  # plans changed meanwhile; a newer refresh is on its way
            self._set_departure_forecast(temperature, forecast_type if temperature is not None else None)

        self.hass.async_create_background_task(refresh(), f"{DOMAIN} departure forecast")

    async def _async_timer(self, _now: datetime) -> None:
        self._unsub_timer = None
        if self._scheduled is None:
            return
        departure, plan = self._scheduled
        entity_id = self.settings.get("weather_entity")
        temperature = None
        if entity_id:
            temperature = await self._async_forecast_temperature(
                entity_id, departure
            )
            if temperature is None:
                temperature = await self._async_daily_low(entity_id, departure)
        if not self._should_preheat(temperature):
            self._record("skipped", "schedule", departure, [], plan=plan.name)
            self._schedule()
            return
        frost = await self._frost_protection(plan, departure, temperature)
        extras = {"steering_wheel": True, "defrost": True} if frost else {}
        await self.async_start(
            source="schedule",
            departure=departure,
            plan=plan.name,
            frost=frost,
            # The battery plan was already moved when planning; rewriting it
            # here would push it to the next departure while it is warming.
            battery=False,
            temperature=plan.temperature,
            **extras,
        )
        self._schedule()

    def _should_preheat(self, temperature: float | None) -> bool:
        """Whether the weather gate allows the scheduled run to go ahead.

        No weather entity configured -> always run (old behaviour). A forecast
        that could not be read (service error, no data for that time) also
        lets the run go ahead, so a temporary weather-integration hiccup never
        silently skips pre-conditioning.
        """
        threshold = self.settings.get("cold_below")
        if not self.settings.get("weather_entity") or threshold is None or temperature is None:
            return True
        return temperature < threshold

    async def _frost_protection(
        self, plan: DeparturePlan, departure: datetime, temperature: float | None
    ) -> bool:
        """Whether the plan's frost protection adds defrost and steering wheel heating.

        Needs a weather entity. ``temperature`` is the hourly forecast at the
        departure; without it the day's low is used. If no forecast can be read
        at all, frost protection runs: better a defrosted windscreen too much
        than one to scrape.
        """
        entity_id = self.settings.get("weather_entity")
        if not plan.frost or not entity_id:
            return False
        if temperature is None:
            temperature = await self._async_daily_low(entity_id, departure)
        if temperature is None:
            return True
        return temperature <= plan.frost_below

    @callback
    def _set_departure_forecast(self, temperature: float | None, forecast_type: str | None) -> None:
        if (temperature, forecast_type) != (self.departure_forecast, self.departure_forecast_type):
            self.departure_forecast, self.departure_forecast_type = temperature, forecast_type
            self._notify()

    async def _async_forecast(self, entity_id: str, forecast_type: str) -> list[dict[str, Any]]:
        """Forecast entries of one type; empty if the weather entity cannot deliver it."""
        try:
            response = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"type": forecast_type},
                target={"entity_id": entity_id},
                blocking=True,
                return_response=True,
            )
        except Exception:  # noqa: BLE001 - a weather hiccup must not break the schedule loop
            _LOGGER.warning("Could not fetch %s forecast from %s", forecast_type, entity_id, exc_info=True)
            return []
        return ((response or {}).get(entity_id) or {}).get("forecast") or []

    async def _async_daily_low(self, entity_id: str, when: datetime) -> float | None:
        """Lowest forecast temperature of the departure day (daily forecast)."""
        day = dt_util.as_local(when).date()
        lows: list[float] = []
        for entry in await self._async_forecast(entity_id, "daily"):
            start = dt_util.parse_datetime(str(entry.get("datetime") or ""))
            if start is None:
                continue
            if start.tzinfo is None:
                start = start.replace(tzinfo=when.tzinfo)
            if dt_util.as_local(start).date() != day:
                continue
            temperature = entry.get("templow")
            if temperature is None:
                temperature = entry.get("temperature")
            if temperature is not None:
                lows.append(float(temperature))
        return min(lows) if lows else None

    async def _async_forecast_temperature(self, entity_id: str, when: datetime) -> float | None:
        """Forecast temperature closest to ``when`` from an hourly forecast."""
        forecast = await self._async_forecast(entity_id, "hourly")
        candidates = []
        for entry in forecast:
            start = dt_util.parse_datetime(str(entry.get("datetime") or ""))
            if start is None:
                continue
            if start.tzinfo is None:
                start = start.replace(tzinfo=when.tzinfo)
            candidates.append((start, entry))
        if not candidates:
            return None
        closest_start, closest = min(
            candidates,
            key=lambda item: abs((item[0] - when).total_seconds()),
        )
        if abs(closest_start - when) > FORECAST_MAX_GAP:
            return None  # departure lies beyond the forecast
        temperature = closest.get("temperature")
        return float(temperature) if temperature is not None else None

    @callback
    def _sync_battery_plan(self, departure: datetime | None) -> None:
        """Keep the car's own battery preheat plan on the next departure.

        The battery needs more time than the cabin, so the car does this with
        its plan; we only move the plan's end time to our next departure.
        """
        plan = self._battery_plan()
        if plan is None or not self.settings["battery"] or departure is None:
            return
        end = departure.strftime("%Y%m%d%H%M%S")
        if plan.end_data == end and plan.is_valid:
            return

        async def sync() -> None:
            try:
                await self._async_set_battery_plan(plan, end)
            except (MazdaError, ValueError, TypeError) as err:
                _LOGGER.warning("Could not move battery preheating to %s: %s", departure, err)

        self.hass.async_create_background_task(sync(), f"{DOMAIN} battery preheat sync")

    async def async_skip_next(self, source: str = "button") -> None:
        """Skip the next departure and record the action."""
        slot = self.next_slot()
        if slot is not None:
            departure, plan = slot
            await self.async_update(skip=departure.isoformat())
            self._record("skipped", source, departure, [], plan=plan.name)

    def skipped_departure(self, now: datetime | None = None) -> datetime | None:
        """The departure the user chose to skip, if it still lies ahead."""
        skipped = dt_util.parse_datetime(self.settings["skip"] or "")
        if skipped is None or skipped <= (now or dt_util.now()):
            return None
        return skipped

    async def async_clear_skip(
        self, plan_id: str | None = None, *, schedule: bool = True
    ) -> None:
        """Run the skipped departure after all.

        With ``plan_id`` only if the skipped departure belongs to that plan
        (same weekday and time), so switching one plan on does not undo a
        skip of another.
        """
        skipped = self.skipped_departure()
        if skipped is None:
            return
        if plan_id is not None:
            plan = next((p for p in self._plans() if p.plan_id == plan_id), None)
            local = dt_util.as_local(skipped)
            if (
                plan is None
                or WEEKDAYS[local.weekday()] not in plan.weekdays
                or local.time().replace(second=0, microsecond=0) != plan.time
            ):
                return
        await self.async_update(skip=None, schedule=schedule)

    async def async_unload(self) -> None:
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None
        if self._unsub_forecast:
            self._unsub_forecast()
            self._unsub_forecast = None
        if self._unsub_weather:
            self._unsub_weather()
            self._unsub_weather = None
            self._weather_tracked = None

    # ----------------------------------------------------------- execution

    async def async_start(
        self,
        *,
        source: str,
        departure: datetime | None = None,
        plan: str | None = None,
        frost: bool | None = None,
        **overrides: Any,
    ) -> list[str]:
        """Run the profile now. ``overrides`` replace single profile values.

        Returns the steps that failed; every step is tried even if one fails.
        """
        profile = {**self.settings, **{k: v for k, v in overrides.items() if v is not None}}
        duration = int(profile.get("duration") or profile["lead"])
        duration = max(LEAD_MIN, min(LEAD_MAX, duration))
        departure = departure or dt_util.now() + timedelta(minutes=duration)
        temperature = min(CLIMATE_MAX_TEMP, max(CLIMATE_MIN_TEMP, float(profile["temperature"])))
        client = self.coordinator.client
        vid = self.vehicle_id

        steps: list[tuple[str, Callable[[], Any]]] = [
            (
                "climate",
                lambda: client.control_air_conditioner(
                    vid,
                    True,
                    temperature,
                    run_time=duration,
                    wind_mode=None,
                ),
            ),
        ]
        if int(profile["seat_heat"]):
            level = int(profile["seat_heat"])
            steps.append(
                (
                    "seat_heat",
                    lambda: client.control_seats_heat(
                        vid, master_switch=1, master_level=level
                    ),
                )
            )
        if profile["steering_wheel"]:
            steps.append(
                ("steering_wheel", lambda: client.control_steering_wheel_heat(vid, True))
            )
        if profile["defrost"]:
            steps.append(("defrost", lambda: client.control_defrost(vid, True)))
        battery_plan = self._battery_plan()
        if profile["battery"] and battery_plan is not None:
            end = departure.strftime("%Y%m%d%H%M%S")
            steps.append(
                ("battery", lambda: self._async_set_battery_plan(battery_plan, end))
            )

        failed = await self._async_run(steps)
        self._record("started", source, departure, failed, plan=plan, frost=frost)
        await self.coordinator.async_request_refresh()
        return failed

    async def async_stop(self, *, source: str) -> list[str]:
        """Switch off everything the profile may have switched on."""
        client = self.coordinator.client
        vid = self.vehicle_id
        data = (self.coordinator.data or {}).get(vid)
        temperature = (
            data.climate.target_temperature_c if data else None
        ) or 21.0
        steps: list[tuple[str, Callable[[], Any]]] = [
            (
                "climate",
                lambda: client.control_air_conditioner(vid, False, temperature),
            ),
        ]
        if self.settings["seat_heat"] or (
            data and data.seats.front_left.heating_level
        ):
            steps.append(
                ("seat_heat", lambda: client.control_seats_heat(vid, master_switch=0))
            )
        if self.settings["steering_wheel"] or (
            data and data.climate.steering_wheel_heater_on
        ):
            steps.append(
                (
                    "steering_wheel",
                    lambda: client.control_steering_wheel_heat(vid, False),
                )
            )
        if self.settings["defrost"] or (data and data.climate.defrost_on):
            steps.append(("defrost", lambda: client.control_defrost(vid, False)))
        failed = await self._async_run(steps)
        scheduled = self._scheduled
        self._record(
            "stopped",
            source,
            scheduled[0] if scheduled else None,
            failed,
            plan=scheduled[1].name if scheduled else None,
        )
        await self.coordinator.async_request_refresh()
        return failed

    def _battery_plan(self) -> BatteryPreheatPlan | None:
        return self.coordinator.battery_preheat_plan(self.vehicle_id)

    async def _async_set_battery_plan(
        self, plan: BatteryPreheatPlan, end: str
    ) -> None:
        """Move the car's battery plan to ``end`` and enable it."""
        if plan.end_data == end and plan.is_valid:
            return
        if plan.plan_id is None:
            raise ValueError("Battery preheat plan has no id")
        client = self.coordinator.client
        await client.control_heating_plan_update(
            self.vehicle_id, plan.plan_id, end, plan_type=plan.plan_type
        )
        if not plan.is_valid:
            await client.control_heating_plan_availability(
                self.vehicle_id, plan.plan_id, True
            )
        plan.end_data = end
        plan.is_valid = True

    async def _async_run(self, steps: list[tuple[str, Callable[[], Any]]]) -> list[str]:
        failed = []
        async with self._running:
            for name, run in steps:
                try:
                    await run()
                except Exception as err:  # noqa: BLE001 - keep the other steps going
                    _LOGGER.warning("Pre-conditioning step %s failed: %s", name, err)
                    failed.append(name)
        return failed

    @callback
    def _record(
        self,
        action: str,
        source: str,
        departure: datetime | None,
        failed: list[str],
        *,
        plan: str | None = None,
        frost: bool | None = None,
    ) -> None:
        self.last_run = {
            "action": action,
            "source": source,
            "time": dt_util.now().isoformat(),
            "departure": departure.isoformat() if departure else None,
            "plan": plan,
            "frost_protection": frost,
            "failed": failed,
        }
        self.hass.bus.async_fire(
            EVENT_PRECONDITIONING,
            {"vehicle_id": self.vehicle_id, **self.last_run},
        )
        self._notify()
