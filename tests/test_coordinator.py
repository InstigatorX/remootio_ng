"""Tests for custom_components.remootio.coordinator."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from custom_components.remootio.coordinator import RemootioCoordinator
from homeassistant.helpers.update_coordinator import UpdateFailed
from tests.conftest import TEST_HOST, make_query_response


class TestAsyncUpdateData:
    """Tests for the coordinator's _async_update_data method."""

    @pytest.mark.asyncio
    async def test_update_relay1_success(self, mock_coordinator):
        """Relay 1 returns a valid state."""
        mock_coordinator.api.async_send_command = AsyncMock(return_value=make_query_response("open"))

        result = await mock_coordinator._async_update_data()

        assert result == {1: "open"}

    @pytest.mark.asyncio
    async def test_update_relay1_returns_none_falls_back_to_previous(self, mock_coordinator):
        """A single soft failure falls back to previous state without raising."""
        mock_coordinator._previous_states = {1: "closed"}
        mock_coordinator.api.async_send_command = AsyncMock(return_value=None)

        result = await mock_coordinator._async_update_data()

        assert result == {1: "closed"}

    @pytest.mark.asyncio
    async def test_update_raises_after_max_consecutive_soft_failures(self, mock_coordinator):
        """A None/empty response with no exception must eventually mark the
        coordinator failed — otherwise a real outage (the device unreachable,
        but async_send_command swallowing the error and returning None) never
        raises UpdateFailed and entities stay available showing stale data
        forever. Confirmed via a 45-hour real-world outage."""
        mock_coordinator._previous_states = {1: "closed"}
        mock_coordinator.api.async_send_command = AsyncMock(return_value=None)

        for _ in range(mock_coordinator._MAX_CONSECUTIVE_FAILURES - 1):
            result = await mock_coordinator._async_update_data()
            assert result == {1: "closed"}  # still soft-failing, no raise yet

        with pytest.raises(UpdateFailed):
            await mock_coordinator._async_update_data()

    @pytest.mark.asyncio
    async def test_update_resets_failure_counter_on_success(self, mock_coordinator):
        """A successful poll in between resets the consecutive-failure count,
        so a single blip doesn't count towards the next outage's threshold."""
        mock_coordinator._previous_states = {1: "closed"}
        mock_coordinator.api.async_send_command = AsyncMock(
            side_effect=[None, None, make_query_response("closed"), None, None]
        )

        for _ in range(5):
            await mock_coordinator._async_update_data()

        assert mock_coordinator._consecutive_failures == 2

    @pytest.mark.asyncio
    async def test_update_raises_update_failed_when_command_raises(self, mock_coordinator):
        """When async_send_command raises, coordinator raises UpdateFailed
        immediately — a hard exception (e.g. bad auth keys) is a config
        error that won't self-heal, so it bypasses the soft-failure
        tolerance rather than waiting out _MAX_CONSECUTIVE_FAILURES."""
        mock_coordinator.api.async_send_command = AsyncMock(side_effect=OSError("network error"))

        with pytest.raises(UpdateFailed):
            await mock_coordinator._async_update_data()

    @pytest.mark.asyncio
    async def test_update_response_missing_state_key_is_a_failure(self, mock_coordinator):
        """A present-but-malformed response (no 'state' key) must be treated
        as a failure, not a success — otherwise it both resets the failure
        streak and wipes the last known door state from one bad frame."""
        mock_coordinator._previous_states = {1: "closed"}
        mock_coordinator._consecutive_failures = 1
        mock_coordinator.api.async_send_command = AsyncMock(return_value={"response": {}})

        result = await mock_coordinator._async_update_data()

        assert result == {1: "closed"}
        assert mock_coordinator._consecutive_failures == 2

    @pytest.mark.asyncio
    async def test_update_response_success_false_is_a_failure(self, mock_coordinator):
        """A response with an explicit success:false must not be trusted
        even though it carries a 'state' value."""
        mock_coordinator._previous_states = {1: "closed"}
        mock_coordinator.api.async_send_command = AsyncMock(
            return_value={"response": {"state": "open", "success": False}}
        )

        result = await mock_coordinator._async_update_data()

        assert result == {1: "closed"}
        assert mock_coordinator._consecutive_failures == 1

    @pytest.mark.asyncio
    async def test_update_skips_poll_while_listener_connected(self, mock_coordinator):
        """A live event listener holds the only allowed connection — no poll."""
        mock_coordinator._previous_states = {1: "open"}
        mock_coordinator._listener = MagicMock(
            connected=True, seconds_idle=0, status_trusted=True
        )
        mock_coordinator.api.async_send_command = AsyncMock()

        result = await mock_coordinator._async_update_data()

        assert result == {1: "open"}
        mock_coordinator.api.async_send_command.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_update_fails_when_listener_has_not_confirmed_state(self, mock_coordinator):
        """A connected listener that missed its QUERY must not keep stale state."""
        mock_coordinator._previous_states = {1: "closed"}
        mock_coordinator._listener = MagicMock(
            connected=True, seconds_idle=0, status_trusted=False
        )
        mock_coordinator.api.async_send_command = AsyncMock()

        with pytest.raises(UpdateFailed):
            await mock_coordinator._async_update_data()

        mock_coordinator.api.async_send_command.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_query_confirmation_restores_availability(self, mock_coordinator):
        """A confirmed QUERY republishes state and clears an update error."""
        mock_coordinator.data = {1: "closed"}
        mock_coordinator._previous_states = {1: "closed"}
        mock_coordinator.last_update_success = False

        await mock_coordinator._handle_query_confirmed("closed")

        assert mock_coordinator.data == {1: "closed"}
        assert mock_coordinator.last_update_success is True

    @pytest.mark.asyncio
    async def test_status_unconfirmed_marks_coordinator_failed(self, mock_coordinator):
        await mock_coordinator._handle_status_unconfirmed()
        assert mock_coordinator.last_update_success is False

    @pytest.mark.asyncio
    async def test_update_listener_connected_resets_failure_streak(self, mock_coordinator):
        """A live listener connection proves the device is reachable, so it
        must reset a failure streak accumulated before the listener came up
        — otherwise it can combine with a later, unrelated poll miss to trip
        the unavailable threshold on what's really the first real failure."""
        mock_coordinator._previous_states = {1: "open"}
        mock_coordinator._consecutive_failures = 2
        mock_coordinator._listener = MagicMock(
            connected=True, seconds_idle=0, status_trusted=True
        )

        await mock_coordinator._async_update_data()

        assert mock_coordinator._consecutive_failures == 0

    @pytest.mark.asyncio
    async def test_update_polls_when_listener_connected_but_stale(self, mock_coordinator):
        """A listener that still reports connected but has received nothing
        for longer than the stale threshold must not block polling — a
        half-open TCP connection can leave 'connected' stuck True long after
        the listener has actually stopped delivering anything. Polling is
        the only mechanism left that can notice and recover."""
        mock_coordinator._previous_states = {1: "open"}
        mock_coordinator._listener = MagicMock(
            connected=True,
            status_trusted=True,
            seconds_idle=mock_coordinator._STALE_LISTENER_SECONDS + 1,
        )
        mock_coordinator.api.async_send_command = AsyncMock(
            return_value=make_query_response("closed")
        )

        with patch("custom_components.remootio.coordinator.async_dispatcher_send"):
            result = await mock_coordinator._async_update_data()

        assert result == {1: "closed"}
        mock_coordinator.api.async_send_command.assert_awaited_once_with("QUERY", 1)

    @pytest.mark.asyncio
    async def test_update_skips_poll_while_command_lock_held(self, mock_coordinator):
        """An in-flight TRIGGER/OPEN/CLOSE has the listener stopped for
        exclusive access — polling must not race it with a second
        connection, and skipping must not itself count as a failure."""
        mock_coordinator._previous_states = {1: "open"}
        mock_coordinator._consecutive_failures = 1
        mock_coordinator.api.async_send_command = AsyncMock()
        await mock_coordinator._command_lock.acquire()
        try:
            result = await mock_coordinator._async_update_data()
        finally:
            mock_coordinator._command_lock.release()

        assert result == {1: "open"}
        assert mock_coordinator._consecutive_failures == 1
        mock_coordinator.api.async_send_command.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_update_polls_when_listener_disconnected(self, mock_coordinator):
        """Polling resumes as a fallback while the listener is reconnecting."""
        mock_coordinator._previous_states = {1: "open"}
        mock_coordinator._listener = MagicMock(connected=False)
        mock_coordinator.api.async_send_command = AsyncMock(
            return_value=make_query_response("closed")
        )

        with patch("custom_components.remootio.coordinator.async_dispatcher_send"):
            result = await mock_coordinator._async_update_data()

        assert result == {1: "closed"}
        mock_coordinator.api.async_send_command.assert_awaited_once_with("QUERY", 1)


