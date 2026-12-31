"""Number platform for Furbo: speaker volume, via the HTTP bridge."""

from __future__ import annotations

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberMode,
    RestoreNumber,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import FurboConfigEntry
from .const import PAN_SECONDS_IGNORED, PAN_SECONDS_MAX, PAN_SECONDS_MIN
from .coordinator import FurboBridgeCoordinator
from .entity import FurboBridgeEntity

# Writes go through the bridge's single P2P session; serialize them.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FurboConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the volume and pan step time entities per configured bridge."""
    bridges = entry.runtime_data.bridges.values()
    entities: list[NumberEntity] = [FurboVolumeNumber(bridge) for bridge in bridges]
    # Not on a camera that ignores it: a setting that does nothing misleads.
    entities.extend(
        FurboPanSecondsNumber(bridge)
        for bridge in bridges
        if _product(bridge) not in PAN_SECONDS_IGNORED
    )
    async_add_entities(entities)


def _product(bridge: FurboBridgeCoordinator) -> str | None:
    """Return the camera's product code, from the cloud's device list.

    A bridge exists only for a camera on that list, so the lookup holds.
    """
    product: str | None = bridge.cloud.data.devices[bridge.device_id].info.get(
        "ProductId"
    )
    return product


class FurboVolumeNumber(FurboBridgeEntity, NumberEntity):
    """Speaker volume of the camera, 0 to 100."""

    _attr_translation_key = "volume"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(self, coordinator: FurboBridgeCoordinator) -> None:
        """Initialise the volume entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_volume"

    @property
    def native_value(self) -> int | None:
        """Return the volume, or None while the camera has not reported it."""
        return self.coordinator.data.volume

    async def async_set_native_value(self, value: float) -> None:
        """Set the volume."""
        await self._async_apply(volume=round(value))


class FurboPanSecondsNumber(FurboBridgeEntity, RestoreNumber):
    """How long one pan press turns the camera before the stop (#32).

    Kept in Home Assistant, not on the camera, and sent with each press.
    """

    _attr_translation_key = "pan_seconds"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = PAN_SECONDS_MIN
    _attr_native_max_value = PAN_SECONDS_MAX
    _attr_native_step = 0.1
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS

    def __init__(self, coordinator: FurboBridgeCoordinator) -> None:
        """Initialise the pan step time entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_pan_seconds"

    async def async_added_to_hass(self) -> None:
        """Bring back the time set before a restart."""
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        value = None if last is None else last.native_value
        if value is not None and PAN_SECONDS_MIN <= value <= PAN_SECONDS_MAX:
            self.coordinator.pan_seconds = value

    @property
    def native_value(self) -> float:
        """Return the time the next press will use."""
        return self.coordinator.pan_seconds

    async def async_set_native_value(self, value: float) -> None:
        """Use this time from the next press. Nothing is sent to the camera."""
        self.coordinator.pan_seconds = round(value, 1)
        self.async_write_ha_state()
