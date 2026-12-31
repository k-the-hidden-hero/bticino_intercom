"""Tests for the button that opens the calling entrance (#57)."""

from unittest.mock import AsyncMock

import pytest
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button import SERVICE_PRESS
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pybticino.exceptions import ApiError

from custom_components.bticino_intercom.const import DOMAIN

from .conftest import BRIDGE_MAC, EXTERNAL_UNIT_2_ID, EXTERNAL_UNIT_ID, HOME_ID


@pytest.fixture
def push(hass: HomeAssistant, mock_setup_entry):
    """Return a function that delivers a push."""
    coordinator = hass.data[DOMAIN][mock_setup_entry.entry_id]["coordinator"]

    async def deliver(message: dict) -> None:
        await coordinator._handle_websocket_message(message)
        await hass.async_block_till_done()

    return deliver


@pytest.fixture
def button(hass: HomeAssistant, mock_setup_entry) -> str:
    """Return the button's entity id."""
    [entity_id] = hass.states.async_entity_ids(BUTTON_DOMAIN)
    return entity_id


def _is_available(hass: HomeAssistant, button: str) -> bool:
    return hass.states.get(button).state != STATE_UNAVAILABLE


async def _press(hass: HomeAssistant, button: str) -> None:
    await hass.services.async_call(BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: button}, blocking=True)


def _from_unit(offer: dict, module_id: str, session_id: str) -> dict:
    """Return an offer like the given one, from another unit."""
    params = offer["extra_params"]
    description = {**params["data"]["session_description"], "module_id": module_id}
    data = {**params["data"], "session_description": description}
    return {**offer, "extra_params": {**params, "session_id": session_id, "data": data}}


async def test_the_door_opens_only_while_somebody_calls(
    hass: HomeAssistant, button: str, push, mock_account: AsyncMock, ws_rtc_offer: dict, ws_rtc_terminate: dict
) -> None:
    """Without a session the cloud says ok and no door opens."""
    assert not _is_available(hass, button)
    await push(ws_rtc_offer)
    assert _is_available(hass, button)
    assert hass.states.get(button).attributes["calling_session_id"] == ws_rtc_offer["extra_params"]["session_id"]

    await _press(hass, button)
    mock_account.async_open_entrance.assert_awaited_once_with(HOME_ID, BRIDGE_MAC, hass.config.time_zone)

    await push(ws_rtc_terminate)
    assert not _is_available(hass, button)


async def test_an_entrance_that_is_no_module_opens_too(
    hass: HomeAssistant, button: str, push, ws_rtc_offer: dict
) -> None:
    """An inner door without a camera can call, and is not in the home's topology (#128)."""
    await push(_from_unit(ws_rtc_offer, "not-a-module", "inner-door"))
    assert _is_available(hass, button)
    assert hass.states.get(button).attributes["calling_session_id"] == "inner-door"


async def test_with_two_entrances_in_session_no_door_opens(
    hass: HomeAssistant, button: str, push, mock_account: AsyncMock, ws_rtc_offer: dict
) -> None:
    """The bridge would choose which one."""
    await push(ws_rtc_offer)
    await push(_from_unit(ws_rtc_offer, EXTERNAL_UNIT_2_ID, "second-entrance"))
    assert not _is_available(hass, button)
    await _press(hass, button)
    mock_account.async_open_entrance.assert_not_awaited()


async def test_a_refused_command_is_an_error(
    hass: HomeAssistant, button: str, push, mock_account: AsyncMock, ws_rtc_offer: dict
) -> None:
    """Whoever pressed it has to know that the door is shut."""
    mock_account.async_open_entrance.side_effect = ApiError(500, "device offline")
    await push(ws_rtc_offer)
    with pytest.raises(HomeAssistantError, match="device offline"):
        await _press(hass, button)


@pytest.mark.parametrize(("module_id", "opens"), [(EXTERNAL_UNIT_ID, True), (BRIDGE_MAC, False)])
async def test_a_live_view_is_a_session_too(
    hass: HomeAssistant, button: str, mock_setup_entry, mock_signaling_client: AsyncMock, module_id: str, opens: bool
) -> None:
    """The app opens the door from there. Call Home is a call to the monitor, not to an entrance."""
    camera = next(
        camera
        for camera in hass.data["camera"].entities
        if getattr(camera, "_module_id", None) == module_id and hasattr(camera, "async_webrtc_connected")
    )
    mock_signaling_client.send_offer.return_value = "session-1"
    await camera.async_handle_async_webrtc_offer("v=0\r\nm=audio 9 X 111\r\n", "browser-1", lambda message: None)
    assert not _is_available(hass, button)

    handler = mock_signaling_client.send_offer.await_args.kwargs["handler"]
    await handler.on_answer("session-1", "v=0\r\nm=audio 9 X 111\r\n")
    await hass.async_block_till_done()
    assert _is_available(hass, button) is opens

    camera.close_webrtc_session("browser-1")
    await hass.async_block_till_done()
    assert not _is_available(hass, button)


async def test_calling_session_id_is_none_when_another_unit_shows_live_view(
    hass: HomeAssistant, button: str, push, mock_setup_entry, ws_rtc_offer: dict
) -> None:
    """When a second unit has a live view open, the button cannot open one clear door."""
    coordinator = hass.data[DOMAIN][mock_setup_entry.entry_id]["coordinator"]
    await push(ws_rtc_offer)
    assert hass.states.get(button).attributes["calling_session_id"] == ws_rtc_offer["extra_params"]["session_id"]

    coordinator.async_set_live_view(EXTERNAL_UNIT_2_ID, True)
    await hass.async_block_till_done()
    assert not _is_available(hass, button)
    assert coordinator.calling_session_id is None
