# Mazda Python SDK

Async SDK for the telemetry and remote-control API of the **Mazda 6e and CX-6e** vehicles (the
Changan Deepal L07 and S07 twins). It talks to the CMA gateway the **MAZDA 6e & CX-6e** app uses
(`com.cma.mazda.eu`, version 1.2.3), not to the My Changan international gateway.

> Unofficial project, not affiliated with Mazda Motor Corporation or Changan Automobile. Use it at
> your own risk. Remote commands act on a real vehicle: make sure it is safe before locking doors,
> moving windows or starting the climate control.
>
> The protocol was recovered from the 1.2.3 APK. The parts that depend on the `cma-app-gw` gateway
> are pending validation with a real Mazda account; every recovered flow is labelled *unverified* in
> the [CMA gateway reference](docs/reference/api.md).

## Features

- ⚡ **Async:** built on `httpx` and `asyncio`.
- 🔐 **Authentication:** email login with a verification code or a password (`cma-app-auth`), with
  the RSA encryption the app uses, the `/v2` password route by default, the new-device email
  verification flow, session refresh and logout.
- 🚗 **Telemetry:** vehicle list, function configuration and condition (battery and charge state,
  AC/DC gun flags, charge currents, range, odometer, doors, windows, climate, seats, tires and fuel
  on PHEVs). MQTT uses the `ChrgSts` enum (`0`-`5`); REST also accepts the app's `0/4/6/7`
  completed/charging/paused states, never a non-zero flag.
- 📅 **Plans:** read the stored departure and heating plans, and write charge, departure and
  heating-plan commands.
- 📡 **MQTT:** CA bootstrap (`getConnConf`, `appGetCarConfFunc`, `getAuthTokenByUserId`) and live
  condition snapshots; the account auth token is reused within a one-minute window.
- 🎛️ **Remote control:** signed commands (climate, doors, windows, trunk, lights/horn, seats,
  charge, departure and heating plans) with the control PIN and a short-lived control token.
- 🚦 **Rate limits:** HTTP 429 responses and PIN lockouts raise a typed rate-limit error carrying
  the gateway's `Retry-After` value.
- 📐 **Strict typing:** models validated with Pydantic v2.
- 🩺 **Diagnostics:** optional redacted request/response logging and a DEBUG MQTT discovery mode.

## Requirements

- Python 3.10 or newer.
- Runtime dependencies: `httpx`, `pydantic` v2 and `cryptography`.

The package is independent from `deepal_sdk`: it does not import it and shares no state with it.
Both SDKs talk to the same CA/MQTT backend and embed the same login RSA key, but each one targets
its own REST gateway (`cma-app-gw` here, `intl-app-gw` there) with its own vendored code.

## Installation

The package is distributed from the repository (it is not on PyPI):

```bash
pip install -e mazda_sdk
```

For the test dependencies:

```bash
pip install -e "mazda_sdk[dev]"
```

The examples under `mazda_sdk/examples/` make the SDK importable from their own location, so they
also run from a clean checkout with any interpreter that has the runtime dependencies.

## Environments

| Identifier | REST | CA/MQTT |
| --- | --- | --- |
| `prod_eu` (default) | `https://cma-m.iov.changanauto.com.de/cma-app-gw` | `https://ca-m.iov.changanauto.com.de/user-apigw` |
| `preprod_eu` | `https://cma-m-uat.iov.changanauto.com.de/cma-app-gw` | `https://ca-m-uat.iov.changanauto.com.de/user-apigw` |
| `asia` | `https://cma.iov.changanauto.sg/cma-app-gw` | `https://ca-m.iov.changanauto.sg/user-apigw` |

The SDK defaults to the live-tested reference identification profile (`appid: cma`, `appversion:
V1.2.3`, iOS headers). Set `client_profile="apk"` to send the APK-derived Android profile
(`com.cma.mazda.eu`, `V1.2.0`). The EU values come from the app's `MazdaEnvBean`; the Asia hosts and `com.cma.mazda.sg` app id come from its APK ASEAN environment and the CA host is not verified live.

## Quickstart: password login

```python
import asyncio

from mazda import MazdaClient


async def main() -> None:
    async with MazdaClient(country="ES") as client:
        token = await client.login_with_email_password("you@example.com", "test-password")
        if token.email_verify:
            await client.request_device_code("you@example.com")
            code = input("Verification code received by email: ").strip()
            await client.verify_device_code("you@example.com", code)

        vehicles = await client.get_vehicles()
        for vehicle in vehicles:
            condition = await client.get_vehicle_condition(vehicle.car_id, vin=vehicle.vin)
            print(
                vehicle.series_name,
                condition.battery.soc_percentage,
                condition.total_odometer_km,
            )


asyncio.run(main())
```