class TestStateTransitionSignals:
    """Tests for dispatcher signal firing on state transitions."""

    @pytest.mark.asyncio
    async def test_state_transition_fires_signal(self, mock_coordinator):
        """Transition from closed→open fires dispatcher signal with (old, new)."""
        mock_coordinator._previous_states = {1: "closed", 2: "closed"}
        mock_coordinator.api.async_send_command = AsyncMock(side_effect=[
            make_query_response("open"),
            make_query_response("closed"),
        ])

        with patch("custom_components.remootio.coordinator.async_dispatcher_send") as mock_send:
            await mock_coordinator._async_update_data()

            mock_send.assert_called_once_with(
                mock_coordinator.hass,
                f"remootio_state_changed_{TEST_HOST}_ch1",
                "closed",
                "open",
            )

    @pytest.mark.asyncio
    async def test_no_signal_on_same_state(self, mock_coordinator):
        """Same state → no dispatcher call."""
        mock_coordinator._previous_states = {1: "open", 2: "closed"}
        mock_coordinator.api.async_send_command = AsyncMock(side_effect=[
            make_query_response("open"),
            make_query_response("closed"),
        ])

        with patch("custom_components.remootio.coordinator.async_dispatcher_send") as mock_send:
            await mock_coordinator._async_update_data()

            mock_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_signal_when_previous_none(self, mock_coordinator):
        """Previous state is None → no dispatcher call (initial poll)."""
        mock_coordinator._previous_states = {1: None, 2: None}
        mock_coordinator.api.async_send_command = AsyncMock(side_effect=[
            make_query_response("open"),
            make_query_response("closed"),
        ])

        with patch("custom_components.remootio.coordinator.async_dispatcher_send") as mock_send:
            await mock_coordinator._async_update_data()

            mock_send.assert_not_called()


