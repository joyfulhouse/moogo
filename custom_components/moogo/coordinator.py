"""Data update coordinator for Moogo integration."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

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
        self._login_rejected = False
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
                await self._async_ensure_login()
                try:
                    await self._fetch_authenticated_data(data)
                except MoogoAuthError as err:
                    _LOGGER.debug("Moogo refused the session: %s", err)
                    self._login.session = None
                    await self._async_ensure_login()
                    await self._fetch_authenticated_data(data)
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
            self._login.session = None
            raise UpdateFailed(f"Moogo refused a new session: {err}") from err
        except (MoogoAPIError, TimeoutError) as err:
            raise UpdateFailed(
                f"Error communicating with Moogo API: {err or 'timeout'}"
            ) from err
        except Exception as err:
            raise UpdateFailed(f"Unexpected error: {err}") from err

    async def _async_ensure_login(self) -> None:
        """Log in if there is no working session.

        Attempts are spaced out, because Moogo locks the account for 24 hours
        after too many of them.
        """
        if self._login.session and self.client.is_authenticated:
            return
        if self._login_rejected:
            raise ConfigEntryAuthFailed("Moogo rejected the saved credentials")

        now = dt_util.utcnow()
        next_attempt = self._login.next_attempt
        if next_attempt and now < next_attempt:
            raise UpdateFailed(f"Not logged in; next attempt at {next_attempt}")
        self._login.next_attempt = now + timedelta(seconds=LOGIN_RETRY_INTERVAL)

        try:
            await self.client.authenticate(self._email, self._password)
        except MoogoAuthError as err:
            self._login_rejected = True
            raise ConfigEntryAuthFailed(f"Moogo rejected the login: {err}") from err
        except MoogoRateLimitError as err:
            self._login.next_attempt = now + timedelta(seconds=LOGIN_LOCKOUT)
            raise UpdateFailed(
                f"Moogo refuses logins, next attempt in 24 hours: {err}"
            ) from err
        self._login.session = self.client.export_session()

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

    async def _fetch_authenticated_data(self, data: dict[str, Any]) -> None:
        """Fetch authenticated user data (devices).

        Args:
            data: Dictionary to populate with fetched data.
        """
        _LOGGER.debug("Fetching authenticated device data")

        # Get devices using pymoogo's MoogoDevice objects
        devices = await self.client.get_devices()
        data["devices"] = []
        self._log_device_count_change(len(devices))
        await self._process_devices(devices, data)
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
        self, devices: list[MoogoDevice], data: dict[str, Any]
    ) -> None:
        """Process and refresh all devices.

        Args:
            devices: List of MoogoDevice objects.
            data: Dictionary to populate with device data.
        """
        # pymoogo builds new objects without a status every few minutes. Keep the
        # known ones, and drop devices that were removed from the account.
        self._devices = {
            device.id: self._devices.get(device.id, device) for device in devices
        }

        for device in self._devices.values():
            # Store device info in legacy format for entity compatibility
            device_data: DeviceData = {
                "deviceId": device.id,
                "deviceName": device.name,
                "model": device.model,
            }
            data["devices"].append(device_data)

            # Refresh device status
            await self._refresh_device_status(device)
            await self._refresh_device_schedules(device)

    async def _refresh_device_status(self, device: MoogoDevice) -> None:
        """Refresh single device status and track availability.

        Args:
            device: MoogoDevice to refresh.
        """
        # pymoogo's status cache lasts as long as the polling interval
        self.client.invalidate_device_status_cache(device.id)
        try:
            await device.refresh()
        except MoogoAuthError:
            raise
        except (MoogoAPIError, TimeoutError) as err:
            failures = self._failed_refreshes.get(device.id, 0) + 1
            self._failed_refreshes[device.id] = failures
            _LOGGER.log(
                logging.WARNING if failures == 1 else logging.DEBUG,
                "Failed to refresh status for %s: %s",
                device.name,
                err or "timeout",
            )
            return

        self._failed_refreshes[device.id] = 0
        self._track_device_availability(device)
        _LOGGER.debug("Updated status for %s (%s)", device.name, device.id)

    async def _refresh_device_schedules(self, device: MoogoDevice) -> None:
        """Refresh the schedules of a device if they are due.

        Args:
            device: MoogoDevice whose schedules to refresh.
        """
        now = dt_util.utcnow()
        updated = self._schedules_updated.get(device.id)
        if updated and now - updated < timedelta(seconds=SCHEDULES_UPDATE_INTERVAL):
            return

        try:
            self._schedules[device.id] = await device.get_schedules()
        except MoogoAuthError:
            raise
        except Exception as err:  # Schedules must not take the device down
            _LOGGER.debug("Failed to get schedules for %s: %s", device.name, err)
            return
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
