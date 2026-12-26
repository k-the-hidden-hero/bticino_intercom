"""What has to outlive a restart: the phone that receives the calls, and the sessions open on the device."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import HomeAssistant
from pybticino.exceptions import ApiError, AuthError, PyBticinoException
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.bticino_intercom.const import DOMAIN

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

SESSION = {"session_id": "session-1", "tag_id": "tag", "device_id": "bridge", "opened": 1700000000.0}
PHONE = {"fcm_token": "token", "credentials": {"gcm": {"android_id": "1", "security_token": "2"}}}


@pytest.fixture
def stored(hass_storage: dict, mock_config_entry):
    """Return functions that read and write what the integration keeps on disk."""

    class Stored:
        def read(self, name: str):
            return hass_storage.get(f"{DOMAIN}.{name}.{mock_config_entry.entry_id}", {}).get("data")

        def write(self, name: str, data) -> None:
            key = f"{DOMAIN}.{name}.{mock_config_entry.entry_id}"
            hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": data}

    return Stored()


@pytest.fixture
def start(
    hass: HomeAssistant,
    mock_config_entry,
    mock_auth_handler: AsyncMock,
    mock_account: AsyncMock,
    mock_websocket_client: AsyncMock,
    mock_signaling_client: AsyncMock,
):
    """Return a function that sets the entry up, with the real storage, and returns the signaling class."""
    package = "custom_components.bticino_intercom"
    with (
        patch(f"{package}.AuthHandler", return_value=mock_auth_handler),
        patch(f"{package}.AsyncAccount", return_value=mock_account),
        patch(f"{package}.WebsocketClient", return_value=mock_websocket_client),
        patch(f"{package}.SignalingClient", return_value=mock_signaling_client) as signaling_class,
    ):

        async def _start() -> MagicMock:
            mock_config_entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
            await hass.async_block_till_done()
            return signaling_class

        yield _start


async def _written(hass: HomeAssistant) -> None:
    """Wait until the storage is on disk."""
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_open_sessions_are_kept_for_the_next_start(hass: HomeAssistant, start, stored) -> None:
    """A restart in the middle of a live view leaves the device's peer slot taken."""
    signaling_class = await start()
    signaling_class.return_value.ensure_connected.assert_not_awaited()

    signaling_class.call_args.kwargs["on_sessions_changed"]([SESSION])
    await _written(hass)
    assert stored.read("sessions") == [SESSION]


async def test_sessions_left_open_are_closed_at_the_start(start, stored) -> None:
    """Without waiting for somebody to open a video, which may find no slot free."""
    stored.write("sessions", [SESSION])
    signaling_class = await start()
    assert signaling_class.call_args.kwargs["open_sessions"] == [SESSION]
    signaling_class.return_value.ensure_connected.assert_awaited_once()


async def test_an_outage_at_the_start_leaves_them_for_later(
    start, stored, mock_signaling_client: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """The client tries again whenever it connects."""
    mock_signaling_client.ensure_connected.side_effect = PyBticinoException("no network")
    stored.write("sessions", [SESSION])
    await start()
    assert "no network" in caplog.text
    assert "Traceback" not in caplog.text


async def test_the_phone_is_kept(hass: HomeAssistant, start, stored, mock_fcm_client: MagicMock) -> None:
    """A new one at every start would fill the account with phones."""
    await start()
    assert mock_fcm_client.call_args.kwargs["registration"] is None
    mock_fcm_client.return_value.run.assert_awaited_once()

    mock_fcm_client.call_args.kwargs["on_registered"](PHONE)
    await _written(hass)
    assert stored.read("fcm") == PHONE


async def test_a_call_sent_only_to_phones_rings(
    hass: HomeAssistant, start, stored, mock_fcm_client: MagicMock, mock_config_entry, ws_rtc_offer: dict
) -> None:
    """The offer of a BDIY, a BNCX or a BPAC never arrives on the WebSocket (#72)."""
    stored.write("fcm", PHONE)
    await start()
    assert mock_fcm_client.call_args.kwargs["registration"] == PHONE

    [_account, _name, on_push] = mock_fcm_client.call_args.args
    await on_push({**ws_rtc_offer, "push_type": "BDIY-rtc"})
    await on_push({**ws_rtc_offer, "push_type": "BDIY-rtc"})
    coordinator = hass.data[DOMAIN][mock_config_entry.entry_id]["coordinator"]
    assert coordinator.ringing_call()["sdp"] == ws_rtc_offer["extra_params"]["data"]["session_description"]["sdp"]


async def test_a_refused_password_asks_for_a_new_one(hass: HomeAssistant, start, mock_fcm_client: MagicMock) -> None:
    """Nothing else would tell the user that the calls stopped."""
    mock_fcm_client.return_value.run.side_effect = AuthError("refused")
    await start()
    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == SOURCE_REAUTH


async def test_unloading_stops_the_phone(
    hass: HomeAssistant, start, mock_fcm_client: MagicMock, mock_config_entry
) -> None:
    """A reload would otherwise receive every call twice."""
    stopped = asyncio.Event()

    async def _run() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    mock_fcm_client.return_value.run.side_effect = _run
    await start()
    assert not stopped.is_set()
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    assert stopped.is_set()


@pytest.mark.parametrize("error", [None, ApiError(500, "down")])
async def test_removing_the_integration_leaves_nothing_behind(
    hass: HomeAssistant, start, stored, mock_account: AsyncMock, mock_config_entry, error: Exception | None
) -> None:
    """The cloud would go on sending it every call. An outage there must not keep the files here."""
    stored.write("fcm", PHONE)
    stored.write("sessions", [])
    stored.write("tokens", {"access_token": "access", "refresh_token": "refresh"})
    await start()
    mock_account.async_drop_push_context.side_effect = error
    await hass.config_entries.async_remove(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    mock_account.async_drop_push_context.assert_awaited_once_with("token")
    assert [stored.read(name) for name in ("fcm", "sessions", "tokens")] == [None, None, None]