class TestExclusiveCommands:
    """Tests for async_trigger/async_open/async_close.

    All three funnel through _async_send_exclusive with the same
    stop-listener/send/restart-listener contract, so they're parametrized
    here rather than duplicated per method. OPEN/CLOSE additionally gate on
    gate status in firmware (unlike TRIGGER, which just toggles), so
    cover.py uses these instead of async_trigger for open_cover/close_cover
    to be idempotent.
    """

    @pytest.mark.parametrize(
        "method_name,command_type",
        [
            ("async_trigger", "TRIGGER"),
            ("async_open", "OPEN"),
            ("async_close", "CLOSE"),
        ],
    )
    @pytest.mark.asyncio
    async def test_sends_expected_command(self, mock_coordinator, method_name, command_type):
        """Stops the listener, sends the expected command, restarts the listener."""
        mock_coordinator.api.async_send_command = AsyncMock(return_value=None)
        mock_listener = MagicMock()
        mock_listener.async_start = AsyncMock()
        mock_listener.async_stop = AsyncMock()
        mock_coordinator._listener = mock_listener

        await getattr(mock_coordinator, method_name)(1)

        mock_coordinator.api.async_send_command.assert_awaited_once_with(command_type, 1)
        mock_listener.async_stop.assert_awaited_once()
        mock_listener.async_start.assert_awaited_once()

    @pytest.mark.parametrize("method_name", ["async_trigger", "async_open", "async_close"])
    @pytest.mark.asyncio
    async def test_restarts_listener_on_command_error(self, mock_coordinator, method_name):
        """Listener is restarted even when the command raises."""
        mock_coordinator.api.async_send_command = AsyncMock(side_effect=OSError("boom"))
        mock_listener = MagicMock()
        mock_listener.async_start = AsyncMock()
        mock_listener.async_stop = AsyncMock()
        mock_coordinator._listener = mock_listener

        with pytest.raises(OSError):
            await getattr(mock_coordinator, method_name)(1)

        mock_listener.async_start.assert_awaited_once()

    @pytest.mark.parametrize("method_name", ["async_trigger", "async_open", "async_close"])
    @pytest.mark.asyncio
    async def test_logs_warning_on_no_response(self, mock_coordinator, method_name):
        """A None result (device unreachable/dropped) is otherwise silent —
        fire-and-forget commands must still surface it in the log."""
        mock_coordinator.api.async_send_command = AsyncMock(return_value=None)
        mock_listener = MagicMock()
        mock_listener.async_start = AsyncMock()
        mock_listener.async_stop = AsyncMock()
        mock_coordinator._listener = mock_listener

        with patch("custom_components.remootio.coordinator._LOGGER") as mock_logger:
            await getattr(mock_coordinator, method_name)(1)

        assert mock_logger.warning.called
        assert "no response" in mock_logger.warning.call_args[0][0].lower()

    @pytest.mark.parametrize("method_name", ["async_trigger", "async_open", "async_close"])
    @pytest.mark.asyncio
    async def test_logs_warning_on_device_rejection(self, mock_coordinator, method_name):
        """A response with success:false means the device rejected the
        command — that must not pass silently."""
        mock_coordinator.api.async_send_command = AsyncMock(
            return_value={"response": {"success": False}}
        )
        mock_listener = MagicMock()
        mock_listener.async_start = AsyncMock()
        mock_listener.async_stop = AsyncMock()
        mock_coordinator._listener = mock_listener

        with patch("custom_components.remootio.coordinator._LOGGER") as mock_logger:
            await getattr(mock_coordinator, method_name)(1)

        assert mock_logger.warning.called
        assert "rejected" in mock_logger.warning.call_args[0][0].lower()


