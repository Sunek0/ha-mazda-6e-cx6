# Changelog

## 0.3.0 - 2026-11-04

### Added

- Account-level setup: one config entry now loads every vehicle on the account.
- Client identification profiles: `reference` (live-tested iOS headers, default) and `apk`.
- Asia/Pacific gateway environment.
- Human-readable vehicle, power and charge state sensors.

### Changed

- Devices and entity unique ids now use the VIN, with an in-place registry migration.
- The scan interval is configured in minutes (`1-60`, default `5`).
- Climate runs for 15 minutes without `windMode`, matching the live-tested reference.
- The charging schedule switches through `charge/validity`, preserves `endSwitch` and uses the
  plan timezone or the local offset.
- The battery preheat plan is refreshed on every poll and enabled through `update-plan`.
- Manual refresh waits 30 seconds before polling the fresh condition.
- Preconditioning buttons report failed steps, and enabling a plan or the schedule clears a skip.
- Missing telemetry is reported as unknown instead of closed or off.
- Diagnostics redact vehicle ids, nicknames and licence plates.

### Fixed

- Seat, find-car and charging-plan entities are only created for supported vehicles.
- Windows and trunk covers remain available without a stored PIN and report the missing PIN.
- REST and MQTT charge states now drive the charging binary sensor and charge mode consistently.

### Breaking changes

- The config entry is now account-level instead of tied to the first VIN.
- Existing entities are migrated to VIN-based unique ids; entity ids are preserved.
- The scan interval option changed from seconds to minutes.
