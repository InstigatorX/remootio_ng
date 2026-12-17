"""Ghost Controls app invitation intake. Parsing cannot establish device access."""

from __future__ import annotations

import re
from base64 import b64decode, b64encode
from urllib.parse import unquote_to_bytes

# Allow the single deep link or the app's full sharing message. Never follow URLs.
_MARKER = re.compile(r"ghostcontrolsapp:", re.IGNORECASE | re.ASCII)
_LINK = re.compile(
    r"ghostcontrolsapp://receivekey\?data=((?:[A-Za-z0-9+/=]|%[A-Fa-f0-9]{2})+)",
    re.ASCII,
)
_MAX_INPUT = 16384


class InvitationError(ValueError):
    """Report a format error without echoing the invitation."""


class AppInvitation:
    """Opaque invitation in memory. No assumption about device, key type or rights."""

    __slots__ = ("_payload",)

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __repr__(self) -> str:
        return "<AppInvitation redacted>"

    def __reduce_ex__(self, protocol):
        raise TypeError("App invitations cannot be serialized")

    @property
    def payload_size(self) -> int:
        return len(self._payload)

    @classmethod
    def parse(cls, text: str) -> AppInvitation:
        """Accept one isolated link, preserving literal plus signs in standard Base64."""
        if not isinstance(text, str) or len(text) > _MAX_INPUT:
            raise InvitationError("Invalid invitation text")
        candidates = [part for part in text.split() if _MARKER.search(part)]
        if len(candidates) != 1:
            raise InvitationError("Expected one Ghost Controls invitation")
        match = _LINK.fullmatch(candidates[0])
        if not match:
            raise InvitationError("Invalid invitation link")
        # Form query parsers translate '+' to space and corrupt standard Base64.
        encoded = unquote_to_bytes(match[1])
        try:
            payload = b64decode(encoded, validate=True)
        except ValueError:
            payload = b""
        if not payload or b64encode(payload) != encoded:
            raise InvitationError("Invalid invitation encoding")
        return cls(payload)


def contains_invitation(value: object) -> bool:
    """Recognize an accidental paste even when the credential is malformed."""
    return isinstance(value, str) and _MARKER.search(value) is not None
