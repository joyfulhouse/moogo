"""Tests that run the integration in Home Assistant with the real pymoogo library.

Only the HTTP session is replaced, by a small in-memory Moogo cloud. No request
leaves the machine and no real device is involved.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Generator
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import aiohttp
import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.config_entries import (  # noqa: E402
    SOURCE_REAUTH,
    SOURCE_USER,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from homeassistant.helpers.event import async_track_state_change_event  # noqa: E402
from homeassistant.util import dt as dt_util  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    async_fire_time_changed,
)

# Imported here so that Home Assistant does not use the test plugin's own
# custom_components package
from custom_components.moogo.diagnostics import (  # noqa: E402
    async_get_config_entry_diagnostics,
)

DOMAIN = "moogo"
EMAIL = "user@example.com"
PASSWORD = "secret"
DEVICE_ID = "dev1"
INTEGRATION_DIR = Path(__file__).parent.parent / "custom_components" / DOMAIN

INVALID_LOGIN = {"code": 10104, "message": "wrong email or password"}
RATE_LIMITED = {"code": 10000, "message": "too many attempts"}
UNAUTHORIZED = {"code": 401, "message": "unauthorized"}
SERVER_ERROR = {"code": 500, "message": "server error"}
MALFORMED = {"code": 0, "message": "ok", "data": None}
DEVICE_OFFLINE = {"code": 10201, "message": "device offline"}


class _Response:
    """Async context manager that looks like an aiohttp response."""

    status = 200
    reason = "OK"

    def __init__(
        self, result: dict[str, Any] | Exception, wait_for: asyncio.Event | None
    ) -> None:
        self._result = result
        self._wait_for = wait_for

    async def __aenter__(self) -> _Response:
        await asyncio.sleep(0)
        if self._wait_for:
            await self._wait_for.wait()
        if isinstance(self._result, Exception):
            raise self._result
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def json(self) -> dict[str, Any]:
        assert isinstance(self._result, dict)
        return self._result


class FakeCloud:
    """In-memory Moogo cloud. Set `fail[key]` to an error to break an endpoint."""

    def __init__(self) -> None:
        self.fail: dict[str, dict[str, Any] | Exception] = {}
        self.fail_once: dict[str, dict[str, Any] | Exception] = {}
        self.calls: list[str] = []
        self.token_ttl = 31536000
        self.start_lag = 0  # Status requests until a start shows up
        self.after_start: dict[str, dict[str, Any] | Exception] = {}
        self.offline_after_start = False
        self.hanging: dict[str, asyncio.Event] = {}
        self.timeouts: dict[str, float] = {}
        self.start_arrives = False  # A start works even if the answer is an error
        self.online = True
        self.token: str | None = None
        self.devices = {DEVICE_ID: "Patio"}
        self.running = False
        self.temperature = 20
        self.schedules = [self.schedule("s1")]

    @staticmethod
    def schedule(schedule_id: str) -> dict[str, Any]:
        """Return an enabled schedule."""
        return {
            "id": schedule_id,
            "hour": 8,
            "minute": 0,
            "duration": 60,
            "repeatSet": "0,1",
            "status": 1,
        }

    def request(self, method: str, url: str, **kwargs: Any) -> _Response:
        """Handle a request made by pymoogo."""
        path = url.removeprefix("https://api.moogo.com/")
        key, data = self._route(method, path)
        self.calls.append(key)
        self.timeouts[key] = kwargs["timeout"].total
        hanging = self.hanging.get(key) or self.hanging.get(path)
        if key == "start" and self.start_arrives:
            self.running = True
        failure = (
            self.fail_once.pop(key, None)
            or self.fail.get("all")
            or self.fail.get(key)
            or self.fail.get(path)
        )
        if (
            failure is None
            and key not in ("liquid", "templates", "login")
            and (self.token is None or kwargs["headers"].get("token") != self.token)
        ):
            failure = UNAUTHORIZED
        if failure is not None:
            return _Response(failure, hanging)
        if key == "login":
            self.token = data["token"]
        elif key == "start":
            self.running = True
            self.fail.update(self.after_start)
            self.online = not self.offline_after_start
        elif key == "stop":
            self.running = False
        return _Response({"code": 0, "message": "ok", "data": data}, hanging)

    def _route(self, method: str, path: str) -> tuple[str, Any]:
        if path == "v1/liquid":
            return "liquid", [{"liquidName": "Fresh"}]
        if path == "v1/devices/schedules":
            return "templates", {"items": [{"title": "Morning"}]}
        if path == "v1/user/login":
            return "login", {
                "token": f"token{self.calls.count('login')}",
                "userId": "u",
                "email": EMAIL,
                "ttl": self.token_ttl,
            }
        if path == "v1/devices":
            return "devices", {
                "items": [
                    {"deviceId": id_, "deviceName": name}
                    for id_, name in self.devices.items()
                ]
            }
        if path.endswith("/schedules"):
            return "schedules", {"items": list(self.schedules)}
        if path.endswith("/start"):
            return "start", {}
        if path.endswith("/stop"):
            return "stop", {}
        device_id = path.rsplit("/", 1)[1]
        lagging = self.running and self.start_lag > 0
        self.start_lag -= int(lagging)
        return "status", {
            "deviceId": device_id,
            "deviceName": self.devices.get(device_id, "?"),
            "onlineStatus": int(self.online),
            "runStatus": int(self.running and not lagging),
            "rssi": -50,
            "temperature": self.temperature,
            "humidity": 40,
            "liquid_level": 1,
            "water_level": 1,
            "firmware": "1.0",
        }


@pytest.fixture(autouse=True)
def _enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load custom_components."""


