"""Ring buttons through Home Assistant's real button platform and Bluetooth matching."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bleak.exc import BleakError
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.exceptions import HomeAssistantError

from custom_components.findmy import ring

from .conftest import make_config_entry
from .ha_platforms import (
    async_setup_findmy,
    get_state,
    primary_key,
    separated_advertisement,
)

pytestmark = pytest.mark.requires_bluetooth

BUTTON = "button.test_tag_ring_experimental"


@pytest.fixture
async def setup_button(platform_hass, accessory_factory, monkeypatch):
    accessory = accessory_factory(name="Test Tag")
    entry = make_config_entry(
        platform_hass,
        {"type": "device_rolling_derived", "data": accessory.to_json()},
    )
    storage = await async_setup_findmy(platform_hass)
    client = SimpleNamespace(write_gatt_char=AsyncMock(), disconnect=AsyncMock())
    connect = AsyncMock(return_value=client)
    monkeypatch.setattr(ring, "establish_connection", connect)
    return SimpleNamespace(
        accessory=accessory,
        entry=entry,
        storage=storage,
        client=client,
        connect=connect,
    )


def _advertise(env, fake_bluetooth):
    key = primary_key(env.accessory, 192)
    return fake_bluetooth.advertise(
        key.mac_address,
        manufacturer_data=separated_advertisement(key, 0),
        connectable=True,
    )


async def _press(hass):
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": BUTTON},
        blocking=True,
    )


async def test_button_becomes_available_and_sends_ring_command(
    platform_hass,
    setup_button,
    fake_bluetooth,
):
    hass = platform_hass
    env = setup_button
    assert get_state(hass, BUTTON).state == STATE_UNAVAILABLE
    _advertise(env, fake_bluetooth)
    await hass.async_block_till_done()
    assert get_state(hass, BUTTON).state == STATE_UNKNOWN
    await _press(hass)
    env.client.write_gatt_char.assert_awaited_once_with(
        "4F860003-943B-49EF-BED4-2F730304427A",
        bytes([1, 0, 3]),
        response=True,
    )
    env.client.disconnect.assert_awaited_once()
    assert get_state(hass, BUTTON).state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)


async def test_button_expires_and_recovers_from_bluetooth_history(
    platform_hass,
    setup_button,
    fake_bluetooth,
    virtual_clock,
):
    hass = platform_hass
    info = _advertise(setup_button, fake_bluetooth)
    await hass.async_block_till_done()
    await virtual_clock.async_advance(hass, timedelta(seconds=61))
    assert get_state(hass, BUTTON).state == STATE_UNAVAILABLE
    # Unchanged payloads update history without triggering an advertisement callback.
    fake_bluetooth.advertise(
        info.address,
        manufacturer_data=info.manufacturer_data,
        notify=False,
        connectable=True,
    )
    await virtual_clock.async_advance(hass, timedelta(seconds=30))
    assert get_state(hass, BUTTON).state == STATE_UNKNOWN


async def test_passive_only_detection_keeps_button_unavailable(
    platform_hass,
    setup_button,
    fake_bluetooth,
    monkeypatch,
):
    from homeassistant.components import bluetooth  # noqa: PLC0415

    monkeypatch.setattr(bluetooth, "async_ble_device_from_address", lambda *_a, **_kw: None)
    _advertise(setup_button, fake_bluetooth)
    await platform_hass.async_block_till_done()
    assert get_state(platform_hass, BUTTON).state == STATE_UNAVAILABLE
    setup_button.connect.assert_not_awaited()


async def test_button_reports_ring_failure_and_releases_connection(
    platform_hass,
    setup_button,
    fake_bluetooth,
):
    _advertise(setup_button, fake_bluetooth)
    await platform_hass.async_block_till_done()
    setup_button.client.write_gatt_char.side_effect = BleakError("rejected")
    with pytest.raises(HomeAssistantError, match="experimental Bluetooth"):
        await _press(platform_hass)
    setup_button.client.disconnect.assert_awaited_once()
    assert not setup_button.storage.rings_in_progress


async def test_button_removed_on_unload(platform_hass, setup_button, virtual_clock):
    await platform_hass.config_entries.async_unload(setup_button.entry.entry_id)
    await virtual_clock.async_advance(platform_hass, timedelta(seconds=61))
    assert get_state(platform_hass, BUTTON).state == STATE_UNAVAILABLE
