# Remote commands guide

How to send signed remote commands with `MazdaClient`: the prerequisites, the control PIN exchange,
every command family and how command results are polled.

> The full command reference — payloads, endpoints, serial-number family per command and the
> verified/recovered status of each one — lives in the
> [remote commands section](../reference/api.md#11-remote-commands) of the reference. The
> signed-command bodies are recovered from the app and pending validation with a real Mazda
> account.

## 1. Prerequisites

Four ingredients, in this order:

| Requirement | Where it comes from | What fails without it |
| --- | --- | --- |
| Login private key (`client.private_key_pem`) | The login keypair (see the [authentication guide](authentication.md#5-the-signing-keypair)) | `MazdaCommandNotReady` |
| Remote-control PIN (`client.control_pin`) | Created with the account in the official app | `MazdaCommandNotReady` on PIN-gated commands |
| Control token (`rc_token`) | Exchanged automatically from the PIN when a PIN-gated command runs | `MazdaCommandNotReady` when there is neither a token nor a PIN |
| Serial number | Fetched and decrypted by the SDK per command family (`1`, `2` or `5` for heating plans) | `MazdaCommandAuthError` when it cannot be fetched or decrypted |

Every command returns a **`commandId` string**; the vehicle executes asynchronously and the result
is polled (see [step 4](#4-poll-the-result)).

## 2. Provide the control PIN

```python
client.control_pin = "000000"  # the account's remote-control PIN
```

The PIN gates the door lock, the windows and the trunk. The SDK exchanges it automatically the
first time a PIN-gated command runs: it asks `get_security_code_status()` for the remaining
attempts, encrypts the PIN (`safeCode`) and stores the returned short-lived `rcToken` in
`client.rc_token`. When a command reuses a stale token the server rejects it once, and the SDK
re-exchanges the PIN and retries that command a single time.

You can also drive the exchange yourself:

```python
status = await client.get_security_code_status()   # retryQuantity and PIN state
await client.check_control_code("000000")           # stores and returns the rc_token
```

Or supply the PIN for a single door command, which forces a fresh exchange and never reuses a token
obtained with another PIN:

```python
await client.control_doors(vehicle_id, True, pin="654321")
```

- No remaining attempts (`retryQuantity <= 0`) ⇒ `MazdaRateLimitError`, and no exchange is attempted.
- Wrong PIN ⇒ `MazdaPinError` with `attempts_left` when the status reported it.
- Expired (`HW_1_1_01_073`) or not-set (`HW_1_1_01_074`) PIN ⇒ `MazdaCommandAuthError`; create or
  reset the PIN in the Mazda app with the same account.
- A response without an `rcToken` ⇒ `MazdaCommandAuthError`.
- `check_control_code()` stores only the returned `rcToken`, not the PIN, so set
  `client.control_pin` for the automatic exchange inside commands.

## 3. Send a command

```python
command_id = await client.control_air_conditioner(
    vehicle.car_id, enabled=True, target_temp_c=22.0
)
```

Every method and its defaults (verified against `client.py`; "PIN" marks commands that require and
send `rcToken`, "Optional" the families whose `require_rc_token` defaults to `False`):

| Family | Method and defaults | PIN |
| --- | --- | --- |
| Climate | `control_air_conditioner(vehicle_id, enabled, target_temp_c, run_time=15, wind_mode=None)` | No |
| Climate | `control_defrost(vehicle_id, enabled, serial_type="1", require_rc_token=False)` | Optional |
| Refresh | `control_condition_inquiry(vehicle_id)` | No |
| Locks | `control_doors(vehicle_id, open_value)` | **Yes** |
| Locks | `control_windows(vehicle_id, open_value, open_type=None)` | **Yes** |
| Locks | `control_trunk(vehicle_id, open_value)` | **Yes** |
| Lights and horn | `control_flashing_honking(vehicle_id, action_type)` | No |
| Seats and wheel | `control_seats_heat(vehicle_id, master_switch=None, master_level=None, copilot_switch=None, copilot_level=None, serial_type="1", require_rc_token=False)` | Optional |
| Seats and wheel | `control_seats_wind(vehicle_id, master_switch=None, master_level=None, copilot_switch=None, copilot_level=None, serial_type="1", require_rc_token=False)` | Optional |
| Seats and wheel | `control_steering_wheel_heat(vehicle_id, open_value, serial_type="1", require_rc_token=False)` | Optional |
| Charging | `control_charge_limit(vehicle_id, percentage)` | No |
| Charging | `control_charge_schedule(vehicle_id, plan_id, start_time, end_time, enabled, plan_type=1, time_format=1, time_zone="GMT+08:00")` | No |
| Charge plans | `control_charge_plan_add(vehicle_id, start_time, end_time, end_switch, plan_type=1, time_format=1, time_zone="GMT+08:00", serial_type="2", require_rc_token=False)` | Optional |
| Charge plans | `control_charge_plan_delete(vehicle_id, plan_id, serial_type="2", require_rc_token=False)` | Optional |
| Charge plans | `control_charge_plan_validity(vehicle_id, plan_id, enabled, serial_type="2", require_rc_token=False)` | Optional |
| Departure plans | `control_departure_plan_add(vehicle_id, start_time, weeks, plan_type=1, schedule_type=1, is_valid=1, serial_type="1", require_rc_token=False)` | Optional |
| Departure plans | `control_departure_plan_modify(vehicle_id, plan_id, start_time, weeks, plan_type=1, schedule_type=1, is_valid=1, serial_type="1", require_rc_token=False)` | Optional |
| Departure plans | `control_departure_plan_delete(vehicle_id, plan_id, serial_type="1", require_rc_token=False)` | Optional |
| Departure plans | `control_departure_plan_validity(vehicle_id, plan_id, enabled, serial_type="1", require_rc_token=False)` | Optional |
| Departure plans | `control_departure_plan_enabled(vehicle_id, plan_id, enabled, serial_type="1", require_rc_token=False)` | Optional |
| Heating plans | `control_heating_plan_add(vehicle_id, end_data, plan_type=1, serial_type="5", require_rc_token=False)` | Optional |
| Heating plans | `control_heating_plan_update(vehicle_id, plan_id, end_data, plan_type=1, serial_type="5", require_rc_token=False)` | Optional |
| Heating plans | `control_heating_plan_remove(vehicle_id, plan_id, serial_type="5", require_rc_token=False)` | Optional |
| Heating plans | `control_heating_plan_availability(vehicle_id, plan_id, enabled, serial_type="5", require_rc_token=False)` | Optional |
| Vehicle | `control_fota_plan(vehicle_id, appointment, timestamp, serial_type="1", require_rc_token=False)` | Optional |

Details that matter:

- `control_air_conditioner` takes the target temperature in degrees Celsius and converts it to the
  app's tenths-of-degree wire value; `run_time` is in minutes. The live-tested default is 15
  minutes without `windMode`; pass `run_time=30, wind_mode=1` for the APK shape.
- `control_windows` omits `openType` by default because the third-party live report says a European
  6e rejects opening with `openType: 10`; pass `open_type=10` only for an A/B test.
- Flash and horn codes are the `FLASH_HONK_*` constants exported by the package:
  `FLASH_HONK_OFF = 0`, `FLASH_HONK_FLASH = 1`, `FLASH_HONK_BEE = 2`,
  `FLASH_HONK_FLASH_BEE = 3`.
- Seat commands serialize only the positions you pass; turning a seat off sends `switch: 0`
  without a level because a zero level is rejected by the gateway (`COMMON_1_1_01_005`).
- The battery heating-plan family uses serial type `5` by default; the third-party report covers
  `update-plan` and `plan-availability`, and extending it to the whole family is our parity
  decision (see `docs/mazda-api.md` §9). The charge-plan family keeps `2`.
- `planId` is a string for the charge and heating-plan families and an integer for the departure
  family, matching the app payloads.
- The optional families accept `serial_type` and `require_rc_token` overrides; the defaults come
  from the app constants and are pending full live validation.
- The body never carries `rcToken` for the non-PIN families even when a cached token exists,
  because the gateway rejects it there (`COMMON_1_1_01_008` on the shared Changan backend, pending
  Mazda confirmation).
- `send_raw_command(vehicle_id, control, params, *, needs_pin=True, wait=True, timeout=30.0, interval=1.0)` is the diagnostics
  escape hatch: it validates that `control` stays inside the `control/*` family, sends it through
  the same signing flow and returns a `RawCommandResult` (`command_id` plus the polled
  `CommandResult`). It raises `MazdaAPIError` when the command does not confirm before `timeout`.
  It is meant for live verification, not for routine automations.

## 4. Poll the result

```python
import asyncio

from mazda import CommandResultStatus

while True:
    result = await client.control_result_status(vehicle.car_id, command_id)
    if result.status is not CommandResultStatus.PENDING:
        break
    await asyncio.sleep(2)

print(result.status, result.error_message)
```

`control_result(vehicle_id, command_id)` returns the raw gateway dictionary;
`control_result_status(...)` classifies it into a `CommandResult`:

| `resultCode` | `status` | Meaning |
| --- | --- | --- |
| absent, `-100` | `pending` | The vehicle has not answered yet |
| `0`, `1201` | `success` | Executed |
| `1015` | `already_done` | The state was already the requested one |
| `-1`, `-2`, unknown or non-numeric | `failed` | Refused or failed; `error_message` carries `errorMsg` |

There is no SDK-side timeout: poll at your own cadence and stop when the status is no longer
`pending`. A signed command whose response does not carry a `commandId` raises `MazdaAPIError`
instead of returning an id.

## 5. Repeating physical commands

Flash and horn drive a real physical cycle on the car: a new request is refused until the cycle
finishes (about 30 seconds for flash and 6 seconds for horn, measured on the shared Changan
platform; pending Mazda confirmation). When you repeat one too soon, wait for the cycle instead of
hammering the gateway — the vehicle would reject the repeats anyway.

## 6. The signature (what the SDK does for you)

Every command body is signed with the login private key:

- `sign_payload(payload, omit_keys=None)` builds the canonical string (alphabetically sorted
  `key=value` pairs joined with `&`), signs it with RSA PKCS#1 v1.5 + SHA-256 and base64-MIME
  encodes it.
- The default `app` policy excludes exactly `sign`, `class` and `command`; the per-command
  `omit_keys` are only used by the `legacy` policy (`signing_policy="legacy"`).
- The body carries `seriralNo` (the gateway's spelling) and `vehicleId` next to the
  command-specific keys; `rcToken` is serialized only by the PIN-gated commands.

The construction is documented in detail in the
[signature section](../reference/api.md#113-signature-construction) of the reference.

## 7. Command-specific errors

| Situation | Exception |
| --- | --- |
| Signed command without a private key or a required PIN | `MazdaCommandNotReady` |
| PIN expired (`HW_1_1_01_073`) or not set (`HW_1_1_01_074`) | `MazdaCommandAuthError` |
| Serial fetch/decrypt failure (`COMMON_1_1_01_001`) or a check-code response without an `rcToken` | `MazdaCommandAuthError` |
| PIN attempts exhausted (`HW_1_1_01_047`) or `retryQuantity <= 0` | `MazdaRateLimitError` |
| Command response without a `commandId` | `MazdaAPIError` |
| Any other gateway code | `MazdaAPIError` with `code` |

## 8. End-to-end example

```python
import asyncio

from mazda import (
    CommandResultStatus,
    MazdaClient,
    MazdaCommandAuthError,
    MazdaCommandNotReady,
)


async def main() -> None:
    async with MazdaClient(country="ES", device_id="restored-device-id") as client:
        # ... restore the session (authentication guide, step 7) ...
        client.control_pin = "000000"

        try:
            command_id = await client.control_doors("CAR_ID", open_value=False)
        except MazdaCommandNotReady as err:
            print("Missing key or PIN:", err)
            return
        except MazdaCommandAuthError as err:
            print("PIN problem:", err)
            return

        while True:
            result = await client.control_result_status("CAR_ID", command_id)
            if result.status is not CommandResultStatus.PENDING:
                break
            await asyncio.sleep(2)
        print("Lock:", result.status, result.error_message)


asyncio.run(main())
```

## Next steps

- [Errors and diagnostics guide](errors-and-diagnostics.md): the complete failure taxonomy.
- [CMA gateway reference](../reference/api.md#11-remote-commands): endpoints, payloads and the
  verified/recovered status of every command.
