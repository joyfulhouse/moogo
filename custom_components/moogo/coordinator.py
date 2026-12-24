"""Data update coordinator for Moogo integration."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from aiohttp import ClientTimeout
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from pymoogo import (
    MoogoAPIError,
    MoogoAuthError,
    MoogoClient,
    MoogoDevice,
    MoogoRateLimitError,
)
from pymoogo.models import Schedule

from .const import (
    AUTH_STATUS_AUTHENTICATED,
    AUTH_STATUS_PUBLIC_ONLY,
    COMMAND_LOGIN_INTERVAL,
    COMMAND_TIMEOUT,
    CONF_EMAIL,
    CONF_PASSWORD,
    DEFAULT_UPDATE_INTERVAL,
    LOG_DEVICE_OFFLINE,
    LOG_DEVICE_ONLINE,
    LOGIN_LOCKOUT,
    LOGIN_RETRY_INTERVAL,
    MAX_FAILED_REFRESHES,
    PUBLIC_DATA_UPDATE_INTERVAL,
    SCHEDULES_UPDATE_INTERVAL,
)
from .models import LOGIN_STATES, CoordinatorData, DeviceData, LoginState

_LOGGER = logging.getLogger(__name__)


class MoogoCoordinator(DataUpdateCoordinator[CoordinatorData]):
    """Moogo data update coordinator using pymoogo library."""

    def __init__(
        self, hass: HomeAssistant, client: MoogoClient, entry: ConfigEntry
    ) -> None:
        """Initialize the coordinator.

        Args:
            hass: Home Assistant instance.
            client: Initialized pymoogo MoogoClient.
            entry: Config entry for this integration instance.
        """
        self.client: MoogoClient = client
        self.entry: ConfigEntry = entry
        self._last_device_count: int = 0
        self._device_availability: dict[str, bool] = {}
        self._devices: dict[str, MoogoDevice] = {}
        self._failed_refreshes: dict[str, int] = {}
        self._schedules: dict[str, list[Schedule]] = {}
        self._schedules_updated: dict[str, datetime] = {}

        self._email: str | None = entry.data.get(CONF_EMAIL)
        self._password: str | None = entry.data.get(CONF_PASSWORD)
        self._has_credentials = bool(self._email and self._password)
        self._login: LoginState = hass.data.setdefault(LOGIN_STATES, {}).setdefault(
            entry.entry_id, LoginState()
        )
        self._login_lock = asyncio.Lock()
        # Requests that Moogo refuses for one device even with a new session
        self._refused: set[str] = set()
        self._last_device_list: list[MoogoDevice] | None = None
        self._missing: dict[str, int] = {}
        if self._login.session:
            client.restore_session(self._login.session)

        update_interval = (
            DEFAULT_UPDATE_INTERVAL
            if self._has_credentials
            else PUBLIC_DATA_UPDATE_INTERVAL
        )

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name="Moogo",
            update_interval=timedelta(seconds=update_interval),
        )

    def get_device(self, device_id: str) -> MoogoDevice | None:
        """Get a MoogoDevice instance by ID."""
        return self._devices.get(device_id)

    def is_device_available(self, device_id: str) -> bool:
        """Return whether recent status data is available for a device."""
        device = self._devices.get(device_id)
        return (
            device is not None
            and device.status is not None
            and self._failed_refreshes.get(device_id, 0) < MAX_FAILED_REFRESHES
        )

    def get_schedules(self, device_id: str) -> list[Schedule] | None:
        """Get the schedules of a device, or None if they were never fetched."""
        return self._schedules.get(device_id)

    async def _async_update_data(self) -> CoordinatorData:
        """Fetch data from Moogo API using pymoogo library."""
        try:
            data: dict[str, Any] = {}

            # Fetch public data (always available)
            await self._fetch_public_data(data)

            # Fetch authenticated data if credentials are configured
            if self._has_credentials:
                is_new = await self._async_ensure_login()
                session = self._login.session
                try:
                    await self._fetch_authenticated_data(data, is_new)
                except MoogoAuthError as err:
                    _LOGGER.debug("Moogo refused the session: %s", err)
                    if is_new:
                        raise
                    await self._async_replace_session(session)
                    await self._fetch_authenticated_data(data, True)
            else:
                data["devices"] = []

            # Add metadata
            data["auth_status"] = (
                AUTH_STATUS_AUTHENTICATED
                if self.client.is_authenticated
                else AUTH_STATUS_PUBLIC_ONLY
            )
            data["update_time"] = self.last_update_success

            # Cast to CoordinatorData - data dict matches the TypedDict structure
            return data  # type: ignore[return-value]

        except (ConfigEntryAuthFailed, UpdateFailed):
            raise
        except MoogoAuthError as err:
            # The login worked, so this is not about the credentials
            raise UpdateFailed(f"Moogo refused a new session: {err}") from err
        except (MoogoAPIError, TimeoutError) as err:
            raise UpdateFailed(
                f"Error communicating with Moogo API: {err or 'timeout'}"
            ) from err
        except Exception as err:
            raise UpdateFailed(f"Unexpected error: {err}") from err

    def _login_block(self, interval: int) -> str | None:
        """Return why a login has to wait, or None if it is allowed now."""
        now = dt_util.utcnow()
        if self._login.locked_until and now < self._login.locked_until:
            return f"Moogo refuses logins, next attempt at {self._login.locked_until}"
        if self._login.last_attempt:
            next_attempt = self._login.last_attempt + timedelta(seconds=interval)
            if now < next_attempt:
                return f"Not logged in to Moogo, next attempt at {next_attempt}"
        return None

    async def _async_ensure_login(self, interval: int = LOGIN_RETRY_INTERVAL) -> bool:
        """Log in if there is no working session. Return whether it is a new one.

        Attempts are at least `interval` seconds apart, because Moogo locks the
        account for 24 hours after too many of them.
        """
        async with self._login_lock:
            if self._login.session and self.client.is_authenticated:
                return False
            await self._async_login(interval)
            return True

    async def _async_replace_session(
        self, refused: dict[str, Any] | None, interval: int = LOGIN_RETRY_INTERVAL
    ) -> None:
        """Replace a session that Moogo refused.

        The old one is kept until the login worked, because only one device may
        have been refused.
        """
        async with self._login_lock:
            if self._login.session is refused:
                await self._async_login(interval)

    async def _async_login(self, interval: int) -> None:
        """Log in, if that is allowed now. Call it with the login lock held."""
        if self._login.rejected:
            raise ConfigEntryAuthFailed("Moogo rejected the saved credentials")
        if reason := self._login_block(interval):
            raise UpdateFailed(reason)

        now = dt_util.utcnow()
        self._login.last_attempt = now
        try:
            await self.client.authenticate(self._email, self._password)
        except MoogoAuthError as err:
            self._login.rejected = True
            raise ConfigEntryAuthFailed(f"Moogo rejected the login: {err}") from err
        except MoogoRateLimitError as err:
            self._login.locked_until = now + timedelta(seconds=LOGIN_LOCKOUT)
            raise UpdateFailed(
                f"Moogo refuses logins, next attempt in 24 hours: {err}"
            ) from err
        self._login.session = self.client.export_session()

    async def async_refresh_status(self, device: MoogoDevice) -> None:
        """Get the current status of a device from the cloud."""
        # pymoogo's status cache lasts as long as the polling interval
        self.client.invalidate_device_status_cache(device.id)
        await device.refresh()
        self._failed_refreshes[device.id] = 0
        self._track_device_availability(device)

    async def async_prepare_start(self, device: MoogoDevice) -> None:
        """Make sure that Moogo answers, and renew the session if it was refused.

        Raises:
            HomeAssistantError: If there is no session.
            Exception: If the status is not available.
        """
        is_new = await self._async_ensure_login(COMMAND_LOGIN_INTERVAL)
        session = self._login.session
        try:
            await self.async_refresh_status(device)
        except MoogoAuthError:
            if is_new or f"status {device.id}" in self._refused:
                raise
            await self._async_replace_session(session, COMMAND_LOGIN_INTERVAL)
            await self.async_refresh_status(device)

    async def async_send_start(self, device: MoogoDevice) -> None:
        """Send one start request. pymoogo's start_spray would repeat it."""
        await self._async_send("device_start", device)

    async def async_send_stop(self, device: MoogoDevice) -> None:
        """Send a stop request, with a new session if the current one is refused.

        pymoogo's stop_spray is not used, because it sends nothing for five
        minutes after five failures.
        """
        is_new = await self._async_ensure_login(COMMAND_LOGIN_INTERVAL)
        session = self._login.session
        try:
            await self._async_send("device_stop", device)
        except MoogoAuthError:
            if is_new:
                raise
            await self._async_replace_session(session, COMMAND_LOGIN_INTERVAL)
            await self._async_send("device_stop", device)

    async def _async_send(self, endpoint: str, device: MoogoDevice) -> None:
        """Send one command request."""
        await self.client.api.request(
            "POST",
            self.client.api.ENDPOINTS[endpoint].format(device_id=device.id),
            json={},
            timeout=ClientTimeout(total=COMMAND_TIMEOUT),
        )

    def _needs_new_session(self, request: str, is_new_session: bool) -> bool:
        """Return whether a new session may help after a request was refused.

        If not, only this request for one device failed, and the other devices
        keep working.
        """
        if is_new_session:
            self._refused.add(request)
            return False
        return (
            request not in self._refused
            and self._login_block(LOGIN_RETRY_INTERVAL) is None
        )

    async def _fetch_public_data(self, data: dict[str, Any]) -> None:
        """Fetch public data (liquid types and schedules).

        Args:
            data: Dictionary to populate with fetched data.
        """
        # pymoogo caches these for as long as the public-only polling interval, so
        # that mode has to bypass the cache to contact the API on every update.
        force = not self._has_credentials
        data["liquid_types"] = await self.client.get_liquid_types(force_refresh=force)
        data["recommended_schedules"] = await self.client.get_recommended_schedules(
            force_refresh=force
        )

    async def _fetch_authenticated_data(
        self, data: dict[str, Any], is_new_session: bool
    ) -> None:
        """Fetch authenticated user data (devices).

        Args:
            data: Dictionary to populate with fetched data.
            is_new_session: Whether the login was part of this update.
        """
        _LOGGER.debug("Fetching authenticated device data")

        # Get devices using pymoogo's MoogoDevice objects
        devices = await self.client.get_devices()
        data["devices"] = []
        self._log_device_count_change(len(devices))
        await self._process_devices(devices, data, is_new_session)
        _LOGGER.debug("Successfully updated data for %d devices", len(self._devices))

    def _log_device_count_change(self, device_count: int) -> None:
        """Log if device count changed.

        Args:
            device_count: Current number of devices.
        """
        if device_count != self._last_device_count:
            _LOGGER.info(
                "Device count changed: %d -> %d",
                self._last_device_count,
                device_count,
            )
            self._last_device_count = device_count

    async def _process_devices(
        self, devices: list[MoogoDevice], data: dict[str, Any], is_new_session: bool
    ) -> None:
        """Process and refresh all devices.

        Args:
            devices: List of MoogoDevice objects.
            data: Dictionary to populate with device data.
            is_new_session: Whether the login was part of this update.
        """
        # pymoogo builds new objects without a status every few minutes. Keep the
        # known ones, and drop devices that two lists in a row do not contain. After
        # a single bad answer, it must still be possible to stop a device.
        current = {
            device.id: self._devices.get(device.id, device) for device in devices
        }
        is_new_list = devices is not self._last_device_list
        self._last_device_list = devices
        for device_id, device in self._devices.items():
            if device_id in current:
                self._missing.pop(device_id, None)
                continue
            missing = self._missing.get(device_id, 0) + int(is_new_list)
            self._missing[device_id] = missing
            if missing < 2:
                current[device_id] = device
        self._devices = current

        for device in self._devices.values():
            # Store device info in legacy format for entity compatibility
            device_data: DeviceData = {
                "deviceId": device.id,
                "deviceName": device.name,
                "model": device.model,
            }
            data["devices"].append(device_data)

            # Refresh device status
            await self._refresh_device_status(device, is_new_session)
            await self._refresh_device_schedules(device, is_new_session)

    async def _refresh_device_status(
        self, device: MoogoDevice, is_new_session: bool
    ) -> None:
        """Refresh single device status and track availability.

        Args:
            device: MoogoDevice to refresh.
            is_new_session: Whether the login was part of this update.
        """
        request = f"status {device.id}"
        try:
            await self.async_refresh_status(device)
        except Exception as err:  # One device must not take the others down
            if isinstance(err, MoogoAuthError) and self._needs_new_session(
                request, is_new_session
            ):
                raise
            failures = self._failed_refreshes.get(device.id, 0) + 1
            self._failed_refreshes[device.id] = failures
            _LOGGER.log(
                logging.WARNING if failures == 1 else logging.DEBUG,
                "Failed to refresh status for %s: %s",
                device.name,
                err or "timeout",
            )
            return

        self._refused.discard(request)
        _LOGGER.debug("Updated status for %s (%s)", device.name, device.id)

    async def _refresh_device_schedules(
        self, device: MoogoDevice, is_new_session: bool
    ) -> None:
        """Refresh the schedules of a device if they are due.

        Args:
            device: MoogoDevice whose schedules to refresh.
            is_new_session: Whether the login was part of this update.
        """
        request = f"schedules {device.id}"
        now = dt_util.utcnow()
        updated = self._schedules_updated.get(device.id)
        if updated and now - updated < timedelta(seconds=SCHEDULES_UPDATE_INTERVAL):
            return

        try:
            self._schedules[device.id] = await device.get_schedules()
        except Exception as err:  # Schedules must not take the device down
            if isinstance(err, MoogoAuthError) and self._needs_new_session(
                request, is_new_session
            ):
                raise
            _LOGGER.debug("Failed to get schedules for %s: %s", device.name, err)
            return
        self._refused.discard(request)
        self._schedules_updated[device.id] = now

    def _track_device_availability(self, device: MoogoDevice) -> None:
        """Track and log device availability changes.

        Args:
            device: MoogoDevice to track.
        """
        is_available = device.is_online
        previous_availability = self._device_availability.get(device.id)

        if previous_availability is not None and previous_availability != is_available:
            if is_available:
                _LOGGER.info(LOG_DEVICE_ONLINE, device.name, device.id)
            else:
                _LOGGER.warning(LOG_DEVICE_OFFLINE, device.name, device.id)

        self._device_availability[device.id] = is_available
