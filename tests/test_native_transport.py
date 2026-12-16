"""Exercise real WebSocket framing over a local socket pair. No controller required."""
import asyncio
import base64
import hashlib
import socket
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.remootio import native_transport as nt


def envelope(body):
    return base64.b64encode(b"\x00\x00" + body + b"\xff\xff").decode("ascii")


def test_framing():
    assert nt.decode_message("PNG") is None
    for size in (64, 96):
        assert nt.decode_message(envelope(bytes(size))) == bytes(size)
    assert nt.encode_message(bytes(64)) == envelope(bytes(64))
    for size in (0, 63, 65, 96):
        with pytest.raises(nt.TransportError):
            nt.encode_message(bytes(size))


@pytest.mark.parametrize("bad", [
    "PING", b"PNG", "!" * 92, "A" * 92, envelope(bytes(63)),
    envelope(bytes(64))[:-4] + "AAAA", "Z" + envelope(bytes(64))[1:],
])
def test_invalid_input_is_redacted(bad):
    with pytest.raises(nt.TransportError) as error:
        nt.decode_message(bad)
    assert str(bad) not in str(error.value)


async def read_client_frame(reader):
    first, second = await reader.readexactly(2)
    assert second & 128
    mask = await reader.readexactly(4)
    data = await reader.readexactly(second & 127)
    return first, bytes(v ^ mask[i % 4] for i, v in enumerate(data))


async def serve_peer(sock, ready):
    reader, writer = await asyncio.open_connection(sock=sock)
    try:
        request = await reader.readuntil(b"\r\n\r\n")
        assert request.startswith(b"GET / HTTP/1.1\r\n")
        assert b"Host: gate.local:18757\r\n" in request
        assert b"Origin: http://gate.local:18757\r\n" in request
        key = request.split(b"Sec-WebSocket-Key: ")[1].split(b"\r\n")[0]
        guid = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(hashlib.sha1(key + guid).digest())
        writer.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                     b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
        assert await read_client_frame(reader) == (129, envelope(bytes(64)).encode())
        # Fragment the long message and send two complete messages in one write.
        msg = envelope(bytes(96)).encode()
        writer.write(b"\x01\x44" + msg[:68] + b"\x80\x44" + msg[68:] +
                     b"\x81\x5c" + envelope(bytes(64)).encode())
        assert await read_client_frame(reader) == (129, b"PNG")
        writer.write(b"\x81\x03PNG")
        ready.set()
        while True:
            opcode, data = await read_client_frame(reader)
            if opcode == 136:
                writer.write(bytes([136, len(data)]) + data)
                break
            assert (opcode, data) == (129, b"PNG")
            writer.write(b"\x81\x03PNG")
        await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_real_upgrade_frames_heartbeat_and_close(monkeypatch):
    client, peer = socket.socketpair()
    loop = asyncio.get_running_loop()
    original = loop.create_connection

    async def connect(factory, *args, **kwargs):
        if kwargs.get("sock") is peer:
            return await original(factory, sock=peer)
        return await original(factory, sock=client)

    monkeypatch.setattr(loop, "create_connection", connect)
    monkeypatch.setattr(nt, "_INTERVAL", 0.08)
    ready = asyncio.Event()
    server = asyncio.create_task(serve_peer(peer, ready))
    try:
        async with nt.open_native_channel("gate.local") as channel:
            await channel.send(bytes(64))
            assert await channel.receive() == bytes(96)
            assert await channel.receive() == bytes(64)
            await asyncio.wait_for(ready.wait(), 2)
        await asyncio.wait_for(server, 2)
        with pytest.raises(nt.TransportError):
            await channel.send(bytes(64))
    finally:
        server.cancel()
        await asyncio.gather(server, return_exceptions=True)
        client.close()
        peer.close()


@pytest.mark.asyncio
async def test_no_retry_and_no_secret_in_error():
    with patch.object(nt, "_DirectConnect", AsyncMock(side_effect=OSError("private"))) as dial:
        with pytest.raises(ValueError):
            async with nt.open_native_channel("example.org/path"):
                pytest.fail()
        with pytest.raises(nt.TransportError) as error:
            async with nt.open_native_channel("gate.local"):
                pytest.fail()
        assert "private" not in str(error.value)
        dial.assert_awaited_once()


@pytest.mark.asyncio
async def test_timeout_invalidates_channel():
    sock = AsyncMock()
    channel = nt.NativeChannel(sock)
    with pytest.raises(nt.TransportError):
        await channel.receive(timeout=0.01)
    with pytest.raises(nt.TransportError):
        await channel.send(bytes(64))
    sock.send.assert_not_called()


@pytest.mark.asyncio
async def test_probe_never_sends_application_messages():
    sock = AsyncMock()
    with patch.object(nt, "_connect", AsyncMock(return_value=sock)):
        await nt.check_native_connection("gate.local")
    sock.close.assert_awaited_once()
    sock.recv.assert_not_called()
    sock.send.assert_not_called()


@pytest.mark.asyncio
async def test_missing_heartbeat_ack_invalidates_session(monkeypatch):
    monkeypatch.setattr(nt, "_INTERVAL", 0.001)
    monkeypatch.setattr(nt, "_TIMEOUT", 0.05)
    sock = AsyncMock()
    channel = nt.NativeChannel(sock)
    await asyncio.wait_for(channel._heartbeat(), 1)
    sock.send.assert_awaited_once_with("PNG")
    with pytest.raises(nt.TransportError):
        await channel.receive()


@pytest.mark.asyncio
async def test_overflow_discards_stale_messages():
    sock = AsyncMock()
    sock.recv.return_value = envelope(bytes(96))
    channel = nt.NativeChannel(sock)
    await asyncio.wait_for(channel._read_loop(), 1)
    with pytest.raises(nt.TransportError):
        await channel.receive()


@pytest.mark.asyncio
async def test_redirect_never_opens_a_second_connection(monkeypatch):
    client, peer = socket.socketpair()
    loop = asyncio.get_running_loop()
    original = loop.create_connection
    attempts = []

    async def connect(factory, *args, **kwargs):
        attempts.append(args)
        if len(attempts) > 1:
            raise OSError("Unexpected redirect")
        return await original(factory, sock=client)

    reader, writer = await asyncio.open_connection(sock=peer)
    monkeypatch.setattr(loop, "create_connection", connect)
    task = asyncio.create_task(nt.check_native_connection("gate.local"))
    try:
        await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
        writer.write(b"HTTP/1.1 302 Found\r\nLocation: ws://other.invalid/\r\n"
                     b"Content-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()
        with pytest.raises(nt.TransportError):
            await asyncio.wait_for(task, 2)
        assert len(attempts) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        writer.close()
        await writer.wait_closed()
        client.close()