The password login uses the app's `/v2` route by default and sends `loginTime`; pass
`use_v2=False` only for the v1 fallback, which keeps `salesCountry`. When the gateway does not
trust the `deviceid` yet, the login result carries `email_verify=True`: request the device code,
ask the user for it and call `verify_device_code` before reading vehicles. The password-login body
is based on third-party live evidence and our own capture is still pending.

Runnable example: `python mazda_sdk/examples/basic_status.py` (reads `MAZDA_EMAIL` and
`MAZDA_PASSWORD` from the environment).

### Persist the session

The access token, the command-signing keypair and the device id are account credentials. Persist
them so a restart does not force a new login (the app treats the keypair as a stable identity):

```python
# Save after login
access_token = token.access_token
refresh_token = token.refresh_token
cac_token = token.cac_token
user_id = client.user_id
private_key_pem = client.private_key_pem
public_key = client.public_key
device_id = client.device_id

# Restore later
client = MazdaClient(country="ES", device_id=device_id)
client.access_token = access_token
client.refresh_token = refresh_token
client.cac_token = cac_token
client.user_id = user_id
client.set_login_keypair(private_key_pem, public_key)
```

Store these values as secrets (for example in an OS keyring or the password manager of your
application), never in source control. The remote-control PIN (`client.control_pin`) is a separate
secret.

## Quickstart: email-code login

```python
import asyncio

from mazda import MazdaClient


async def main() -> None:
    async with MazdaClient(country="ES") as client:
        await client.request_email_code("you@example.com")
        code = input("Verification code received by email: ").strip()
        token = await client.login_with_email_code("you@example.com", code)
        print("Logged in:", bool(token.access_token))


asyncio.run(main())
```

Runnable example: `python mazda_sdk/examples/email_login_example.py`.

## Quickstart: MQTT telemetry

Vehicles whose `protocol_type` is `MQTT` do not refresh their state over REST; the SDK performs the
app's single-use MQTT exchange instead:

```python
import asyncio

from mazda import MazdaClient


async def main() -> None:
    async with MazdaClient(country="ES") as client:
        await client.login_with_email_password("you@example.com", "test-password")
        vehicle = (await client.get_vehicles())[0]
        if MazdaClient.is_mqtt_vehicle(vehicle):
            condition = await client.mqtt_condition(vehicle.car_id, vin=vehicle.vin)
        else:
            condition = await client.get_vehicle_condition(vehicle.car_id, vin=vehicle.vin)
        print(condition.battery.soc_percentage, condition.doors.locked)


asyncio.run(main())
```

Runnable example: `python mazda_sdk/examples/mqtt_status.py`. The whole MQTT path is pending live
validation with a real Mazda account; the bootstrap, the connection options and the parameter
mapping are documented in [`docs/reference/mqtt-telemetry.md`](docs/reference/mqtt-telemetry.md).

## Quickstart: signed remote control

Commands are signed with the login private key. Door, window and trunk commands additionally require
the remote-control PIN created with the account, which the SDK exchanges for a short-lived control
token:

```python
import asyncio

from mazda import CommandResultStatus, MazdaClient


async def main() -> None:
    async with MazdaClient(country="ES", device_id="restored-device-id") as client:
        # ... restore the session (see above) ...
        client.control_pin = "000000"  # gates the door, window and trunk commands

        command_id = await client.control_air_conditioner(
            "CAR_ID", enabled=True, target_temp_c=22.0
        )

        while True:
            result = await client.control_result_status("CAR_ID", command_id)
            if result.status is not CommandResultStatus.PENDING:
                break
            await asyncio.sleep(2)
        print(result.status, result.error_message)


asyncio.run(main())
```

