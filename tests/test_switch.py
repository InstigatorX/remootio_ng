"""Tests for the party mode switch."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.remootio.switch import RemootioPartyModeSwitch
from tests.conftest import TEST_HOST


def _coordinator(**overrides):
    coordinator = MagicMock()
    coordinator.host = TEST_HOST
    coordinator.hold_active = False
    coordinator.hold_until = None
    coordinator.device_info = {"identifiers": {("remootio", TEST_HOST)}}
    coordinator.async_enable_party_mode = AsyncMock()
    coordinator.async_disable_party_mode = AsyncMock()
    for key, value in overrides.items():
        setattr(coordinator, key, value)
    return coordinator


class TestPartyModeSwitch:

    def test_identity(self):
        switch = RemootioPartyModeSwitch(_coordinator())
        assert switch._attr_unique_id == f"remootio_{TEST_HOST.replace('.', '_')}_party_mode"
        assert switch._attr_translation_key == "party_mode"
        assert switch.is_on is False
        assert switch.extra_state_attributes == {}
        assert switch.device_info["identifiers"] == {("remootio", TEST_HOST)}

    def test_reports_hold_end_when_known(self):
        switch = RemootioPartyModeSwitch(
            _coordinator(hold_active=True, hold_until="2026-12-05T01:00:00+00:00")
        )
        assert switch.is_on is True
        assert switch.extra_state_attributes == {
            "hold_until": "2026-12-05T01:00:00+00:00"
        }

    @pytest.mark.asyncio
    async def test_turn_on_and_off(self):
        coordinator = _coordinator()
        switch = RemootioPartyModeSwitch(coordinator)
        await switch.async_turn_on()
        coordinator.async_enable_party_mode.assert_awaited_once()
        await switch.async_turn_off()
        coordinator.async_disable_party_mode.assert_awaited_once()
