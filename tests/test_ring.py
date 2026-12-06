"""Experimental ringing uses matched addresses and releases connections on every outcome."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache
from homeassistant.components import bluetooth
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.findmy import ring, services
from custom_components.findmy.const import DOMAIN
from custom_components.findmy.local_bluetooth import LocalObservation
from custom_components.findmy.storage import RuntimeStorage

from .conftest import make_config_entry

pytestmark = pytest.mark.requires_bluetooth


@pytest.fixture
def setup_ring(hass, monkeypatch, accessory_factory):
    accessory = accessory_factory()
    entry = make_config_entry(hass, {"type": "device_rolling_derived"})
    observation = LocalObservation(
        mac_address="C0:11:22:33:44:55",
        detected_at=datetime.now(UTC),
        rssi=-50,
        state="separated",
        battery_level="Full",
        status=0,
        key_index=192,
        can_align=True,
    )
    storage = SimpleNamespace(
        get_item=MagicMock(return_value=accessory),
        local_observations={accessory.identifier: (observation, "passive-source")},
        rings_in_progress=set(),
    )
    monkeypatch.setattr(RuntimeStorage, "get", lambda _: storage)
    info = SimpleNamespace(time=100.0)
    device = BLEDevice(observation.mac_address, "AirTag", {})
    monkeypatch.setattr(bluetooth, "MONOTONIC_TIME", lambda: 101.0)
    history = MagicMock(return_value=info)
    lookup = MagicMock(return_value=device)
    monkeypatch.setattr(bluetooth, "async_last_service_info", history)
    monkeypatch.setattr(bluetooth, "async_ble_device_from_address", lookup)
    client = SimpleNamespace(write_gatt_char=AsyncMock(), disconnect=AsyncMock())
    connect = AsyncMock(return_value=client)
    monkeypatch.setattr(ring, "establish_connection", connect)
    services.async_register(hass)
    return SimpleNamespace(
        entry=entry,
        storage=storage,
        info=info,
        device=device,
        history=history,
        lookup=lookup,
        client=client,
        connect=connect,
    )


async def _call(hass, entry_id):
    await hass.services.async_call(
        DOMAIN,
        services.SERVICE_RING,
        {"config_entry_id": entry_id},
        blocking=True,
    )


async def test_ring_sends_upstream_command_through_connectable_device(hass, setup_ring):
    env = setup_ring
    await _call(hass, env.entry.entry_id)
    env.lookup.assert_called_once_with(hass, env.device.address, connectable=True)
    env.history.assert_called_once_with(hass, env.device.address, connectable=True)
    env.connect.assert_awaited_once_with(
        BleakClientWithServiceCache,
        env.device,
        "Test Tag",
        max_attempts=1,
    )
    env.client.write_gatt_char.assert_awaited_once_with(
        "4F860003-943B-49EF-BED4-2F730304427A",
        bytes([1, 0, 3]),
        response=True,
    )
    env.client.disconnect.assert_awaited_once()
    assert not env.storage.rings_in_progress


@pytest.mark.parametrize("item", [None, "account", "static-key"])
async def test_ring_rejects_unloaded_or_unsupported_entries(hass, setup_ring, item):
    setup_ring.storage.get_item.return_value = item
    with pytest.raises(ServiceValidationError, match="loaded rolling-key"):
        await _call(hass, setup_ring.entry.entry_id)
    setup_ring.connect.assert_not_awaited()


async def test_ring_rejects_missing_or_foreign_entry(hass, setup_ring, monkeypatch):
    with pytest.raises(ServiceValidationError, match="FindMy accessory"):
        await _call(hass, "missing")
    monkeypatch.setattr(
        hass.config_entries,
        "async_get_entry",
        lambda _: SimpleNamespace(domain="other"),
    )
    with pytest.raises(ServiceValidationError, match="FindMy accessory"):
        await _call(hass, "foreign")
    setup_ring.connect.assert_not_awaited()


async def test_ring_requires_local_match(hass, setup_ring):
    setup_ring.storage.local_observations.clear()
    with pytest.raises(ServiceValidationError, match="not been matched"):
        await _call(hass, setup_ring.entry.entry_id)
    setup_ring.connect.assert_not_awaited()


@pytest.mark.parametrize("unreachable", ["stale", "no_history", "passive_only"])
async def test_ring_rejects_stale_or_nonconnectable_address(hass, setup_ring, unreachable):
    env = setup_ring
    if unreachable == "stale":
        env.info.time = 40.0
    elif unreachable == "no_history":
        env.history.return_value = None
    else:
        env.lookup.return_value = None
    with pytest.raises(ServiceValidationError, match="No recent connectable"):
        await _call(hass, env.entry.entry_id)
    env.connect.assert_not_awaited()


@pytest.mark.parametrize("failure", [BleakError("rejected"), TimeoutError(), OSError()])
async def test_write_failures_disconnect_and_allow_retry(hass, setup_ring, failure):
    env = setup_ring
    env.client.write_gatt_char.side_effect = failure
    with pytest.raises(HomeAssistantError, match="experimental Bluetooth ring request failed"):
        await _call(hass, env.entry.entry_id)
    env.client.disconnect.assert_awaited_once()
    assert not env.storage.rings_in_progress
    env.client.write_gatt_char.side_effect = None
    await _call(hass, env.entry.entry_id)


async def test_connection_failure_releases_guard(hass, setup_ring):
    setup_ring.connect.side_effect = BleakError("unreachable")
    with pytest.raises(HomeAssistantError, match="experimental Bluetooth"):
        await _call(hass, setup_ring.entry.entry_id)
    assert not setup_ring.storage.rings_in_progress
    setup_ring.client.disconnect.assert_not_awaited()


async def test_command_timeout_disconnects(hass, setup_ring, monkeypatch):
    async def stalled_write(*_args, **_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(ring, "_COMMAND_TIMEOUT", 0.01)
    setup_ring.client.write_gatt_char.side_effect = stalled_write
    with pytest.raises(HomeAssistantError, match="experimental Bluetooth"):
        await _call(hass, setup_ring.entry.entry_id)
    setup_ring.client.disconnect.assert_awaited_once()
    assert not setup_ring.storage.rings_in_progress


async def test_concurrent_request_rejected_and_cancellation_disconnects(hass, setup_ring):
    started = asyncio.Event()

    async def stalled_write(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    env = setup_ring
    env.client.write_gatt_char.side_effect = stalled_write
    task = asyncio.create_task(ring.async_ring(hass, env.entry.entry_id))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        with pytest.raises(ServiceValidationError, match="already in progress"):
            await _call(hass, env.entry.entry_id)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    env.client.disconnect.assert_awaited_once()
    assert not env.storage.rings_in_progress


async def test_disconnect_error_does_not_repeat_write(hass, setup_ring):
    setup_ring.client.disconnect.side_effect = BleakError("already disconnected")
    await _call(hass, setup_ring.entry.entry_id)
    setup_ring.client.write_gatt_char.assert_awaited_once()
    assert not setup_ring.storage.rings_in_progress


async def test_ring_registration_independent_and_idempotent(hass, setup_ring):
    hass.services.async_remove(DOMAIN, services.SERVICE_RING)
    services.async_register(hass)
    services.async_register(hass)
    await _call(hass, setup_ring.entry.entry_id)
    setup_ring.client.write_gatt_char.assert_awaited_once()
