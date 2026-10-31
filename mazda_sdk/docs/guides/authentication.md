# Authentication guide

How to establish and keep a `MazdaClient` session: the email-code and password logins, the `/v2`
route variants, the signing keypair, the values to persist, and how to restore, refresh or end a
session.

> Protocol detail (endpoints, headers, encryption) lives in the
> [authentication section](../reference/api.md#5-authentication) of the reference. The whole
> `cma-app-gw` path is recovered from the **MAZDA 6e & CX-6e 1.2.3** app and pending validation
> with a real Mazda account; the flows marked *unverified* below must be confirmed with one.

## 1. Create the client

The client is an async context manager and creates its HTTP client lazily, so constructing one per
process is cheap:

```python
import asyncio

from mazda import MazdaClient


async def main() -> None:
    async with MazdaClient(country="ES") as client:
        ...  # log in, then read telemetry or send commands
```

- `country` is the sales country sent as `selectcountry` and used as the default `salesCountry` in
  the login flows.
- `environment` selects the regional gateway set (`prod_eu` for Europe, `preprod_eu` for its
  preproduction UAT hosts; see [Environments](../reference/api.md#2-environments)).
- `device_id` is a persistent client fingerprint. When you omit it, the SDK generates a random one;
  persist it and reuse it across restarts so the account sees a stable device.
- `x-os-version` is sent by parity with the verified Changan flow (*unverified*: the Mazda DEX has
  no literal for it). Every other header carries the declared app identity documented in the
  [request headers section](../reference/api.md#4-request-headers).

## 2. Log in with an email code

Two calls: request the code, then exchange it.

```python
await client.request_email_code("you@example.com")
code = input("Verification code: ").strip()
token = await client.login_with_email_code("you@example.com", code)
print("Logged in:", bool(token.access_token))
```

The email address is RSA-encrypted with the app's public key (PKCS#1 v1.5) before it leaves the
process. The login stores the session on the client (`access_token`, `refresh_token`, `cac_token`,
`user_id`, `ca_user_id`, `cac_user_id`) and returns the same values as an `AuthToken`.

Both calls accept optional arguments:

| Argument | Effect |
| --- | --- |
| `sales_country="ES"` | Overrides the client `country` for this call; the `salesCountry` key is not a Mazda DEX literal (*unverified*) |
| `pub_key="..."` | Registers an explicit public key instead of the stored or generated one |
| `use_v2=True` | Targets the `/v2` route (see [step 3](#3-the-v2-route-variants)) |

Wrong or expired codes raise `MazdaAuthError`; rate limits raise `MazdaRateLimitError` with the
gateway wait when it is known.

## 3. The `/v2` route variants

Both login endpoints exist in the app in a base form and a `/v2` form (`email-code-in/v2`,
`email-pass-in/v2`). Pass `use_v2=True` to select the newer route; the request body is the same in
both variants. Which variant the gateway prefers has not been verified with a real account
([reference](../reference/api.md#55-the-v2-route-variants)).

## 4. Log in with a password (unverified)

`login_with_email_password(email, password)` calls the route recovered from the app
(`LoginApi.emailLoginByPwd`). The app method body is VMP-extracted, so the field names are modelled
on the email-code flow and are **not verified** against live traffic; the verification-code flow is
the documented path.

```python
token = await client.login_with_email_password("you@example.com", "test-password")
```

Both the email and the password are RSA-encrypted before they leave the process
([reference](../reference/api.md#54-password-login-unverified)).

## 5. The signing keypair

Remote commands are signed with the RSA keypair the login registers as `pubKey`. Treat it as part
of the account identity:

- A login without key material generates a pair (RSA 1024-bit) and exposes it as
  `client.private_key_pem` and `client.public_key`.
- A stored pair is never replaced, and a login never registers a second public key while one is
  available: the order is the caller-provided key, `client.public_key`, the public key derived from
  `client.private_key_pem`, and only then a new keypair.
- If only `pub_key` is provided (no private key), signed commands raise `MazdaCommandNotReady`.

Utilities:

```python
private_key_pem, public_key = MazdaClient.generate_login_keypair()  # once, then persist
body = MazdaClient.public_key_body_from_private(private_key_pem)    # derive the pubKey body
client.set_login_keypair(private_key_pem, public_key)               # restore a persisted pair
```

## 6. What to persist

Store these values as secrets (OS keyring or the password manager of your application), never in
source control:

| Value | Attribute | Why |
| --- | --- | --- |
| Access token | `client.access_token` | Authenticates every request |
| Refresh token | `client.refresh_token` | Required by `refresh_tokens()` |
| CAC token | `client.cac_token` | Appended to `authorization` and used by the CA/MQTT path |
| Account user id | `client.user_id` | Required by the MQTT bootstrap |
| CA / CAC user ids | `client.ca_user_id`, `client.cac_user_id` | Kept for completeness and diagnostics |
| Device id | `client.device_id` | Stable client fingerprint |
| Private key | `client.private_key_pem` | Signs remote commands |
| Public key | `client.public_key` | Registered at login, reused on restore |

The remote-control PIN is a separate secret: set `client.control_pin = "000000"` (your own PIN)
before sending PIN-gated commands; see the [remote commands guide](remote-commands.md#2-provide-the-control-pin).

## 7. Restore a session

A restored client skips the login and keeps signing commands:

```python
client = MazdaClient(
    country="ES",
    device_id=device_id,
    private_key_pem=private_key_pem,
    public_key=public_key,
)
client.access_token = access_token
client.refresh_token = refresh_token
client.cac_token = cac_token
client.user_id = user_id
client.ca_user_id = ca_user_id
client.cac_user_id = cac_user_id
```

`set_login_keypair(private_key_pem)` is the alternative when you did not persist the public half;
it derives it from the private key.

## 8. Keep the session fresh

```python
if client.access_token_expires_soon():          # JWT exp within five minutes
    await client.refresh_tokens()
await client.refresh_tokens(force=True)         # after an authentication rejection
```

- `access_token_expires_soon(margin_seconds=300)` parses the JWT `exp` claim lazily, so it works on
  restored sessions; a token without a readable `exp` never counts as expiring.
- `refresh_tokens()` is throttled with a monotonic 30-minute window
  (`MAZDA_REFRESH_THROTTLE_SECONDS = 1800.0`) matching the app: a throttled call returns the
  current session without sending a request or raising.
- A refresh is single-flight (concurrent callers share one outcome) and runs proactively when the
  access token is about to expire. A failed attempt also occupies the window, like the app
  interceptor does.
- `force=True` bypasses the window after a `MazdaAuthError`.
- Omitted fields in the refresh response keep their previous values; when the response carries no
  new CAC token the SDK logs a warning and the CA/MQTT bootstrap keeps the previous token. A
  successful refresh invalidates the cached MQTT auth token.
- `refresh_tokens()` requires a stored `refresh_token`, otherwise `MazdaAuthError`.

## 9. Log out

```python
await client.logout()
```

The local session (`access_token`, `refresh_token`, `cac_token`, `rc_token`, expiry) is cleared
even when the remote call fails. Without an access token the call is a no-op. The logout request is
recovered from the app and **not verified live**
([reference](../reference/api.md#58-logout-unverified)).

## 10. When things fail

| Symptom | Exception | Action |
| --- | --- | --- |
| Missing, expired or rejected session | `MazdaAuthError` | Restore or re-run a login; refresh if you have a `refresh_token` |
| Gateway rate limit | `MazdaRateLimitError` | Wait `retry_after` seconds when set, then retry |
| Transport failure or timeout | `MazdaConnectionError` | Retry later; the request never reached the gateway |

The complete mapping is in the [errors guide](errors-and-diagnostics.md) and the
[error section](../reference/api.md#13-errors) of the reference.

## Next steps

- [Telemetry guide](telemetry.md): list vehicles, read their condition and the stored plans.
- [Remote commands guide](remote-commands.md): use the session to control the car.
- [Errors and diagnostics guide](errors-and-diagnostics.md): handle failures and log safely.
