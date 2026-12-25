"""What has to outlive a restart: the sessions open on the device."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from pybticino.exceptions import PyBticinoException
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.bticino_intercom.const import DOMAIN

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

SESSION = {"session_id": "session-1", "tag_id": "tag", "device_id": "bridge", "opened": 1700000000.0}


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


async def test_removing_the_integration_leaves_nothing_behind(
    hass: HomeAssistant, start, stored, mock_config_entry
) -> None:
    """Neither the open sessions nor the tokens."""
    stored.write("sessions", [])
    stored.write("tokens", {"access_token": "access", "refresh_token": "refresh"})
    await start()
    await hass.config_entries.async_remove(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert [stored.read(name) for name in ("sessions", "tokens")] == [None, None]
