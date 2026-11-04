# Data models reference

The SDK exposes its data as **Pydantic v2** models with snake_case fields; raw API payloads are
parsed into these models and never returned directly (except where a method documents a `dict`
result). Unknown fields in a response are ignored, and absent fields keep their documented default,
so a partial payload is always a valid model.

All models listed here are importable from `mazda.models`; the top-level `mazda` package
re-exports every one of them except `UserProfile` (see the note in
[Authentication](#1-authentication)).

## Contents

1. [Authentication](#1-authentication)
2. [Vehicles and capabilities](#2-vehicles-and-capabilities)
3. [Telemetry](#3-telemetry)
4. [Commands](#4-commands)
5. [Module constants](#5-module-constants)

## 1. Authentication

### `AuthToken`

Result of a successful login or refresh.

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `access_token` | `str` | required | API bearer token |
| `token_type` | `str` | `"Bearer"` | Token type |
| `expires_in` | `int?` | `None` | Lifetime in seconds when the API reports it; the CMA login response does not fill it |
| `refresh_token` | `str?` | `None` | Refresh token |
| `cac_token` | `str?` | `None` | CAC token of the session |
| `ca_user_id` | `str?` | `None` | CA user id |
| `cac_user_id` | `str?` | `None` | CAC user id |
| `user_id` | `str?` | `None` | Account user id |
| `email_verify` | `bool` | `False` | True while the gateway requires the new-device email verification code |

### `UserProfile`

Account profile placeholder: `user_id` (`str`, required), `phone`, `nickname` and `avatar_url`
(all `str?`, `None`). The current client flows do not return it; it is exported for applications
that persist account metadata. It is importable from `mazda.models` only, not from `mazda`.

## 2. Vehicles and capabilities

### `Vehicle`

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `car_id` | `str` | required | Unique vehicle id used by every call (empty string when the API omits it) |
| `vin` | `str` | required | Vehicle identification number |
| `series_name` | `str?` | `"Mazda"` | Series/model name |
| `series_code` | `str?` | `None` | Series code (for example `CX-6e`) |
| `model_name` | `str?` | `None` | Model name |
| `model_code` | `str?` | `None` | Model code |
| `car_name` | `str?` | `None` | Custom nickname |
| `license_plate` | `str?` | `None` | Plate |
| `thumbnail_url` | `str?` | `None` | Vehicle image URL |
| `protocol_type` | `str?` | `None` | Backend telemetry protocol; `MQTT` marks MQTT-backed vehicles |

### `SeatCapabilities` and `VehicleCapabilities`

`SeatCapabilities` holds `heating` and `ventilation` booleans (default `False`) for one seat
position.

`VehicleCapabilities` is built from the per-vehicle function configuration:

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `raw_codes` | `list[str]` | `[]` | Raw function codes |
| `seats` | `dict[str, SeatCapabilities]` | `{}` | Capabilities per position (`front_left`, `front_right`, `rear_left`, `rear_right`) |
| `has_fuel` | `bool` | `False` | The vehicle declares the `#oilMileage` code (PHEV / range extender) |
| `has_spoiler` | `bool` | `False` | Electric tail wing capability |
| `has_air_purifier` | `bool` | `False` | Air purifier capability |
| `has_air_recirculation` | `bool` | `False` | Air recirculation capability |
| `has_wiper_heating` | `bool` | `False` | Windshield wiper heating capability |
| `has_window_ventilation` | `bool` | `False` | Window ventilation capability |
| `has_power_tailgate` | `bool` | `False` | Automatic tailgate capability |
| `trim_hint` | `"max" \| "pro" \| "unknown"` | `"unknown"` | Trim hint derived from the capabilities, never from telemetry |

`VehicleCapabilities.from_codes(codes)` performs the derivation: seat `heating`/`ventilation` from
the app's `#driverSeatHeat` / `#passengerSeatHeat` / `#LeftRearSeatHeat` / `#RightRearSeatHeat`
and `#…SeatVent` function codes, `has_fuel` from `#oilMileage`, the extended groups from the codes
listed in [Vehicle capabilities](api.md#8-vehicle-capabilities), and `trim_hint` as `max` when a
front seat reports ventilation else `pro` (`from_codes` never produces `unknown`). A `…BT` code
only reports that the car carries the capability, not that the cloud can control it.

### `BatteryPreheatPlan`

The car's own battery preheating plan (`planType` 0), returned by
`get_battery_preheat_plan`:

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `plan_id` | `str?` | `None` | Gateway plan id |
| `plan_type` | `int` | `0` | Plan type; 0 is the battery preheat plan |
| `end_data` | `str?` | `None` | End time as `YYYYmmddHHMMSS` |
| `is_valid` | `bool` | `False` | Enabled state reported by the car |
| `raw` | `dict` | `{}` | Original plan payload |

`BatteryPreheatPlan.from_payload(payload)` parses the raw entry used by the coordinator and the
switch/time entities.

## 3. Telemetry

### `VehicleCondition`

Full telemetry snapshot shared by the REST and MQTT paths.

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `car_id` | `str` | required | Vehicle id |
| `vin` | `str` | required | VIN |
| `total_odometer_km` | `float?` | `None` | Total odometer (km) |
| `mileage_yesterday_km` | `float?` | `None` | Mileage yesterday (km) |
| `trip_mileage_km` | `float?` | `None` | Mileage since the current ignition cycle (km) |
| `speed_kmh` | `float?` | `None` | Speed (km/h) |
| `gear` | `str?` | `None` | Raw gear signal |
| `epb_status` | `int?` | `None` | Raw electronic parking brake status |
| `power_status` | `int?` | `None` | Raw power status |
| `vehicle_status` | `int?` | `None` | Raw vehicle status |
| `vehicle_state_label` | `str?` | `None` | `driving` / `parked` |
| `power_state_label` | `str?` | `None` | `off` / `accessory` / `on` |
| `charge_state_label` | `str?` | `None` | `not_charging`, `ac_connected`, `dc_connected`, `ac_charging`, `dc_charging` or `charge_stopped` |
| `engine_on` | `bool` | `False` | Drivetrain running |
| `connected` | `bool?` | `None` | Cloud connection; `None` when not reported |
| `battery` | `BatteryCondition` | empty | Battery and charging |
| `fuel` | `FuelCondition` | empty | Fuel (PHEV / range extender) |
| `doors` | `DoorsCondition` | empty | Doors, trunk and hood |
| `windows` | `WindowsCondition` | empty | Window positions |
| `seats` | `SeatsCondition` | empty | Seat comfort levels |
| `climate` | `ClimateCondition` | empty | Climate and air quality |
| `tires` | `TiresCondition` | empty | Tire pressure and temperature |
| `lamps` | `LampsCondition` | empty | Exterior lamps |
| `last_updated_timestamp` | `int?` | `None` | Report time, Unix seconds |
| `raw_data` | `dict?` | `None` | REST path: the raw gateway payload. MQTT path: the normalized payload |
| `mqtt_raw_data` | `dict?` | `None` | Original decrypted MQTT parameters (MQTT path only) |

`car_id` and `vin` are required on direct construction; `MazdaClient.parse_condition` always fills
them (the VIN falls back to the `vin` argument and then to `""`).

### `BatteryCondition`

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `soc_percentage` | `int?` (0-100) | `None` | State of charge (%) |
| `remaining_range_km` | `int?` | `None` | Estimated range (km) |
| `charging_status` | `str?` | `None` | Raw charging state (MQTT `0`-`5`, REST `0/4/6/7`) |
| `charger_connected` | `bool?` | `None` | Charging cable plugged in; `None` when not reported |
| `ac_gun_connected` | `bool?` | `None` | AC charging gun connected; `None` when not reported |
| `dc_gun_connected` | `bool?` | `None` | DC charging gun connected; `None` when not reported |
| `charge_current_a` | `float?` | `None` | Charging current (A) |
| `ac_charge_current_a` | `float?` | `None` | AC charging current (A) |
| `dc_charge_current_a` | `float?` | `None` | DC charging current (A) |
| `remaining_charge_time_min` | `int?` | `None` | Remaining charge time (min); the `8191` sentinel becomes `None` |
| `charge_limit_percent` | `int?` (0-100) | `None` | Maximum charge percentage |
| `charge_schedule_enabled` | `bool` | `False` | Charging schedule enabled (`isValid` when present, else both switches `1`) |
| `charge_schedule_end_switch` | `int?` | `None` | Raw plan `endSwitch`, kept for time edits |
| `charge_schedule_start` / `charge_schedule_end` | `str?` | `None` | Schedule window |
| `charge_plan_id` | `str?` | `None` | Raw plan id |
| `charge_plan_type` | `int?` | `None` | Raw plan type |
| `charge_plan_time_format` | `int?` | `None` | Raw plan time format |
| `charge_plan_time_zone` | `str?` | `None` | Raw plan time zone |

A `0`/`1` charging-gun state means "not connected"; higher values mean connected. MQTT snapshots
never carry the charge-plan block, so the `charge_plan_*` fields and the schedule times stay
`None`/unset there. `charge_state_label` uses the CMA `0`-`5` labels for MQTT and the REST
reference's `0/4/6/7` labels (`not_charging`/`completed`/`charging`/`paused`) for REST, falling
back to the CMA labels for the other REST values.

### `FuelCondition`

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `level_percent` | `int?` | `None` | Fuel level (%) |
| `volume_l` | `float?` | `None` | Fuel volume (L) |
| `tank_capacity_l` | `float?` | `None` | Tank capacity (L) |
| `remaining_range_km` | `int?` | `None` | Fuel range (km) |
| `temperature_c` | `float?` | `None` | Fuel temperature (C) |

A BEV reports no fuel block and every field stays `None`.

### `DoorsCondition`

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `locked` | `bool?` | `None` | Doors locked (driver lock preferred, else passenger, else unknown) |
| `driver_locked` / `passenger_locked` | `bool?` | `None` | Individual lock states when reported |
| `driver_door_open`, `passenger_door_open`, `rear_left_door_open`, `rear_right_door_open` | `bool?` | `None` | Open doors; `None` when not reported |
| `trunk_open` / `hood_open` | `bool?` | `None` | Boot / hood; `None` when not reported |

### `WindowsCondition`

`front_left_open`, `front_right_open`, `rear_left_open`, `rear_right_open` (all `bool?`, default
`None`; `None` means the window state was not reported).

### `SeatStatus` and `SeatsCondition`

`SeatStatus` holds `heating_level` and `ventilation_level`, both optional `0-3` levels; an absent
value or the MQTT sleep sentinel stays `None` instead of a made-up zero.
The parser keeps absent or out-of-range values as `None` ("unknown"), so a sleeping seat module
does not publish a made-up level. `SeatsCondition` has the four positions `front_left`,
`front_right`, `rear_left`, `rear_right`.

### `ClimateCondition`

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `power_on` | `bool?` | `None` | AC state; `None` when not reported (unknown, not off) |
| `target_temperature_c` | `float?` | `None` | Target temperature (C) |
| `inside_temperature_c` / `outside_temperature_c` | `float?` | `None` | Cabin / outside temperature (C) |
| `humidity` | `float?` | `None` | Cabin humidity (%) |
| `inside_pm25` | `float?` | `None` | PM2.5 |
| `air_quality_level` | `int?` | `None` | Air quality level |
| `defrost_on` | `bool?` | `None` | Front defrost; `None` when not reported |
| `fan_level` | `int?` | `None` | Fan level |
| `steering_wheel_heater_on` | `bool?` | `None` | Steering wheel heater; `None` when not reported |
| `steering_wheel_heater_level` | `int?` | `None` | Heater level; `None` when not reported |
| `driver_seat_ventilation_level` / `driver_seat_heating_level` | `int` | `0` | Legacy driver-seat levels, retained for compatibility; seat data lives in `SeatsCondition` |

### `TireStatus` and `TiresCondition`

`TireStatus` holds `pressure_bar` (`float?`, converted from the raw kPa), `temperature_c`
(`float?`) and `alarm` (`bool?`, default `None`; true when either the payload's `alarm` or its
`status` is truthy, false when either is explicitly off, unknown when neither is reported).
`TiresCondition` has the four positions `front_left`, `front_right`, `rear_left`, `rear_right`.

### `LampsCondition`

`high_beam`, `low_beam`, `position_lamp`, `front_fog`, `rear_fog`, `left_turn`, `right_turn` (all
`bool?`, default `None`; `None` means the lamp state was not reported).

## 4. Commands

### `CommandResultStatus`

String enum: `pending`, `success`, `already_done`, `failed`.

### `CommandResult`

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `code` | `int?` | `None` | Raw `resultCode` when parsable |
| `status` | `CommandResultStatus` | required | Normalized status |
| `error_message` | `str?` | `None` | Gateway `errorMsg` |
| `raw` | `dict` | `{}` | Original payload |

`CommandResult.from_payload(payload)` classifies absent `resultCode`/`-100` as `pending`,
`0`/`1201` as `success`, `1015` as `already_done` and `-1`/`-2`/unknown/non-numeric as `failed`;
`code` is `None` when `resultCode` is absent or not an integer.

### `RawCommandResult`

Diagnostics result of `send_raw_command`:

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `command_id` | `str` | required | Command id returned by the gateway |
| `result` | `CommandResult?` | `None` | Polled result; `None` when the caller skips waiting |

## 5. Module constants

| Constant | Value | Purpose |
| --- | --- | --- |
| `MQTT_TRIM_MAX` / `MQTT_TRIM_PRO` / `MQTT_TRIM_UNKNOWN` | `"max"` / `"pro"` / `"unknown"` | Capability trim hints |
| `SEAT_HEAT_FUNCTION_CODES` | position to `#…SeatHeat` code | Seat heating capabilities |
| `SEAT_VENT_FUNCTION_CODES` | position to `#…SeatVent` code | Seat ventilation capabilities |

These constants are exported by `mazda.models`. The signing, flash/honk and environment constants
(`SIGNING_POLICY_*`, `FLASH_HONK_*`, `MAZDA_ENVIRONMENTS`) are exported by the top-level `mazda`
package and documented in the [API reference](api.md).
