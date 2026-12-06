"""Experimental ring buttons for locally matched rolling-key accessories."""

from __future__ import annotations

from datetime import timedelta
from functools import cached_property
from typing import TYPE_CHECKING, override

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval

from findmy import FindMyAccessory

from ._entity import build_device_info, device_unique_id
from .const import signal_local_observation
from .ring import async_get_ring_device, async_ring
from .storage import RuntimeStorage

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceInfo
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

_REFRESH_INTERVAL = timedelta(seconds=30)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    item = RuntimeStorage.get(hass).get_entry(entry)
    # Only derived-key accessories have the local matching needed by the ring command.
    if isinstance(item, FindMyAccessory):
        async_add_entities([FindMyRingButton(item, entry.entry_id)])


class FindMyRingButton(ButtonEntity):
    """Try the non-owner sound command; availability is reachability, not proven support."""

    _attr_has_entity_name: bool = True
    _attr_name: str | None = "Ring (experimental)"
    _attr_icon: str | None = "mdi:bell-ring"
    _attr_device_class: ButtonDeviceClass | None = ButtonDeviceClass.IDENTIFY
    _attr_should_poll: bool = False

    def __init__(self, accessory: FindMyAccessory, entry_id: str) -> None:
        self._accessory: FindMyAccessory = accessory
        self._entry_id: str = entry_id

    @cached_property
    @override
    def unique_id(self) -> str:
        return f"{device_unique_id(self._accessory)}_ring"

    @cached_property
    @override
    def device_info(self) -> DeviceInfo:
        return build_device_info(self._accessory)

    @property
    @override
    def available(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        try:
            _ = async_get_ring_device(self.hass, self._accessory)
        except ServiceValidationError:
            return False
        return True

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_local_observation(device_unique_id(self._accessory)),
                self._refresh_availability,
            ),
        )
        self.async_on_remove(
            async_track_time_interval(self.hass, self._refresh_availability, _REFRESH_INTERVAL),
        )

    @callback
    def _refresh_availability(self, *_args: object) -> None:
        self.async_write_ha_state()

    @override
    async def async_press(self) -> None:
        await async_ring(self.hass, self._entry_id)
