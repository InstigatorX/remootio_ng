"""Verify native state and command isolation from the public API."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.remootio.native import NativePartyClient, NativePartyMode
from custom_components.remootio.switch import RemootioPartyModeSwitch
from tests.conftest import TEST_HOST


@pytest.fixture
def client(mock_coordinator):
    transport = AsyncMock(spec=NativePartyClient)
    mock_coordinator.party_mode = NativePartyMode(transport)
    return transport


@pytest.mark.asyncio
async def test_missing_client_is_unavailable(mock_coordinator):
    switch = RemootioPartyModeSwitch(mock_coordinator)
    assert switch._attr_unique_id == f"remootio_{TEST_HOST.replace('.', '_')}_party_mode"
    assert switch._attr_translation_key == "party_mode"
    assert switch.device_info["identifiers"] == {("remootio", TEST_HOST)}
    assert not switch.should_poll
    await switch.async_update()
    for action in (switch.async_turn_on, switch.async_turn_off):
        with pytest.raises(HomeAssistantError):
            await action()
    assert switch.is_on is None
    assert not switch.available
    mock_coordinator.api.async_send_command.assert_not_called()


@pytest.mark.asyncio
async def test_external_mode_is_independent_of_relay_and_position(mock_coordinator, client):
    switch = RemootioPartyModeSwitch(mock_coordinator)
    assert switch.should_poll
    mock_coordinator.data = {1: "open"}
    client.read_party_mode.side_effect = [False, True, False, OSError(), True]
    for expected in (False, True, False, None, True):
        await switch.async_update()
        for held in (True, False):
            await mock_coordinator._handle_hold_changed(held)
            assert switch.is_on is expected
            assert switch.available is (expected is not None)
            assert mock_coordinator.data[1] == "open"
    client.set_party_mode.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_read_before_write_and_confirm(mock_coordinator, client, enabled):
    switch = RemootioPartyModeSwitch(mock_coordinator)
    action = switch.async_turn_on if enabled else switch.async_turn_off
    client.read_party_mode.side_effect = [not enabled, enabled, enabled]
    await asyncio.gather(action(), action())
    client.set_party_mode.assert_awaited_once_with(enabled)
    assert client.read_party_mode.await_count == 3
    assert switch.is_on is enabled
    assert mock_coordinator.motion is None
    mock_coordinator.api.async_send_command.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, "on", 1, TimeoutError()])
async def test_indeterminate_read_never_writes(mock_coordinator, client, bad):
    switch = RemootioPartyModeSwitch(mock_coordinator)
    client.read_party_mode.side_effect = [True, bad]
    await switch.async_update()
    assert switch.is_on
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_off()
    assert not switch.available
    client.set_party_mode.assert_not_called()
    mock_coordinator.api.async_send_command.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [True, None, TimeoutError()])
async def test_unconfirmed_disable_never_retries_or_closes(mock_coordinator, client, reply):
    switch = RemootioPartyModeSwitch(mock_coordinator)
    client.read_party_mode.side_effect = [True, reply]
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_off()
    client.set_party_mode.assert_awaited_once_with(False)
    assert not switch.available
    mock_coordinator.api.async_send_command.assert_not_called()


@pytest.mark.asyncio
async def test_write_failure_redacts_error_and_never_retries(mock_coordinator, client):
    switch = RemootioPartyModeSwitch(mock_coordinator)
    client.read_party_mode.return_value = False
    await switch.async_update()
    client.set_party_mode.side_effect = OSError("private transport detail")
    with pytest.raises(HomeAssistantError) as err:
        await switch.async_turn_on()
    assert "private transport detail" not in str(err.value)
    assert switch.is_on is None
    client.set_party_mode.assert_awaited_once_with(True)
    mock_coordinator.api.async_send_command.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_during_write_invalidates_previous_state(mock_coordinator, client):
    switch = RemootioPartyModeSwitch(mock_coordinator)
    client.read_party_mode.return_value = True
    await switch.async_update()
    client.set_party_mode.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await switch.async_turn_off()
    assert not switch.available
    await switch.async_update()
    assert switch.is_on is True
    mock_coordinator.api.async_send_command.assert_not_called()
