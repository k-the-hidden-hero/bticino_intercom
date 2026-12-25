"""Tests for the TURN credentials of the WebRTC cameras."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.util.dt import utcnow
from pybticino.exceptions import ApiError
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.bticino_intercom.camera import BticinoWebRTCCamera

from .conftest import _setup_integration


def _webrtc_cameras(hass: HomeAssistant) -> list[BticinoWebRTCCamera]:
    return [e for e in hass.data["entity_components"]["camera"].entities if isinstance(e, BticinoWebRTCCamera)]


async def test_turn_credentials_are_shared_and_renewed(
    hass: HomeAssistant, mock_setup_entry: MockConfigEntry, mock_account: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """They are temporary, and one fetch serves every camera."""
    cameras = _webrtc_cameras(hass)
    assert len(cameras) > 1
    mock_account.async_get_turn_servers.assert_awaited_once()

    mock_account.async_get_turn_servers.return_value = [
        {"urls": ["turn:turn.example:443"], "username": "new", "credential": "secret"}
    ]
    freezer.tick(timedelta(minutes=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    mock_account.async_get_turn_servers.assert_awaited_once()

    freezer.tick(timedelta(minutes=31))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert mock_account.async_get_turn_servers.await_count == 2
    for camera in cameras:
        servers = camera._async_get_webrtc_client_configuration().configuration.ice_servers
        assert [server.username for server in servers] == ["new"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_cameras_wait_for_the_first_turn_credentials(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_auth_handler: AsyncMock,
    mock_account: AsyncMock,
    mock_websocket_client: AsyncMock,
    mock_signaling_client: AsyncMock,
) -> None:
    """A stream keeps the servers it started with, so none may start before they are here."""
    cameras_meanwhile = None

    async def slow_fetch() -> list[dict]:
        nonlocal cameras_meanwhile
        for _ in range(50):
            await asyncio.sleep(0)
        cameras_meanwhile = hass.states.async_entity_ids("camera")
        return [{"urls": ["turn:turn.example:443"], "username": "user", "credential": "secret"}]

    mock_account.async_get_turn_servers.side_effect = slow_fetch
    await _setup_integration(
        hass, mock_config_entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
    )

    assert cameras_meanwhile == []
    assert hass.states.async_entity_ids("camera")


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_failed_turn_fetch_is_repeated(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_auth_handler: AsyncMock,
    mock_account: AsyncMock,
    mock_websocket_client: AsyncMock,
    mock_signaling_client: AsyncMock,
) -> None:
    """The cloud may be down when Home Assistant starts."""
    server = {"urls": ["turn:turn.example:443"], "username": "user", "credential": "secret"}
    mock_account.async_get_turn_servers.side_effect = [ApiError(503, "Down"), [server]]
    await _setup_integration(
        hass, mock_config_entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
    )
    camera = _webrtc_cameras(hass)[0]
    assert camera._async_get_webrtc_client_configuration().configuration.ice_servers == []

    async_fire_time_changed(hass, utcnow() + timedelta(minutes=6))
    await hass.async_block_till_done()

    servers = camera._async_get_webrtc_client_configuration().configuration.ice_servers
    assert [server.username for server in servers] == ["user"]
