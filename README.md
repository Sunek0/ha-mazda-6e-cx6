# ha-mazda-6e-cx6

Home Assistant custom integration for **Mazda 6e** and **Mazda CX-6e** connected vehicles over the official Mazda app backend (`com.cma.mazda.eu`).

## Important warnings

- Unofficial project, not affiliated with Mazda or Changan Automobile. Use it at your own risk.
- Remote commands act on the real vehicle. Make sure it is safe before using locks, windows, trunk,
  climate, lights or horn.
- It cannot drive the car: the BLE/digital-key path is not implemented.
- The Mazda gateway has not been verified with a real account and vehicle yet (see
  **Troubleshooting**). Treat the integration as experimental until that happens.
- Signing in with an account can sign that account out of the official Mazda app, and signing in to
  the app again can invalidate the Home Assistant session. Use a **secondary account** shared from
  your main account to avoid this (see below).

## Supported vehicles

The integration talks to the Mazda CMA gateway the MAZDA 6e & CX-6e app uses.

| Model | Notes |
| --- | --- |
| Mazda 6e | Telemetry and signed remote controls through the REST API; MQTT telemetry when the API reports `protocolType: MQTT`. |
| Mazda CX-6e | Telemetry and signed remote controls through the REST API; MQTT telemetry when the API reports `protocolType: MQTT`. |

Vehicles whose API reports `protocolType: MQTT` report telemetry through the CA/MQTT gateway and
stay read-only unless you enable the experimental remote controls option; the rest use the signed
REST command flow. Controls also depend on what each car and account allow. For a model not listed
here, telemetry and the generic vehicle image still work.

## Recommended setup: use a secondary account

Logging in to Home Assistant with your main Mazda app account can sign it out of your phone. The
recommended setup is to create a second account, share the vehicle from the main account and use the
secondary account only for Home Assistant:

1. In the Mazda app, create a new account with a different email and note its credentials.
2. Still signed in with your **main** account, open the vehicle, tap **Share** and invite the new
   account.
3. Sign in to the app with the **new** account and accept the shared vehicle control.
4. If you want to control the doors, windows or trunk, create the control PIN with the new account:
   try to lower the windows from the app, it asks you to create a PIN, create it and check that the
   command works. Those commands are signed with the PIN and require it; climate, lights and horn do
   not need it.
5. Sign out of the app and add the integration in Home Assistant with the **new** account. Your main
   account can stay signed in on the phone.

## Requirements

- Home Assistant 2026.3.0 or newer, matching the `homeassistant` baseline in `hacs.json`
  (Python 3.13+; Home Assistant 2026.9 uses Python 3.14).
- A Mazda app account (`com.cma.mazda.eu`) with at least one 6e or CX-6e linked. The HACS metadata
  advertises the countries with a translated language: Spain, Portugal, the United Kingdom, Ireland,
  France, Belgium, Luxembourg, Germany, Austria, Switzerland, Italy and Greece.

## Installation

### HACS

1. In HACS, add this repository as a custom repository of type **Integration**:
   `https://github.com/Sunek0/ha-mazda-6e-cx6`.
2. Install **Mazda 6e & CX-6e** and restart Home Assistant.
3. Add the integration from **Settings > Devices & services** and sign in with the account email and
   password, or request an email verification code.

Updating keeps the same `mazda_6e_cx6` domain, so no reconfiguration is needed.

### Manual

1. Copy `custom_components/mazda_6e_cx6/` into your Home Assistant `config/custom_components/`
   directory.
2. Restart Home Assistant and add the integration as described above.

## Configuration

Open **Settings > Devices & services > Mazda 6e & CX-6e > Configure** to change these options:

- **Enable experimental remote controls for MQTT vehicles**: required to control climate, lights and
  horn on vehicles that report over MQTT. Without it, those vehicles stay read-only.
- **Store control PIN** and **Remote control PIN**: the PIN is validated against the account before
  it is saved. The door lock can also ask for it on demand; windows and the trunk need it stored
  because Home Assistant covers cannot prompt. Use the PIN created with the account Home Assistant
  signs in with (the secondary one); a PIN created with another account is rejected.
- **Scan interval** (`1-60` minutes, default `5`), **API logging**, **regional environment**
  (Europe, preproduction or Asia/Pacific), **client identification profile** and **declared Android
  version** (APK profile only): polling cadence and troubleshooting helpers. Leave the defaults
  unless you are debugging.

## Supported features

### Authentication and session

- Email and password login, with a new-device email verification step when Mazda does not trust the
  device, the email verification code flow as an alternative, automatic token refresh and a
  reauthentication flow. One config entry represents the whole account and loads every vehicle.
