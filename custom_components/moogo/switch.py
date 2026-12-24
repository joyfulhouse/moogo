"""Switch platform for Moogo integration."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from pymoogo import MoogoAPIError, MoogoDevice, MoogoDeviceError

from .const import ICON_SPRAY_SWITCH
from .coordinator import MoogoCoordinator
from .entity import MoogoDeviceControlEntity

_LOGGER = logging.getLogger(__name__)

# Limit parallel updates to prevent overwhelming the API
# This is important for device control operations to avoid race conditions
PARALLEL_UPDATES = 1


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
    - Availability based on device online status and authentication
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

    @property
    def is_on(self) -> bool | None:
        """Return true if the spray is running, or None without a recent status."""
        device = self.device
        if device and self.coordinator.is_device_available(self.device_id):
            return bool(device.is_running)
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the spray.

        pymoogo retries, and waits until the device reports that it is running.
        """
        device = self._require_device()
        await self._async_control(device, True, device.start_spray)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the spray.

        pymoogo retries, and waits until the device reports that it has stopped.
        """
        device = self._require_device()
        await self._async_control(device, False, device.stop_spray)

    def _require_device(self) -> MoogoDevice:
        """Return the device, or raise if it is no longer in the account."""
        if (device := self.device) is None:
            raise HomeAssistantError(f"Moogo device {self.device_name} not found")
        if not self.coordinator.client.is_authenticated:
            raise HomeAssistantError("Not logged in to Moogo")
        return device

    async def _async_control(
        self,
        device: MoogoDevice,
        running: bool,
        command: Callable[[], Awaitable[bool]],
    ) -> None:
        """Run a command, update the state and report a failure to the caller.

        A failed start is only reported if the device is known not to have started.
        The error ends the script that called it, which would skip its stop action.
        """
        error: Exception | None = None
        try:
            await command()
        except (MoogoAPIError, TimeoutError) as err:
            error = err
            self.coordinator.client.invalidate_device_status_cache(device.id)

        # The coordinator limits how often it refreshes, so show the new state now
        status_known = True
        try:
            await device.refresh()
        except (MoogoAPIError, TimeoutError) as err:
            status_known = False
            _LOGGER.debug("Failed to refresh %s: %s", self.device_name, err)
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

        if error is None:
            return
        if status_known and device.is_online and device.is_running == running:
            return

        # pymoogo raises MoogoDeviceError if the start was refused, or not confirmed
        # after several tries. Any other error comes from a status request after
        # Moogo accepted the start, and the device takes seconds to report it.
        if running and not (status_known and isinstance(error, MoogoDeviceError)):
            _LOGGER.warning(
                "Could not confirm that %s started, it may be spraying: %s",
                self.device_name,
                error or "timeout",
            )
            return
        raise HomeAssistantError(
            f"Failed to {'start' if running else 'stop'} spray on "
            f"{self.device_name}: {error or 'timeout'}"
        ) from error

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