class TestDirectionalCommandsRejectSecondaryRelay:
    """async_open/async_close must refuse relay 2: Remootio has no
    directional action for the secondary relay, only TRIGGER_SECONDARY —
    silently sending a raw OPEN/CLOSE there would have undefined behavior.
    """

    @pytest.mark.parametrize("method_name", ["async_open", "async_close"])
    @pytest.mark.asyncio
    async def test_rejects_relay_2(self, mock_coordinator, method_name):
        mock_coordinator.api.async_send_command = AsyncMock()

        with pytest.raises(ValueError):
            await getattr(mock_coordinator, method_name)(2)

        mock_coordinator.api.async_send_command.assert_not_awaited()


class TestEventListenerLifecycle:
    """Tests for listener start/stop methods."""

    @pytest.mark.asyncio
    async def test_async_start_event_listener_creates_listener(self, mock_coordinator):
        """async_start_event_listener creates and starts a RemootioEventListener."""
        mock_listener = MagicMock()
        mock_listener.async_start = AsyncMock()

        with patch(
            "custom_components.remootio.coordinator.RemootioEventListener",
            return_value=mock_listener,
        ) as mock_cls:
            await mock_coordinator.async_start_event_listener()

        mock_cls.assert_called_once_with(
            mock_coordinator.api,
            mock_coordinator._handle_event_state_change,
            on_query_confirmed=mock_coordinator._handle_query_confirmed,
            on_status_failed=mock_coordinator._handle_status_unconfirmed,
            on_hold_changed=mock_coordinator._handle_hold_changed,
        )
        mock_listener.async_start.assert_awaited_once()
        assert mock_coordinator._listener is mock_listener

    @pytest.mark.asyncio
    async def test_async_start_event_listener_reuses_instance(self, mock_coordinator):
        """A second start reuses the existing listener (keeps event-cnt dedup)."""
        mock_listener = MagicMock()
        mock_listener.async_start = AsyncMock()
        mock_coordinator._listener = mock_listener

        await mock_coordinator.async_start_event_listener()

        assert mock_coordinator._listener is mock_listener
        mock_listener.async_start.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_async_stop_event_listener_stops_and_keeps_instance(self, mock_coordinator):
        """async_stop_event_listener stops the listener but keeps the instance."""
        mock_listener = MagicMock()
        mock_listener.async_stop = AsyncMock()
        mock_coordinator._listener = mock_listener

        await mock_coordinator.async_stop_event_listener()

        mock_listener.async_stop.assert_awaited_once()
        assert mock_coordinator._listener is mock_listener

    @pytest.mark.asyncio
    async def test_async_stop_event_listener_noop_when_none(self, mock_coordinator):
        """async_stop_event_listener does nothing if no listener is running."""
        mock_coordinator._listener = None
        await mock_coordinator.async_stop_event_listener()  # must not raise