- The account vehicle list is re-checked at most every ten minutes, so a vehicle added to or
  removed from the account appears (or disappears) without reloading the entry by hand.
- Integration options for the scan interval in minutes, API logging, the regional environment, the
  client identification profile and the declared Android version.

### Telemetry

- REST telemetry: battery and range, charging state and currents, AC/DC gun flags, remaining
  charge time, charge limit, charge schedule and plan, doors, windows, climate, seats, tires and
  lamps. MQTT uses the `ChrgSts` enum (`0`-`5`, only `3`/`4` charging) and REST accepts the app's
  `0/4/6/7` completed/charging/paused states; the state sensors expose human-readable labels and
  keep the raw code as an attribute.
- A missing door, window, lamp or charger field is shown as unknown, never as closed or off.
- Charging sessions: the charging sensor exposes the current and last session (start/end time,
  battery level and range) and the integration reads only charging vehicles every ten minutes.
- MQTT telemetry for MQTT-backed vehicles through the CA gateway, including the mileage fields.
  For European production accounts, enable **Live vehicle telemetry** in the integration options
  to receive incremental updates from eligible vehicles. The connection is read-only and requires
  no local MQTT broker. The integration keeps polling REST at your selected interval to reconcile
  readings and continues doing so if a vehicle has no live connection.
- Live charging reports can distinguish charging, completed, paused and waiting when the vehicle
  supplies those states. The AC/DC type is shown when a connector reading identifies it.
- Fuel telemetry on PHEV/range-extender vehicles (fuel level, fuel range and tank capacity); the
  entities are only created when the vehicle reports the fuel capability and its model is not a
  BEV, so electric vehicles keep their entity set minimal.
- One Home Assistant device per vehicle, with translated entity names.

### Remote controls

- Signed REST commands: climate, door lock, windows, trunk, charge limit, charge schedule, departure
  plans, lights and horn.
- Comfort commands: seat heating and ventilation levels, steering-wheel heating and front defrost.
- Climate shows the interior temperature and supports on/off. A temperature-only change while the
  climate is off or its state is unknown stores the target across restarts. The next explicit
  turn-on uses the saved target.
  Remote climate runs for 15 minutes, matching the live-tested profile.
- The door lock is created with the login keypair and asks for the six-digit control PIN when none
  is stored; stored-PIN entries lock without a prompt. Windows and the trunk stay visible without a
  stored PIN and report a translated missing-PIN error when used.
- Seat controls, find-car buttons and charging-schedule entities are only created when the car
  declares the matching capability or reports the plan.
- The car's own battery preheating plan is exposed as a switch and a time entity when the vehicle
  reports it; enabling uses `heating-plans/update-plan`, disabling uses `plan-availability`, and the
  plan is refreshed on every poll. The switch and time entities are created when the plan is
  present at setup; if the car starts reporting a plan later, reload the entry once.
- The charging-schedule switch toggles through `charge/validity`; editing a time preserves the
  plan's `endSwitch` and uses the plan timezone or the local offset.

### Preconditioning

- **Departure plans** are config subentries (*Add departure plan* on the integration page): name,
  time, weekdays, temperature and optional frost protection. Each plan gets its own device with a
  switch, a departure time, a temperature and a frost threshold.
- The **profile** controls the automatic runs: enabled, lead time (5-30 min), target temperature,
  driver seat heating, steering-wheel heating, defrost, battery preheating, weather source and a
  minimum temperature. These settings are stored in Home Assistant and survive restarts.
- **Weather-aware runs**: with a `weather.*` source, a plan only runs when the hourly forecast at
  departure is below the profile minimum, falling back to the day's low when the departure lies
  beyond the hourly forecast; a forecast that cannot be read never blocks the run. **Frost
  protection** adds defrost and steering-wheel heating when the plan threshold is met.
- **Skip next departure** and **Undo skip** buttons are available, and switching a plan or the
  schedule on clears a pending skip. The last run is exposed on the next-departure sensor. Start and
  stop buttons report failed steps with a translated error. Every run fires the
  `mazda_preconditioning` event with the action, source, departure, plan, frost flag and failed
  steps.
- Services for automations: `mazda_6e_cx6.start_preconditioning` (optional temperature, duration,
  seat, steering wheel, defrost and battery overrides), `stop_preconditioning` and
  `skip_next_departure`. A `device_id` is only needed with several cars.
- Dashboard entities include next departure, next start, forecast at departure, start/stop/skip/undo
  buttons, the profile numbers and selects, and the schedule/profile switches.

