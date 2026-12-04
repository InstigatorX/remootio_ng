"""DataUpdateCoordinator for Remootio integration."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import RemootioAPI, RemootioEventListener
from .const import (
    CONF_PARTY_DURATION,
    CONF_TRAVEL_TIME,
    DEFAULT_PARTY_DURATION,
    DEFAULT_TRAVEL_TIME,
    DOMAIN,
    MANUFACTURER,
    MAX_PARTY_DURATION,
    MAX_TRAVEL_TIME,
    MIN_PARTY_DURATION,
    MIN_TRAVEL_TIME,
    MODEL,
    SIGNAL_REMOOTIO_STATE_CHANGED,
    bounded_int,
)

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(seconds=30)


class RemootioCoordinator(DataUpdateCoordinator[dict[int, str | None]]):
    """Coordinator that polls relay 1 and maintains a real-time event listener.

    Two independent mechanisms tolerate a flaky device, at different layers
    and for different reasons — they're intentionally not unified:

    - ``RemootioEventListener`` (api.py) uses a time-based exponential
      backoff to keep retrying its own WebSocket reconnect indefinitely.
      That's about the listener staying alive, not about entity state.
    - ``_MAX_CONSECUTIVE_FAILURES`` below is a poll-count threshold that
      decides when *entities* should stop trusting the cached state and go
      unavailable. It only applies to the polling fallback path, since a
      connected *and recently active* listener already proves liveness on
      its own (see ``_async_update_data``) — ``_STALE_LISTENER_SECONDS`` is
      what "recently active" means, because ``connected`` by itself isn't
      trustworthy indefinitely (see below).
    """

    # RemootioAPI.async_send_command swallows most communication errors
    # (timeouts, connection failures) and returns None rather than raising,
    # so a real outage shows up here as a falsy/invalid QUERY response, not
    # an exception. Tolerate a few in a row (transient blips) before raising
    # UpdateFailed — but once we hit this many consecutive misses, raise so
    # last_update_success flips False and entities go unavailable instead of
    # silently reporting a stale state indefinitely.
    #
    # This threshold only governs that soft-failure path. A hard exception
    # (CannotConnect/InvalidAuth, raised when the auth handshake itself
    # fails — e.g. wrong keys or an unexpected protocol response) is a
    # configuration-level error that won't self-heal by retrying, so it
    # deliberately raises UpdateFailed immediately rather than waiting out
    # this same tolerance window.
    _MAX_CONSECUTIVE_FAILURES = 3

    # A half-open TCP connection can leave the listener's `connected` flag
    # stuck True long after it has actually stopped receiving anything — the
    # local socket keeps accepting writes even though nothing more will ever
    # arrive from the peer. `connected` alone can't be trusted forever, so
    # once a nominally-connected listener has been silent for this long,
    # polling resumes despite it. Matches the listener's own
    # `_ACTIVITY_TIMEOUT` (api.py) — its watchdog should have already forced
    # a reconnect by this point; this is the independent backstop for the
    # case where it hasn't.
    _STALE_LISTENER_SECONDS = 90

    def __init__(
        self,
        hass: HomeAssistant,
        api: RemootioAPI,
        name: str,
        options: dict | None = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"Remootio {name}",
            update_interval=UPDATE_INTERVAL,
        )
        self.api = api
        self._device_name = name
        self._previous_states: dict[int, str | None] = {1: None}
        self._listener: RemootioEventListener | None = None
        self._consecutive_failures = 0
        # Serializes TRIGGER/OPEN/CLOSE against the poller: both stop the
        # listener to get exclusive WebSocket access, and the device only
        # accepts one connection at a time. See _async_send_exclusive and
        # the poll-skip check in _async_update_data.
        self._command_lock = asyncio.Lock()
        # "opening" / "closing" / None. The device never sends those words.
        self._motion: str | None = None
        self._motion_handle: asyncio.TimerHandle | None = None
        self._hold_active = False
        self._hold_until = None
        self._hold_handle: asyncio.TimerHandle | None = None
        self.apply_options(options)

    def apply_options(self, options: dict | None) -> None:
        """Apply Configure values. Missing or junk values keep the defaults."""
        options = options or {}
        self._travel_time = bounded_int(
            options.get(CONF_TRAVEL_TIME),
            DEFAULT_TRAVEL_TIME,
            MIN_TRAVEL_TIME,
            MAX_TRAVEL_TIME,
        )
        self._party_duration_minutes = bounded_int(
            options.get(CONF_PARTY_DURATION),
            DEFAULT_PARTY_DURATION,
            MIN_PARTY_DURATION,
            MAX_PARTY_DURATION,
        )

    @property
    def travel_time_seconds(self) -> int:
        """Seconds opening or closing stays on the cover."""
        return self._travel_time

    @property
    def party_duration_minutes(self) -> int:
        """Minutes a new party-mode hold asks the device to keep the output on."""
        return self._party_duration_minutes

    @property
    def motion(self) -> str | None:
        """``opening``, ``closing``, or None."""
        return self._motion

    @property
    def hold_active(self) -> bool:
        """True while party mode is holding the gate open."""
        return self._hold_active

    @property
    def hold_until(self) -> str | None:
        """ISO end time when we started the hold, or None if the end is unknown."""
        if self._hold_until is None:
            return None
        return self._hold_until.isoformat()

    @property
    def host(self) -> str:
        """Return the device host for unique ID construction."""
        return self.api.host

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info shared by all entities."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.api.host)},
            name=self._device_name,
            manufacturer=MANUFACTURER,
            model=MODEL,
        )

    async def async_start_event_listener(self) -> None:
        """Start the persistent WebSocket event listener.

        The listener instance is created once and reused across restarts so
        its event-counter dedup survives the stop/start cycle around
        exclusive commands (TRIGGER/OPEN/CLOSE).
        """
        if self._listener is None:
            self._listener = RemootioEventListener(
                self.api,
                self._handle_event_state_change,
                on_query_confirmed=self._handle_query_confirmed,
                on_status_failed=self._handle_status_unconfirmed,
                on_hold_changed=self._handle_hold_changed,
            )
        await self._listener.async_start()

    async def async_stop_event_listener(self) -> None:
        """Stop the persistent WebSocket event listener."""
        if self._listener:
            await self._listener.async_stop()

    async def _handle_event_state_change(self, state: str) -> None:
        """Handle a real-time StateChange event from the listener."""
        if state is None:
            return

        # A delivered event proves the listener has live connectivity right
        # now, regardless of whether the state actually changed — reset the
        # poll-failure streak so a stale count from an earlier blip can't
        # combine with a later, unrelated poll miss to trip the threshold.
        self._consecutive_failures = 0
        if state not in ("open", "closed"):
            return

        old_state = self._previous_states.get(1)
        if old_state == state:
            return

        self._observe_position(old_state, state)
        self._previous_states[1] = state
        new_data = dict(self.data or {})
        new_data[1] = state
        self.async_set_updated_data(new_data)

        if old_state is not None:
            signal = f"{SIGNAL_REMOOTIO_STATE_CHANGED}_{self.api.host}_ch1"
            async_dispatcher_send(self.hass, signal, old_state, state)

    async def _handle_query_confirmed(self, state: str | None) -> None:
        """Publish a QUERY the device authenticated, even when state is unchanged.

        An unchanged confirmation still clears an earlier update error, so a
        cover that was marked unavailable comes back without waiting for the
        gate to move.
        """
        self._consecutive_failures = 0
        new_data = dict(self.data or self._previous_states)
        if state in ("open", "closed"):
            old_state = self._previous_states.get(1)
            new_data[1] = state
            if old_state != state:
                self._observe_position(old_state, state)
            self._previous_states[1] = state
            if old_state is not None and old_state != state:
                signal = f"{SIGNAL_REMOOTIO_STATE_CHANGED}_{self.api.host}_ch1"
                async_dispatcher_send(self.hass, signal, old_state, state)
        self.async_set_updated_data(new_data)

    async def _handle_status_unconfirmed(self) -> None:
        """The listener's QUERY was not answered. Stop showing a stale gate."""
        _LOGGER.warning(
            "Remootio at %s did not confirm gate state with an authenticated QUERY",
            self.api.host,
        )
        self.async_set_update_error(
            UpdateFailed(
                "Remootio status was not confirmed by an authenticated QUERY"
            )
        )

    async def _async_update_data(self) -> dict[int, str | None]:
        """Query relay 1 only.

        The Remootio API has no QUERY_SECONDARY — QUERY always returns the
        primary output state.  Relay 2 (secondary) has no queryable state.

        Skips the network call while the event listener holds a live,
        recently-active connection whose last authenticated QUERY is still
        fresh. The device only accepts one WebSocket connection at a time,
        so opening a second connection for polling would time out while the
        listener holds the persistent one. A connected listener with an
        overdue QUERY fails the update immediately. When the listener is
        down, reconnecting, or reports connected but hasn't received
        anything in over ``_STALE_LISTENER_SECONDS`` (a half-open TCP
        connection can leave ``connected`` stuck True long after it's
        actually stopped delivering anything), polling resumes as a
        fallback so the state can never stay frozen indefinitely.

        A missing/invalid response is tolerated for up to
        ``_MAX_CONSECUTIVE_FAILURES`` consecutive polls (a transient blip
        keeps serving the cached state); beyond that this raises
        ``UpdateFailed``, which HA turns into ``last_update_success = False``
        so dependent entities go unavailable instead of reporting a stale
        state through an extended outage.
        """
        if self._listener is not None and self._listener.connected:
            if not self._listener.status_trusted:
                # The socket is up, but no authenticated QUERY has confirmed
                # the gate. Holding the previous state here is how a dropped
                # StateChange used to freeze a closed door after it opened.
                raise UpdateFailed(
                    "Remootio status was not confirmed by an authenticated QUERY"
                )
            if self._listener.seconds_idle < self._STALE_LISTENER_SECONDS:
                # A live, authenticated listener connection is itself proof
                # the device is reachable right now.
                self._consecutive_failures = 0
                return dict(self._previous_states)
            _LOGGER.warning(
                "Event listener for %s reports connected but has received "
                "nothing for %.0fs — polling despite the connected flag",
                self.api.host,
                self._listener.seconds_idle,
            )

        if self._command_lock.locked():
            # An exclusive command (TRIGGER/OPEN/CLOSE) currently has the
            # listener stopped for exclusive WebSocket access — skip this
            # cycle rather than race it with a second connection. This is
            # neither a success nor a failure, so the streak is left as-is.
            return dict(self._previous_states)

        async with self._command_lock:
            try:
                result = await self.api.async_send_command("QUERY", 1)
            except Exception as err:
                _LOGGER.warning(
                    "Error querying relay 1: %s — marking update failed", err
                )
                raise UpdateFailed("Unable to communicate with Remootio device") from err

        response = result.get("response") if result else None
        # Require an explicit state and no explicit failure flag — a present
        # but malformed response (e.g. missing "state") is just as much a
        # failure as no response at all, and must not be treated as a
        # successful poll (which would wipe out the last known door state).
        state_value = response.get("state") if response else None
        if (
            response
            and response.get("success", True) is True
            and state_value in ("open", "closed")
        ):
            state = state_value
            self._consecutive_failures = 0
        else:
            self._consecutive_failures += 1
            _LOGGER.warning(
                "Invalid or missing response for relay 1 (%d consecutive), "
                "keeping previous state",
                self._consecutive_failures,
            )
            if self._consecutive_failures >= self._MAX_CONSECUTIVE_FAILURES:
                raise UpdateFailed(
                    f"No valid response from Remootio device for "
                    f"{self._consecutive_failures} consecutive polls"
                )
            state = self._previous_states.get(1)

        states: dict[int, str | None] = {1: state}

        old_state = self._previous_states.get(1)
        if state in ("open", "closed") and old_state != state:
            self._observe_position(old_state, state)
            if old_state is not None:
                signal = f"{SIGNAL_REMOOTIO_STATE_CHANGED}_{self.api.host}_ch1"
                async_dispatcher_send(self.hass, signal, old_state, state)

        self._previous_states = dict(states)
        return states

    def _observe_position(self, old: str | None, new: str) -> None:
        """Infer travel from a position change. The device has no motion word.

        Opening runs for the full travel time after the gate leaves closed,
        including after the sensor already says open. An external close
        arrives after the gate is shut, so it skips the closing animation.
        A closed reading during opening means the move reversed or failed.
        """
        if new == "closed":
            self._clear_motion()
            if self._hold_active:
                self._clear_hold()
            return
        if new == "open" and old == "closed" and self._motion not in (
            "opening",
            "closing",
        ):
            self._begin_motion("opening")

    def _begin_motion(self, motion: str) -> None:
        """Show opening or closing until travel time elapses."""
        self._cancel_handle("_motion_handle")
        self._motion = motion
        self._motion_handle = asyncio.get_running_loop().call_later(
            self._travel_time, self._motion_timed_out
        )
        self.async_update_listeners()

    def _clear_motion(self) -> None:
        """Drop the opening/closing overlay."""
        self._motion = None
        self._cancel_handle("_motion_handle")

    def _motion_timed_out(self) -> None:
        """Travel time ended. Show the last device state and ask it again."""
        self._motion = None
        self._motion_handle = None
        self.async_update_listeners()
        if self._listener is not None:
            asyncio.ensure_future(self._query_after_motion())

    async def _query_after_motion(self) -> None:
        listener = self._listener
        if listener is None:
            return
        try:
            await listener.async_request_query()
        except Exception:
            _LOGGER.debug("QUERY after travel time failed", exc_info=True)

    def _arm_hold(self, minutes: int) -> None:
        """Mark party mode on until this many minutes from now."""
        self._cancel_handle("_hold_handle")
        self._hold_active = True
        self._hold_until = dt_util.utcnow() + timedelta(minutes=minutes)
        self._hold_handle = asyncio.get_running_loop().call_later(
            minutes * 60, self._hold_timed_out
        )
        self.async_update_listeners()

    def _set_hold_unknown(self) -> None:
        """The output is held, but we did not start it and do not know when it ends."""
        self._cancel_handle("_hold_handle")
        self._hold_active = True
        self._hold_until = None
        self.async_update_listeners()

    def _clear_hold(self) -> None:
        """Turn the party-mode flag off. Does not send a command."""
        self._cancel_handle("_hold_handle")
        self._hold_active = False
        self._hold_until = None
        self.async_update_listeners()

    def _hold_timed_out(self) -> None:
        """Our hold window ended. The device releases the output on its own."""
        self._hold_active = False
        self._hold_until = None
        self._hold_handle = None
        self.async_update_listeners()

    def _cancel_handle(self, attr: str) -> None:
        handle = getattr(self, attr)
        setattr(self, attr, None)
        if handle is not None:
            handle.cancel()

    async def _handle_hold_changed(self, active: bool) -> None:
        """Phone or device hold event. Does not move the gate position."""
        if active:
            # Keep an end time we already armed. A later Output1Activated
            # only means the output is still on.
            if not self._hold_active:
                self._set_hold_unknown()
            return
        self._clear_hold()

    def _finish_move(self, result: dict | None) -> None:
        """Clear motion the device refused. A missing response may still have moved."""
        if _error_code(result) == "ERR_RELAY_BUSY":
            self._clear_motion()
            self._set_hold_unknown()
            return
        if _command_rejected(result):
            self._clear_motion()
            self.async_update_listeners()

    async def _async_send_exclusive(
        self,
        command_type: str,
        relay_number: int,
        duration: int | None = None,
    ) -> dict | None:
        """Send *command_type* with exclusive WebSocket access.

        Stops the event listener first so the command gets exclusive
        WebSocket access — the device rejects a second concurrent connection.
        Holds ``_command_lock`` for the same reason against the poller, and
        to serialize overlapping command calls (e.g. a rapid double press)
        so they can't both try to stop/restart the listener at once.  No
        explicit refresh is needed: the restarted listener queries the door
        state as part of its connect handshake, which both syncs any change
        caused by the command and avoids a polling connection racing the
        listener's reconnect.
        """
        result: dict | None = None
        async with self._command_lock:
            await self.async_stop_event_listener()
            try:
                if duration is None:
                    result = await self.api.async_send_command(
                        command_type, relay_number
                    )
                else:
                    result = await self.api.async_send_command(
                        command_type, relay_number, duration=duration
                    )
            finally:
                await self.async_start_event_listener()

        # The response is otherwise unused (fire-and-forget) — the listener's
        # reconnect QUERY is what syncs door state — but a device-side
        # rejection or dropped response would otherwise fail completely
        # silently.
        if result is None:
            _LOGGER.warning(
                "%s command to relay %d got no response from the device",
                command_type,
                relay_number,
            )
        elif _response_dict(result).get("success") is False:
            _LOGGER.warning(
                "%s command to relay %d was rejected by the device",
                command_type,
                relay_number,
            )
        return result

    async def async_trigger(self, relay_number: int) -> None:
        """Send TRIGGER command.

        TRIGGER always toggles the gate regardless of its current state.
        This is what the non-directional toggle buttons want; the cover
        entity's open/close must NOT use this — see async_open/async_close.
        """
        if self._hold_active:
            _LOGGER.info("Ignoring trigger while party mode is holding the gate")
            return
        result = await self._async_send_exclusive("TRIGGER", relay_number)
        if _error_code(result) == "ERR_RELAY_BUSY":
            self._set_hold_unknown()

    async def async_open(self, relay_number: int) -> None:
        """Send OPEN command.

        Unlike TRIGGER, OPEN/CLOSE are directional and gate on the door's
        current status in firmware, so this is a no-op if the door is
        already open — matching Remootio's own cloud/SmartThings integration.

        Only relay 1 (the primary output) supports OPEN — the API has no
        directional action for the secondary relay, only TRIGGER_SECONDARY.
        """
        if relay_number != 1:
            raise ValueError(
                "OPEN is only supported on relay 1 — Remootio has no "
                "directional action for the secondary relay"
            )
        if self._hold_active:
            _LOGGER.info("Ignoring open while party mode is holding the gate")
            return
        self._begin_motion("opening")
        try:
            result = await self._async_send_exclusive("OPEN", relay_number)
        except Exception:
            self._clear_motion()
            self.async_update_listeners()
            raise
        self._finish_move(result)

    async def async_close(self, relay_number: int) -> None:
        """Send CLOSE command. See async_open for why this isn't TRIGGER.

        Only relay 1 (the primary output) supports CLOSE — see async_open.
        Refuses while party mode is holding the output. Turning party mode
        off is the path that sends CLOSE during a hold.
        """
        if relay_number != 1:
            raise ValueError(
                "CLOSE is only supported on relay 1 — Remootio has no "
                "directional action for the secondary relay"
            )
        if self._hold_active:
            _LOGGER.info("Ignoring close while party mode is holding the gate")
            return
        self._begin_motion("closing")
        try:
            result = await self._async_send_exclusive("CLOSE", relay_number)
        except Exception:
            self._clear_motion()
            self.async_update_listeners()
            raise
        self._finish_move(result)

    async def async_enable_party_mode(self) -> None:
        """Hold the output so the opener's auto-close timer stops.

        OPEN with a duration only energizes the output when the gate is
        closed. Turning party mode on while the gate is already open used
        to do nothing, and the auto-close countdown kept running. TRIGGER
        with a duration holds the output instead of pulsing it, which is
        the latch that overrides auto-close. ERR_RELAY_BUSY means a hold
        is already running, often from the phone, with an unknown end.
        """
        was_closed = self._previous_states.get(1) == "closed"
        if was_closed:
            self._begin_motion("opening")
        # Hold from a closed gate with OPEN so the gate actually starts
        # moving. If that does not energize the output, or the gate is
        # already open, latch with TRIGGER.
        command = "OPEN" if was_closed else "TRIGGER"
        try:
            result = await self._hold_output(command)
        except Exception:
            if was_closed:
                self._clear_motion()
                self.async_update_listeners()
            raise
        if result == "held" or result == "busy":
            return
        response = _response_dict(result) if isinstance(result, dict) else {}
        if (
            command == "OPEN"
            and response.get("success") is True
            and response.get("relayTriggered") is False
        ):
            try:
                result = await self._hold_output("TRIGGER")
            except Exception:
                self._clear_motion()
                self.async_update_listeners()
                raise
            if result == "held" or result == "busy":
                return
            response = _response_dict(result) if isinstance(result, dict) else {}
        if response.get("success") is True and response.get("relayTriggered") is False:
            _LOGGER.info(
                "Party mode did not hold the output; the auto-close timer was left running"
            )
        if was_closed and response.get("success") is False:
            self._clear_motion()
        self.async_update_listeners()

    async def _hold_output(self, command: str) -> dict | None | str:
        """Send command with the party-mode duration. Return held, busy, or the raw result."""
        result = await self._async_send_exclusive(
            command, 1, duration=self._party_duration_minutes
        )
        if _error_code(result) == "ERR_RELAY_BUSY":
            self._set_hold_unknown()
            return "busy"
        response = _response_dict(result)
        if response.get("success") is True and response.get("relayTriggered") is True:
            self._arm_hold(self._party_duration_minutes)
            return "held"
        return result

    # How long to wait for the device to accept connections after RESTART.
    # The reboot drops the held relay; the listener then has to authenticate
    # again before CLOSE can run.
    _RESTART_WAIT_SECONDS = 45
    _RESTART_POLL_SECONDS = 1

    async def async_disable_party_mode(self) -> None:
        """End party mode by closing the gate.

        A CLOSE the device accepts ends the hold, so the switch turns off
        while the gate is still moving. While the output is held, CLOSE
        comes back ERR_RELAY_BUSY and does not release it. RESTART is the
        action that is not a relay trigger, so it still runs, the device
        reboots, and the relay drops. CLOSE is sent again once the device
        is back. A missing response or a second busy answer leaves the
        hold on. This does not go through async_close, which refuses
        commands during a hold.
        """
        self._begin_motion("closing")
        try:
            result = await self._close_releasing_hold()
        except Exception:
            self._clear_motion()
            self.async_update_listeners()
            raise
        response = _response_dict(result)
        if _error_code(result) == "ERR_RELAY_BUSY" or response.get("success") is not True:
            self._clear_motion()
            self.async_update_listeners()
            return
        self._clear_hold()

    async def _close_releasing_hold(self) -> dict | None:
        """CLOSE, or restart the device first when the output is held."""
        result = await self._async_send_exclusive("CLOSE", 1)
        if _error_code(result) != "ERR_RELAY_BUSY":
            return result
        _LOGGER.info(
            "Party mode hold rejected CLOSE; restarting the device so the output drops"
        )
        restart = await self._async_send_exclusive("RESTART", 1)
        if _response_dict(restart).get("success") is False:
            return result
        if not await self._wait_for_listener():
            _LOGGER.warning(
                "Remootio did not come back after restart; the hold is still on"
            )
            return result
        return await self._async_send_exclusive("CLOSE", 1)

    async def _wait_for_listener(self) -> bool:
        """Return True once the event listener has authenticated again."""
        listener = self._listener
        if listener is None:
            return False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._RESTART_WAIT_SECONDS
        while True:
            if getattr(listener, "connected", False):
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(self._RESTART_POLL_SECONDS)


def _response_dict(result: dict | None) -> dict:
    """Return the response object, or an empty dict."""
    if not isinstance(result, dict):
        return {}
    response = result.get("response")
    return response if isinstance(response, dict) else {}


def _error_code(result: dict | None) -> str | None:
    code = _response_dict(result).get("errorCode")
    return code if isinstance(code, str) else None


def _command_rejected(result: dict | None) -> bool:
    return _response_dict(result).get("success") is False
