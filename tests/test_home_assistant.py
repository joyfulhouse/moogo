"""Tests that run the integration in Home Assistant with the real pymoogo library.

Only the HTTP session is replaced, by a small in-memory Moogo cloud. No request
leaves the machine and no real device is involved.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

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
from homeassistant.util import dt as dt_util  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    async_fire_time_changed,
)

DOMAIN = "moogo"
EMAIL = "user@example.com"
PASSWORD = "secret"
DEVICE_ID = "dev1"
INTEGRATION_DIR = Path(__file__).parent.parent / "custom_components" / DOMAIN

INVALID_LOGIN = {"code": 10104, "message": "wrong email or password"}
RATE_LIMITED = {"code": 10000, "message": "too many attempts"}
UNAUTHORIZED = {"code": 401, "message": "unauthorized"}
DEVICE_OFFLINE = {"code": 10201, "message": "device offline"}


class _Response:
    """Async context manager that looks like an aiohttp response."""

    status = 200
    reason = "OK"

    def __init__(self, result: dict[str, Any] | Exception) -> None:
        self._result = result

    async def __aenter__(self) -> _Response:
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
        self.calls: list[str] = []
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
        key, data = self._route(method, url.removeprefix("https://api.moogo.com/"))
        self.calls.append(key)
        failure = self.fail.get("all") or self.fail.get(key)
        if failure is not None:
            return _Response(failure)
        if key == "start":
            self.running = True
        elif key == "stop":
            self.running = False
        return _Response({"code": 0, "message": "ok", "data": data})

    def _route(self, method: str, path: str) -> tuple[str, Any]:
        if path == "v1/liquid":
            return "liquid", [{"liquidName": "Fresh"}]
        if path == "v1/devices/schedules":
            return "templates", {"items": [{"title": "Morning"}]}
        if path == "v1/user/login":
            return "login", {"token": "token", "userId": "u", "email": EMAIL}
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
        return "status", {
            "deviceId": device_id,
            "deviceName": self.devices.get(device_id, "?"),
            "onlineStatus": 1,
            "runStatus": int(self.running),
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
def cloud() -> Generator[FakeCloud]:
    """Serve pymoogo from the fake cloud, and make its retry delays instant."""

    async def no_sleep(delay: float) -> None:
        return None

    fake = FakeCloud()
    with (
        patch(
            "homeassistant.helpers.aiohttp_client.async_get_clientsession",
            return_value=fake,
        ),
        patch("pymoogo.client.asyncio.sleep", no_sleep),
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


async def call_switch(hass: HomeAssistant, service: str) -> None:
    """Call a service on the spray switch."""
    entity_id = er.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, f"{DEVICE_ID}_spray_switch"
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


async def test_setup_does_not_retry_while_rate_limited(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """More logins could extend the 24-hour lockout, so setup must not retry."""
    cloud.fail["login"] = RATE_LIMITED
    entry = await setup_entry(hass)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    await poll(hass, freezer, 600)
    assert cloud.calls.count("login") == 1
    assert not reauth_flows(hass)


# --- Polling -----------------------------------------------------------------


async def test_session_recovers_after_failed_login(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    """A login that fails while the token is renewed is tried again later."""
    entry = await setup_entry(hass)
    cloud.fail["status"] = UNAUTHORIZED
    cloud.fail["login"] = aiohttp.ClientError("no network")
    await poll(hass, freezer)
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

    logins = cloud.calls.count("login")
    await poll(hass, freezer, 600)
    assert cloud.calls.count("login") == logins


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
    assert cloud.calls.count("login") - before <= 6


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
    assert temperature(hass) == "unavailable"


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
    cloud.fail[key] = DEVICE_OFFLINE
    with pytest.raises(HomeAssistantError):
        await call_switch(hass, service)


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


def test_translations_match_strings() -> None:
    """Home Assistant only reads translations/en.json for custom integrations."""
    strings = json.loads((INTEGRATION_DIR / "strings.json").read_text())
    english = json.loads((INTEGRATION_DIR / "translations" / "en.json").read_text())
    assert english["config"] == strings["config"]


async def test_diagnostics_hide_email(hass: HomeAssistant, cloud: FakeCloud) -> None:
    """Diagnostics are posted in public issues, so they must not name the user."""
    from custom_components.moogo.diagnostics import async_get_config_entry_diagnostics

    entry = await setup_entry(hass)
    hass.config_entries.async_update_entry(entry, title=f"Moogo ({EMAIL})")
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert EMAIL not in json.dumps(diagnostics)
