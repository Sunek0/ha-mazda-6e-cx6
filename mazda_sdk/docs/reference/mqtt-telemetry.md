# MQTT telemetry reference

Vehicles whose API reports `protocolType: MQTT` do not refresh their state over REST: the app
keeps a foreground MQTT session with the CA gateway, and the SDK replicates the same one-shot
exchange to fetch a live condition. For those vehicles the REST condition is a stored snapshot
rather than a live read (shared platform behaviour, pending Mazda confirmation), so the MQTT path
is the one that reflects live state; callers fall back to `get_vehicle_condition()` when the
exchange fails.

> **Pending live validation.** No Mazda account has been verified against the CA gateway yet. The
> endpoints, broker identity, topics, `secretKey` handling and parameters below come from the
> shared Changan app code recovered for the 1.2.3 app and must be confirmed with a real Mazda
> account and vehicle. Treat the whole path as unproven.

## Contents

1. [Which vehicles report over MQTT](#1-which-vehicles-report-over-mqtt)
2. [Bootstrap on the CA gateway](#2-bootstrap-on-the-ca-gateway)
3. [Connection options](#3-connection-options)
4. [The exchange](#4-the-exchange)
5. [Parameter mapping](#5-parameter-mapping)
6. [Unknown and absent values](#6-unknown-and-absent-values)
7. [Methods](#7-methods)
8. [Limitations](#8-limitations)

## 1. Which vehicles report over MQTT

The routing flag is the vehicle's `protocol_type`: `MazdaClient.is_mqtt_vehicle(vehicle)` is a
static helper that returns `True` only when it equals `MQTT` (case-insensitive). A vehicle with
an empty, absent or different `protocol_type` reports over REST; use
`get_vehicle_condition(vehicle_id)` for it. The live condition entry point for MQTT vehicles is
`mqtt_condition(vehicle_id, vin=None)`; see [Methods](#7-methods).

## 2. Bootstrap on the CA gateway

The CA host (`ca_base_url`, see [Environments](api.md#2-environments)) serves the connection
configuration and the MQTT password. All requests are POST with the same session headers and
`authorization` as the CMA gateway.

| Method | Endpoint | Body | Response |
| --- | --- | --- | --- |
| `get_mqtt_config(vehicle_id)` | `/user-apigw/vot-connect-conf-center/api/device/getConnConf` | `deviceId`, `carId`, `deviceType: 1`, `confTimestamp: 0`, `deviceTimestamp` (ms) | `mqttConnectionInfos[0]` with the broker URL/port and the topic maps |
| `get_mqtt_token(force=False)` | `/user-apigw/vot-connect-auth-center/api/auth/getAuthTokenByUserId` | `userId` | `authToken`, used as the MQTT password |

Fallback (recovered from the 1.2.3 app; on by default):

- If `getConnConf` fails with a non-authentication, non-rate-limit `MazdaAPIError` and
  `mqtt_config_fallback=True`, the SDK retries
  `/user-apigw/vot-connect-conf-center/api/device/appGetCarConfFunc` with the same body.

Authentication errors and rate limits are never masked by the fallback; both are re-raised.
`get_mqtt_token()` requires `user_id` and raises `MazdaAPIError` without it. The account-level
token is cached within `mqtt_token_ttl` (one minute by default), so a refresh cycle with several
vehicles asks the CA gateway once; a rejected broker connection invalidates the cache. The
per-vehicle connection configuration is cached within `mqtt_config_ttl` (660 s by default) and is
cleared on logout, failed fetch or a rejected CONNACK, so a normal polling cycle does not ask
`getConnConf` again.

## 3. Connection options

| Constructor option | Default | Purpose |
| --- | --- | --- |
| `mqtt_config_fallback` | `True` | Allow the connection-config fallback endpoint |
| `mqtt_config_ttl` | `660.0` | Reuse window of the per-vehicle connection configuration, in seconds |
| `mqtt_token_ttl` | `60.0` | Reuse window of the account MQTT auth token, in seconds |
| `mqtt_client_id` | `None` | Override the MQTT client id; otherwise resolved from the connection config with a fallback to the login DID |
| `mqtt_username` | `None` | Override the MQTT username; otherwise resolved from the connection config with a fallback to the login DID |
| `mqtt_keepalive` | `60` | Keepalive seconds (`PINGREQ` is sent while waiting) |
| `mqtt_clean_start` | `True` | MQTT 5.0 clean-start flag |
| `mqtt_tls_insecure` | `False` | Disables TLS certificate and hostname verification (diagnostic; logs a warning on every connection) |
| `mqtt_connection_factory` | `None` | Injectable transport for tests instead of `asyncio.open_connection` |

TLS uses `ssl.create_default_context()` by default. The SDK speaks MQTT 5.0 (protocol level 5)
with an empty properties block.

The broker address comes from the configuration
(`mqttConnectionInfos[0].clusterInfos[0].brokerUrl`, with `ssl://` stripped, and `brokerPort`,
default `8883`); the topics are resolved from the configuration maps (`topicInfos`,
`pubTopicMap`/`subTopicMap`/`allSubTopics`, `topicToMsgtype`), with the app templates
(`$vdp/<did>/client/loginout`, `$vdp/<did>/server/loginout`, `$vdp/<did>/<did>/server/event`)
as the fallback when the configuration omits the login or event topics. Command topics
(`/commands/`, `/set/`, `/client/action` and the app `msgType` command values) are excluded.
Only topics the configuration marks as subscriptions are subscribed: a publish topic such as
`events/down` is never added, because the broker rejects it as not authorized. The SUBACK is
parsed as MQTT 5 (properties before reason codes) and a failed reason code raises
`MazdaAPIError` before the login exchange. Malformed or non-object PUBLISH payloads are skipped.

## 4. The exchange

`mqtt_condition(vehicle_id, vin=None)` runs one connection/read/close cycle:

1. Fetch the connection configuration and the account MQTT auth token.
2. Connect over TLS to the broker with the resolved client id and username and the auth token as
   password. A non-zero CONNACK reason code invalidates the cached token and raises
   `MazdaAPIError` with the MQTT 5.0 reason description.
3. Subscribe with QoS 1 to every non-command topic of the configuration (the login and event
   topics are added when the configuration omits them).
4. Publish the `loginout` message with the `ReqPayLoad` envelope (`did`, `r`, `v`, `mt`, `e`,
   `z`, `tf`, `dt`, `sers` and a `b` object with the known `vin`/`sc`/`mc`/`uid`/`cid`/`ruid`
   identifiers).
5. The response carries a `secretKey`. Publish the `car_condition` properties request, with the
   `sers` payload AES-CBC encrypted (key = `secretKey`, IV = MD5 of the request id) over
   `base64 + gzip + JSON`.
6. Decrypt the `rs`/`sers` fields of the incoming messages and accumulate the parameters of the
   `car_condition`, `BDC_Service`, `BMS_Service`, `OBC_Service` and `THU_Service` services (an
   item without a `service_code` is merged too).
7. Send `PINGREQ` when the keepalive expires while waiting, and `DISCONNECT` (reason code `0`)
   before closing.

The exchange returns as soon as a `/properties/get/res` message carries more than 10 parameters,
or once the accumulated partial set exceeds 30 parameters after the condition request, or at the
deadline (`max(timeout, 20)` seconds) with whatever was collected. The raw decrypted parameters
are kept in `VehicleCondition.mqtt_raw_data`; `raw_data` holds the normalized payload that the
shared parser ([Telemetry](api.md#7-telemetry)) maps into the model.

A mid-exchange broker failure (`asyncio.TimeoutError`, `EOFError`, `OSError`, `ssl.SSLError`)
surfaces as `MazdaAPIError` so callers can fall back to the REST condition; a response without
parameters also raises `MazdaAPIError`.

## 5. Parameter mapping

`normalize_mqtt_params()` translates the MQTT parameter names into the normalized condition shape
of the shared Changan app code, ported into `mazda/mqtt.py`; the tables in
[REST telemetry](api.md#7-telemetry) then apply unchanged.

| MQTT parameter | Normalized field | Model property |
| --- | --- | --- |
| `lastUpdatedTime`, `lastUpdatedAt`, `latestDate` | `lastUpdatedAt` | `last_updated_timestamp` (Unix seconds) |
| `soc`, `socDsp`, `remainPower` | `vehicleStatus.soc` | `battery.soc_percentage` |
| `remainedPowerMile`, `totalResidualMileage` | `vehicleStatus.drvMileage` | `battery.remaining_range_km` |
| `totalOdometer` | `vehicleStatus.totalMileage` | `total_odometer_km` |
| `totalMeterYesterday` | `vehicleStatus.totalMeterYesterday` | `mileage_yesterday_km` |
| `igniteCumulativeMileage` | `vehicleStatus.igniteCumulativeMileage` | `trip_mileage_km` |
| `engineStatus` | `vehicleStatus.engineSts` (fallback for `engine_on`) | `engine_on` |
| `powerStatusFeedBack` | `vehicleStatus.powerStatus` (preferred for `engine_on` on a BEV) | `power_status` |
| `electronichandbrakeStatus` | `vehicleStatus.epbSts` | `epb_status` |
| (forced to `1` by the mapping) | `vehicleStatus.connectStatus` | `connected = True` |
| `vehicleTemperature` | `hvac.insideTemp` (×10) | `climate.inside_temperature_c` |
| `innerHumidity` | `hvac.insideHumidity` (raw tenths) | `climate.humidity` |
| `airConditioningSetTemperature` | `hvac.remoteTemp` (×10) | `climate.target_temperature_c` |
| `airStatus` | `hvac.acStatus` | `climate.power_on` |
| `frontDefrostStatus` | `hvac.defrostStatus` | `climate.defrost_on` |
| `airPurifierStatus` | `hvac.insideAirQualityLevel` | `climate.air_quality_level` |
| `airConditioningHairRatings` | `hvac.fanLevel` | `climate.fan_level` |
| `ChrgSts` | `charge.chargeStatus` (`0` not charging, `1` AC connected, `2` DC connected, `3` AC charging, `4` DC charging, `5` charge stopped with the cable connected) | `battery.charging_status` |
| `acChargeGunConnectionState` | `charge.acChargeGunConnectStatus` (tri-state; state `0` ignores the raw field) | `battery.ac_gun_connected` |
| `dcDhargeGunConnectionState` (app typo), `dcChargeGunConnectionState` | `charge.dcChargeGunConnectStatus` (tri-state; state `0` ignores the raw field) | `battery.dc_gun_connected` |
| `acChargeGunConnectionState`, `dcDhargeGunConnectionState` (app typo), `dcChargeGunConnectionState` | `charge.chargeConStatus` (resolved from the state, or either gun in the raw fallback) | `battery.charger_connected` |
| `BattACChrgInCurr`, `battACChrgInCurr` | `charge.acChargeCurrent` (magnitude, `<= 600 A`) | `battery.ac_charge_current_a` |
| `BattDCChrgInCurr`, `battDCChrgInCurr` | `charge.dcChargeCurrent` (magnitude, `<= 600 A`) | `battery.dc_charge_current_a` |
| `BattACChrgInCurr` (else `BattDCChrgInCurr`) | `charge.chargeCurrent` (the active mode's current; magnitude) | `battery.charge_current_a` |
| `chargDeltMins` | `charge.remainChargeTime` (`8191` sentinel to unknown) | `battery.remaining_charge_time_min` |
| `remainingFuel` | `fuel.leftPercent` | `fuel.level_percent` |
| `remainedOilMile` | `fuel.remainingRange` | `fuel.remaining_range_km` |
| `driverDoor`, `passengerDoor`, `leftRearDoor`, `rightRearDoor` | `door.doors[0..3]` | `doors.*_door_open` |
| `trunk` | `door.trunk` | `doors.trunk_open` |
| `hood`, `hoodStatus` | `door.hood` | `doors.hood_open` |
| `driverDoorLock`, `passengerDoorLock` | `door.driverLock`, `door.passengerLock` | `doors.locked`, `doors.driver_locked`, `doors.passenger_locked` |
| `diverWindow` (app typo), `passengerWindow`, `leftRearWindow`, `rightRearWindow` | `window.windows[0..3]` | `windows.*_open` |
| `highBeam`, `lowBeam`, `positionLamp`, `frontFoglamp`, `rearFoglamp`, `turnLndicatorLeft` (app typo), `turnLndicatorRight` | `lamp.*` | `lamps.*` |
| `lfTyrePressure`, `rfTyrePressure`, `lrTyrePressure`, `rrTyrePressure` | `tire.*.pressure` (kPa) | `tires.*.pressure_bar` (kPa / 100) |
| `leftFrontTireTemperature`, `rightFrontTireTemperature`, `leftRearTireTemperature`, `rightRearTireTemperature` | `tire.*.temperature` | `tires.*.temperature_c` |
| `lfPressureWarning`, `rfPressureWarning`, `lrPressureWarning`, `rrPressureWarning` | `tire.*.alarm` | `tires.*.alarm` |
| `driverSeatHeatStatus` / `driverSeatAirStatus` | `seat.leftFront.heatStatus` (raw 0-6, halved) / `ventStatus` | `seats.front_left.heating_level` / `ventilation_level` |
| `passengerSeatHeatStatus` / `passengerSeatAirStatus` | `seat.rightFront.*` | `seats.front_right.*` |
| `leftBackSeatHeatStatus` / `leftBackSeatVentilateStatus` | `seat.leftBack.*` | `seats.rear_left.*` |
| `rightBackSeatHeatStatus` / `rightBackSeatVentilateStatus` | `seat.rightBack.*` | `seats.rear_right.*` |

Notes:

- The exchange never populates `speed_kmh`, `gear`, `vehicle_status`, the outside temperature,
  `inside_pm25`, the steering-wheel heater, the fuel volume/capacity/temperature, the charge
  limit or the charge-plan block; those fields stay at their model defaults on an MQTT snapshot
  (see the [models reference](models.md)).
- `ChrgSts` drives the charging state: only `3` and `4` are charging. State `0` means no gun is
  connected and ignores the raw AC/DC fields, which can stay stale; state `5` means the cable is
  still connected but the charge is stopped, with the DC field selecting the DC gun and the AC gun
  assumed otherwise. An absent or unrecognized state uses the conservative raw-code fallback
  (`0`/`1` not connected, higher values connected).
- `charge.chargeCurrent` is the current of the active mode, not simply the first present field;
  the dedicated `ac_charge_current_a` / `dc_charge_current_a` fields carry their own values. A
  reading is exposed as its magnitude when `abs(value) <= 600 A`; `2538` and `-2538` are dropped.
- `innerHumidity` keeps the raw fixed-point value (0-1000 tenths of a percent) in the normalized
  payload; `parse_condition()` converts it to percent exactly once.
- Every parameter not listed above is currently unmapped. Debug logging of unmapped keys is
  available through `logging.getLogger("mazda_sdk")` at `DEBUG` level.

## 6. Unknown and absent values

- An absent parameter becomes `None` in the normalized payload; the shared parser then
  materializes it as the model default. `climate.power_on` and `connected` stay `None` ("not
  reported") only when their normalized input is absent; the web of booleans defaults to
  `False` and the numeric fields to `None` or `0`.
- `connectStatus` is forced to `1` by the mapping, so every MQTT snapshot reports
  `connected = True`.
- `chargDeltMins = 8191` means "no remaining-time estimate" and becomes `None`, never a number.
- This port applies no sleep-sentinel or range rule to the seat levels: the raw heating gear
  (0-6) is halved to the app's 0-3 scale and ventilation is passed through as reported, with
  absent values becoming `0` after the parse. Out-of-range values are treated literally; whether
  a sleeping module reports a sentinel on this platform is pending live validation. Callers that
  keep state should retain the last plausible level when a report degrades.
- The exact sleep behaviour of the Mazda modules over MQTT is unverified; the whole path is
  pending live validation.

## 7. Methods

| Method | Purpose |
| --- | --- |
| `is_mqtt_vehicle(vehicle)` | Static: `protocol_type` is `MQTT` |
| `get_mqtt_config(vehicle_id)` | CA connection configuration (with fallback) |
| `get_mqtt_token(force=False)` | MQTT auth token from the account user id: reused within `mqtt_token_ttl`, `force` bypasses the cache after a rejection, and a failed fetch never leaves a stale value |
| `mqtt_condition(vehicle_id, vin=None)` | Full single-use exchange returning a `VehicleCondition` |

Errors: a refused CONNACK, missing broker topics, a missing `authToken`, a missing `user_id` and
timeouts/EOF/TLS failures surface as `MazdaAPIError`; transport errors on the CA requests use the
standard taxonomy (`MazdaConnectionError`, `MazdaAuthError`, `MazdaRateLimitError`). The full
mapping is in the [error section](api.md#13-errors) of the reference.

## 8. Limitations

- One connection/read/close cycle per call; there is no background session or reconnect. Callers
  poll at their own cadence.
- The path is read-only: remote commands are always REST calls signed with the login keypair
  (see [Remote commands](api.md#11-remote-commands)); there is no MQTT command channel in the
  SDK.
- For an MQTT-backed vehicle the REST condition is a stored snapshot; the MQTT exchange is the
  live source and the REST condition the fallback.
- The broker identity and topic layout come from the server configuration; the app templates are
  only used when the configuration omits the login or event topics.
- The account token is reused within a one-minute window; a CONNACK rejection invalidates the
  cache, and a successful session refresh or a logout drops it, so the next attempt fetches a
  fresh one.
- The exchange returns partial data at the deadline instead of raising when some parameters
  arrived; a response with no parameters at all raises `MazdaAPIError`.
- `mqtt_tls_insecure=True` disables certificate verification and is meant for diagnostics only.
- Everything on this path is pending live validation with a real Mazda account (see the warning
  at the top).
