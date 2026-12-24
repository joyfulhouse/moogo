"""Switch platform for Moogo integration."""

from __future__ import annotations

import logging
from asyncio import Lock, sleep, timeout
from datetime import datetime, timedelta
from typing import Any

from aiohttp import ClientConnectorError
from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util
from pymoogo import (
    MoogoAuthError,
    MoogoDevice,
    MoogoDeviceError,
    MoogoRateLimitError,
)

from .const import (
    CONFIRM_INTERVAL,
    CONFIRM_TIMEOUT,
    ICON_SPRAY_SWITCH,
    START_PREPARE_TIMEOUT,
    STOP_RETRY_DELAYS,
    UNCONFIRMED_START_TIME,
)
from .coordinator import MoogoCoordinator
from .entity import MoogoDeviceControlEntity

_LOGGER = logging.getLogger(__name__)

# Commands for one device run in order, but a stop never waits for another device
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Moogo switch entities."""
    coordinator: MoogoCoordinator = config_entry.runtime_data

    entities: list[SwitchEntity] = []

    # Only add switch entities if authenticated and devices found
    if coordinator.client.is_authenticated and coordinator.data.get("devices"):
        for device_data in coordinator.data["devices"]:
            device_id = device_data.get("deviceId")
            device_name = device_data.get("deviceName", f"Moogo Device {device_id}")

            if device_id:
                entities.append(MoogoSpraySwitch(coordinator, device_id, device_name))

    if entities:
        async_add_entities(entities)


class MoogoSpraySwitch(MoogoDeviceControlEntity, SwitchEntity):
    """Switch entity for controlling spray functionality using pymoogo.

    Uses MoogoDeviceControlEntity base class which handles:
    - Device lookup via coordinator
    - Device info for registry
    - Availability
    - Availability logging
    """

    def __init__(
        self, coordinator: MoogoCoordinator, device_id: str, device_name: str
    ) -> None:
        """Initialize the switch.

        Args:
            coordinator: The Moogo data coordinator.
            device_id: Unique device identifier.
            device_name: Human-readable device name.
        """
        super().__init__(coordinator, device_id, device_name)
        self._attr_name = "Spray"
        self._attr_unique_id = f"{device_id}_spray_switch"
        self._attr_icon = ICON_SPRAY_SWITCH
        self._command_lock = Lock()
        self._stops = 0
        # Whether the device may be running although it does not report it
        self._pending_starts = 0
        self._unconfirmed_until: datetime | None = None

    @property
    def is_on(self) -> bool | None:
        """Return whether the spray is running, or None if that is not known."""
        device = self.device
        if (
            device
            and self.coordinator.last_update_success
            and self.coordinator.is_device_available(self.device_id)
            and device.is_online
        ):
            return bool(device.is_running)
        return None

    async def async_toggle(self, **kwargs: Any) -> None:
        """Start the spray if it is known to be stopped, otherwise stop it."""
        may_have_started = self._pending_starts > 0 or (
            self._unconfirmed_until is not None
            and dt_util.utcnow() < self._unconfirmed_until
        )
        if self.is_on is False and not may_have_started:
            await self.async_turn_on(**kwargs)
        else:
            await self.async_turn_off(**kwargs)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start the spray. The start request is sent at most once.

        This only raises if the device cannot have started. The error ends the
        script that called it, which would skip its stop action.
        """
        device = self._require_device()
        stops = self._stops
        self._pending_starts += 1
        try:
            problem = await self._async_send_start(device, stops)
            if self._stops != stops:
                return
            if await self._async_confirm(device, True, stops):
                self._unconfirmed_until = None
            elif self._stops == stops:
                self._mark_start_unconfirmed()
                _LOGGER.warning(
                    "Could not confirm that %s started, it may be spraying: %s",
                    self.device_name,
                    problem or "the device did not report it",
                )
        finally:
            self._pending_starts -= 1
            self._show_state()

    async def _async_send_start(self, device: MoogoDevice, stops: int) -> str | None:
        """Send a start, unless a stop is requested before that.

        Return the problem if it is not clear whether Moogo accepted it.
        """
        try:
            # Do not start long after the request, for example behind a slow stop
            async with timeout(START_PREPARE_TIMEOUT):
                await self._command_lock.acquire()
        except TimeoutError as err:
            raise self._error("start", "another command is in progress") from err

        try:
            try:
                async with timeout(START_PREPARE_TIMEOUT):
                    await self.coordinator.async_prepare_start(device)
            except Exception as err:
                raise self._error("start", err) from err

            if self._stops != stops:
                _LOGGER.debug("Start of %s was canceled by a stop", self.device_name)
                return None

            # Remember it before sending: a restarted automation cancels this call
            previous = self._unconfirmed_until
            self._mark_start_unconfirmed()
            try:
                await self.coordinator.async_send_start(device)
            except (MoogoDeviceError, MoogoAuthError, MoogoRateLimitError) as err:
                self._unconfirmed_until = previous
                raise self._error("start", err) from err
            except Exception as err:
                if isinstance(err.__cause__, ClientConnectorError):
                    self._unconfirmed_until = previous
                    raise self._error("start", err) from err
                return str(err) or "timeout"
            return None
        finally:
            self._command_lock.release()

    def _mark_start_unconfirmed(self) -> None:
        """Let a toggle send a stop for a while, because the device may be running."""
        self._unconfirmed_until = dt_util.utcnow() + timedelta(
            seconds=UNCONFIRMED_START_TIME
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop the spray. The stop is repeated until the device confirms it."""
        device = self._require_device()
        self._stops += 1
        async with self._command_lock:
            error: Exception | None = None
            for delay in (0, *STOP_RETRY_DELAYS):
                if delay:
                    await sleep(delay)
                try:
                    await self.coordinator.async_send_stop(device)
                except ConfigEntryAuthFailed as err:
                    error = err
                    break
                except Exception as err:
                    _LOGGER.debug("Stop of %s failed: %r", self.device_name, err)
                    error = err
                    continue
                if await self._async_confirm(device, False):
                    error = None
                    self._unconfirmed_until = None
                    break
                error = MoogoDeviceError("the device did not confirm that it stopped")

        self._show_state()
        if error:
            raise self._error("stop", error) from error

    def _require_device(self) -> MoogoDevice:
        """Return the device, or raise if it is no longer in the account."""
        if (device := self.device) is None:
            raise HomeAssistantError(f"Moogo device {self.device_name} not found")
        return device

    def _error(self, action: str, err: Exception | str) -> HomeAssistantError:
        """Return the error for a command that failed."""
        return HomeAssistantError(
            f"Failed to {action} spray on {self.device_name}: {err or 'timeout'}"
        )

    async def _async_confirm(
        self, device: MoogoDevice, running: bool, stops: int | None = None
    ) -> bool:
        """Wait until the device reports the state. It takes some seconds.

        With `stops`, give up as soon as another stop is requested.
        """
        try:
            async with timeout(CONFIRM_TIMEOUT):
                for _ in range(CONFIRM_TIMEOUT // CONFIRM_INTERVAL):
                    try:
                        await self.coordinator.async_refresh_status(device)
                    except Exception as err:
                        _LOGGER.debug("No status of %s: %r", self.device_name, err)
                    else:
                        if device.is_online and device.is_running == running:
                            return True
                    if stops is not None and self._stops != stops:
                        return False
                    await sleep(CONFIRM_INTERVAL)
        except TimeoutError:
            pass
        return False

    def _show_state(self) -> None:
        """Show the new state now, and refresh all data in the background.

        That refresh can take minutes if Moogo is slow, so no command waits for it.
        """
        self.async_write_ha_state()
        self.coordinator.entry.async_create_background_task(
            self.hass,
            self.coordinator.async_request_refresh(),
            f"moogo refresh after command for {self.device_id}",
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        device = self.device
        if not device:
            return {}

        attrs: dict[str, Any] = {
            "device_id": self.device_id,
            "is_running": device.is_running,
            "is_online": device.is_online,
        }

        # Add status details if available
        if device.status:
            attrs["latest_spraying_duration"] = (
                device.status.latest_spraying_duration or 0
            )
            attrs["liquid_level"] = device.liquid_level
            attrs["water_level"] = device.water_level

        # Add circuit breaker status for diagnostics
        circuit_status = device.circuit_status
        if circuit_status:
            attrs["circuit_breaker_open"] = circuit_status.get("circuit_open", False)
            attrs["circuit_breaker_failures"] = circuit_status.get("failures", 0)

        return attrs
