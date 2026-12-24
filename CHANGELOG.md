# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.1.0] - 2026-12-23

### Fixed

- Setup is retried by itself if the Moogo cloud or the network is down when Home Assistant starts.
- Home Assistant asks for new credentials when Moogo rejects the saved ones. Before, the integration failed to load or silently switched to public data only.
- Devices come back by themselves after a login that failed for a temporary reason.
- While polling, logins are at least 5 minutes apart, and all logins stop for 24 hours after Moogo's lockout response. A start or stop command can log in sooner, but at most every 30 seconds. Restarting Home Assistant resets this.
- Active Schedules follows changes made in the Moogo app (every 5 minutes). Before, it only updated on a reload.
- Sensors become unavailable after three failed status updates in a row, or when two device lists in a row do not contain the device, instead of showing old values.
- A stop gets through or fails visibly, as long as the integration is loaded and the device is in the account. The spray switch stays available during an outage, after the session ended and while the device is offline. It then shows "unknown". Before, it was unavailable, and Home Assistant drops commands for unavailable switches without an error.
- A failed status update no longer makes a device look offline and stopped.
- A start is sent only once, and only if Moogo reports the status of the device first. Before, it was repeated up to 5 times if the device did not confirm it.
- Toggling the switch while its state is unknown, or while it is being started, stops the device. It never starts it.
- The spray switch shows its new state right after a command.
- The API Status sensor reports "Disconnected" during an outage instead of becoming unavailable.
- Adding an account logs in two times instead of three.
- Timeouts during setup are reported as a connection problem.
- Entering only an email or only a password is an error. Before, it silently selected public data only, and reconfiguring that way erased the saved account.
- Diagnostics no longer contain the account's email address.

### Changed

- A start or stop command that fails now raises an error, so automations and scripts end at that action. Before, the failure was only logged. If a script starts and later stops the device, add `continue_on_error: true` to the start action so that the stop always runs. If it is unclear whether the device started, a warning is logged and the script goes on.
- The spray switch shows "unknown" instead of "unavailable" during an outage or while the device is offline.
- Sensors can become unavailable sooner than before. An automation with a `numeric_state` trigger can run when the sensor comes back; the README shows a condition that prevents it.
- The minimum Home Assistant version is 2025.11.0. Older versions could not install the pymoogo library that 2.0.0 and later need.

### Development

- CI runs the tests, including new ones that run the integration in Home Assistant 2025.11.0 and 2026.10.4.

## [2.0.1] - 2025-11-26

### Changed

- Refactored integration to use the [pymoogo](https://github.com/joyfulhouse/pymoogo) library for all API interactions.
- Improved code quality and maintainability throughout.
- Updated CI workflows for pymoogo-based architecture.

### Added

- Exponential backoff retry logic for device operations.
- HACS and Hassfest GitHub Actions validation workflows.
- Platinum Tier Home Assistant Quality Scale implementation.

## [2.0.0] - 2025-11-26

### Added

- Major refactor: pymoogo library replaces the bundled API client.
- Full switch entity support for start/stop mosquito misting.
- Device registry integration with firmware version tracking.

## [1.5.1] - 2025-11-26

### Fixed

- Minor bug fixes and stability improvements.

## [1.0.0] - 2025-11-26

### Added

- Initial release with public and authenticated sensor data.
- Config flow supporting full-access and public-data-only modes.
- DataUpdateCoordinator with 30-second polling for device data.

<!-- Version comparison links -->
[Unreleased]: https://github.com/joyfulhouse/moogo/compare/v2.1.0...HEAD
[2.1.0]: https://github.com/joyfulhouse/moogo/compare/v2.0.1...v2.1.0
[2.0.1]: https://github.com/joyfulhouse/moogo/compare/v2.0.0...v2.0.1
[2.0.0]: https://github.com/joyfulhouse/moogo/compare/v1.5.1...v2.0.0
[1.5.1]: https://github.com/joyfulhouse/moogo/compare/v1.0.0...v1.5.1
[1.0.0]: https://github.com/joyfulhouse/moogo/releases/tag/v1.0.0
