"""Synthetic fixtures only. Never include real device credentials."""

from base64 import b64encode
import pickle
from unittest.mock import MagicMock, patch
from urllib.parse import quote

import pytest

from custom_components.remootio.config_flow import RemootioConfigFlow
from custom_components.remootio.invitation import AppInvitation, InvitationError

PREFIX = "ghostcontrolsapp://receivekey?data="
DATA = b64encode(bytes([251, 255, 191, 0]) * 100).decode("ascii")


@pytest.mark.parametrize("encoded", [DATA, quote(DATA, safe="")])
def test_share_message_and_link(encoded):
    assert "+" in DATA and "/" in DATA
    for message in (PREFIX + encoded, "Receive key\r\n" + PREFIX + encoded + "\nhttps://example.org"):
        invitation = AppInvitation.parse(message)
        assert invitation.payload_size == 400
        assert invitation._payload == bytes([251, 255, 191, 0]) * 100
        assert DATA not in str(invitation)
        assert DATA not in repr(invitation)
        with pytest.raises(TypeError):
            pickle.dumps(invitation)


@pytest.mark.parametrize("text", [
    "", None, PREFIX, PREFIX + "%ZZ", PREFIX + DATA + "&data=AAAA",
    PREFIX + DATA + "#fragment", PREFIX + DATA + "\n" + PREFIX + DATA,
    PREFIX + "AB==", PREFIX + DATA[:-1], PREFIX + "A" * 17000,
    "https://example.org/" + PREFIX + DATA, PREFIX + quote(quote(DATA, safe=""), safe=""),
])
def test_reject_malformed_or_ambiguous(text):
    with pytest.raises(InvitationError) as err:
        AppInvitation.parse(text)
    assert DATA not in str(err.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["user", "reconfigure"])
@pytest.mark.parametrize("field", ["host", "name", "api_secret_key", "api_auth_key"])
@pytest.mark.parametrize("payload,error", [(DATA, "app_invitation"), ("%", "invalid_invitation")])
async def test_no_network_or_persistence_on_accidental_paste(step, field, payload, error, caplog):
    flow = RemootioConfigFlow()
    flow.async_show_form = MagicMock()
    flow.async_create_entry = MagicMock()
    flow.async_update_reload_and_abort = MagicMock()
    flow._get_reconfigure_entry = MagicMock()
    values = dict(host="gate.local", name="Gate", api_secret_key="1"*64, api_auth_key="2"*64)
    values[field] = PREFIX + payload
    with patch("custom_components.remootio.config_flow.validate_input") as validate:
        await getattr(flow, "async_step_" + step)(values)
    validate.assert_not_called()
    flow.async_create_entry.assert_not_called()
    flow.async_update_reload_and_abort.assert_not_called()
    assert values[field] == ""
    assert flow.async_show_form.call_args.kwargs["errors"] == {field: error}
    assert DATA not in caplog.text
