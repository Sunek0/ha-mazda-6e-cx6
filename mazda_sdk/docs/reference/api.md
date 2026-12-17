# Mazda CMA API reference

Reference for `MazdaClient`, the client for the **Mazda CMA** connected-vehicle platform
(Mazda 6e and CX-6e, the Changan Deepal L07/S07 twins). It documents the behaviour implemented in
`mazda_sdk/mazda/client.py`, `endpoints.py` and `models/`.

> The protocol was recovered from the **MAZDA 6e & CX-6e 1.2.3** app (`com.cma.mazda.eu`). The
> gateway flows have **not been exercised against `cma-app-gw` with a real Mazda account yet**;
> everything marked *unverified* comes from static analysis (the app method bodies are
> VMP-extracted) and must be confirmed with a real account. The CA/MQTT backend and the login RSA
> key are shared with the Changan / My Changan apps.

> All requests are **POST** with a compact JSON body, including reads. There is no GET.

## Contents

1. [Architecture and gateways](#1-architecture-and-gateways)
2. [Environments](#2-environments)
3. [Client construction](#3-client-construction)
4. [Request headers](#4-request-headers)
5. [Authentication](#5-authentication)
6. [Vehicles](#6-vehicles)
7. [Telemetry](#7-telemetry)
8. [Vehicle capabilities](#8-vehicle-capabilities)
9. [Plans](#9-plans)
10. [CA and MQTT bootstrap](#10-ca-and-mqtt-bootstrap)
11. [Remote commands](#11-remote-commands)
12. [Command results](#12-command-results)
13. [Errors](#13-errors)
14. [Diagnostics and redaction](#14-diagnostics-and-redaction)
15. [Public method index](#15-public-method-index)

## 1. Architecture and gateways

The Mazda platform is reached through two hosts:

| Gateway | Purpose | Path prefix |
| --- | --- | --- |
| CMA REST (`base_url`) | Login, vehicles, capabilities, REST telemetry, plans, signed commands | `/cma-app-gw/...` |
| CA (`ca_base_url`) | MQTT bootstrap: connection configuration and auth token | `/user-apigw/...` |

The CMA REST gateway is host `cma-m.iov.changanauto.com.de` with the `/cma-app-gw` prefix, which
fronts four service trees:

| Service tree | Purpose |
| --- | --- |
| `cma-app-auth` | Email code, login, refresh and logout |
| `cma-app-user` | Vehicle list and per-vehicle function configuration |
| `cma-app-car-condition` | REST telemetry (`condition/v2`) |
| `cma-app-car-control` | Serial number, control PIN, signed commands, plans |

Not covered: the app's BLE digital key (`cma-app-user/api/digital-key/mix/*` and
`/app2/api/dk/key/*`) is out of scope for this SDK.

Response envelope:

```json
{ "success": true, "code": "0", "msg": "", "data": {} }
```

`MazdaClient` returns the `data` field. A `success: false` response raises a typed exception (see
[Errors](#13-errors)); `message` is accepted as an alternative to `msg`.

The CA host (`ca-m.iov.changanauto.com.de/user-apigw`) and the login RSA public key are the same
backend the My Changan / Deepal apps use, reached with a Mazda account. A Mazda account has not
been verified against the CA gateway yet (see [Pending verification](#pending-verification)).

## 2. Environments

`MazdaClient(environment=...)` resolves the REST host, the CA host, the `appid` value and the
`/cma-app-gw` gateway prefix from `mazda/endpoints.py::MAZDA_ENVIRONMENTS`, recovered from the
app's `MazdaEnvBean`:

| `environment` | Label | REST base URL | CA/MQTT base URL | `appid` | Gateway prefix |
| --- | --- | --- | --- | --- | --- |
| `prod_eu` (default) | Europe | `https://cma-m.iov.changanauto.com.de` | `https://ca-m.iov.changanauto.com.de` | `com.cma.mazda.eu` | `/cma-app-gw` |
| `preprod_eu` | Europe preproduction | `https://cma-m-uat.iov.changanauto.com.de` | `https://ca-m-uat.iov.changanauto.com.de` | `com.cma.mazda.eu` | `/cma-app-gw` |
| `asia` | Asia/Pacific | `https://cma.iov.changanauto.sg` | `https://ca-m.iov.changanauto.sg` | `com.cma.mazda.sg` | `/cma-app-gw` |

The Asia/Pacific hosts and `com.cma.mazda.sg` app id come from the APK ASEAN environment; the
REST host is confirmed by the live community integration and the CA host is not verified live yet.
An unknown identifier raises `ValueError` listing the supported values.

The default client profile is the live-tested reference one (`cma`, `V1.2.3`, iOS headers). The
`apk` profile keeps `V1.2.0`, `com.cma.mazda.eu` and the Android headers. `base_url` and
`ca_base_url` override the hosts individually (diagnostics or tests); trailing slashes are
stripped. Every
endpoint constant in `endpoints.py` already includes the full `/cma-app-gw/...` or
`/user-apigw/...` path, so the final URL is `base_url + path`.

## 3. Client construction

```python
MazdaClient(
    country="GB",
    language="en_US",
    client_profile="reference",
    app_version=None,
    app_type=None,
    device_type=None,
    os_version=None,
    tsp_token_source="access",
    environment="prod_eu",
    mqtt_config_fallback=True,
    mqtt_token_ttl=60.0,
    mqtt_client_id=None,
    mqtt_username=None,
    mqtt_keepalive=60,
    mqtt_clean_start=True,
    mqtt_tls_insecure=False,
    mqtt_connection_factory=None,
    device_id=None,
    private_key_pem=None,
    public_key=None,
    base_url=None,
    ca_base_url=None,
    timeout=15.0,
    enable_api_logging=False,
    signing_policy="app",
    httpx_client=None,
    device_name="Mazda SDK",
    device_model=None,
    app_id=None,
    user_agent=None,
)
```

| Parameter | Default | Description |
| --- | --- | --- |
| `country` | `"GB"` | Sales country; the APK profile sends it as `selectcountry` and the v1 login fallback uses it as `salesCountry`. |
| `language` | `"en_US"` | Sent as `language` and `accept-language`. |
| `client_profile` | `"reference"` | `reference` uses `cma`, `V1.2.3`, iOS headers and the reference user agent; `apk` uses the APK-derived Android profile. |
| `app_version` | profile default | Sent as `appversion`; `V1.2.3` for the reference profile, `V1.2.0` for `apk`. |
| `app_type` | profile default | Sent as `apptype`; `IOS` or `Android`. |
| `device_type` | profile default | Sent as `devicetype`; `iPhone` or `samsung`. |
| `os_version` | profile default | Sent as `x-os-version` only by the `apk` profile. |
| `tsp_token_source` | `"access"` | Which session value is sent as `X-Tsp-User-Token`/`X-VCS-User-Token`: `access`, `cac`, `cac_user_id` or `ca_user_id`; any other value falls back to the access token. Diagnostic only. |
| `environment` | `"prod_eu"` | Regional gateway set (see [Environments](#2-environments)). |
| `mqtt_config_fallback` | `True` | Allow the `appGetCarConfFunc` fallback when `getConnConf` fails (see [CA and MQTT bootstrap](#10-ca-and-mqtt-bootstrap)). |
| `mqtt_token_ttl` | `60.0` | Reuse window of the account MQTT auth token before it is fetched again, in seconds. |
| `mqtt_client_id` | `None` | Override the MQTT client id; otherwise resolved from the connection configuration with a fallback to the login DID. |
| `mqtt_username` | `None` | Override the MQTT username; otherwise resolved from the connection configuration with a fallback to the login DID. |
| `mqtt_keepalive` | `60` | MQTT keepalive seconds (`PINGREQ` is sent while waiting). |
| `mqtt_clean_start` | `True` | MQTT 5.0 clean-start flag. |
| `mqtt_tls_insecure` | `False` | Disables MQTT certificate and hostname verification (diagnostic; logs a warning). |
| `mqtt_connection_factory` | `None` | Injectable transport for tests: called as `factory(host, port, ssl=..., server_hostname=...)` instead of `asyncio.open_connection`. |
| `device_id` | `None` | Persistent client fingerprint; generated as 32 lowercase hex characters (`secrets.token_hex(16)`) when omitted. Reuse the same value across restarts. |
| `private_key_pem`, `public_key` | `None` | Command-signing keypair to reuse; see [Login keypair](#52-login-keypair). |
| `base_url`, `ca_base_url` | `None` | Override the environment hosts. |
| `timeout` | `15.0` | HTTP timeout in seconds, applied per request even when a shared `httpx` client is injected; also bounds each MQTT bootstrap step and the broker connect. |
| `enable_api_logging` | `False` | Log redacted requests and responses at `WARNING` level. |
| `signing_policy` | `"app"` | `app` or `legacy`; see [Signature construction](#113-signature-construction). An unknown value raises `ValueError`. |
| `httpx_client` | `None` | Inject an `httpx.AsyncClient`; the SDK uses it as-is and never closes it. |
| `device_name` | `"Mazda SDK"` | Sent as `deviceName` in the new-device email verification flow. |
| `device_model` | `None` | Sent as `deviceModel`; defaults to `device_name` when omitted. |
| `app_id` | profile default | Overrides `appid`; `cma` for the reference profile, the environment app id for `apk`. |
| `user_agent` | profile default | Overrides the `user-agent` header for an A/B test. |

The managed HTTP client is created lazily on the first request, outside the event loop, under an
internal lock. `close()` tolerates a client that was never created and is a no-op for an injected
client. `MazdaClient` is an async context manager (`async with ... as client`) that calls `close()`
on exit.

```python
async with MazdaClient(country="ES") as client:
    await client.login_with_email_password("you@example.com", "test-password")
    vehicles = await client.get_vehicles()
```

## 4. Request headers

Every request carries the declared app identity:

| Header | Value |
| --- | --- |
| `appid` | `cma` for the reference profile, environment `app_id` for `apk` |
| `appversion` | `V1.2.3` for the reference profile, `V1.2.0` for `apk` |
| `apptype` | `IOS` for the reference profile, `Android` for `apk` |
| `devicetype` | `iPhone` for the reference profile, `samsung` for `apk` |
| `deviceid` | `device_id` |
| `selectcountry` | `country` (APK profile only) |
| `language` / `accept-language` | `language` |
| `x-os-version` | `os_version` (APK profile only) |
| `content-type` | `application/json; charset=UTF-8` |
| `user-agent` | reference Alamofire agent or `okhttp/4.12.0` |

With a session (`access_token` set), authenticated requests add:

| Header | Value |
| --- | --- |
| `authorization` | `access_token`, or `access_token\|cac_token` when a CAC token is present; an access token that already contains `\|` is sent unchanged |
| `X-Tsp-User-Token` / `X-VCS-User-Token` | The value selected by `tsp_token_source`; both headers are omitted when that value is missing |

The exported Mazda app does **not** carry `X-Tsp-Timestamp`, `X-VCS-Timestamp`, `X-VCS-Nonce`,
`X-Pkg-Id` or `X-VCS-Hu-Token`, and the client never sends them. `x-os-version` has no literal in
the Mazda DEX either: the APK profile sends it by parity with the verified Changan flow
(*unverified*).

## 5. Authentication

All authentication calls are `POST` with a JSON body; sensitive values are RSA-encrypted (see
below). The routes live under `cma-app-auth`.

### 5.1 Sensitive value encryption

Email, password and control PIN are encrypted with the app's RSA public key
(`endpoints.REQUEST_ENCRYPTION_PUBLIC_KEY`, DER/SPKI in base64; the same key the Changan app uses)
using **RSA PKCS#1 v1.5** and sent base64-encoded:

```python
encrypted = MazdaClient.encrypt_request_value("you@example.com")
```

### 5.2 Login keypair

The login registers a public key (`pubKey`) that later signs remote commands. It is an RSA
1024-bit identity, like the app's persisted key material:

- `generate_login_keypair()` returns `(private_key_pem, public_key_body)`: a PKCS#8 PEM without a
  passphrase and the app `pubKey` body (base64 DER without the PEM headers, trailing newline).
- `public_key_body_from_private(private_key_pem)` derives the app `pubKey` body from a stored
  private key.
- `set_login_keypair(private_key_pem, public_key=None)` restores a persisted pair; the public key
  is derived when omitted. An empty private PEM raises `ValueError`.
- When a login runs without any key material, the SDK generates a pair and exposes
  `client.private_key_pem` and `client.public_key`.
- A stored keypair is never replaced while only the public half is missing: the login resolves
  `pubKey` in the order caller-provided key, `client.public_key`, public key derived from
  `client.private_key_pem`, new keypair.

If a login only provides `pub_key` (no private key), commands cannot be signed: signed command
methods raise `MazdaCommandNotReady`.

### 5.3 Email verification code

```python
await client.request_email_code("you@example.com")
token = await client.login_with_email_code("you@example.com", "000000")
```

| Operation | Path | Body |
| --- | --- | --- |
| Send email code | `/cma-app-gw/cma-app-auth/api/login/email-send-auth-code` | `{type: "0", email}` (encrypted) |
| Login with code | `/cma-app-gw/cma-app-auth/api/login/email-code-in[/v2]` | `{authCode, salesCountry, email, pubKey}` (`email` encrypted) |

Optional `sales_country` and `pub_key` arguments override the client `country` and the stored
keypair for that login. `salesCountry` is not a literal in the Mazda DEX, so the key is
*unverified*.

### 5.4 Password login

`login_with_email_password(email, password, ...)` uses the app's `/v2` route by default. The
third-party live evidence (`docs/mazda-api.md` §9) sends `{loginTime, email, password, pubKey}`;
the v1 fallback (`use_v2=False`) keeps `{salesCountry, email, password, pubKey}`. Both encrypt the
email and password:

| Operation | Path | Body |
| --- | --- | --- |
| Password login (v2, default) | `/cma-app-gw/cma-app-auth/api/login/email-pass-in/v2` | `{loginTime, email, password, pubKey}` |
| Password login (v1 fallback) | `/cma-app-gw/cma-app-auth/api/login/email-pass-in` | `{salesCountry, email, password, pubKey}` |

The APK body was VMP-extracted; the v2 shape follows the third-party live report and is still
pending our own live capture. The verification-code flow remains available as the alternative.

### 5.4.1 New-device email verification

When the login response carries `emailVerify: true`, the device is unknown. The SDK exposes the
pending state as `AuthToken.email_verify` / `client.email_verify` and provides two methods:

| Operation | Path | Body |
| --- | --- | --- |
| Send device code | `/cma-app-gw/cma-app-user/api/send-email/device-login/send` | `{email, deviceName, loginTime, type:"1"}` |
| Verify device code | `/cma-app-gw/cma-app-user/api/login-device/email-verify` | `{authCode, email, deviceName, deviceModel, lastLoginTime, type:"3"}` |

`deviceName` comes from `device_name` and `deviceModel` from `device_model` (falling back to
`device_name`).

```python
token = await client.login_with_email_password(email, password)
if token.email_verify:
    await client.request_device_code(email)
    code = input("Verification code: ").strip()
    await client.verify_device_code(email, code)
```

### 5.5 The `/v2` route variants

Both login endpoints exist in the app in a base form and a `/v2` form (`email-code-in/v2`,
`email-pass-in/v2`). The password login uses `/v2` by default; the email-code login keeps the v1
route unless `use_v2=True` is passed. For the password login, v2 sends `loginTime` and no `salesCountry`, while v1 sends
`salesCountry`; the email-code login keeps `salesCountry` on both routes. Our own live capture is
still pending.

### 5.6 Session and tokens

A successful login or refresh stores the account tokens on the client and returns them as
`AuthToken`:

| Client attribute | Response field | `AuthToken` field | Description |
| --- | --- | --- | --- |
| `client.access_token` | `token` | `access_token` | Bearer token; must be present, otherwise `MazdaAuthError` |
| `client.refresh_token` | `refreshToken` | `refresh_token` | Refresh token (exchanged at `auth/refresh-token`) |
| `client.cac_token` | `cacToken` | `cac_token` | CAC token; when present, `authorization` becomes `access\|cac` |
| `client.user_id` | `userId` | `user_id` | Account user id (required by the MQTT bootstrap) |
| `client.ca_user_id` | `caUserId` | `ca_user_id` | CA user id |
| `client.cac_user_id` | `cacUserId` | `cac_user_id` | CAC user id |
| `client.email_verify` | `emailVerify` | `email_verify` | Pending new-device verification; request and confirm the code before normal use |

`client.access_token_expires_at` is the `exp` claim of the access token when it is a JWT
(`AuthToken.expires_in` stays `None`; the app's response also carries `hwId`, `controlToken` and
`caControlToken`, which the SDK ignores). `access_token_expires_soon(margin_seconds=300)` reports
whether the token expires within the margin, parsing the JWT lazily when the session was restored
without parsing it; a token without a readable `exp` never counts as expiring.

### 5.7 Token refresh

`await client.refresh_tokens(force=False, rejected_token=None, rejected_session=None)` posts `{"refreshToken": ...}` to
`/cma-app-gw/cma-app-auth/api/auth/refresh-token`:

- **Throttled** with a monotonic 30-minute window (`MAZDA_REFRESH_THROTTLE_SECONDS = 1800.0`),
  matching the app's `tokenExpireTime = 1800000`. A throttled call returns the current session
  without raising or sending a request.
- **Single-flight**: an internal lock serializes attempts and concurrent callers share the outcome
  of the attempt already in flight; a failed shared attempt re-raises its error.
- **Proactive**: a refresh bypasses the window when the access token expires within five minutes
  (the `access_token_expires_soon()` margin).
- **Forced**: `force=True` bypasses the window after an authentication rejection.
- The attempt is recorded before the request, so failures also occupy the window, like the app
  interceptor does.
- The response may omit fields: omitted `refreshToken`, `cacToken`, `userId`, `caUserId` and
  `cacUserId` keep their previous values. The CAC token is not guaranteed to be renewed; when the
  response does not carry a new one, the SDK logs a warning and the CA/MQTT bootstrap keeps the
  previous token. A successful refresh invalidates the cached MQTT auth token.
- Requires a stored `refresh_token`, otherwise `MazdaAuthError`.

### 5.8 Logout (unverified)

`await client.logout()` posts an empty body to `/cma-app-gw/cma-app-auth/api/logout` with the
session headers and clears `access_token`, `refresh_token`, `cac_token`, `rc_token` and
`access_token_expires_at` even when the remote call fails. Without an access token it does
nothing. The remote response was not verified against live traffic.

## 6. Vehicles

`await client.get_vehicles()` returns the account vehicles as `Vehicle` models:

| API field | Model field |
| --- | --- |
| `carId` / `car_id` | `car_id` (empty string when absent) |
| `vin` | `vin` |
| `seriesName` / `series_name` | `series_name` (default `"Mazda"`) |
| `seriesCode` / `series_code` | `series_code` |
| `modelName` / `model_name` | `model_name` |
| `modelCode` / `model_code` | `model_code` |
| `nickName` / `carName` | `car_name` |
| `licensePlate` / `plateNumber` | `license_plate` |
| `imgUrl`, `vehicleImageUrl`, `imageUrl`, `carImageUrl`, `modelImageUrl` | `thumbnail_url` |
| `protocolType` / `protocol_type` | `protocol_type` (`MQTT` marks MQTT-backed telemetry) |

`data` is a list or a `{ "list": [...] }` object. `MazdaClient.is_mqtt_vehicle(vehicle)` is a
static helper returning whether the vehicle reports telemetry over MQTT (`protocol_type` equals
`MQTT`, case-insensitive); see the [MQTT telemetry reference](mqtt-telemetry.md).

## 7. Telemetry

`await client.get_vehicle_condition(vehicle_id, vin=None)` requests the app's condition sections
and maps the response into `VehicleCondition`. The request body is:

```json
{
  "vechileCriteria": {
    "seat": "1", "door": "1", "hvac": "1", "charge": "1", "lamp": "1",
    "window": "1", "tire": "1", "vehicleStatus": "1", "fuel": "1"
  },
  "vehicleId": "<vehicle_id>"
}
```

The typo `vechileCriteria` is the app's. Only the v2 route exists in the Mazda app
(`/cma-app-gw/cma-app-car-condition/api/vehicle/condition/v2`); the response shape is assumed to
match the Changan v1 block names and the parser is tolerant (*unverified* with a real payload).

`parse_condition(raw, vehicle_id, vin=None)` applies the same mapping to a raw payload (the MQTT
path calls it after its own normalization).

Mapping:

| API field | Meaning | Model property |
| --- | --- | --- |
| `vin` (root, else the `vin` argument) | VIN | `vin` |
| `lastUpdatedAt` (root, else `vehicleStatus.lastUpdatedAt`) | Unix ms or ISO-8601 | `last_updated_timestamp` (Unix seconds) |
| `vehicleStatus.soc` | State of charge (%) | `battery.soc_percentage` |
| `vehicleStatus.drvMileage` | Estimated range (km) | `battery.remaining_range_km` |
| `vehicleStatus.totalMileage` | Total odometer (km) | `total_odometer_km` |
| `vehicleStatus.totalMeterYesterday` | Mileage yesterday (km) | `mileage_yesterday_km` |
| `vehicleStatus.igniteCumulativeMileage` | Mileage since ignition (km) | `trip_mileage_km` |
| `vehicleStatus.speed` | Speed (km/h) | `speed_kmh` |
| `vehicleStatus.gearSignal` | Raw gear signal | `gear` (string) |
| `vehicleStatus.epbSts` / `powerStatus` / `status` | Raw states | `epb_status` / `power_status` / `vehicle_status` |
| `vehicleStatus.engineSts` | Engine running (`!= 0`); fallback for `engine_on` | `engine_on` |
| `vehicleStatus.powerStatus` | Power state; preferred for `engine_on` on a BEV | `power_status` |
| `vehicleStatus.connectStatus` | Cloud connection (`== 1`); absent stays unknown | `connected` |
| `vehicleStatus.steeringWheelHeater` | Steering wheel heater (`!= 0`); absent stays unknown | `climate.steering_wheel_heater_on` |
| `vehicleStatus.steeringWheelHeaterLevel` | Heater level; absent stays unknown | `climate.steering_wheel_heater_level` |
| `charge.chargeStatus` | Raw charging state; MQTT keeps the CMA `0`-`5` enum, REST accepts the reference `0/4/6/7` states, both kept as a string | `battery.charging_status` |
| `charge.chargeStatus` / `charge.chargeConStatus` | MQTT: `0` no gun, `1`-`5` connected. REST: `0` no gun, `4/6/7` connected. Otherwise the raw gun codes decide | `battery.charger_connected` |
| `charge.acChargeGunConnectStatus` | AC gun state (tri-state) | `battery.ac_gun_connected` |
| `charge.dcChargeGunConnectStatus` | DC gun state (tri-state) | `battery.dc_gun_connected` |
| `charge.chargeCurrent` / `acChargeCurrent` / `dcChargeCurrent` | Charging currents (A), magnitude when `abs(value) <= 600 A`; `2538`/`-2538` dropped | `battery.charge_current_a` / `ac_charge_current_a` / `dc_charge_current_a` |
| `charge.remainChargeTime` | Remaining minutes; `8191` = no estimate | `battery.remaining_charge_time_min` (`8191` becomes `None`) |
| `charge.maxSocPercent` | Charge limit (%) | `battery.charge_limit_percent` |
| First `charge.chargePlanList` entry whose `planType` is not `0` | `isValid` (preferred), else `startSwitch == 1 and endSwitch == 1` | `battery.charge_schedule_enabled` |
| First `charge.chargePlanList` entry whose `planType` is not `0` | `startTime`, `endTime`, `planId`, `planType`, `timeFormat`, `timeZone`, `endSwitch` | `battery.charge_schedule_start` / `charge_schedule_end`, the `charge_plan_*` fields and `charge_schedule_end_switch` |
| `fuel.leftPercent` | Fuel level (%) | `fuel.level_percent` |
| `fuel.leftVolume` / `tankVolume` | Fuel volume / tank capacity (L) | `fuel.volume_l` / `fuel.tank_capacity_l` |
| `fuel.temperature` | Fuel temperature (C) | `fuel.temperature_c` |
| `fuel.remainingRange`, then `fuelWltcRemainingMileage` / `fuelNedcRemainingMileage` / `fuelCltcRemainingMileage` / `fuelSumRemainingMileage` | Fuel range (km), the MQTT name first, then WLTC preferred | `fuel.remaining_range_km` |
| `door.doors[0..3]` | Driver, passenger, rear left, rear right | `doors.driver_door_open`, `passenger_door_open`, `rear_left_door_open`, `rear_right_door_open` |
| `door.trunk` / `door.hood` | Boot / hood | `doors.trunk_open` / `doors.hood_open` |
| `door.driverLock` / `passengerLock` | `0` = locked | `doors.locked` (driver preferred, else passenger, else `None`/unknown) and `doors.driver_locked` / `passenger_locked` |
| `window.windows[0..3]` | Rear left, rear right, front left, front right (the third-party live report's order) | `windows.rear_left_open`, `rear_right_open`, `front_left_open`, `front_right_open` |
| `seat.leftFront` / `rightFront` | `heatStatus` (else `level`), `ventStatus` | `seats.front_left` / `front_right` |
| `seat.leftBack` / `rightBack` | Same rule | `seats.rear_left` / `rear_right` |
| `tire.leftFront`, `rightFront`, `leftBack`, `rightBack` | `pressure` (kPa), `temperature`, `alarm`/`status` (either truthy sets the alarm) | `tires.*` (`pressure_bar` = kPa / 100) |
| `hvac.acStatus` | AC (`!= 0` on; absent stays unknown) | `climate.power_on` |
| `hvac.remoteTemp` | Target temperature (tenths of degree) | `climate.target_temperature_c` |
| `hvac.insideTemp` / `outsideTemp` | Cabin / outside temperature (tenths) | `climate.inside_temperature_c` / `outside_temperature_c` |
| `hvac.insideHumidity` | Cabin humidity (fixed-point tenths of a percent, `0-1000`) | `climate.humidity` |
| `hvac.insidePm25` / `insideAirQualityLevel` | Air quality | `climate.inside_pm25` / `air_quality_level` |
| `hvac.defrostStatus` / `fanLevel` | Defrost / fan | `climate.defrost_on` / `fan_level` |
| `lamp.highBeam`, `lowBeam`, `positionLamp`, `frontFoglamp`, `rearFoglamp`, `leftTurn`, `rightTurn` | Exterior lamps | `lamps.*` |

Notes:

- Missing door, window, lamp, lock, charger and tire-alarm fields stay `None`/unknown; a reported
  zero remains an explicit false. No error is raised, so a partial payload is a valid snapshot.
- REST `chargeStatus` uses the reference's `0/4/6/7` labels (not charging/completed/charging/paused);
  MQTT `ChrgSts` keeps the CMA `0`-`5` labels and only `3`/`4` count as charging. The raw value stays
  in `battery.charging_status`.
- Charge-plan status: the live 6e toggles the schedule through `charge/validity` while the
  switch pair stays at `1`, so the SDK prefers `isValid` when present and falls back to
  `startSwitch == 1 and endSwitch == 1`.
- MQTT `ChrgSts` states `1`/`3` mean AC, `2`/`4` DC and `5` cable connected but not charging;
  state `0` means no gun. On REST, state `0` means no gun and `4/6/7` mean connected; the raw gun
  fields identify the AC/DC side. A raw gun code above `1` means connected (observed on a parked
  car reporting `0` with nothing plugged in).
- Seat heating and ventilation levels are exposed as `0-3` when reported; the MQTT heat field
  keeps the app's `0-6` scale and is halved, while out-of-range or missing levels are `None`
  instead of a made-up zero.
- `remaining_charge_time_min` never exposes the `8191` sentinel.
- `hvac.insideHumidity` is a fixed-point integer from 0 to 1000 tenths of a percent (`453` is
  45.3 %); values outside that range become unknown.
- Seat levels are plain integers: the parser reads `heatStatus` (falling back to `level`) and
  `ventStatus`, and non-positive or missing values become `0`, so a `0` means "off or no report"
  rather than a verified off state.
- The original payload is kept in `VehicleCondition.raw_data`; on the MQTT path `raw_data` holds
  the normalized payload and `mqtt_raw_data` the decrypted parameters.

Field types, defaults and the unknown semantics of every telemetry model are listed in the
[models reference](models.md).

## 8. Vehicle capabilities

`await client.get_vehicle_capabilities(vehicle_id, vin=None)` queries the per-vehicle function
configuration (`/cma-app-gw/cma-app-user/api/vehicle/function-config`) that the app uses to decide
which controls a vehicle supports. The request body key was not recovered from the DEX (the
builder is VMP-extracted), so the known candidates are tried in order: `{"carId": ...}`,
`{"vehicleId": ...}` and `{"vin": ...}` when a VIN is given.

The method is non-fatal and returns `VehicleCapabilities` built from the response `confList`, or
`None` when unavailable:

- A rate-limited or authentication-failing request returns `None` (logged).
- A `MazdaAPIError` for one candidate body tries the next candidate.
- Any other `MazdaError`, a response without a `confList` list, or all candidates exhausted
  returns `None`.

`VehicleCapabilities.from_codes(codes)` derives:

| Field | Meaning |
| --- | --- |
| `raw_codes` | The raw `confList` strings |
| `seats` | Per position (`front_left`, `front_right`, `rear_left`, `rear_right`) `heating` (`#driverSeatHeat`, `#passengerSeatHeat`, `#LeftRearSeatHeat`, `#RightRearSeatHeat`) and `ventilation` (`#driverSeatVent`, `#passengerSeatVent`, `#LeftRearSeatVent`, `#RightRearSeatVent`) |
| `has_fuel` | The `#oilMileage` code is present (PHEV / range extender) |
| `has_spoiler` | `ElectricTailWingSW`, `#SpoilerRaiseLowerBT`, `#openTail` or `#closeTail` |
| `has_air_purifier` | `#airPurification` or `ACAirPurifierSW` |
| `has_air_recirculation` | `ACAirCirculatorSW` |
| `has_wiper_heating` | `#windshieldWiperHeat` |
| `has_window_ventilation` | `WindowSlightlyDown`, `#windowVentilationBT` or `#windowControlBT` |
| `has_power_tailgate` | `TrunkAutoSW`, `#trunkOpenLockBtn`, `#rearTrunkDoorControl` or `#rearTrunkDoorBT` |
| `trim_hint` | `max` when a front seat reports ventilation, else `pro` (`from_codes` never produces `unknown`; the field defaults to `unknown` only on direct construction) |

A `…BT` code means the app drives that feature through the Bluetooth key only: the flag reports
that the car carries the capability, not that the cloud can control it.

## 9. Plans

Two read methods return the raw plan entries the gateway stores, as `list[dict]`:

| Method | Path | Body | Result |
| --- | --- | --- | --- |
| `await client.get_departure_plans(vehicle_id)` | `/cma-app-gw/cma-app-car-control/api/departure-plans/plan-list` | `{vehicleId}` (*unverified*) | The response list, or `[]` |
| `await client.get_heating_plans(vehicle_id)` | `/cma-app-gw/cma-app-car-control/api/heating-plans/query/list` | `{vehicleId}` (*unverified*) | The response list, or `[]` |

The app builders behind both bodies are VMP-extracted, so the `vehicleId` key ships until a live
check confirms it. The entries have no typed model yet. The write operations are
`control_departure_plan_*` and `control_heating_plan_*` (see
[Command reference](#114-command-reference)); the charge plan of the vehicle is read from the
telemetry payload (see [Telemetry](#7-telemetry)) and written with `control_charge_plan_*`.

## 10. CA and MQTT bootstrap

Vehicles whose `protocol_type` is `MQTT` publish live telemetry over the CA broker; the REST
condition of such a vehicle is a stored snapshot rather than a live read (shared platform
behaviour, pending Mazda confirmation). The bootstrap runs against `ca_base_url` with the session
headers:

| Method | Endpoint | Body |
| --- | --- | --- |
| `get_mqtt_config(vehicle_id)` | `/user-apigw/vot-connect-conf-center/api/device/getConnConf` | `{deviceId, carId, deviceType: 1, confTimestamp: 0, deviceTimestamp}` (ms) |
| `get_mqtt_config` fallback | `/user-apigw/vot-connect-conf-center/api/device/appGetCarConfFunc` | same |
| `get_mqtt_token(force=False)` | `/user-apigw/vot-connect-auth-center/api/auth/getAuthTokenByUserId` | `{userId}` |

When `getConnConf` raises a non-authentication, non-rate-limit `MazdaAPIError` and
`mqtt_config_fallback=True`, the SDK retries `appGetCarConfFunc` with the same body; rate limits
and authentication errors are re-raised. `get_mqtt_token()` requires `user_id` and caches the
account `authToken` for `mqtt_token_ttl` (one minute by default).

The broker connection, the single-use exchange and the parameter mapping are documented in the
[MQTT telemetry reference](mqtt-telemetry.md).

## 11. Remote commands

All commands send a signed JSON body to `cma-app-car-control` and return a `commandId` string
that is polled through the command-result endpoint.

### 11.1 Prerequisites

- `private_key_pem`: signs the payload (`MazdaCommandNotReady` otherwise).
- `control_pin`: the account PIN, stored on the client (`client.control_pin = "000000"`), used to
  obtain an `rc_token` automatically when a PIN-gated command runs. The door command also accepts a
  per-call `pin` override for a Home Assistant lock that asks for the code on demand.
- `rc_token`: required by the PIN-gated commands (doors, windows, trunk). Obtained once with the
  control PIN and cached; a per-call PIN forces a fresh exchange instead of reusing the cache. The
  server rejects a stale token only when a command reuses it, at which point the SDK re-exchanges
  the stored PIN and retries once.
- Serial number: fetched per command family (`type: "1"`, `"2"` or `"5"` for heating plans) with `serial-no/get` and
  decrypted with the login private key; it travels in the signed body as `seriralNo` (the
  gateway's spelling).

### 11.2 Control-code exchange

| Method | Behaviour |
| --- | --- |
| `await client.get_security_code_status()` | Fetches the PIN state; the official app always calls it immediately before the exchange |
| `await client.check_control_code(control_pin)` | Encrypts the PIN (`safeCode`), exchanges it for `rcToken`, stores it in `client.rc_token` and returns it |

When `get-status` reports a `retryQuantity` of `0` or less, `MazdaRateLimitError` is raised and no
exchange is attempted. A rejected PIN raises `MazdaPinError` with `attempts_left` derived from the
status; a response without an `rcToken` raises `MazdaCommandAuthError`. The
gateway errors `HW_1_1_01_073` (expired) and `HW_1_1_01_074` (not set) raise
`MazdaCommandAuthError` with guidance to set or reset the PIN in the Mazda app, and
`HW_1_1_01_047` raises `MazdaRateLimitError` after too many failed attempts.
`check_control_code` exchanges the PIN it is given and stores only the returned `rcToken`; it does
not persist the PIN, so set `client.control_pin` for the automatic exchange inside commands.

```python
# Per-call PIN for the door command
await client.control_doors(vehicle_id, True, pin="654321")
```

### 11.3 Signature construction

`sign_payload(payload, omit_keys=None)` builds the canonical string and signs it:

- Keys sorted alphabetically, `key=value` pairs joined with `&`.
- The `app` policy (default) excludes exactly `sign`, `class` and `command`; the per-command
  `omit_keys` are ignored and `rcToken`, when present in the body, is part of the canonical
  string. `APP_SIGN_EXCLUDED_KEYS` exposes the set.
- The `legacy` policy keeps the previous per-command omission sets for rollback and live A/B
  checks. `SIGNING_POLICY_APP` (`"app"`), `SIGNING_POLICY_LEGACY` (`"legacy"`) and
  `SIGNING_POLICIES` expose the supported values.
- Booleans become lowercase `true`/`false`; `None` becomes `null`.
- Signature: **RSA PKCS#1 v1.5 + SHA-256** with the login private key, base64 **MIME** encoded
  (with line breaks), like the app.

Example canonical string for the air conditioner with the `app` policy and serial number `SN123`:

```
enabled=true&runTime=15&seriralNo=SN123&targetTemp=220&vehicleId=CAR_ID
```

The command body carries `seriralNo`, `vehicleId`, the command-specific keys, optionally
`rcToken` (PIN-gated commands only) and `sign`. The body never carries `rcToken` for the other
families even when a cached token exists, because the gateway rejects it there with
`COMMON_1_1_01_008 Operation failed` (rule verified on the shared Changan backend with the Deepal
twin; pending Mazda confirmation).

### 11.4 Command reference

`serial_type` is the serial-number family fetched before signing. "PIN" marks commands that
require and send `rcToken`; the optional families expose `require_rc_token` (default `False`) and
the listed defaults are recovered from the app constants, pending full live validation. Every
method returns the `commandId` string.

| Method | Endpoint | Payload | PIN | `serial_type` |
| --- | --- | --- | --- | --- |
| `control_air_conditioner(vehicle_id, enabled, target_temp_c, run_time=15, wind_mode=None)` | `/control/air-conditioner` | `command="air"`, `enabled`, `runTime`, `targetTemp` (tenths), `windMode` only when passed | No | `1` |
| `control_condition_inquiry(vehicle_id)` | `/control/condition-inquiry` | `command="COMMAND_GET_NEW_CONDITION"` | No | `1` |
| `control_doors(vehicle_id, open_value, pin=None)` | `/control/doors` | `command="lock"`, `open` (`True` unlocks); `pin` overrides the stored PIN | Yes | `1` |
| `control_windows(vehicle_id, open_value, open_type=None)` | `/control/windows` | `command="window"`, `open`, `openType` only when passed | Yes | `1` |
| `control_trunk(vehicle_id, open_value)` | `/control/trunk` | `command="trunk"`, `open` | Yes | `1` |
| `control_charge_limit(vehicle_id, percentage)` | `/charge/percentage` | `command="charge_max"`, `chargePercentageMax` | No | `2` |
| `control_charge_schedule(vehicle_id, plan_id, start_time, end_time, enabled, plan_type=1, time_format=1, time_zone="GMT+08:00")` | `/charge/modify-plan` | `command="modify-plan"`, `planId`, `startTime`, `endTime`, `endSwitch` (`1`/`0`), `planType`, `timeFormat`, `timeZone` | No | `2` |
| `control_flashing_honking(vehicle_id, action_type)` | `/control/flashing-honking` | `command="flash_bee"`, `type` | No | `1` |
| `control_defrost(vehicle_id, enabled, serial_type="1", require_rc_token=False)` | `/control/defrost` | `command="defrost"`, `enabled` | Optional | `1` |
| `control_seats_heat(vehicle_id, master_switch=None, master_level=None, copilot_switch=None, copilot_level=None, serial_type="1", require_rc_token=False)` | `/control/seats/heat` | `command="seats_heat"` plus only the provided positions | Optional | `1` |
| `control_seats_wind(vehicle_id, master_switch=None, master_level=None, copilot_switch=None, copilot_level=None, serial_type="1", require_rc_token=False)` | `/control/seats/wind` | `command="seats_wind"` plus only the provided positions | Optional | `1` |
| `control_steering_wheel_heat(vehicle_id, open_value, serial_type="1", require_rc_token=False)` | `/control/steering-wheel/heat` | `command="steering_wheel_heating"`, `open` | Optional | `1` |
| `control_charge_plan_add(vehicle_id, start_time, end_time, end_switch, plan_type=1, time_format=1, time_zone="GMT+08:00", serial_type="2", require_rc_token=False)` | `/charge/add-plan` | `command="add_charge_plan"`, `startTime`, `endTime`, `endSwitch`, `planType`, `timeFormat`, `timeZone` | Optional | `2` |
| `control_charge_plan_delete(vehicle_id, plan_id, serial_type="2", require_rc_token=False)` | `/charge/delete-plan` | `command="delete_charge_plan"`, `planId` | Optional | `2` |
| `control_charge_plan_validity(vehicle_id, plan_id, enabled, serial_type="2", require_rc_token=False)` | `/charge/validity` | `command="COMMAND_VALID_CHARGE_PLAN"`, `enabled`, `planId` | Optional | `2` |
| `control_departure_plan_add(vehicle_id, start_time, weeks, plan_type=1, schedule_type=1, is_valid=1, serial_type="1", require_rc_token=False)` | `/departure-plans/add-plan` | `command="COMMAND_TRAVELPLAN_ADD"`, `isValid`, `planType`, `startTime`, `type`, `weeks` | Optional | `1` |
| `control_departure_plan_modify(vehicle_id, plan_id, start_time, weeks, plan_type=1, schedule_type=1, is_valid=1, serial_type="1", require_rc_token=False)` | `/departure-plans/modify-plan` | `command="COMMAND_TRAVELPLAN_MODIFY_PLAN"`, `planId`, `isValid`, `planType`, `startTime`, `type`, `weeks` | Optional | `1` |
| `control_departure_plan_delete(vehicle_id, plan_id, serial_type="1", require_rc_token=False)` | `/departure-plans/delete` | `command="COMMAND_TRAVELPLAN_DELETE"`, `planId` | Optional | `1` |
| `control_departure_plan_validity(vehicle_id, plan_id, enabled, serial_type="1", require_rc_token=False)` | `/departure-plans/validity` | `command="COMMAND_TRAVELPLAN_MODIFY_VALIDITY"`, `planId`, `enabled` | Optional | `1` |
| `control_departure_plan_enabled(vehicle_id, plan_id, enabled, serial_type="1", require_rc_token=False)` | `/departure-plans/enabled` | `command="COMMAND_TRAVELPLAN_STARTSTOPPINGPLANNOW"`, `planId`, `enabled` | Optional | `1` |
| `control_heating_plan_add(vehicle_id, end_data, plan_type=1, serial_type="5", require_rc_token=False)` | `/heating-plans/add-plan` | `command="COMMAND_HEATING_PLANS_ADD"`, `endData`, `planType` | Optional | `5` |
| `control_heating_plan_update(vehicle_id, plan_id, end_data, plan_type=1, serial_type="5", require_rc_token=False)` | `/heating-plans/update-plan` | `command="COMMAND_HEATING_PLANS_UPDATE"`, `endData`, `planId`, `planType` | Optional | `5` |
| `control_heating_plan_remove(vehicle_id, plan_id, serial_type="5", require_rc_token=False)` | `/heating-plans/remove` | `command="COMMAND_HEATING_PLANS_DELETE"`, `planId` | Optional | `5` |
| `control_heating_plan_availability(vehicle_id, plan_id, enabled, serial_type="5", require_rc_token=False)` | `/heating-plans/plan-availability` | `command="COMMAND_HEATING_PLANS_AVAILABILITY"`, `enabled`, `planId` | Optional | `5` |
| `control_fota_plan(vehicle_id, appointment, timestamp, serial_type="1", require_rc_token=False)` | `/control/fota-plan` | `command="COMMAND_APPOINT_UPGRADE"`, `appointment`, `timestamp` | Optional | `1` |

All paths are relative to `/cma-app-gw/cma-app-car-control/api`. Flash/horn action codes:
`FLASH_HONK_OFF = 0`, `FLASH_HONK_FLASH = 1`, `FLASH_HONK_BEE = 2`,
`FLASH_HONK_FLASH_BEE = 3`.

Seat commands serialize only the provided positions (the app omits null fields). Turning a seat
off sends `switch: 0` without a level, because a zero level is rejected with
`COMMON_1_1_01_005`. The heating-plan family defaults to the heating serial type `"5"`; the
third-party report covers `update-plan`/`plan-availability`, and the family-wide default is our
parity decision. It stays parameterised for A/B validation. `planId` is a string for the charge and
heating families and an integer for the departure family, matching the app payloads.

## 12. Command results

```python
raw = await client.control_result(vehicle_id, command_id)            # dict
result = await client.control_result_status(vehicle_id, command_id)  # CommandResult
```

`control_result` returns the raw `control-result` payload (or `{}`) and
`control_result_status` classifies it. `CommandResult` maps `resultCode`:

| `resultCode` | `status` |
| --- | --- |
| absent, `-100` | `pending` |
| `0`, `1201` | `success` |
| `1015` | `already_done` |
| `-1`, `-2`, unknown or non-numeric | `failed` |

`error_message` carries `errorMsg` when present and `raw` keeps the original payload. A signed
command whose response does not carry a `commandId` raises `MazdaAPIError` instead of returning
an id.

## 13. Errors

All errors derive from `MazdaError`, so a single `except` can cover the SDK.
`MazdaRateLimitError` extends `MazdaAPIError`, and `MazdaCommandAuthError` and
`MazdaCommandNotReady` extend `MazdaAuthError`, so existing `except MazdaAPIError` /
`except MazdaAuthError` clauses keep working. `MazdaPinError` extends `MazdaCommandAuthError` and
carries the remaining attempts. Error messages include the gateway code when one is available.

| Situation | Exception |
| --- | --- |
| HTTP 429 | `MazdaRateLimitError`; `retry_after` carries the positive `Retry-After` delta-seconds or HTTP-date remaining time when the header is present |
| `success: false` with `CAC_1_1_01_033` (gateway rate limit) | `MazdaRateLimitError` (with `code`) |
| `success: false` with `HW_1_1_01_047` (too many control-code attempts) | `MazdaRateLimitError` |
| HTTP 401/403 | `MazdaAuthError` |
| `success: false` with a code containing `AUTH`, starting with `401`, or one of `APP_1_1_02_003`, `APP_1_1_02_004`, `APP_1_1_02_005`, `APP_1_1_02_006`, `CAC_1_1_01_045`, `46000` | `MazdaAuthError` |
| `success: false` without a recognized code but a message saying the session token is invalid/expired (not an `rcToken` message) | `MazdaAuthError` |
| `success: false` with `HW_1_1_01_073` (control code expired) or `HW_1_1_01_074` (no control code set) | `MazdaCommandAuthError` |
| `success: false` with `COMMON_1_1_01_001` on `/serial-no/get`, or a serial number that cannot be decrypted | `MazdaCommandAuthError` |
| `check-code` response without an `rcToken` | `MazdaCommandAuthError` |
| `get-status` with `retryQuantity <= 0` | `MazdaRateLimitError` |
| `check-code` rejects the PIN | `MazdaPinError` with `attempts_left` when the status reports it |
| Signed command without a login private key, or a PIN-gated command without a PIN or token | `MazdaCommandNotReady` |
| Any other `success: false` code | `MazdaAPIError` (with `code`) |
| Non-2xx HTTP status without `success: false` | `MazdaAPIError` (with `status_code` and `code`) |
| Invalid JSON or a non-object payload | `MazdaAPIError` |
| Transport failure or timeout (`httpx.RequestError`) | `MazdaConnectionError` |
| Command response without a `commandId` | `MazdaAPIError` |
| MQTT bootstrap: broker CONNACK rejection, missing broker topics, missing `authToken`, missing `user_id`, or a mid-exchange timeout/EOF/OSError/TLS failure | `MazdaAPIError` |

## 14. Diagnostics and redaction

`enable_api_logging=True` logs each request path, safe headers and redacted payload at `WARNING`
level, and each response status and redacted body. Redaction (`mazda/redact.py`) masks tokens,
keys, VINs, emails, phones, PINs, serial numbers, user ids and vehicle ids — any key whose
normalized form matches the sensitive list or contains a sensitive part such as `token`, `key`,
`pin`, `pem`, `serial`, `vin`, `email`, `phone`, `password` or `authorization` — and truncates
strings longer than 500 characters (`...[truncated N chars]`); bytes become `<N bytes>`. Only the
non-sensitive headers are logged as-is: `selectcountry`, `appversion`, `language`, `x-os-version`,
`x-tsp-timestamp`, `x-vcs-timestamp` (the last two are never sent by this client; they are in the
safe list for parity with the shared redaction module).

The SDK also logs whether a login/refresh produced `token`, `refreshToken`, `cacToken`, `userId`,
`caUserId` and `cacUserId` (booleans only, never values).

With `logging.getLogger("mazda_sdk")` at `DEBUG` level, the MQTT exchange additionally logs the
parameters the normalization does not consume yet and the `service_code` groups it skipped, which
helps extend the mapping from live captures.

## 15. Public method index

Authentication and session:

| Method | Summary |
| --- | --- |
| `close()` | Close the managed HTTP client (no-op for an injected client) |
| `generate_login_keypair()` | Static: generate the 1024-bit RSA login keypair |
| `public_key_body_from_private(private_key_pem)` | Static: derive the app `pubKey` body from a private PEM |
| `set_login_keypair(private_key_pem, public_key=None)` | Restore a persisted keypair; returns the resolved public key |
| `encrypt_request_value(value)` | Static: RSA-encrypt a sensitive value |
| `request_email_code(email)` | Send an email verification code |
| `request_device_code(email)` | Send the new-device email verification code |
| `verify_device_code(email, code, device_model=None)` | Confirm the new-device code and clear `email_verify` |
| `login_with_email_code(email, code, sales_country=None, pub_key=None, use_v2=False)` | Email-code login; returns `AuthToken` |
| `login_with_email_password(email, password, sales_country=None, pub_key=None, use_v2=True)` | Email/password login; v2 default, v1 fallback |
| `logout()` | Clear the session (unverified remote call) |
| `access_token_expires_soon(margin_seconds=300)` | JWT expiry check |
| `refresh_tokens(force=False, rejected_token=None, rejected_session=None)` | Refresh the session tokens (throttled, single-flight) |

Vehicles, telemetry and plans:

| Method | Summary |
| --- | --- |
| `get_vehicles()` | List the account vehicles |
| `get_vehicle_capabilities(vehicle_id, vin=None)` | Function configuration or `None` |
| `get_departure_plans(vehicle_id)` | Raw departure-plan entries |
| `get_heating_plans(vehicle_id)` | Raw battery heating-plan entries |
| `get_battery_preheat_plan(vehicle_id)` | Typed `BatteryPreheatPlan` for `planType` 0, or `None` |
| `get_vehicle_condition(vehicle_id, vin=None)` | Full REST condition snapshot |
| `parse_condition(raw, vehicle_id, vin=None)` | Map a raw condition payload into `VehicleCondition` |

MQTT:

| Method | Summary |
| --- | --- |
| `is_mqtt_vehicle(vehicle)` | Static: whether `protocol_type` is `MQTT` |
| `get_mqtt_config(vehicle_id)` | CA connection configuration (with fallback) |
| `get_mqtt_token(force=False)` | MQTT auth token, reused within `mqtt_token_ttl` |
| `mqtt_condition(vehicle_id, vin=None)` | Live MQTT condition snapshot |

Commands and results:

| Method | Summary |
| --- | --- |
| `sign_payload(payload, omit_keys=None)` | Build and sign the canonical command payload |
| `get_serial_data(serial_type="1")` | Fetch the encrypted vehicle serial number |
| `decrypt_serial_no(serial_data)` | Decrypt the serial with the login private key |
| `get_security_code_status()` | Control PIN state (`retryQuantity`) |
| `check_control_code(control_pin)` | Exchange the PIN for an `rcToken` and store it |
| `control_air_conditioner(vehicle_id, enabled, target_temp_c, run_time=15, wind_mode=None)` | Climate on/off and target temperature (`wind_mode=1` restores the APK shape) |
| `control_condition_inquiry(vehicle_id)` | Ask the car for fresh condition data |
| `control_doors(vehicle_id, open_value, pin=None)` | Lock/unlock (PIN-gated, optional per-call PIN) |
| `control_windows(vehicle_id, open_value, open_type=None)` | Open/close all windows (PIN-gated) |
| `control_trunk(vehicle_id, open_value)` | Open/close the trunk (PIN-gated) |
| `control_charge_limit(vehicle_id, percentage)` | Set the maximum charge percentage |
| `control_charge_schedule(vehicle_id, plan_id, start_time, end_time, enabled, plan_type=1, time_format=1, time_zone="GMT+08:00")` | Update the charging schedule |
| `control_flashing_honking(vehicle_id, action_type)` | Flash the lights and/or sound the horn |
| `control_defrost(vehicle_id, enabled, serial_type="1", require_rc_token=False)` | Front defrost |
| `control_seats_heat(vehicle_id, master_switch=None, master_level=None, copilot_switch=None, copilot_level=None, serial_type="1", require_rc_token=False)` | Seat heating levels |
| `control_seats_wind(vehicle_id, master_switch=None, master_level=None, copilot_switch=None, copilot_level=None, serial_type="1", require_rc_token=False)` | Seat ventilation levels |
| `control_steering_wheel_heat(vehicle_id, open_value, serial_type="1", require_rc_token=False)` | Steering wheel heating |
| `control_charge_plan_add(vehicle_id, start_time, end_time, end_switch, plan_type=1, time_format=1, time_zone="GMT+08:00", serial_type="2", require_rc_token=False)` | Add a charging schedule plan |
| `control_charge_plan_delete(vehicle_id, plan_id, serial_type="2", require_rc_token=False)` | Delete a charging schedule plan |
| `control_charge_plan_validity(vehicle_id, plan_id, enabled, serial_type="2", require_rc_token=False)` | Enable/disable a charging schedule plan |
| `control_departure_plan_add(vehicle_id, start_time, weeks, plan_type=1, schedule_type=1, is_valid=1, serial_type="1", require_rc_token=False)` | Add a departure plan |
| `control_departure_plan_modify(vehicle_id, plan_id, start_time, weeks, plan_type=1, schedule_type=1, is_valid=1, serial_type="1", require_rc_token=False)` | Modify a departure plan |
| `control_departure_plan_delete(vehicle_id, plan_id, serial_type="1", require_rc_token=False)` | Delete a departure plan |
| `control_departure_plan_validity(vehicle_id, plan_id, enabled, serial_type="1", require_rc_token=False)` | Enable/disable a departure plan |
| `control_departure_plan_enabled(vehicle_id, plan_id, enabled, serial_type="1", require_rc_token=False)` | Start/stop a departure plan immediately |
| `control_heating_plan_add(vehicle_id, end_data, plan_type=1, serial_type="5", require_rc_token=False)` | Add a battery heating plan |
| `control_heating_plan_update(vehicle_id, plan_id, end_data, plan_type=1, serial_type="5", require_rc_token=False)` | Update a battery heating plan |
| `control_heating_plan_remove(vehicle_id, plan_id, serial_type="5", require_rc_token=False)` | Remove a battery heating plan |
| `control_heating_plan_availability(vehicle_id, plan_id, enabled, serial_type="5", require_rc_token=False)` | Enable/disable a battery heating plan |
| `control_fota_plan(vehicle_id, appointment, timestamp, serial_type="1", require_rc_token=False)` | Schedule an OTA upgrade appointment |
| `control_result(vehicle_id, command_id)` | Raw status payload of a signed command |
| `send_raw_command(vehicle_id, control, params=None, *, needs_pin=True, wait=True, timeout=30.0, interval=1.0)` | Diagnostics: send a signed `control/*` command and return a `RawCommandResult` |
| `control_result_status(vehicle_id, command_id)` | Classified `CommandResult` |

## Pending verification

Without a real Mazda account the following cannot be confirmed and remain *unverified*:

1. Which headers `cma-app-gw` accepts (whether the Changan header set applies as-is);
   `x-os-version` has no literal in the Mazda DEX and the APK profile sends it by parity.
2. The exact `condition/v2` and `function-config` response shapes (block names are assumed to
   match the Changan v1 shape, and only the v2 condition route exists in the Mazda app).
3. That the CA gateway accepts a Mazda account access token as `X-Tsp-User-Token` /
   `X-VCS-User-Token`, and one complete MQTT snapshot (topics, `secretKey`, parameter names).
4. The exact email-code login body (`salesCountry` is not a Mazda DEX literal) and the logout
   response; the password body follows the third-party live report but still needs our own capture.
5. The `departure-plans/plan-list` and `heating-plans/*` request bodies (builders
   VMP-extracted); the heating-plan serial type `5` follows the third-party report for two endpoints
   and our family-wide parity decision, and still needs our own capture.
6. The `serial_type` and `require_rc_token` defaults of the optional command families, recorded
   from the app constants and pending full live validation.
7. That the gateway enforces the PIN-only `rcToken` rule observed on the shared Changan backend
   with a Mazda vehicle.
