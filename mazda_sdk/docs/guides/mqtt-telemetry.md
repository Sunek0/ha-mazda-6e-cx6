# MQTT telemetry guide

How to read live state from vehicles that report over MQTT, which client values are required and
which options matter. The protocol-level tables (endpoints, connection options, parameter mapping)
stay in the [MQTT telemetry reference](../reference/mqtt-telemetry.md).

> **Pending live validation.** No Mazda account has been verified against the CA gateway yet. The
> broker identity, topics, `secretKey` handling and parameters come from the shared Changan app
> code recovered for the 1.2.3 app, so treat the whole path below as unproven until one complete
> snapshot has been confirmed with a real account and vehicle.

## 1. Check whether the vehicle needs it

```python
if MazdaClient.is_mqtt_vehicle(vehicle):
    ...  # read over MQTT instead of REST
```

- `protocol_type == "MQTT"`: the REST condition is a stored snapshot rather than a live read
  (shared platform behaviour, pending Mazda confirmation); only the MQTT exchange reflects live
  state.
- Anything else (empty, absent or a different value): use `get_vehicle_condition()` as described in
  the [telemetry guide](telemetry.md).

## 2. Read a live condition

One call performs the whole bootstrap/connect/read/close cycle:

```python
condition = await client.mqtt_condition(vehicle.car_id, vin=vehicle.vin)
print(condition.battery.soc_percentage, condition.doors.locked)
```

`mqtt_condition(vehicle_id, vin=None)` fetches the CA connection configuration and the account MQTT
auth token, connects over TLS, publishes the `loginout` exchange, requests the `car_condition`
properties, decrypts the response and maps the parameters into the same `VehicleCondition` model
used by REST. The decrypted parameters are kept in `condition.mqtt_raw_data`; `condition.raw_data`
holds the normalized payload the shared parser consumes.

## 3. Required client values

| Value | Why |
| --- | --- |
| `access_token` (logged-in session) | The bootstrap requests run with the session headers |
| `user_id` | `get_mqtt_token()` exchanges it for the broker password; missing it raises `MazdaAPIError` |
| `device_id` | Stable client fingerprint, sent in the `getConnConf` body |

A logged-in client already carries all three ([authentication guide](authentication.md)); no extra
configuration is needed for a default setup.

## 4. What the exchange does