See [`docs/reference/api.md`](docs/reference/api.md#11-remote-commands) for the complete command
list, the signature construction, the PIN/token rules and the command result codes.

## Error handling

All errors derive from `MazdaError`, so a single `except` can cover the SDK:

```python
from mazda import (
    MazdaAPIError,
    MazdaAuthError,
    MazdaCommandAuthError,
    MazdaCommandNotReady,
    MazdaConnectionError,
    MazdaRateLimitError,
)

try:
    condition = await client.get_vehicle_condition(vehicle.car_id)
except MazdaAuthError:
    ...  # the session is gone: log in again (or refresh the tokens with force=True)
except MazdaConnectionError:
    ...  # network or timeout: retry later
except MazdaAPIError as err:
    ...  # gateway rejected the call; err.code and err.status_code carry the detail
```

- `MazdaAuthError`: missing, expired or rejected session (HTTP 401/403 and the app kick-out codes).
- `MazdaRateLimitError`: the gateway rate-limits the request or the control PIN has no attempts
  left.
- `MazdaCommandAuthError`: the command-signing material was rejected, or the PIN is expired/not
  set.
- `MazdaCommandNotReady`: a signed command was attempted without the private key or the required
  PIN.
- `MazdaAPIError`: any other gateway or HTTP failure, with `code` and `status_code`.
- `MazdaConnectionError`: transport failure (`httpx.RequestError`).

The full code-to-exception mapping is in
[`docs/reference/api.md`](docs/reference/api.md#13-errors).

## Diagnostics

`MazdaClient(enable_api_logging=True)` logs every request and response at `WARNING` level with
tokens, keys, VINs, emails, phones, PINs, serial numbers, user ids and vehicle ids redacted, and
truncates long strings. Payload parsing never fails on missing groups: absent telemetry is reported
as `None`, `False` or `0` according to [`docs/reference/models.md`](docs/reference/models.md). A
`DEBUG` logger on `mazda_sdk` additionally prints the MQTT parameters the normalization does not
consume yet.

## Documentation

Task guides (step-by-step walkthroughs):

| Guide | Contents |
| --- | --- |
| [`docs/guides/authentication.md`](docs/guides/authentication.md) | Login flows, session persistence and restore, refresh and logout |
| [`docs/guides/telemetry.md`](docs/guides/telemetry.md) | Vehicles, condition, capabilities, plans and the REST/MQTT routing decision |
| [`docs/guides/remote-commands.md`](docs/guides/remote-commands.md) | Control PIN, signing prerequisites, command families and result polling |
| [`docs/guides/mqtt-telemetry.md`](docs/guides/mqtt-telemetry.md) | When MQTT applies and the single-use condition exchange |
| [`docs/guides/errors-and-diagnostics.md`](docs/guides/errors-and-diagnostics.md) | Error taxonomy in practice and redacted API logging |

Reference (protocol and models):

| Document | Contents |
| --- | --- |
| [`docs/reference/api.md`](docs/reference/api.md) | CMA gateway: environments, headers, login, session refresh, telemetry, capabilities, plans, signed commands, errors, diagnostics |
| [`docs/reference/mqtt-telemetry.md`](docs/reference/mqtt-telemetry.md) | MQTT bootstrap, connection options, exchange and parameter mapping |
| [`docs/reference/models.md`](docs/reference/models.md) | Every public Pydantic model, its fields and their semantics |

LLM-friendly entry points:

| File | Contents |
| --- | --- |
| [`llms.txt`](llms.txt) | Index of every document with one-line descriptions (llmstxt.org shape) |
| [`llms-full.txt`](llms-full.txt) | Every document concatenated verbatim for ingestion |

Regenerate them after changing any document with `python scripts/generate-llms-docs.py --sdk mazda`;
the SDK suite fails when they go stale.

Runnable examples:

| Example | Shows |
| --- | --- |
| [`examples/basic_status.py`](examples/basic_status.py) | Password login and REST telemetry |
| [`examples/email_login_example.py`](examples/email_login_example.py) | Email-code login against the CMA gateway |
| [`examples/mqtt_status.py`](examples/mqtt_status.py) | Live MQTT condition snapshot |

## Development

```bash
.venv/bin/python -m pytest mazda_sdk/tests -q
```

The test suite uses `httpx.MockTransport` and fake MQTT transports; it never contacts the real API
or a real broker. When changing the SDK, update the affected reference document and regenerate the
LLM files in the same change.

## Project layout

- `mazda/client.py`: main async client (`MazdaClient`).
- `mazda/models/`: Pydantic models (`Vehicle`, `VehicleCondition`, `AuthToken`, ...).
- `mazda/endpoints.py`: CMA gateway environments and endpoints.
- `mazda/mqtt.py`: MQTT 5.0 transport and parameter normalization.
- `mazda/redact.py`: diagnostics redaction.
- `examples/`: demonstration scripts.
