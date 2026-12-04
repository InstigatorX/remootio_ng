"""Remootio API Client — single source of truth for device communication."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
from base64 import b64decode, b64encode
from collections.abc import Awaitable, Callable

import websockets
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .const import DEFAULT_PORT

_LOGGER = logging.getLogger(__name__)


class CannotConnect(Exception):
    """Error to indicate we cannot connect."""


class InvalidAuth(Exception):
    """Error to indicate there is invalid auth."""


_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_API_KEY = re.compile(r"^[0-9a-fA-F]{64}$")
_ALLOWED_GATE_STATES = frozenset({"open", "closed"})


def normalize_device_host(host: str) -> str:
    """Return a host safe to place in a ws:// URL.

    Accepts a hostname, an IPv4 address, or an IPv6 address. Rejects
    anything that would change the WebSocket target: userinfo, a path,
    a query, a port, or whitespace.
    """
    if not isinstance(host, str):
        raise ValueError("Host must be a string")
    value = host.strip().lower()
    if not value or any(char in value for char in " /?#@\\\t\r\n"):
        raise ValueError("Host must be an IP address or hostname")
    if value.startswith("[") and value.endswith("]") and value.count("[") == 1:
        ipaddress.IPv6Address(value[1:-1])
        return value
    if ":" in value:
        ipaddress.IPv6Address(value)
        return f"[{value}]"
    try:
        ipaddress.IPv4Address(value)
    except ValueError:
        labels = value.split(".")
        if not labels or not all(_HOST_LABEL.fullmatch(label) for label in labels):
            raise ValueError("Host must be an IP address or hostname") from None
    return value


def normalize_api_key(key: str) -> str:
    """Return a 64-character hex API key, or raise ValueError."""
    if not isinstance(key, str):
        raise ValueError("API key must be a string")
    value = key.strip()
    if _API_KEY.fullmatch(value) is None:
        raise ValueError("API key must be 64 hexadecimal characters")
    return value


def _mac_message(iv_b64: str, payload_b64: str) -> bytes:
    """MAC input from the v3 spec: compact JSON, iv before payload."""
    return json.dumps(
        {"iv": iv_b64, "payload": payload_b64},
        separators=(",", ":"),
    ).encode("utf-8")


def _hmac_sha256(auth_key_hex: str, message: bytes) -> bytes:
    return hmac.new(
        bytes.fromhex(auth_key_hex), message, hashlib.sha256
    ).digest()


def mac_is_valid(data: object, received_mac: object, auth_key_hex: str) -> bool:
    """Return True when received_mac is the HMAC-SHA256 of data.

    Comparison is on the raw 32 MAC bytes. A length mismatch or any
    decoding error fails closed.
    """
    if not isinstance(data, dict) or not isinstance(received_mac, str):
        return False
    iv = data.get("iv")
    payload = data.get("payload")
    if not isinstance(iv, str) or not isinstance(payload, str):
        return False
    try:
        expected = _hmac_sha256(auth_key_hex, _mac_message(iv, payload))
        received = b64decode(received_mac, validate=True)
    except Exception:
        return False
    if len(received) != len(expected):
        return False
    return hmac.compare_digest(expected, received)


def _pkcs7_unpad(padded: bytes) -> bytes | None:
    """Remove PKCS7 padding, or return None when the padding is not valid."""
    if not padded or len(padded) % 16 != 0:
        return None
    padding_length = padded[-1]
    if not 1 <= padding_length <= 16:
        return None
    if padded[-padding_length:] != bytes([padding_length]) * padding_length:
        return None
    return padded[:-padding_length]


def encrypt_frame(
    payload: dict, encryption_key: str, mac_key: str | None = None
) -> dict:
    """Encrypt a frame using AES-CBC with HMAC-SHA256 MAC."""
    encryption_key_bytes = bytes.fromhex(encryption_key)
    mac_key_hex = mac_key if mac_key else encryption_key

    iv = secrets.token_bytes(16)

    payload_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")

    padding_length = 16 - (len(payload_bytes) % 16)
    padded_payload = payload_bytes + bytes([padding_length] * padding_length)

    cipher = Cipher(
        algorithms.AES(encryption_key_bytes), modes.CBC(iv), backend=default_backend()
    )
    encryptor = cipher.encryptor()
    ciphertext = encryptor.update(padded_payload) + encryptor.finalize()

    iv_b64 = b64encode(iv).decode("utf-8")
    payload_b64 = b64encode(ciphertext).decode("utf-8")
    mac = _hmac_sha256(mac_key_hex, _mac_message(iv_b64, payload_b64))

    return {"iv": iv_b64, "payload": payload_b64, "mac": b64encode(mac).decode("utf-8")}


def build_encrypted_message(
    payload: dict, session_key_hex: str, auth_key: str
) -> str:
    """Encrypt *payload* and wrap it in the ENCRYPTED frame the device expects."""
    encrypted = encrypt_frame(payload, session_key_hex, auth_key)
    return json.dumps(
        {
            "type": "ENCRYPTED",
            "data": {"iv": encrypted["iv"], "payload": encrypted["payload"]},
            "mac": encrypted["mac"],
        }
    )


def decrypt_frame(encrypted_frame: dict, key: str) -> dict | None:
    """Decrypt an AES-CBC data object.

    Does not authenticate the frame. Callers that accept network input
    must use decrypt_verified_frame, which checks the MAC first.
    """
    parsed: dict | None = None
    try:
        key_bytes = bytes.fromhex(key)

        iv = b64decode(encrypted_frame["iv"])
        ciphertext = b64decode(encrypted_frame["payload"])

        cipher = Cipher(
            algorithms.AES(key_bytes), modes.CBC(iv), backend=default_backend()
        )
        decryptor = cipher.decryptor()
        padded_plaintext = decryptor.update(ciphertext) + decryptor.finalize()

        plaintext = _pkcs7_unpad(padded_plaintext)
        if plaintext is not None:
            loaded = json.loads(plaintext.decode("utf-8"))
            if isinstance(loaded, dict):
                parsed = loaded
    except Exception:
        parsed = None
    if parsed is None:
        _LOGGER.debug("Discarding a Remootio frame that failed decryption")
    return parsed


def decrypt_verified_frame(
    frame: dict, aes_key_hex: str, auth_key_hex: str
) -> dict | None:
    """Verify the v3 HMAC, then decrypt. Return None if either step fails."""
    if not isinstance(frame, dict) or not mac_is_valid(
        frame.get("data"), frame.get("mac"), auth_key_hex
    ):
        _LOGGER.warning("Rejecting Remootio frame with a missing or invalid MAC")
        return None
    return decrypt_frame(frame["data"], aes_key_hex)


class RemootioEventListener:
    """Persistent WebSocket listener that delivers real-time StateChange events.

    Maintains an authenticated connection and calls *on_state_change* whenever
    a StateChange event arrives.  Reconnects automatically with exponential
    backoff.  Tracks event counters across reconnections to skip replayed
    events from the device's 100-event buffer.

    The Remootio device does not answer WebSocket protocol-level ping frames,
    so ``ping_interval`` is disabled (enabling it makes the ``websockets``
    library declare a perfectly healthy connection dead every ping_timeout
    seconds).  Instead the listener sends the device's own application-level
    ``PING`` frame periodically to keep the session alive, and a watchdog
    force-closes the connection if nothing at all — not even a reply — has
    been heard for too long, so a silently-dropped TCP connection (e.g. a
    Wi-Fi blip) can't block the read loop forever.  On every (re)connect the
    listener sends a QUERY so state changes that happened while disconnected
    are picked up immediately, and repeats that QUERY on the same socket.
    A QUERY that is not answered is treated as a lost status, not as
    "still closed".
    """

    _BACKOFF_INITIAL = 5
    _BACKOFF_MAX = 60
    _PING_INTERVAL = 45
    _ACTIVITY_TIMEOUT = 90
    _IO_TIMEOUT = 10
    _QUERY_INTERVAL = 30
    _QUERY_RESPONSE_TIMEOUT = 10
    _WATCHDOG_TICK = 5

    def __init__(
        self,
        api: RemootioAPI,
        on_state_change: Callable[[str], Awaitable[None]],
        on_query_confirmed: Callable[[str | None], Awaitable[None]] | None = None,
        on_status_failed: Callable[[], Awaitable[None]] | None = None,
        on_hold_changed: Callable[[bool], Awaitable[None]] | None = None,
    ) -> None:
        self._api = api
        self._on_state_change = on_state_change
        self._on_query_confirmed = on_query_confirmed
        self._on_status_failed = on_status_failed
        self._on_hold_changed = on_hold_changed
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._last_event_cnt: int = -1
        self._connected = False
        self._last_activity: float = 0.0
        self._session_key_hex: str | None = None
        self._last_action_id = 0
        self._pending_query_id: int | None = None
        self._query_sent_at = 0.0
        self._last_query_ok_at = 0.0
        self._websocket = None
        # Serializes QUERY sends so a travel-time refresh cannot reuse an
        # action id the watchdog is sending on the same socket.
        self._send_lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        """Return True while the listener holds an authenticated connection."""
        return self._connected

    @property
    def seconds_idle(self) -> float:
        """Return seconds since the last inbound frame from the device.

        The coordinator uses this alongside ``connected`` — a connection can
        go half-open (the local socket accepts writes but the peer is gone)
        without ``connected`` ever flipping False, so callers that need to
        know whether the listener is *actually* live, not just nominally
        connected, should check this too.
        """
        return asyncio.get_running_loop().time() - self._last_activity

    @property
    def status_trusted(self) -> bool:
        """Return True when a recent authenticated QUERY confirms the gate.

        A socket that only forwards PINGs is not enough: StateChange events
        can be dropped on the cleartext WebSocket. The coordinator marks
        the cover unavailable when this is false while ``connected`` is true.
        """
        if not self._connected:
            return False
        now = asyncio.get_running_loop().time()
        if (
            self._pending_query_id is not None
            and (now - self._query_sent_at) <= self._QUERY_RESPONSE_TIMEOUT
        ):
            return True
        fresh_for = (
            self._QUERY_INTERVAL
            + self._QUERY_RESPONSE_TIMEOUT
            + self._WATCHDOG_TICK
        )
        return self._last_query_ok_at > 0 and (now - self._last_query_ok_at) <= fresh_for

    async def async_start(self) -> None:
        """Start the background listener task."""
        self._stop_event.clear()
        self._task = asyncio.ensure_future(self._listen_loop())

    async def async_stop(self) -> None:
        """Stop the background listener task and wait for it to exit."""
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _listen_loop(self) -> None:
        """Reconnect loop with exponential backoff."""
        backoff = self._BACKOFF_INITIAL
        while not self._stop_event.is_set():
            try:
                await self._connect_and_listen()
                backoff = self._BACKOFF_INITIAL
            except asyncio.CancelledError:
                return
            except Exception as err:
                _LOGGER.warning(
                    "Remootio event listener error (%s): %s — retrying in %ss",
                    self._api.host,
                    err,
                    backoff,
                )

            if self._stop_event.is_set():
                return
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                return
            except asyncio.TimeoutError:
                backoff = min(backoff * 2, self._BACKOFF_MAX)

    async def _connect_and_listen(self) -> None:
        """Authenticate then consume events until the connection drops."""
        uri = self._api.websocket_uri
        watchdog_task: asyncio.Task | None = None
        async with websockets.connect(uri, ping_interval=None) as websocket:
            self._websocket = websocket
            try:
                session_key_hex, initial_action_id = await self._api._async_authenticate(
                    websocket
                )
                _LOGGER.debug("Event listener authenticated to %s", self._api.host)
                self._session_key_hex = session_key_hex
                self._last_action_id = initial_action_id
                self._last_query_ok_at = 0.0
                # No watchdog is running yet (it starts below), so _send_query
                # bounds this send itself. A half-open connection here would
                # otherwise wedge the reconnect loop.
                await self._send_query(websocket)

                loop = asyncio.get_running_loop()
                self._last_activity = loop.time()
                watchdog_task = asyncio.ensure_future(
                    self._keepalive_watchdog(websocket)
                )
                self._connected = True
                async for raw in websocket:
                    self._last_activity = loop.time()
                    try:
                        frame = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(frame, dict) or frame.get("type") != "ENCRYPTED":
                        continue

                    decrypted = decrypt_verified_frame(
                        frame, session_key_hex, self._api._api_auth_key
                    )
                    if not decrypted:
                        continue

                    response = decrypted.get("response")
                    if response is not None:
                        await self._handle_response(response, loop)
                        continue

                    await self._handle_event(decrypted.get("event", {}))
            finally:
                self._connected = False
                self._websocket = None
                self._pending_query_id = None
                if watchdog_task is not None:
                    watchdog_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await watchdog_task
                self._session_key_hex = None

    async def async_request_query(self) -> None:
        """QUERY on the live socket. A second connection would be rejected."""
        websocket = self._websocket
        if websocket is None or self._session_key_hex is None:
            return
        if self._pending_query_id is not None:
            return
        try:
            await self._send_query(websocket)
        except Exception:
            _LOGGER.debug("On-demand QUERY failed", exc_info=True)

    async def _send_query(self, websocket) -> None:
        """Send the next QUERY and remember its action id."""
        async with self._send_lock:
            if self._session_key_hex is None:
                raise CannotConnect("Not authenticated")
            # A QUERY is already in flight. Sending another would replace
            # the id the response has to match.
            if self._pending_query_id is not None:
                return
            action_id = (self._last_action_id + 1) % 0x7FFFFFFF
            self._last_action_id = action_id
            self._pending_query_id = action_id
            self._query_sent_at = asyncio.get_running_loop().time()
            await asyncio.wait_for(
                websocket.send(
                    build_encrypted_message(
                        {"action": {"type": "QUERY", "id": action_id}},
                        self._session_key_hex,
                        self._api._api_auth_key,
                    )
                ),
                timeout=self._IO_TIMEOUT,
            )

    async def _handle_response(self, response: object, loop: asyncio.AbstractEventLoop) -> None:
        """Apply a QUERY response only when it matches the QUERY we sent."""
        if not isinstance(response, dict):
            return
        if (
            response.get("type") != "QUERY"
            or response.get("id") != self._pending_query_id
            or response.get("success") is not True
        ):
            return
        self._pending_query_id = None
        self._last_query_ok_at = loop.time()
        state = response.get("state")
        confirmed = state if state in _ALLOWED_GATE_STATES else None
        if self._on_query_confirmed is not None:
            await self._on_query_confirmed(confirmed)
        elif confirmed is not None:
            await self._on_state_change(confirmed)

    async def _notify_hold(self, active: bool) -> None:
        """Tell the coordinator the output hold changed.

        Hold frames are logging events. Their counter must not move the
        StateChange cursor, or the next real state event is dropped as a replay.
        """
        if self._on_hold_changed is None:
            return
        try:
            await self._on_hold_changed(active)
        except Exception:
            _LOGGER.debug("Remootio hold callback raised", exc_info=True)

    async def _handle_event(self, event: object) -> None:
        """Apply an authenticated StateChange, or a primary-output hold event."""
        if not isinstance(event, dict):
            return
        event_type = event.get("type")
        # The phone's party mode shows up as these frames when API logging
        # is enabled. They do not say whether the gate is open.
        if event_type in ("Output1Activated", "OutputHeldActive"):
            await self._notify_hold(True)
            return
        if event_type == "Output1Deactivated":
            await self._notify_hold(False)
            return
        if event_type != "StateChange":
            return
        state = event.get("state")
        if state not in _ALLOWED_GATE_STATES:
            return
        cnt = event.get("cnt", -1)
        # Skip replayed events; large backward jump means device restarted.
        if (
            isinstance(cnt, int)
            and not isinstance(cnt, bool)
            and cnt <= self._last_event_cnt
            and (self._last_event_cnt - cnt) < 50
        ):
            return
        if isinstance(cnt, int) and not isinstance(cnt, bool):
            self._last_event_cnt = cnt
        await self._on_state_change(state)

    async def _report_status_failed(self) -> None:
        if self._on_status_failed is None:
            return
        try:
            await self._on_status_failed()
        except Exception:
            _LOGGER.debug("Remootio status-failure callback raised", exc_info=True)

    async def _keepalive_watchdog(self, websocket) -> None:
        """Send application-level PINGs and force-close a silently-dead connection.

        The device doesn't answer protocol-level WebSocket pings, so this is
        the only way to detect a connection that has died without a clean
        TCP close (e.g. the network dropped out from under it).  Any inbound
        traffic — including the device's own PONG reply — resets the
        activity clock via ``_connect_and_listen``'s read loop.
        """
        loop = asyncio.get_running_loop()
        last_ping = loop.time()
        while True:
            # Unit tests drive the ping path by setting _PING_INTERVAL to 0.
            # A live session wakes on the shorter tick so a dropped QUERY
            # response is noticed within _QUERY_RESPONSE_TIMEOUT.
            delay = self._PING_INTERVAL
            if self._session_key_hex is not None:
                delay = min(delay, self._WATCHDOG_TICK)
            await asyncio.sleep(delay)
            now = loop.time()
            if (
                self._pending_query_id is not None
                and (now - self._query_sent_at) >= self._QUERY_RESPONSE_TIMEOUT
            ):
                _LOGGER.warning(
                    "No QUERY response from Remootio at %s — closing connection",
                    self._api.host,
                )
                # Report before closing. Closing unblocks the read loop, which
                # cancels this watchdog, so the callback has to run first.
                await self._report_status_failed()
                await self._force_close(websocket)
                return
            idle = now - self._last_activity
            if idle >= self._ACTIVITY_TIMEOUT:
                _LOGGER.warning(
                    "No response from Remootio at %s for %.0fs — closing stale connection",
                    self._api.host,
                    idle,
                )
                await self._force_close(websocket)
                return
            if (
                self._session_key_hex is not None
                and self._pending_query_id is None
                and (now - self._last_query_ok_at) >= self._QUERY_INTERVAL
            ):
                try:
                    await self._send_query(websocket)
                except Exception:
                    await self._report_status_failed()
                    await self._force_close(websocket)
                    return
                continue
            if (now - last_ping) >= self._PING_INTERVAL:
                try:
                    await asyncio.wait_for(
                        websocket.send(json.dumps({"type": "PING"})),
                        timeout=self._IO_TIMEOUT,
                    )
                except Exception:
                    # Failed OR stuck PING send means the connection is broken —
                    # force it closed so the read loop unblocks and the
                    # reconnect loop takes over.
                    await self._force_close(websocket)
                    return
                last_ping = loop.time()

    async def _force_close(self, websocket) -> None:
        """Guarantee the connection actually terminates.

        A half-open TCP connection — the local socket keeps accepting writes
        into its send buffer even though nothing ever reaches or comes back
        from the peer — can make a graceful ``close()`` hang exactly the way
        ``send()`` does, since closing writes a frame too and waits for the
        peer's reply.  Bound it with the same timeout as PING, and if even
        that doesn't return in time, abort the transport directly — a local,
        synchronous operation that can't block on the network — rather than
        leave the watchdog (and the read loop it exists to unblock) stuck
        forever.
        """
        try:
            await asyncio.wait_for(websocket.close(), timeout=self._IO_TIMEOUT)
        except Exception:
            transport = getattr(websocket, "transport", None)
            if transport is not None:
                with contextlib.suppress(Exception):
                    transport.abort()


class RemootioAPI:
    """Remootio device API client.

    Handles WebSocket connection, authentication, encryption, and command
    execution.  Each call opens a fresh WebSocket — the Remootio hardware is a
    limited embedded system where persistent connections add complexity for
    marginal benefit.
    """

    # Bounds for every send/recv in the auth and command exchange. A bare
    # ``send()`` can hang as easily as ``recv()`` on a half-open TCP
    # connection (the local socket accepts the write; nothing ever reaches
    # or comes back from the peer), so both directions get the same timeout
    # around each step — see RemootioEventListener for the same pattern.
    _AUTH_TIMEOUT = 10
    _COMMAND_TIMEOUT = 5

    def __init__(
        self,
        host: str,
        api_secret_key: str,
        api_auth_key: str,
        port: int = DEFAULT_PORT,
    ) -> None:
        """Initialize the API client."""
        self._host = normalize_device_host(host)
        self._api_secret_key = api_secret_key
        self._api_auth_key = api_auth_key
        self._port = port

    @property
    def host(self) -> str:
        """Return the device host."""
        return self._host

    @property
    def websocket_uri(self) -> str:
        """Return the device WebSocket URI. The host has already been checked."""
        return f"ws://{self._host}:{self._port}"

    async def _async_authenticate(
        self, websocket
    ) -> tuple[str, int]:
        """Perform the auth handshake and return (session_key_hex, initial_action_id).

        Raises CannotConnect or InvalidAuth on failure.
        """
        auth_payload = {"type": "AUTH"}
        await asyncio.wait_for(
            websocket.send(json.dumps(auth_payload)), timeout=self._AUTH_TIMEOUT
        )
        _LOGGER.debug("Sent AUTH frame")

        response = await asyncio.wait_for(websocket.recv(), timeout=self._AUTH_TIMEOUT)
        auth_response = json.loads(response)
        _LOGGER.debug("Received auth response type: %s", auth_response.get("type"))

        if auth_response.get("type") != "ENCRYPTED":
            raise CannotConnect("Unexpected response from device")

        encrypted_data = auth_response.get("data")
        received_mac = auth_response.get("mac")

        if not isinstance(encrypted_data, dict) or not received_mac:
            raise CannotConnect("Invalid response structure")

        # Validate MAC before decrypting with the long-term secret.
        if not mac_is_valid(encrypted_data, received_mac, self._api_auth_key):
            raise InvalidAuth("MAC verification failed - invalid API keys")

        _LOGGER.debug("MAC Verification SUCCESS for Auth Response")

        # Decrypt challenge
        challenge = decrypt_frame(encrypted_data, self._api_secret_key)
        if not challenge or not isinstance(challenge.get("challenge"), dict):
            raise InvalidAuth("Failed to decrypt challenge - invalid API keys")

        challenge_data = challenge["challenge"]
        if "sessionKey" not in challenge_data:
            raise InvalidAuth("Missing sessionKey in challenge response")

        session_key_b64 = challenge_data["sessionKey"]
        session_key_hex = b64decode(session_key_b64).hex()
        initial_action_id = challenge_data.get("initialActionId", 0)

        return session_key_hex, initial_action_id

    async def async_send_command(
        self,
        command_type: str,
        relay_number: int,
        duration: int | None = None,
    ) -> dict | None:
        """Open WS, authenticate, send command, return decrypted response dict.

        Returns the decrypted response payload, or None on communication failure.
        """
        uri = self.websocket_uri

        try:
            async with websockets.connect(uri) as websocket:
                session_key_hex, initial_action_id = await self._async_authenticate(
                    websocket
                )
                action_id = (initial_action_id + 1) % 0x7FFFFFFF

                # Remootio API uses separate action types per output.
                # relay 1 → TRIGGER / QUERY; relay 2 → TRIGGER_SECONDARY (no QUERY variant).
                api_action_type = (
                    "TRIGGER_SECONDARY"
                    if relay_number == 2 and command_type == "TRIGGER"
                    else command_type
                )

                action: dict = {
                    "type": api_action_type,
                    "id": action_id,
                }
                # duration is minutes the primary output stays on. OPEN uses
                # it to hold the gate open (party mode). Omit it for a pulse.
                if isinstance(duration, int) and not isinstance(duration, bool):
                    action["duration"] = duration
                command_payload = {"action": action}

                _LOGGER.debug(
                    "Command payload for relay %d: %s",
                    relay_number,
                    command_payload,
                )

                await asyncio.wait_for(
                    websocket.send(
                        build_encrypted_message(
                            command_payload, session_key_hex, self._api_auth_key
                        )
                    ),
                    timeout=self._COMMAND_TIMEOUT,
                )
                _LOGGER.debug(
                    "Sent %s command (relay %d)", api_action_type, relay_number
                )

                response = await asyncio.wait_for(
                    websocket.recv(), timeout=self._COMMAND_TIMEOUT
                )
                result = json.loads(response)
                _LOGGER.debug("Command response: %s", result)

                if result.get("type") == "ENCRYPTED":
                    decrypted_result = decrypt_verified_frame(
                        result, session_key_hex, self._api_auth_key
                    )
                    _LOGGER.debug("Command result: %s", decrypted_result)
                    return decrypted_result

                return None

        except (CannotConnect, InvalidAuth):
            raise
        except asyncio.TimeoutError:
            _LOGGER.error("Timeout communicating with Remootio at %s", self._host)
            return None
        except Exception as err:
            _LOGGER.error("Error sending command: %s", err, exc_info=True)
            return None

    async def async_validate_connection(self) -> bool:
        """Open WS, authenticate only (no command). Used by config_flow.

        Raises CannotConnect or InvalidAuth on failure.
        Returns True on success.
        """
        uri = self.websocket_uri

        try:
            async with websockets.connect(uri, close_timeout=5) as websocket:
                await self._async_authenticate(websocket)
                _LOGGER.debug(
                    "Successfully validated connection to Remootio at %s", self._host
                )
                return True
        except (CannotConnect, InvalidAuth):
            raise
        except websockets.exceptions.WebSocketException as err:
            _LOGGER.debug("WebSocket error: %s", err)
            raise CannotConnect(f"WebSocket connection failed: {err}") from err
        except asyncio.TimeoutError as err:
            raise CannotConnect("Connection timed out") from err
        except Exception as err:
            _LOGGER.debug("Unexpected error: %s", err)
            raise CannotConnect(f"Unexpected error: {err}") from err