The reference has the full step list; in short, `mqtt_condition()` runs one single-use exchange
([details](../reference/mqtt-telemetry.md#4-the-exchange)):

1. `get_mqtt_config(vehicle_id)` reads `mqttConnectionInfos[0]` (with the `appGetCarConfFunc`
   fallback when enabled), and `get_mqtt_token()` returns the account `authToken`.
2. Connect over TLS to the broker with the resolved client id and username and the token as
   password. A non-zero CONNACK reason code invalidates the cached token and raises `MazdaAPIError`.
3. Subscribe with QoS 1 to every non-command topic of the configuration.
4. Publish the `loginout` message; the response carries a `secretKey`.
5. Publish the `car_condition` properties request with the AES-CBC-encrypted payload and decrypt
   the `rs`/`sers` fields of the incoming messages.
6. Accumulate the parameters and return as soon as a `/properties/get/res` message carries more
   than 10 parameters, once the accumulated partial set exceeds 30 parameters after the condition
   request, or at the deadline (`max(timeout, 20)` seconds) with whatever was collected.

A mid-exchange broker failure (`asyncio.TimeoutError`, `EOFError`, `OSError`, `ssl.SSLError`)
surfaces as `MazdaAPIError`, and so does a response without any parameters, so callers can fall back
to the REST condition.

## 5. Options that matter

| Constructor option | Default | When to touch it |
| --- | --- | --- |
| `mqtt_config_fallback` | `True` | Allow the recovered `appGetCarConfFunc` endpoint when `getConnConf` fails |
| `mqtt_token_ttl` | `60.0` | Reuse window of the account MQTT token across several vehicles |
| `mqtt_client_id`, `mqtt_username` | `None` | Override the broker identity resolved from the connection config |
| `mqtt_keepalive` | `60` | Broker drops long idle waits; the SDK sends `PINGREQ` while waiting |
| `mqtt_clean_start` | `True` | MQTT 5.0 clean-start flag, like the app |
| `mqtt_tls_insecure` | `False` | **Diagnostics only**: disables certificate verification and logs a warning |
| `mqtt_connection_factory` | `None` | Injectable transport for tests instead of `asyncio.open_connection` |
| `timeout` | `15.0` | Bounds each bootstrap request, the broker connect and the read deadline (`max(timeout, 20)`) |

Authentication errors and rate limits are never masked by the connection-config fallback; both are
re-raised.

## 6. Reading the result

- The returned `VehicleCondition` is the same model as the REST path, so downstream code does not
  branch on the protocol.
- `condition.mqtt_raw_data` keeps the decrypted parameters and `condition.raw_data` the normalized
  payload; both are diagnostics-only.
- `connectStatus` is forced to `1` by the MQTT mapping, so every MQTT snapshot reports
  `connected = True`.
- The exchange never populates `speed_kmh`, `gear`, `vehicle_status`, the outside temperature,
  `inside_pm25`, the steering-wheel heater, the fuel volume/capacity/temperature, the charge limit
  or the charge-plan block; those fields stay at their model defaults.
- Seat levels follow the **literal** mapping with no sleep-sentinel rule: the raw heating gear
  (0-6) is halved to the app's 0-3 scale and ventilation is passed through as reported, with
  missing or non-positive values becoming `0` after the parse. A `0` therefore means "off or no
  report"; whether a sleeping module reports a sentinel on this platform is pending live
  validation, so callers that keep state should retain the last plausible level when a report
  degrades.
- `chargDeltMins = 8191` means "no remaining-time estimate" and becomes `None`, never a number.

If the MQTT exchange fails but the REST condition is still useful, catch `MazdaAPIError` and fall
back:

```python
try:
    condition = await client.mqtt_condition(vehicle.car_id, vin=vehicle.vin)
except MazdaAPIError:
    condition = await client.get_vehicle_condition(vehicle.car_id, vin=vehicle.vin)
```

## 7. One-shot limitations

- Each one-shot call performs one connection/read/close cycle. Poll at your own cadence.
- The path is read-only: remote commands are always REST calls signed with the login keypair (see
  the [remote commands guide](remote-commands.md)); there is no MQTT command channel in the SDK.
- The broker identity and topics come from the server configuration; the app templates are only a
  fallback.
- The account token is reused within a one-minute window; a CONNACK rejection invalidates the
  cache, and a successful session refresh or a logout drops it, so the next attempt fetches a fresh
  one.
- The CA gateway can reject the account; the call fails and the REST condition remains available.
- Everything on this path is pending live validation with a real Mazda account (see the warning at
  the top).

## 8. Subscribe to European live reports

Use the persistent listener with the `prod_eu` environment after an initial REST read. It
discovers eligibility from the vehicle's advertised cloud configuration, including vehicles that
do not have the one-shot MQTT protocol label. For the duration of a listener, use
`get_vehicle_condition()` for full reads to avoid competing broker sessions.

```python
import asyncio

from mazda import MazdaLiveReport, MazdaLiveStatus


def on_report(car_id: str, report: MazdaLiveReport) -> None:
    apply_fields(car_id, report.fields, report.observed_at)


def on_status(car_id: str, status: MazdaLiveStatus) -> None:
    update_connection_health(car_id, status.state, status.failure)


listener = client.live_telemetry(vehicles, on_report, on_status)
task = asyncio.create_task(listener.run())
try:
    await run_periodic_rest_reconciliation()
finally:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
```

Cancel the task you created so shutdown also works before the listener starts. The example callbacks represent application logic. The SDK calls them on the listener's event loop
and expects them to return promptly. A report contains only observed fields in `fields`, keyed by
tuples such as `("battery", "soc_percentage")`. Use `observed_at` to compare observations in Unix
seconds, with fractional seconds when available. `None` means the report had no usable timestamp.
An online-only report may have an observation time while its vehicle condition's telemetry timestamp
is empty. Reconcile this field independently.

The SDK uses the advertised European telematics unit to bootstrap, shares compatible connections,
validates TLS, and reconnects with fresh broker credentials. The connection status reports whether a
vehicle is connecting, connected, reconnecting, unsupported or stopped, with sanitized failure
categories and received report counters. This subscription implementation uses the community
European MQTT reference and is covered by simulated connection tests.

## Next steps

- [MQTT telemetry reference](../reference/mqtt-telemetry.md): endpoints, options and the full
  parameter mapping.
- [Errors and diagnostics guide](errors-and-diagnostics.md): how MQTT failures surface.
