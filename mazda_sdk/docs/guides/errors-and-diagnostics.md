# Errors and diagnostics guide

How the SDK reports failures, how to react to each class and how to log traffic without leaking
credentials.

> The exact gateway code lists live in the [error section](../reference/api.md#13-errors) of the
> reference; this guide is about handling them in an application. The gateway flows are pending
> validation with a real Mazda account, so the code-to-exception mapping may still grow.

## 1. The taxonomy

```
MazdaError
├── MazdaAuthError
│   ├── MazdaCommandAuthError    # signing material rejected, PIN expired or not set
│   └── MazdaCommandNotReady     # private key or PIN missing before signing
├── MazdaAPIError                # any other gateway or HTTP failure (code, status_code)
│   └── MazdaRateLimitError      # 429 or business rate limit (retry_after)
└── MazdaConnectionError         # transport failure (httpx.RequestError)
```

Every error derives from `MazdaError`, so one `except` can cover the SDK.
`MazdaRateLimitError` extends `MazdaAPIError`, and `MazdaCommandAuthError` and
`MazdaCommandNotReady` extend `MazdaAuthError`, so existing `except MazdaAPIError` /
`except MazdaAuthError` clauses keep working. Error messages include the gateway code when one is
available.

## 2. React to each class

| Situation | Exception | What to do |
| --- | --- | --- |
| HTTP 401/403 or an app kick-out code | `MazdaAuthError` | Restore or re-login; `refresh_tokens(force=True)` first when you have a refresh token |
| HTTP 429 or a gateway rate limit (`CAC_1_1_01_033`) | `MazdaRateLimitError` | Wait `retry_after` seconds when set, then retry |
| PIN attempts exhausted (`HW_1_1_01_047`) or `retryQuantity <= 0` | `MazdaRateLimitError` | Reset the PIN in the app; there is no SDK-side unlock |
| PIN expired (`HW_1_1_01_073`) or not set (`HW_1_1_01_074`) | `MazdaCommandAuthError` | Create or reset the PIN with the account used by your application |
| Serial fetch/decrypt failure (`COMMON_1_1_01_001`) or a check-code response without an `rcToken` | `MazdaCommandAuthError` | Check the keypair and retry; the SDK re-exchanges the PIN once automatically |
| Signed command without key or required PIN | `MazdaCommandNotReady` | Fix the prerequisites before retrying (see the [commands guide](remote-commands.md#1-prerequisites)) |
| Any other `success: false` code, a non-2xx HTTP status or a command response without a `commandId` | `MazdaAPIError` | Inspect `code` / `status_code`; usually not retryable without a change |
| Transport failure or timeout | `MazdaConnectionError` | Retry later; the request never reached the gateway |
| MQTT bootstrap failure (CONNACK rejection, missing topics or `authToken`, mid-exchange timeout) | `MazdaAPIError` | Fall back to the REST condition (see the [MQTT guide](mqtt-telemetry.md#6-reading-the-result)) |

## 3. Retry pattern

```python
import asyncio

from mazda import MazdaAuthError, MazdaConnectionError, MazdaRateLimitError


async def read_condition(client, car_id):
    try:
        return await client.get_vehicle_condition(car_id)
    except MazdaRateLimitError as err:
        await asyncio.sleep(err.retry_after or 60)
        return await client.get_vehicle_condition(car_id)
    except MazdaAuthError:
        await client.refresh_tokens(force=True)
        return await client.get_vehicle_condition(car_id)
    except MazdaConnectionError:
        raise  # let the caller decide how to back off
```

- `retry_after` carries the gateway's `Retry-After` value when it sent a positive one, and is
  `None` for business rate limits without a wait.
- A forced refresh is single-flight, so concurrent failures do not storm the gateway, and its
  failures also occupy the 30-minute throttle window.
- Avoid unbounded retry loops: a second `MazdaAuthError` after a refresh means the session is gone
  and a new login is required.

## 4. Redacted diagnostics

Pass `enable_api_logging=True` to log every request and response at `WARNING` level:

```python
client = MazdaClient(country="ES", enable_api_logging=True)
```

- Tokens, keys, VINs, emails, phones, PINs, serial numbers, user ids and vehicle ids are masked;
  strings longer than 500 characters are truncated (`mazda/redact.py`).
- Only non-sensitive headers are logged as-is: `selectcountry`, `appversion`, `language`,
  `x-os-version`, `x-tsp-timestamp`, `x-vcs-timestamp` (the last two are never sent by this
  client; they are in the safe list for parity with the shared redaction module).
- Logins and refreshes log **booleans** for whether `token`, `refreshToken`, `cacToken`, `userId`,
  `caUserId` and `cacUserId` arrived, never the values.
- Unmapped MQTT parameters and the `service_code` groups the normalization skips can be surfaced by
  enabling `DEBUG` on the `mazda_sdk` logger:

```python
import logging

logging.getLogger("mazda_sdk").setLevel(logging.DEBUG)
```

## 5. Keeping secrets out of your logs

- The SDK never logs credential values itself, but your application can: catch the exceptions and
  log `err.code` / `err.status_code`, not the payloads you passed in.
- Store tokens, the signing keypair and the control PIN in a secret store; never in source control
  or plain-text config files (see [what to persist](authentication.md#6-what-to-persist)).

## Next steps

- [CMA gateway reference](../reference/api.md#13-errors): the complete code-to-exception mapping.
- [Remote commands guide](remote-commands.md#7-command-specific-errors): command-specific failures.