@pytest.fixture
def cloud(hass: HomeAssistant, freezer: Any) -> Generator[FakeCloud]:
    """Serve pymoogo from the fake cloud.

    While a command waits, time moves on and the polls that become due run.
    """
    real_sleep = asyncio.sleep

    async def sleep(delay: float) -> None:
        freezer.tick(timedelta(seconds=delay))
        async_fire_time_changed(hass, dt_util.utcnow())
        for _ in range(50):
            await real_sleep(0)

    fake = FakeCloud()
    with (
        patch(
            "homeassistant.helpers.aiohttp_client.async_get_clientsession",
            return_value=fake,
        ),
        patch("custom_components.moogo.switch.sleep", sleep),
    ):
        yield fake


async def setup_entry(
    hass: HomeAssistant, data: dict[str, str] | None = None
) -> MockConfigEntry:
    """Add and set up a config entry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Moogo",
        unique_id=EMAIL,
        data=data if data is not None else {"email": EMAIL, "password": PASSWORD},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def poll(hass: HomeAssistant, freezer: Any, seconds: int = 31) -> None:
    """Move time forward by one polling interval."""
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)


def state(hass: HomeAssistant, platform: str, unique_id: str) -> str:
    """Return the state of an entity by its unique ID."""
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    assert entity_id is not None
    entity_state = hass.states.get(entity_id)
    assert entity_state is not None
    return entity_state.state


def temperature(hass: HomeAssistant) -> str:
    """Return the state of the device's temperature sensor."""
    return state(hass, "sensor", f"{DEVICE_ID}_temperature")


def reauth_flows(hass: HomeAssistant) -> list[Any]:
    """Return the reauthentication flows in progress."""
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == SOURCE_REAUTH
    ]


async def spin() -> None:
    """Let other tasks run. The clock is frozen, so a real sleep never ends."""
    for _ in range(200):
        await asyncio.sleep(0)


async def call_switch(
    hass: HomeAssistant, service: str, device_id: str = DEVICE_ID
) -> None:
    """Call a service on the spray switch."""
    entity_id = er.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, f"{device_id}_spray_switch"
    )
    await hass.services.async_call(
        "switch", service, {"entity_id": entity_id}, blocking=True
    )


# --- Setup -------------------------------------------------------------------


