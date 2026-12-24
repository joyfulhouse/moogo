# Architecture

How Moogo Smart Mosquito Misting Device is structured and why.

## Overview

This is a Home Assistant custom integration that polls the Moogo cloud REST API
(`https://api.moogo.com/`) to expose mosquito misting device state as HA entities.
All API interactions are delegated to the
[pymoogo](https://github.com/joyfulhouse/pymoogo) library.

## Components

| Module | Responsibility |
|---|---|
| `__init__.py` | Integration setup, entry point, coordinator wiring |
| `config_flow.py` | Config UI — email/password or public-data-only mode |
| `coordinator.py` | `DataUpdateCoordinator` — fetches data every 30 s (auth) or 1 h (public) |
| `sensor.py` | Sensor entities: status, levels, temperature, humidity, signal, schedules |
| `switch.py` | Switch entities: start/stop misting per device |
| `const.py` | Constants: API endpoints, update intervals, entity keys |
| `strings.json` | UI translations and error messages |

## Data Flow

1. HA calls the coordinator on its update interval.
2. The coordinator calls `pymoogo` to fetch the device list, per-device status and (every 5 minutes) schedules.
3. Sensor and switch entities read state from the coordinator's cached data.
4. `switch.py` sends start and stop requests through pymoogo's low-level client and waits until the device reports the new state. It does not use pymoogo's `start_spray` and `stop_spray`: the first repeats a start, and both send nothing for 5 minutes after 5 failures.

## Key Design Decisions

- **Two-mode config flow**: unauthenticated access for public data (concentrate types, schedule templates) avoids requiring credentials for basic use.
- **DataUpdateCoordinator**: single polling point avoids redundant API calls across entities.
- **pymoogo delegation**: API client lives in a separate library for testability and reuse.
- **Rate-limit handling**: 24-hour lockout (`code 10000`) stops automatic logins for 24 hours. Other logins while polling are at least 5 minutes apart, also across setup retries. Commands need a session at once, so for them it is 30 seconds. pymoogo gets no credentials, so it never logs in by itself. A restart of Home Assistant forgets this state.
