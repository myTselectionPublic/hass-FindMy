"""Experimental local sound command adapted from FindMy.py PR #211.

https://github.com/malmeloo/FindMy.py/pull/211 (265c0bc)
Uses its non-owner control point and payload, through Home Assistant's shared Bluetooth
connections so active proxies can be used too. A successful write does not prove a sound played.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from findmy import FindMyAccessory

from ._entity import device_unique_id
from .const import DOMAIN
from .storage import RuntimeStorage

if TYPE_CHECKING:
    from bleak.backends.device import BLEDevice
    from homeassistant.core import HomeAssistant

RING_CHARACTERISTIC = "4F860003-943B-49EF-BED4-2F730304427A"
RING_COMMAND = bytes([1, 0, 3])
_MAX_ADVERTISEMENT_AGE = 60.0
_COMMAND_TIMEOUT = 20.0
_DISCONNECT_TIMEOUT = 5.0


async def async_ring(hass: HomeAssistant, entry_id: str) -> None:
    """Send one sound request to a loaded, locally matched rolling-key accessory."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        msg = "Select a FindMy accessory configuration entry."
        raise ServiceValidationError(msg)

    storage = RuntimeStorage.get(hass)
    accessory = storage.get_item(entry_id)
    if not isinstance(accessory, FindMyAccessory):
        msg = "Ring requires a loaded rolling-key accessory, not an account or static-key tag."
        raise ServiceValidationError(msg)

    device = async_get_ring_device(hass, accessory)

    if entry_id in storage.rings_in_progress:
        msg = "A ring request for this accessory is already in progress."
        raise ServiceValidationError(msg)

    storage.rings_in_progress.add(entry_id)
    try:
        await _async_send_ring(device, accessory.name or "FindMy accessory")
    except BleakError, TimeoutError, OSError:
        # Bluetooth exceptions can contain addresses or backend details; keep the UI concise.
        msg = (
            "The experimental Bluetooth ring request failed. The accessory may be out of "
            "range, near its owner's Apple devices, or may not support this sound command."
        )
        raise HomeAssistantError(msg) from None
    finally:
        storage.rings_in_progress.discard(entry_id)


def async_get_ring_device(hass: HomeAssistant, accessory: FindMyAccessory) -> BLEDevice:
    """Resolve a recent connectable match, shared by the action and button availability."""
    stored = RuntimeStorage.get(hass).local_observations.get(device_unique_id(accessory))
    if stored is None:
        msg = "The accessory has not been matched over Bluetooth since Home Assistant started."
        raise ServiceValidationError(msg)
    address = stored[0].mac_address
    info = bluetooth.async_last_service_info(hass, address, connectable=True)
    device = bluetooth.async_ble_device_from_address(hass, address, connectable=True)
    if (
        info is None
        or device is None
        or bluetooth.MONOTONIC_TIME() - info.time > _MAX_ADVERTISEMENT_AGE
    ):
        msg = (
            "No recent connectable Bluetooth advertisement for this accessory. Move it near "
            "a Home Assistant Bluetooth adapter or an active Bluetooth proxy and retry."
        )
        raise ServiceValidationError(msg)

    return device


async def _async_send_ring(device: BLEDevice, name: str) -> None:
    """Bound the connection/write and always release the Bluetooth connection."""
    client: BleakClientWithServiceCache | None = None
    try:
        async with asyncio.timeout(_COMMAND_TIMEOUT):
            client = await establish_connection(
                BleakClientWithServiceCache,
                device,
                name,
                max_attempts=1,
            )
            await client.write_gatt_char(RING_CHARACTERISTIC, RING_COMMAND, response=True)
    finally:
        if client is not None:
            try:
                async with asyncio.timeout(_DISCONNECT_TIMEOUT):
                    _ = await client.disconnect()
            except BleakError, TimeoutError, OSError:
                # A disconnect failure must not hide a write failure or cancellation.
                pass