### Vehicle image

- One image entity per vehicle: the API picture when it loads, and a bundled per-model placeholder
  (Mazda 6e, Mazda CX-6e or a generic Mazda image) served instantly otherwise, so the device page
  always shows a picture even when the API image is slow or missing.

### Diagnostics

- Redacted diagnostics download with the mapped telemetry, the raw payloads, the unmapped MQTT keys
  and the per-vehicle capability codes reported by the app backend.
- The administrator-only `mazda_6e_cx6.send_raw_command` service sends a signed
  `cma-app-car-control/api/control/*` command and returns the car's answer. It is a live
  verification tool for the protocol, **not** a normal automation API, and the car really executes
  the command:

  ```yaml
  action: mazda_6e_cx6.send_raw_command
  data:
    control: windows
    params:
      command: window
      open: false
    needs_pin: true
  response_variable: raw_result
  ```

  The service uses `SupportsResponse.ONLY`, so a `response_variable` is required. `device_id` is
  only needed with multiple cars. The service is restricted to administrators, redacts credential
  keys from the returned payload and never returns the control PIN or session tokens.

## Troubleshooting

- **"Authentication failed"**: check the email and password, or request a new verification code.
  Repeated failures can rate-limit the account; wait before retrying.
- **Rate limited by the gateway**: the integration defers the next refresh using the gateway's
  `Retry-After` when it is provided, and never polls sooner than the configured scan interval.
- **No entities**: the account may have no vehicle linked, or the vehicle reports a model the
  integration does not know; telemetry and the generic image still work.
- **"Remote control PIN is not set" although a PIN is configured in Home Assistant**: the PIN was
  not created in the account Home Assistant uses. Sign in to the app with that account, create the
  PIN (step 4 above) and save it again in the integration options.
- **The lock asks for a PIN on every action**: enable **Store control PIN** and save it; windows and
  the trunk only work with a stored PIN.
- **Upgrading from 0.2**: the integration now stores one account entry, uses VIN-based device and
  unique ids and stores the scan interval in minutes. Existing entity ids are preserved by an
  in-place registry migration; the old `vehicle_id` is kept only as a cleanup fallback and the VIN
  is adopted automatically.
- **Home Assistant asks to reauthenticate**: the session was invalidated from the app or another
  device. Sign in again; using the secondary account avoids most of these.
- **Values look stale**: the vehicle only reports telemetry while it is awake; the integration shows
  the last known snapshot until the car reports again.
- **Commands rejected**: the control PIN must be created with the account used by Home Assistant.
- **MQTT vehicles read-only**: enable the experimental MQTT controls option.
- **Fuel entities are missing on a PHEV**: the integration creates them only when the vehicle's
  function configuration reports `#oilMileage` and the model is not a BEV. Check `capabilities` in
  the diagnostics.
- **A telemetry field is missing**: download the diagnostics from the device page and check
  `unmapped_mqtt_keys`; enable debug logging for `mazda_sdk` to see the candidate values in the
  Home Assistant log. Credentials, VIN and location-like values are redacted in the report.
- **Login, telemetry or commands fail with gateway errors**: the Mazda gateway behaviour is still
  pending live verification. Enable **Log redacted API traffic**, reproduce the failure and report
  it with the redacted log.

## Repository layout and development

This GitHub repository is the distribution mirror HACS reads. Development happens in the
canonical GitLab repository (`https://scm.suneko.es/DreamApps/ha-mazda`); do not open pull
requests here.

| Path | Contents |
| --- | --- |
| `custom_components/mazda_6e_cx6/` | Home Assistant integration |
| `mazda_sdk/` | Async Python SDK, its tests, examples and guides |
| `docs/` | Private reverse-engineering evidence and the release process (not published to the mirror) |
| `openspec/` | Change proposals and capability specs (not published to the mirror) |
| `scripts/` | LLM documentation generator and GitHub mirror sync |

```bash
python -m venv .venv
.venv/bin/pip install -e "mazda_sdk[dev,ha]"
.venv/bin/python -m pytest mazda_sdk/tests -q
.venv/bin/python mazda_sdk/examples/basic_status.py
```

The SDK documentation lives in `mazda_sdk/docs/` and is also published as `mazda_sdk/llms.txt` and
`mazda_sdk/llms-full.txt`. Releases are tagged `vX.Y.Z` from the `main` branch and published with
`scripts/sync-github.sh`; see `docs/releasing.md` for the full checklist.

## Disclaimer

Unofficial project, not affiliated with Mazda or Changan Automobile. Use it at your own risk.