class TestHandleEventStateChange:
    """Tests for the real-time event callback."""

    @pytest.mark.asyncio
    async def test_state_change_updates_data_and_fires_signal(self, mock_coordinator):
        """New state updates coordinator.data and fires dispatcher signal."""
        mock_coordinator._previous_states = {1: "closed"}
        mock_coordinator.data = {1: "closed"}

        with patch("custom_components.remootio.coordinator.async_dispatcher_send") as mock_send:
            await mock_coordinator._handle_event_state_change("open")

        assert mock_coordinator.data[1] == "open"
        assert mock_coordinator._previous_states[1] == "open"
        mock_send.assert_called_once_with(
            mock_coordinator.hass,
            f"remootio_state_changed_{TEST_HOST}_ch1",
            "closed",
            "open",
        )

    @pytest.mark.asyncio
    async def test_no_signal_when_state_unchanged(self, mock_coordinator):
        """No dispatcher signal when event delivers same state as current."""
        mock_coordinator._previous_states = {1: "open"}
        mock_coordinator.data = {1: "open"}

        with patch("custom_components.remootio.coordinator.async_dispatcher_send") as mock_send:
            await mock_coordinator._handle_event_state_change("open")

        mock_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_signal_on_first_event_when_previous_none(self, mock_coordinator):
        """First event (previous state is None) updates data but fires no signal."""
        mock_coordinator._previous_states = {1: None}
        mock_coordinator.data = {}

        with patch("custom_components.remootio.coordinator.async_dispatcher_send") as mock_send:
            await mock_coordinator._handle_event_state_change("open")

        assert mock_coordinator.data[1] == "open"
        mock_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_delivered_event_resets_failure_streak(self, mock_coordinator):
        """Any delivered event proves live connectivity right now, even when
        it repeats the current state — it must reset a failure streak
        accumulated before the listener reconnected."""
        mock_coordinator._previous_states = {1: "open"}
        mock_coordinator.data = {1: "open"}
        mock_coordinator._consecutive_failures = 2

        with patch("custom_components.remootio.coordinator.async_dispatcher_send"):
            await mock_coordinator._handle_event_state_change("open")

        assert mock_coordinator._consecutive_failures == 0


class TestDeviceInfo:
    """Tests for the coordinator's device_info property."""

    def test_device_info(self, mock_coordinator):
        """device_info returns correct DeviceInfo dict."""
        info = mock_coordinator.device_info

        assert info["identifiers"] == {("remootio", TEST_HOST)}
        assert info["name"] == "Test Garage"
        assert info["manufacturer"] == "Remootio"
        assert info["model"] == "Garage Door Controller"


def _exclusive_listener(coordinator):
    """Attach a listener so a command does not open a real socket."""
    listener = MagicMock()
    listener.async_start = AsyncMock()
    listener.async_stop = AsyncMock()
    listener.async_request_query = AsyncMock()
    coordinator._listener = listener
    return listener


