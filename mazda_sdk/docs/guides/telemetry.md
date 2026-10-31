# Telemetry guide

How to list an account's vehicles, read their condition, learn what each car supports, read the
stored plans and pick the right telemetry path. Everything here assumes a logged-in `MazdaClient`
(see the [authentication guide](authentication.md)).

> Field-level mapping and unknown-value semantics live in the
> [REST telemetry section](../reference/api.md#7-telemetry) and the
> [models reference](../reference/models.md). The `cma-app-gw` gateway is pending validation with a
> real Mazda account: only the `condition/v2` route exists in the app, and the response block names
> are assumed to match the Changan shape (*unverified* with a real payload).

## 1. List the vehicles

```python
vehicles = await client.get_vehicles()
for vehicle in vehicles:
    print(vehicle.car_id, vehicle.series_name, vehicle.vin, vehicle.protocol_type)
```

Every `Vehicle` carries the ids used by the rest of the API (`car_id`, `vin`), the model identity
(`series_name`, `series_code`, `model_name`, `model_code`), the account nickname (`car_name`), the
plate (`license_plate`), a thumbnail URL and `protocol_type`, which decides how telemetry is read
(see [step 3](#3-choose-the-telemetry-path)).

## 2. Read a condition over REST

```python
condition = await client.get_vehicle_condition(vehicle.car_id, vin=vehicle.vin)
print(
    condition.battery.soc_percentage,
    condition.battery.remaining_range_km,
    condition.total_odometer_km,
    condition.doors.locked,
)
```

- The SDK requests the app's condition sections (seats, doors, climate, charge, lamps, windows,
  tires, vehicle status, fuel) and maps the response into `VehicleCondition`.
- The request body carries the app's `vechileCriteria` typo and `vehicleId`; the response shape is
  recovered, so treat the first live check as a validation step.
- A partial payload is valid: absent groups stay at their defaults (`None`, `False` or `0`), so
  check for `None` when a field matters.
- `condition.raw_data` keeps the untouched payload for diagnostics.
- To map a raw payload you already have (for example one captured from the app), use
  `client.parse_condition(raw, vehicle_id, vin=vehicle.vin)`.

Units and semantics per field are in the [models reference](../reference/models.md); the mapping
from wire names is in the [reference table](../reference/api.md#7-telemetry).

## 3. Choose the telemetry path

Some vehicles do not refresh their REST condition — it is a stored snapshot (shared platform
behaviour, pending Mazda confirmation). The API tells you through `protocol_type`:

```python
if MazdaClient.is_mqtt_vehicle(vehicle):
    ...  # live snapshot over MQTT
else:
    ...  # REST condition
```

| `protocol_type` | Telemetry path |
| --- | --- |
| `MQTT` | Single-use MQTT exchange; see the [MQTT guide](mqtt-telemetry.md) |
| empty, absent or anything else | REST condition, as in step 2 |

Sending commands works the same way for every protocol (see the
[remote commands guide](remote-commands.md)).

## 4. Discover what the car supports

```python
capabilities = await client.get_vehicle_capabilities(vehicle.car_id, vin=vehicle.vin)
if capabilities is None:
    ...  # unavailable for this vehicle or region
else:
    print(capabilities.trim_hint, capabilities.has_fuel, capabilities.seats)
```

`get_vehicle_capabilities()` reads the per-vehicle function configuration the app uses to decide
which controls to offer. It is **non-fatal**: authentication failures, rate limits and unavailable
endpoints return `None` instead of raising, and the request body candidates (`carId`, then
`vehicleId`, then `vin`) are tried in order because the app builder is VMP-extracted. The returned
`VehicleCapabilities` exposes the raw function codes (`raw_codes`), per-seat heating and ventilation
(`seats`), `has_fuel` (derived from the `#oilMileage` code) and `trim_hint` (`max` or `pro`;
`from_codes` never produces `unknown`).

A `…BT` code means the app drives that feature through the Bluetooth key only: the flag reports
that the car carries the capability, not that the cloud can control it.

## 5. Read the stored plans

```python
departures = await client.get_departure_plans(vehicle.car_id)
heatings = await client.get_heating_plans(vehicle.car_id)
for plan in departures:
    print(plan)
```

Both calls return the raw plan entries the gateway stores, as `list[dict]`, or `[]` when there are
none. The bodies ship as `{vehicleId}` because the app builders are VMP-extracted (*unverified*);
the entries have no typed model yet. The charge schedule is part of the condition snapshot
(`battery.charge_schedule_*`, `battery.charge_plan_*`), and writing plans is done with the
`control_*_plan_*` commands (see the [remote commands guide](remote-commands.md#3-send-a-command));
the reference tables are in the [plans section](../reference/api.md#9-plans).

## 6. Freshness and unknown values

- `condition.last_updated_timestamp` is the report time in Unix seconds; treat a snapshot as stale
  when it does not move.
- Comfort states are tri-state where the payload reports them: `climate.power_on` is `None` when
  the report omits it, which means **unknown**, not off. `connected` is also `None` when
  `connectStatus` is absent.
- The seat mapping applies **no sleep-sentinel rule**: the parser reads `heatStatus` (falling back
  to `level`) and `ventStatus` and reports missing or non-positive values as `0`. A `0` therefore
  means "off or no report" rather than a verified off state, and there is no `None` ("unknown")
  representation for a seat level in this port. Keep the last plausible level in your application
  when a report degrades.
- `battery.charger_connected` is `True` when `chargeStatus` is present and not `0`; otherwise the
  gun state counts: `0` or `1` (or an absent value) means not connected, higher values mean
  connected (a charging AC gun reports `3`).
- Mileage and charge fields follow the same rule: a missing or invalid value is `None` (or a model
  default), not an error. A BEV reports no fuel block, so every `fuel.*` field stays `None`.

## Next steps

- [MQTT guide](mqtt-telemetry.md): read live state from MQTT-backed vehicles.
- [Remote commands guide](remote-commands.md): act on the vehicle.
- [Errors and diagnostics guide](errors-and-diagnostics.md): handle failures and log safely.