async def test_setup_poll_and_unload(
    hass: HomeAssistant,
    cloud: FakeCloud,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The entry loads, follows the device and unloads."""
    entry = await setup_entry(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert temperature(hass) == "20.0"
    assert "should pass the config entry explicitly" not in caplog.text

    cloud.temperature = 25
    await poll(hass, freezer)
    assert temperature(hass) == "25.0"

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


@pytest.mark.parametrize("error", [aiohttp.ClientError("no network"), TimeoutError()])
async def test_setup_retries_after_outage(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any, error: Exception
) -> None:
    """An outage while Home Assistant starts does not need a manual reload."""
    cloud.fail["all"] = error
    entry = await setup_entry(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY

    cloud.fail.clear()
    await poll(hass, freezer, 60)
    assert entry.state is ConfigEntryState.LOADED


async def test_setup_with_rejected_password_asks_for_new_one(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """Rejected credentials start the reauthentication flow, which fixes the entry."""
    cloud.fail["login"] = INVALID_LOGIN
    entry = await setup_entry(hass)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    (flow,) = reauth_flows(hass)

    cloud.fail.clear()
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"email": EMAIL, "password": "new"}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.data["password"] == "new"
    assert entry.state is ConfigEntryState.LOADED


async def test_setup_waits_out_lockout(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """Setup makes no login attempts for 24 hours after the lockout response."""
    cloud.fail["login"] = RATE_LIMITED
    entry = await setup_entry(hass)
    for _ in range(5):
        await poll(hass, freezer, 3600)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert cloud.calls.count("login") == 1
    assert not reauth_flows(hass)

    cloud.fail.clear()
    await poll(hass, freezer, 24 * 3600)
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    ("key", "error", "max_logins"),
    [("login", SERVER_ERROR, 3), ("devices", SERVER_ERROR, 1)],
)
async def test_setup_retries_space_out_logins(
    hass: HomeAssistant,
    cloud: FakeCloud,
    freezer: Any,
    key: str,
    error: dict[str, Any],
    max_logins: int,
) -> None:
    """Setup retries keep the time between logins and reuse the session."""
    cloud.fail[key] = error
    entry = await setup_entry(hass)
    for _ in range(12):
        await poll(hass, freezer, 60)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert cloud.calls.count("liquid") > 3
    assert cloud.calls.count("login") <= max_logins


async def test_reload_shows_new_device_without_login(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """A reload reuses the session, but not the cached device list."""
    entry = await setup_entry(hass)
    cloud.devices["dev2"] = "Garden"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert state(hass, "sensor", "dev2_temperature") == "20.0"
    assert cloud.calls.count("login") == 1


# --- Polling -----------------------------------------------------------------


async def test_session_recovers_after_failed_login(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """A login that fails while the token is renewed is tried again later."""
    entry = await setup_entry(hass)
    cloud.fail["status"] = UNAUTHORIZED
    cloud.fail["login"] = aiohttp.ClientError("no network")
    for _ in range(3):
        await poll(hass, freezer)
    assert temperature(hass) == "unavailable"
    assert not reauth_flows(hass)

    cloud.fail.clear()
    cloud.temperature = 30
    await poll(hass, freezer, 301)
    await poll(hass, freezer)
    assert temperature(hass) == "30.0"
    assert entry.state is ConfigEntryState.LOADED


async def test_changed_password_starts_reauth(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """A password changed in the app starts the reauthentication flow."""
    await setup_entry(hass)
    cloud.fail["status"] = UNAUTHORIZED
    cloud.fail["login"] = INVALID_LOGIN
    await poll(hass, freezer)
    await poll(hass, freezer, 301)
    assert len(reauth_flows(hass)) == 1

    # Something else may ask for an update while the user is asked for a password
    logins = cloud.calls.count("login")
    for _ in range(3):
        await poll(hass, freezer, 600)
        await hass.config_entries.async_loaded_entries(DOMAIN)[
            0
        ].runtime_data.async_refresh()
    assert cloud.calls.count("login") == logins


async def test_expiring_token_is_renewed_once(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """A token near its end is used until it expires, then renewed."""
    cloud.token_ttl = 1800
    await setup_entry(hass)
    for _ in range(10):
        await poll(hass, freezer)
    assert cloud.calls.count("login") == 1
    await poll(hass, freezer, 1800)
    assert temperature(hass) == "20.0"
    assert cloud.calls.count("login") == 2


async def test_revoked_token_is_renewed_in_the_same_update(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """A single refused request does not make the entities unavailable."""
    await setup_entry(hass)
    await poll(hass, freezer, 301)
    cloud.fail_once["status"] = UNAUTHORIZED
    await poll(hass, freezer)
    assert temperature(hass) == "20.0"
    assert cloud.calls.count("login") == 2


async def test_no_logins_during_lockout(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """Polling makes no login attempts for 24 hours after the lockout response."""
    await setup_entry(hass)
    cloud.fail["status"] = UNAUTHORIZED
    cloud.fail["login"] = RATE_LIMITED
    await poll(hass, freezer)
    await poll(hass, freezer, 301)
    logins = cloud.calls.count("login")
    for _ in range(5):
        await poll(hass, freezer, 3600)
    assert cloud.calls.count("login") == logins

    cloud.fail.clear()
    await poll(hass, freezer, 24 * 3600)
    assert temperature(hass) == "20.0"


async def test_repeated_unauthorized_does_not_hammer_login(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """Logins stay rare if the cloud accepts them but still refuses the device."""
    await setup_entry(hass)
    cloud.fail["status"] = UNAUTHORIZED
    before = cloud.calls.count("login")
    for _ in range(20):
        await poll(hass, freezer)
    assert cloud.calls.count("login") - before <= 3


@pytest.mark.parametrize("request_path", ["", "/schedules"])
async def test_refused_device_does_not_affect_others(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any, request_path: str
) -> None:
    """Moogo refusing one device is not a problem with the session."""
    cloud.devices["dev2"] = "Garden"
    cloud.fail[f"v1/devices/dev2{request_path}"] = UNAUTHORIZED
    entry = await setup_entry(hass)
    assert entry.state is ConfigEntryState.LOADED
    for _ in range(20):
        await poll(hass, freezer)
        assert temperature(hass) == "20.0"
    assert cloud.calls.count("login") == 1


async def test_device_refused_later_does_not_affect_others(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """The same, if Moogo starts to refuse the device while polling."""
    cloud.devices["dev2"] = "Garden"
    await setup_entry(hass)
    cloud.fail["v1/devices/dev2"] = UNAUTHORIZED
    for _ in range(30):
        await poll(hass, freezer)
        assert temperature(hass) == "20.0"
    assert cloud.calls.count("login") == 2


async def test_reload_keeps_asking_for_password(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """A reload does not try rejected credentials again."""
    cloud.fail["login"] = INVALID_LOGIN
    entry = await setup_entry(hass)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(reauth_flows(hass)) == 1
    assert cloud.calls.count("login") == 1


async def test_schedules_follow_changes(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """Schedules changed in the Moogo app show up without a reload."""
    await setup_entry(hass)
    unique_id = f"{DEVICE_ID}_active_schedules"
    assert state(hass, "sensor", unique_id) == "1"

    cloud.schedules.append(cloud.schedule("s2"))
    await poll(hass, freezer, 301)
    assert state(hass, "sensor", unique_id) == "2"


async def test_failing_device_becomes_unavailable(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """One failed poll is tolerated; old values are not shown forever."""
    await setup_entry(hass)
    cloud.fail["status"] = DEVICE_OFFLINE
    await poll(hass, freezer)
    assert temperature(hass) == "20.0"
    await poll(hass, freezer)
    await poll(hass, freezer)
    assert temperature(hass) == "unavailable"

    cloud.fail.clear()
    await poll(hass, freezer)
    assert temperature(hass) == "20.0"


async def test_device_removed_from_account_becomes_unavailable(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """A device removed in the Moogo app no longer shows its last values."""
    await setup_entry(hass)
    cloud.devices = {"dev2": "Garden"}
    await poll(hass, freezer, 301)
    assert temperature(hass) == "20.0"
    await poll(hass, freezer, 301)
    assert temperature(hass) == "unavailable"


async def test_stop_works_after_empty_device_list(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """A single empty answer must not make a stop impossible."""
    await setup_entry(hass)
    await call_switch(hass, "turn_on")
    cloud.devices = {}
    await poll(hass, freezer, 301)
    await call_switch(hass, "turn_off")
    assert not cloud.running


async def test_malformed_status_does_not_affect_others(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """An answer that pymoogo cannot read is a failure of that device only."""
    cloud.devices["dev2"] = "Garden"
    cloud.fail["v1/devices/dev2"] = MALFORMED
    await setup_entry(hass)
    for _ in range(4):
        await poll(hass, freezer)
    assert temperature(hass) == "20.0"
    assert state(hass, "sensor", "dev2_temperature") == "unavailable"


async def test_api_status_reports_outage(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """The API status sensor says Disconnected instead of being unavailable."""
    await setup_entry(hass)
    assert state(hass, "sensor", "moogo_api_status") == "Connected"
    cloud.fail["all"] = aiohttp.ClientError("no network")
    await poll(hass, freezer, 3601)
    assert state(hass, "sensor", "moogo_api_status") == "Disconnected"


# --- Control (fake cloud only) -----------------------------------------------


async def test_switch_controls_device(hass: HomeAssistant, cloud: FakeCloud) -> None:
    """The switch starts and stops the device."""
    await setup_entry(hass)
    await call_switch(hass, "turn_on")
    assert cloud.running
    assert state(hass, "switch", f"{DEVICE_ID}_spray_switch") == "on"
    await call_switch(hass, "turn_off")
    assert not cloud.running
    assert state(hass, "switch", f"{DEVICE_ID}_spray_switch") == "off"


@pytest.mark.parametrize(
    ("service", "key"), [("turn_on", "start"), ("turn_off", "stop")]
)
async def test_failed_command_raises(
    hass: HomeAssistant, cloud: FakeCloud, service: str, key: str
) -> None:
    """A command the device did not accept is reported to the caller."""
    await setup_entry(hass)
    cloud.running = service == "turn_off"
    cloud.fail[key] = DEVICE_OFFLINE
    with pytest.raises(HomeAssistantError):
        await call_switch(hass, service)


@pytest.mark.parametrize(
    "error", [DEVICE_OFFLINE, SERVER_ERROR, RATE_LIMITED, TimeoutError()]
)
async def test_start_is_sent_once(
    hass: HomeAssistant, cloud: FakeCloud, error: dict[str, Any] | Exception
) -> None:
    """A start is never repeated, whatever the answer is."""
    await setup_entry(hass)
    cloud.fail["start"] = error
    with contextlib.suppress(HomeAssistantError):
        await call_switch(hass, "turn_on")
    assert cloud.calls.count("start") == 1


@pytest.mark.parametrize("error", [SERVER_ERROR, TimeoutError(), ValueError()])
async def test_start_with_lost_answer_does_not_raise(
    hass: HomeAssistant,
    cloud: FakeCloud,
    caplog: pytest.LogCaptureFixture,
    error: dict[str, Any] | Exception,
) -> None:
    """The device may start although the answer to the request got lost."""
    await setup_entry(hass)
    cloud.start_arrives = True
    cloud.start_lag = 1000
    cloud.fail["start"] = error
    await call_switch(hass, "turn_on")
    assert "it may be spraying" in caplog.text


async def test_start_without_connection_raises(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """Without a connection, the start cannot have reached Moogo."""
    await setup_entry(hass)
    cloud.fail["start"] = aiohttp.ClientConnectorError(MagicMock(), OSError())
    with pytest.raises(HomeAssistantError):
        await call_switch(hass, "turn_on")


async def test_start_without_effect_is_sent_once(
    hass: HomeAssistant, cloud: FakeCloud, caplog: pytest.LogCaptureFixture
) -> None:
    """A start that the device never reports is not repeated either."""
    await setup_entry(hass)
    cloud.start_lag = 1000
    await call_switch(hass, "turn_on")
    assert cloud.calls.count("start") == 1
    assert "it may be spraying" in caplog.text


async def test_start_waits_for_slow_status(
    hass: HomeAssistant, cloud: FakeCloud, caplog: pytest.LogCaptureFixture
) -> None:
    """The device needs some seconds to report a start."""
    await setup_entry(hass)
    cloud.start_lag = 5
    await call_switch(hass, "turn_on")
    assert state(hass, "switch", f"{DEVICE_ID}_spray_switch") == "on"
    assert "it may be spraying" not in caplog.text


async def test_no_start_without_status(hass: HomeAssistant, cloud: FakeCloud) -> None:
    """Nothing is sent if the state of the device cannot be read."""
    await setup_entry(hass)
    cloud.fail["status"] = SERVER_ERROR
    with pytest.raises(HomeAssistantError):
        await call_switch(hass, "turn_on")
    assert cloud.calls.count("start") == 0


@pytest.mark.parametrize(
    "error", [SERVER_ERROR, DEVICE_OFFLINE, UNAUTHORIZED, MALFORMED]
)
async def test_unconfirmed_start_does_not_raise(
    hass: HomeAssistant,
    cloud: FakeCloud,
    caplog: pytest.LogCaptureFixture,
    error: dict[str, Any],
) -> None:
    """An error would end the calling script before its stop."""
    await setup_entry(hass)
    cloud.after_start = {"status": error}
    await call_switch(hass, "turn_on")
    assert "it may be spraying" in caplog.text

    cloud.fail.clear()
    await call_switch(hass, "turn_off")
    assert not cloud.running


async def test_device_goes_offline_after_start(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """A stop for an offline device is tried and fails visibly."""
    await setup_entry(hass)
    cloud.offline_after_start = True
    await call_switch(hass, "turn_on")
    assert state(hass, "switch", f"{DEVICE_ID}_spray_switch") == "unknown"

    cloud.fail["stop"] = DEVICE_OFFLINE
    with pytest.raises(HomeAssistantError):
        await call_switch(hass, "turn_off")
    assert cloud.calls.count("stop") == 5


async def test_unconfirmed_stop_raises(hass: HomeAssistant, cloud: FakeCloud) -> None:
    """A stop is only successful if the device says so."""
    await setup_entry(hass)
    cloud.fail["status"] = SERVER_ERROR
    with pytest.raises(HomeAssistantError):
        await call_switch(hass, "turn_off")


async def test_stop_works_without_recent_status(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """The switch can be used while its state is unknown."""
    await setup_entry(hass)
    await call_switch(hass, "turn_on")
    cloud.fail["status"] = SERVER_ERROR
    for _ in range(4):
        await poll(hass, freezer)
    assert temperature(hass) == "unavailable"
    assert state(hass, "switch", f"{DEVICE_ID}_spray_switch") == "unknown"
    with pytest.raises(HomeAssistantError):
        await call_switch(hass, "turn_off")
    assert not cloud.running


@pytest.mark.parametrize("polls", [0, 1, 4])
async def test_stop_works_after_session_ended(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any, polls: int
) -> None:
    """A stop gets a new session, no matter how recent the last login is."""
    await setup_entry(hass)
    await call_switch(hass, "turn_on")
    await poll(hass, freezer)
    cloud.token = None
    for _ in range(polls):
        await poll(hass, freezer)
    await call_switch(hass, "turn_off")
    assert not cloud.running
    assert cloud.calls.count("stop") <= 2
    assert cloud.calls.count("login") == 2


async def test_stop_works_after_session_ended_twice(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """The retries of a stop last longer than the shortest time between logins."""
    await setup_entry(hass)
    await call_switch(hass, "turn_on")
    await poll(hass, freezer)
    cloud.token = None
    cloud.fail_once["login"] = aiohttp.ClientError("no network")
    await call_switch(hass, "turn_off")
    assert not cloud.running


async def test_start_works_after_session_ended(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """The session is renewed before the start, so that one start is enough."""
    await setup_entry(hass)
    await poll(hass, freezer)
    cloud.token = None
    await call_switch(hass, "turn_on")
    assert cloud.running
    assert cloud.calls.count("start") == 1


async def test_stop_during_outage_raises(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """Home Assistant would drop a stop for an unavailable switch silently."""
    await setup_entry(hass)
    await call_switch(hass, "turn_on")
    cloud.fail["all"] = aiohttp.ClientError("no network")
    await poll(hass, freezer, 3601)
    assert temperature(hass) == "unavailable"
    with pytest.raises(HomeAssistantError):
        await call_switch(hass, "turn_off")

    cloud.fail.clear()
    await call_switch(hass, "turn_off")
    assert not cloud.running


async def test_failed_commands_do_not_block_stop(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """pymoogo's own commands would block a stop for minutes after failures."""
    await setup_entry(hass)
    cloud.running = True
    cloud.fail.update({"start": DEVICE_OFFLINE, "stop": DEVICE_OFFLINE})
    for service in ["turn_on"] * 6 + ["turn_off"]:
        with pytest.raises(HomeAssistantError):
            await call_switch(hass, service)
    cloud.fail.clear()
    await call_switch(hass, "turn_off")
    assert not cloud.running


async def test_stop_during_start(
    hass: HomeAssistant, cloud: FakeCloud, caplog: pytest.LogCaptureFixture
) -> None:
    """A stop does not wait until a start is confirmed, and is sent after it."""
    await setup_entry(hass)
    cloud.start_lag = 1000
    start = hass.async_create_task(call_switch(hass, "turn_on"))
    while "start" not in cloud.calls:
        await asyncio.sleep(0)
    await call_switch(hass, "turn_off")
    await start
    assert not cloud.running
    assert "it may be spraying" not in caplog.text


async def test_stop_during_start_preparation(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """A stop cancels a start that was not sent yet."""
    await setup_entry(hass)
    cloud.hanging["status"] = asyncio.Event()
    start = hass.async_create_task(call_switch(hass, "turn_on"))
    await spin()
    stop = hass.async_create_task(call_switch(hass, "turn_off"))
    await spin()
    cloud.hanging.pop("status").set()
    await start
    await stop
    assert "start" not in cloud.calls
    assert "stop" in cloud.calls


@pytest.mark.parametrize("wait_for", ["status", "start"])
async def test_second_toggle_stops(
    hass: HomeAssistant, cloud: FakeCloud, wait_for: str
) -> None:
    """Pressing a button again during a start stops the device."""
    await setup_entry(hass)
    cloud.start_lag = 1000
    cloud.calls.clear()
    first = hass.async_create_task(call_switch(hass, "toggle"))
    while wait_for not in cloud.calls:
        await asyncio.sleep(0)
    await call_switch(hass, "toggle")
    await first
    assert not cloud.running
    assert cloud.calls.count("start") <= 1
    assert cloud.calls.count("stop") == 1


async def test_toggle_after_canceled_start_stops(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """An automation with mode restart cancels its first run."""
    await setup_entry(hass)
    cloud.start_lag = 1000
    first = hass.async_create_task(call_switch(hass, "toggle"))
    while "start" not in cloud.calls:
        await asyncio.sleep(0)
    first.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first
    await call_switch(hass, "toggle")
    assert not cloud.running
    assert cloud.calls.count("start") == 1
    assert cloud.calls.count("stop") == 1


async def test_toggle_after_refused_start_starts(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """A start that certainly failed does not turn the next toggle into a stop."""
    await setup_entry(hass)
    cloud.fail_once["start"] = DEVICE_OFFLINE
    with pytest.raises(HomeAssistantError):
        await call_switch(hass, "toggle")
    await call_switch(hass, "toggle")
    assert cloud.running


async def test_start_of_refused_device_does_not_log_in(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """A new session does not help if Moogo refuses only this device."""
    cloud.fail["status"] = UNAUTHORIZED
    await setup_entry(hass)
    await poll(hass, freezer)
    logins = cloud.calls.count("login")
    with pytest.raises(HomeAssistantError):
        await call_switch(hass, "turn_on")
    assert cloud.calls.count("login") == logins


async def test_toggle_after_unconfirmed_start_stops(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """After a start that was not confirmed, "off" is not reliable at first."""
    await setup_entry(hass)
    cloud.start_lag = 1000
    await call_switch(hass, "turn_on")
    await call_switch(hass, "toggle")
    assert not cloud.running

    await call_switch(hass, "turn_on")
    await poll(hass, freezer, 61)
    await call_switch(hass, "toggle")
    assert cloud.calls.count("start") == 3


@pytest.mark.parametrize("error", [None, DEVICE_OFFLINE])
async def test_commands_do_not_wait_for_poll(
    hass: HomeAssistant, cloud: FakeCloud, error: dict[str, Any] | None
) -> None:
    """Another device that does not answer delays neither a start nor a stop."""
    cloud.devices["dev2"] = "Garden"
    await setup_entry(hass)
    if error:
        cloud.fail["start"] = error
    event = cloud.hanging["v1/devices/dev2"] = asyncio.Event()
    start = hass.async_create_task(call_switch(hass, "turn_on"))
    await spin()
    assert start.done()
    assert (start.exception() is not None) == (error is not None)
    cloud.running = True
    stop = hass.async_create_task(call_switch(hass, "turn_off"))
    await spin()
    assert stop.done()
    assert not cloud.running
    event.set()
    await stop


async def test_commands_have_short_timeouts(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """A stop has to be repeated soon if Moogo does not answer."""
    await setup_entry(hass)
    await call_switch(hass, "turn_on")
    await call_switch(hass, "turn_off")
    assert cloud.timeouts["start"] == cloud.timeouts["stop"] == 10


async def test_start_does_not_wait_long_for_stop(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """A start is not sent minutes after it was requested."""
    await setup_entry(hass)
    event = cloud.hanging["stop"] = asyncio.Event()
    stop = hass.async_create_task(call_switch(hass, "turn_off"))
    await spin()
    start = hass.async_create_task(call_switch(hass, "turn_on"))
    await spin()
    freezer.tick(timedelta(seconds=16))
    await spin()
    assert isinstance(start.exception(), HomeAssistantError)
    event.set()
    await stop
    assert "start" not in cloud.calls


async def test_refused_stop_does_not_affect_others(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """Moogo refusing the stop of one device does not end the session."""
    cloud.devices["dev2"] = "Garden"
    await setup_entry(hass)
    await poll(hass, freezer)
    cloud.fail["v1/devices/dev2/stop"] = UNAUTHORIZED
    unavailable = []
    async_track_state_change_event(
        hass,
        "sensor.patio_temperature",
        lambda event: unavailable.append(event.data["new_state"].state),
    )
    with pytest.raises(HomeAssistantError):
        await call_switch(hass, "turn_off", "dev2")
    await poll(hass, freezer)
    assert "unavailable" not in unavailable
    assert cloud.calls.count("login") <= 3


async def test_two_stops_share_one_login(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """Commands that need a new session at the same time log in once."""
    cloud.devices["dev2"] = "Garden"
    await setup_entry(hass)
    await poll(hass, freezer)
    cloud.token = None
    before = dt_util.utcnow()
    await asyncio.gather(
        call_switch(hass, "turn_off"), call_switch(hass, "turn_off", "dev2")
    )
    assert cloud.calls.count("login") == 2
    assert dt_util.utcnow() == before  # Neither had to wait and try again


async def test_toggle_never_starts_unknown_device(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """Toggle sends a stop, unless the device is known to be stopped."""
    await setup_entry(hass)
    cloud.fail["status"] = SERVER_ERROR
    for _ in range(4):
        await poll(hass, freezer)
    with pytest.raises(HomeAssistantError):
        await call_switch(hass, "toggle")
    assert cloud.calls.count("start") == 0

    cloud.fail.clear()
    await poll(hass, freezer)
    await call_switch(hass, "toggle")
    assert cloud.running
    cloud.fail["status"] = SERVER_ERROR
    for _ in range(4):
        await poll(hass, freezer)
    with pytest.raises(HomeAssistantError):
        await call_switch(hass, "toggle")
    assert cloud.calls.count("start") == 1
    assert not cloud.running


# --- Config flow -------------------------------------------------------------


async def test_user_flow_logs_in_once(hass: HomeAssistant, cloud: FakeCloud) -> None:
    """Adding an account uses one login in the flow and one in setup."""
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"email": EMAIL, "password": PASSWORD}
    )
    await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    assert cloud.calls.count("login") == 2


async def test_user_flow_public_only(hass: HomeAssistant, cloud: FakeCloud) -> None:
    """Both fields blank still means public data only."""
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    assert result["result"].state is ConfigEntryState.LOADED
    assert cloud.calls.count("login") == 0


async def test_user_flow_timeout(hass: HomeAssistant, cloud: FakeCloud) -> None:
    """A timeout is reported as a connection problem."""
    cloud.fail["all"] = TimeoutError()
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"email": EMAIL, "password": PASSWORD}
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_reconfigure_without_password_keeps_account(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """A blank password must not silently turn the account into public data only."""
    entry = await setup_entry(hass)
    flow = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"email": EMAIL}
    )
    assert result["errors"] == {"base": "missing_credentials"}
    assert entry.data["password"] == PASSWORD

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"email": EMAIL, "password": "new"}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["password"] == "new"


async def test_reconfigure_to_public_only(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """The frontend leaves out cleared fields."""
    entry = await setup_entry(hass)
    flow = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert not entry.data.get("email")
    assert entry.state is ConfigEntryState.LOADED


def test_translations_match_strings() -> None:
    """Home Assistant only reads translations/en.json for custom integrations."""
    strings = json.loads((INTEGRATION_DIR / "strings.json").read_text())
    english = json.loads((INTEGRATION_DIR / "translations" / "en.json").read_text())
    assert english["config"] == strings["config"]


async def test_diagnostics_hide_email(hass: HomeAssistant, cloud: FakeCloud) -> None:
    """Diagnostics are posted in public issues, so they must not name the user."""
    entry = await setup_entry(hass)
    hass.config_entries.async_update_entry(entry, title=f"Moogo ({EMAIL})")
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert EMAIL not in json.dumps(diagnostics)