class TestTravelAndPartyMode:
    """Opening/closing is local. Party mode is an OPEN with duration."""

    def test_apply_options_clamps(self, mock_coordinator):
        mock_coordinator.apply_options({"travel_time": 1, "party_duration": 9999})
        assert mock_coordinator.travel_time_seconds == 5
        assert mock_coordinator.party_duration_minutes == 1440
        mock_coordinator.apply_options({"travel_time": "30", "party_duration": "10"})
        assert mock_coordinator.travel_time_seconds == 30
        assert mock_coordinator.party_duration_minutes == 10
        mock_coordinator.apply_options(None)
        assert mock_coordinator.travel_time_seconds == 25
        assert mock_coordinator.party_duration_minutes == 1440

    @pytest.mark.asyncio
    async def test_opening_continues_after_device_reports_open(self, mock_coordinator):
        _exclusive_listener(mock_coordinator)
        mock_coordinator._travel_time = 60
        mock_coordinator._previous_states[1] = "closed"
        mock_coordinator.api.async_send_command = AsyncMock(
            return_value={"response": {"success": True, "relayTriggered": True}}
        )
        await mock_coordinator.async_open(1)
        assert mock_coordinator.motion == "opening"
        await mock_coordinator._handle_event_state_change("open")
        assert mock_coordinator.motion == "opening"
        assert mock_coordinator.data[1] == "open"

    @pytest.mark.asyncio
    async def test_external_open_starts_opening(self, mock_coordinator):
        mock_coordinator._travel_time = 60
        mock_coordinator._previous_states[1] = "closed"
        mock_coordinator.data = {1: "closed"}
        await mock_coordinator._handle_event_state_change("open")
        assert mock_coordinator.motion == "opening"

    @pytest.mark.asyncio
    async def test_closing_clears_when_gate_reports_closed(self, mock_coordinator):
        _exclusive_listener(mock_coordinator)
        mock_coordinator._travel_time = 60
        mock_coordinator._previous_states[1] = "open"
        mock_coordinator.data = {1: "open"}
        mock_coordinator.api.async_send_command = AsyncMock(
            return_value={"response": {"success": True}}
        )
        await mock_coordinator.async_close(1)
        assert mock_coordinator.motion == "closing"
        await mock_coordinator._handle_event_state_change("closed")
        assert mock_coordinator.motion is None

    @pytest.mark.asyncio
    async def test_travel_timeout_clears_motion_and_queries(self, mock_coordinator):
        listener = _exclusive_listener(mock_coordinator)
        mock_coordinator._travel_time = 0.05
        mock_coordinator._begin_motion("opening")
        await asyncio.sleep(0.12)
        assert mock_coordinator.motion is None
        listener.async_request_query.assert_awaited()

    @pytest.mark.asyncio
    async def test_rejected_open_clears_motion(self, mock_coordinator):
        _exclusive_listener(mock_coordinator)
        mock_coordinator._travel_time = 60
        mock_coordinator.api.async_send_command = AsyncMock(
            return_value={"response": {"success": False, "errorCode": "ERR_NO_SENSOR"}}
        )
        await mock_coordinator.async_open(1)
        assert mock_coordinator.motion is None

    @pytest.mark.asyncio
    async def test_party_mode_on_arms_hold_when_relay_triggers(self, mock_coordinator):
        _exclusive_listener(mock_coordinator)
        mock_coordinator._travel_time = 60
        mock_coordinator._previous_states[1] = "closed"
        mock_coordinator.apply_options({"party_duration": 90})
        mock_coordinator.api.async_send_command = AsyncMock(
            return_value={
                "response": {"success": True, "relayTriggered": True, "state": "closed"}
            }
        )
        await mock_coordinator.async_enable_party_mode()
        mock_coordinator.api.async_send_command.assert_awaited_once_with(
            "OPEN", 1, duration=90
        )
        assert mock_coordinator.hold_active is True
        assert mock_coordinator.hold_until is not None
        assert mock_coordinator.motion == "opening"

    @pytest.mark.asyncio
    async def test_party_mode_busy_sets_unknown_hold(self, mock_coordinator):
        _exclusive_listener(mock_coordinator)
        mock_coordinator._previous_states[1] = "open"
        mock_coordinator.api.async_send_command = AsyncMock(
            return_value={"response": {"success": False, "errorCode": "ERR_RELAY_BUSY"}}
        )
        await mock_coordinator.async_enable_party_mode()
        assert mock_coordinator.hold_active is True
        assert mock_coordinator.hold_until is None
        assert mock_coordinator.motion is None

    @pytest.mark.asyncio
    async def test_party_mode_holds_an_open_gate_with_trigger(self, mock_coordinator):
        """OPEN does nothing once the gate is open, so the auto-close timer
        keeps counting. TRIGGER with duration is the latch."""
        _exclusive_listener(mock_coordinator)
        mock_coordinator._previous_states[1] = "open"
        mock_coordinator.apply_options({"party_duration": 90})
        mock_coordinator.api.async_send_command = AsyncMock(
            return_value={"response": {"success": True, "relayTriggered": True, "state": "open"}}
        )
        await mock_coordinator.async_enable_party_mode()
        mock_coordinator.api.async_send_command.assert_awaited_once_with(
            "TRIGGER", 1, duration=90
        )
        assert mock_coordinator.hold_active is True
        assert mock_coordinator.motion is None

    @pytest.mark.asyncio
    async def test_party_mode_falls_back_to_trigger_when_open_does_not_hold(
        self, mock_coordinator
    ):
        _exclusive_listener(mock_coordinator)
        mock_coordinator._travel_time = 60
        mock_coordinator._previous_states[1] = "closed"
        mock_coordinator.apply_options({"party_duration": 90})
        mock_coordinator.api.async_send_command = AsyncMock(
            side_effect=[
                {"response": {"success": True, "relayTriggered": False, "state": "open"}},
                {"response": {"success": True, "relayTriggered": True, "state": "open"}},
            ]
        )
        await mock_coordinator.async_enable_party_mode()
        assert mock_coordinator.api.async_send_command.await_args_list[0].args == ("OPEN", 1)
        assert mock_coordinator.api.async_send_command.await_args_list[0].kwargs == {
            "duration": 90
        }
        assert mock_coordinator.api.async_send_command.await_args_list[1].args == (
            "TRIGGER",
            1,
        )
        assert mock_coordinator.hold_active is True

    @pytest.mark.asyncio
    async def test_party_mode_does_not_latch_when_relay_does_not_trigger(
        self, mock_coordinator
    ):
        _exclusive_listener(mock_coordinator)
        mock_coordinator._previous_states[1] = "open"
        mock_coordinator.api.async_send_command = AsyncMock(
            return_value={"response": {"success": True, "relayTriggered": False}}
        )
        await mock_coordinator.async_enable_party_mode()
        mock_coordinator.api.async_send_command.assert_awaited_once_with(
            "TRIGGER", 1, duration=1440
        )
        assert mock_coordinator.hold_active is False
        assert mock_coordinator.motion is None

    @pytest.mark.asyncio
    async def test_party_mode_off_sends_close_and_clears_hold(self, mock_coordinator):
        _exclusive_listener(mock_coordinator)
        mock_coordinator._travel_time = 60
        mock_coordinator._hold_active = True
        mock_coordinator.api.async_send_command = AsyncMock(
            return_value={"response": {"success": True}}
        )
        await mock_coordinator.async_disable_party_mode()
        mock_coordinator.api.async_send_command.assert_awaited_once_with("CLOSE", 1)
        assert mock_coordinator.hold_active is False
        assert mock_coordinator.motion == "closing"

    @pytest.mark.asyncio
    async def test_party_mode_off_restarts_a_busy_relay_then_closes(self, mock_coordinator):
        """CLOSE during a hold is ERR_RELAY_BUSY. RESTART drops the relay."""
        listener = _exclusive_listener(mock_coordinator)
        listener.connected = True
        mock_coordinator._travel_time = 60
        mock_coordinator._hold_active = True
        mock_coordinator.api.async_send_command = AsyncMock(
            side_effect=[
                {"response": {"success": False, "errorCode": "ERR_RELAY_BUSY"}},
                {"response": {"success": True, "type": "RESTART", "relayTriggered": False}},
                {"response": {"success": True, "relayTriggered": True, "state": "open"}},
            ]
        )
        await mock_coordinator.async_disable_party_mode()
        assert mock_coordinator.api.async_send_command.await_args_list == [
            call("CLOSE", 1),
            call("RESTART", 1),
            call("CLOSE", 1),
        ]
        assert mock_coordinator.hold_active is False
        assert mock_coordinator.motion == "closing"

    @pytest.mark.asyncio
    async def test_party_mode_off_stays_on_when_restart_is_refused(self, mock_coordinator):
        listener = _exclusive_listener(mock_coordinator)
        listener.connected = False
        mock_coordinator._RESTART_WAIT_SECONDS = 0
        mock_coordinator._travel_time = 60
        mock_coordinator._hold_active = True
        mock_coordinator.api.async_send_command = AsyncMock(
            side_effect=[
                {"response": {"success": False, "errorCode": "ERR_RELAY_BUSY"}},
                {"response": {"success": False, "errorCode": "ERR_RELAY_BUSY"}},
            ]
        )
        await mock_coordinator.async_disable_party_mode()
        assert mock_coordinator.api.async_send_command.await_count == 2
        assert mock_coordinator.hold_active is True
        assert mock_coordinator.motion is None

    @pytest.mark.asyncio
    async def test_party_mode_off_stays_on_when_device_does_not_return(self, mock_coordinator):
        listener = _exclusive_listener(mock_coordinator)
        listener.connected = False
        mock_coordinator._RESTART_WAIT_SECONDS = 0
        mock_coordinator._travel_time = 60
        mock_coordinator._hold_active = True
        mock_coordinator.api.async_send_command = AsyncMock(
            side_effect=[
                {"response": {"success": False, "errorCode": "ERR_RELAY_BUSY"}},
                None,
            ]
        )
        await mock_coordinator.async_disable_party_mode()
        assert mock_coordinator.api.async_send_command.await_count == 2
        assert mock_coordinator.hold_active is True
        assert mock_coordinator.motion is None

    @pytest.mark.asyncio
    async def test_cover_commands_are_blocked_while_held(self, mock_coordinator):
        mock_coordinator._hold_active = True
        mock_coordinator.api.async_send_command = AsyncMock()
        await mock_coordinator.async_open(1)
        await mock_coordinator.async_close(1)
        await mock_coordinator.async_trigger(1)
        mock_coordinator.api.async_send_command.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_closed_clears_hold(self, mock_coordinator):
        mock_coordinator._travel_time = 60
        mock_coordinator._hold_active = True
        mock_coordinator._previous_states[1] = "open"
        mock_coordinator.data = {1: "open"}
        mock_coordinator._begin_motion("closing")
        await mock_coordinator._handle_event_state_change("closed")
        assert mock_coordinator.hold_active is False
        assert mock_coordinator.motion is None
        assert mock_coordinator.data[1] == "closed"

    @pytest.mark.asyncio
    async def test_hold_event_does_not_change_position(self, mock_coordinator):
        mock_coordinator.data = {1: "open"}
        mock_coordinator._previous_states[1] = "open"
        await mock_coordinator._handle_hold_changed(True)
        assert mock_coordinator.hold_active is True
        assert mock_coordinator.hold_until is None
        assert mock_coordinator.data[1] == "open"
        mock_coordinator._arm_hold(10)
        until = mock_coordinator.hold_until
        await mock_coordinator._handle_hold_changed(True)
        assert mock_coordinator.hold_until == until
        await mock_coordinator._handle_hold_changed(False)
        assert mock_coordinator.hold_active is False
