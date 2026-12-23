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
from pymoogo import MoogoAPIError, MoogoDevice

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
        """Return true if the spray is currently running."""
        device = self.device
        if device:
            return bool(device.is_running)
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the spray.

        pymoogo retries, and waits until the device reports that it is running.
        """
        device = self._require_device()
        await self._async_control(device, "start", device.start_spray)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the spray.

        pymoogo retries, and waits until the device reports that it has stopped.
        """
        device = self._require_device()
        await self._async_control(device, "stop", device.stop_spray)

    def _require_device(self) -> MoogoDevice:
        """Return the device, or raise if it is no longer in the account."""
        if (device := self.device) is None:
            raise HomeAssistantError(f"Moogo device {self.device_name} not found")
        return device

    async def _async_control(
        self,
        device: MoogoDevice,
        action: str,
        command: Callable[[], Awaitable[bool]],
    ) -> None:
        """Run a command, report a failure to the caller and update the state."""
        try:
            await command()
        except (MoogoAPIError, TimeoutError) as err:
            await self.coordinator.async_request_refresh()
            raise HomeAssistantError(
                f"Failed to {action} spray on {self.device_name}: {err or 'timeout'}"
            ) from err

        # The coordinator limits how often it refreshes, so show the new state now
        try:
            await device.refresh()
        except (MoogoAPIError, TimeoutError) as err:
            _LOGGER.debug("Failed to refresh %s: %s", self.device_name, err)
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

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
