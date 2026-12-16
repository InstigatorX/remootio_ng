"""Ghost Controls local WebSocket transport. No enrollment or command codec."""

from __future__ import annotations

import asyncio
import inspect
import logging
from base64 import b64decode, b64encode
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import websockets

from .api import normalize_device_host

PORT = 18757
_KEEPALIVE = "PNG"
_INTERVAL = 15.0
_TIMEOUT = 5.0
# Prevent websockets debug logging from exposing opaque device messages.
_WIRE_LOG = logging.Logger(__name__ + ".wire", level=logging.CRITICAL + 1)


class _DirectConnect(websockets.connect):
    """Reject redirects. A controller check must stay on the configured endpoint."""

    def process_redirect(self, exc):
        # Current websockets returns the exception to stop redirection.
        return exc

    def handle_redirect(self, uri):
        # Legacy websockets follows the redirect unless this raises.
        raise TransportError("Native WebSocket redirect refused")


class TransportError(Exception):
    """A native link failed. Error text must never include frame data."""


def decode_message(message: str | bytes) -> bytes | None:
    """Check observed outer framing only. None denotes a keepalive."""
    if message == _KEEPALIVE:
        return None
    if isinstance(message, str) and len(message) in (92, 136):
        try:
            raw = b64decode(message, validate=True)
        except ValueError:
            pass
        else:
            if (
                len(raw) in (68, 100)
                and raw.startswith(b"\x00\x00")
                and raw.endswith(b"\xff\xff")
                and b64encode(raw).decode("ascii") == message
            ):
                return raw[2:-2]
    raise TransportError("Unexpected native message format")


def encode_message(body: bytes) -> str:
    """Encode only the short client envelope size observed on the wire."""
    if not isinstance(body, bytes) or len(body) != 64:
        raise TransportError("Expected a 64-byte opaque client body")
    return b64encode(b"\x00\x00" + body + b"\xff\xff").decode("ascii")


class NativeChannel:
    """One connection with a single receive pump and bounded buffering."""

    def __init__(self, socket) -> None:
        self._socket = socket
        self._messages: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=32)
        self._ack = asyncio.Event()
        self._failed = False
        self._writes = asyncio.Lock()

    def _invalidate(self) -> None:
        if self._failed:
            return
        self._failed = True
        # Discard queued packets on loss of session, including stale state.
        while not self._messages.empty():
            self._messages.get_nowait()
        self._messages.put_nowait(None)
        self._ack.set()

    async def _write(self, text: str) -> None:
        async with self._writes:
            if self._failed:
                raise TransportError("Native connection closed")
            try:
                await asyncio.wait_for(self._socket.send(text), _TIMEOUT)
            except asyncio.CancelledError:
                self._invalidate()
                raise
            except Exception:
                self._invalidate()
                raise TransportError("Native write failed") from None

    async def send(self, body: bytes) -> None:
        """Send a single envelope without retries or implied acknowledgement."""
        await self._write(encode_message(body))

    async def receive(self, timeout: float = _TIMEOUT) -> bytes:
        """Return the next opaque body. The session must use one consumer."""
        if self._failed:
            raise TransportError("Native connection closed")
        try:
            body = await asyncio.wait_for(self._messages.get(), timeout)
        except asyncio.CancelledError:
            self._invalidate()
            raise
        except asyncio.TimeoutError:
            self._invalidate()
            raise TransportError("Native receive timed out") from None
        if self._failed or body is None:
            raise TransportError("Native connection lost")
        return body

    async def _read_loop(self) -> None:
        try:
            while not self._failed:
                body = decode_message(await self._socket.recv())
                if body is None:
                    self._ack.set()
                else:
                    self._messages.put_nowait(body)
        except Exception:
            # Disconnects, malformed frames and queue overflow end the session.
            pass
        finally:
            self._invalidate()

    async def _heartbeat(self) -> None:
        try:
            while not self._failed:
                await asyncio.sleep(_INTERVAL)
                if self._failed:
                    return
                self._ack.clear()
                await self._write(_KEEPALIVE)
                await asyncio.wait_for(self._ack.wait(), _TIMEOUT)
        except TransportError:
            return
        except asyncio.TimeoutError:
            self._invalidate()


async def _connect(host: str):
    """Open a local link on demand. A 101 response proves no device identity."""
    address = f"{normalize_device_host(host)}:{PORT}"
    # websockets 15+ enables system proxies by default.
    options = {}
    if "proxy" in inspect.signature(_DirectConnect).parameters:
        options["proxy"] = None
    try:
        socket = await _DirectConnect(
            f"ws://{address}/",
            origin=f"http://{address}",
            compression=None,
            ping_interval=None,
            open_timeout=_TIMEOUT,
            close_timeout=1,
            max_size=136,
            max_queue=16,
            logger=_WIRE_LOG,
            **options,
        )
    except Exception:
        raise TransportError("Native WebSocket upgrade failed") from None
    return socket


async def check_native_connection(host: str) -> None:
    """Test only the WebSocket upgrade. No receive pump or application traffic."""
    socket = await _connect(host)
    try:
        await socket.close()
    except Exception:
        raise TransportError("Native WebSocket close failed") from None


@asynccontextmanager
async def open_native_channel(host: str) -> AsyncIterator[NativeChannel]:
    """Own the socket and its background tasks for one session."""
    socket = await _connect(host)
    channel = NativeChannel(socket)
    reader = asyncio.create_task(channel._read_loop())
    heartbeat = asyncio.create_task(channel._heartbeat())
    try:
        yield channel
    finally:
        channel._invalidate()
        reader.cancel()
        heartbeat.cancel()
        await asyncio.gather(reader, heartbeat, return_exceptions=True)
        await socket.close()
