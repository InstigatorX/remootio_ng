"""Controller-confirmed Party Mode. Transport implementations own authentication."""

from __future__ import annotations

import asyncio
from typing import Protocol


class NativePartyClient(Protocol):
    """A device-bound session with explicit mode commands and fresh readback."""

    async def read_party_mode(self) -> bool:
        """Read the native mode bit independently of gate position."""
        ...

    async def set_party_mode(self, enabled: bool) -> None:
        """Set an absolute mode. Disabling restores the configured auto-close."""
        ...


class PartyModeUnavailable(Exception):
    """No authenticated client or no confirmed native state."""


class NativePartyMode:
    """Serialize reads and writes, and never infer success from an ACK."""

    def __init__(self, client: NativePartyClient | None = None) -> None:
        self._client = client
        self._lock = asyncio.Lock()
        self.state: bool | None = None

    @property
    def configured(self) -> bool:
        return self._client is not None

    async def refresh(self) -> None:
        """Sync external changes even if the position sensor has not moved."""
        await self._sync(None)

    async def set_enabled(self, enabled: bool) -> None:
        """Skip duplicate requests. Never retry or toggle after an uncertain write."""
        if type(enabled) is not bool:
            raise ValueError("Expected a boolean Party Mode target")
        await self._sync(enabled)

    async def _sync(self, target: bool | None) -> None:
        async with self._lock:
            client = self._client
            if client is None:
                raise PartyModeUnavailable("Native Party Mode client unavailable")
            try:
                self.state = await asyncio.wait_for(self._apply(client, target), 10)
            except asyncio.CancelledError:
                self.state = None
                raise
            except PartyModeUnavailable:
                self.state = None
                raise
            except Exception:
                # A transport exception may include sensitive connection details.
                self.state = None
                raise PartyModeUnavailable("Native Party Mode connection failed") from None

    @staticmethod
    async def _apply(client: NativePartyClient, target: bool | None) -> bool:
        current = await client.read_party_mode()
        if type(current) is not bool:
            raise PartyModeUnavailable("Unknown native Party Mode state")
        if target is None or current is target:
            return current
        await client.set_party_mode(target)
        if await client.read_party_mode() is not target:
            raise PartyModeUnavailable("Party Mode change unconfirmed")
        return target
