"""Calls from the push to the last screen that closes: who rings, who answers, how it ends."""

import asyncio
import time
from copy import deepcopy
from datetime import timedelta
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.components.camera.webrtc import WebRTCAnswer, WebRTCError
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pybticino import PyBticinoException
from pybticino.exceptions import ApiError
from pytest_homeassistant_custom_component.common import async_capture_events, async_fire_time_changed

from custom_components.bticino_intercom import camera as camera_platform
from custom_components.bticino_intercom.const import (
    CALL_SENSOR_TIMEOUT,
    DATA_LAST_EVENT,
    DOMAIN,
    EVENT_CALL,
    EVENT_LOGBOOK_ACCEPTED_CALL,
    EVENT_LOGBOOK_INCOMING_CALL,
    EVENT_LOGBOOK_MISSED_CALL,
    EVENT_TYPE_ACCEPTED_CALL,
    EVENT_TYPE_INCOMING_CALL,
    EVENT_TYPE_MISSED_CALL,
    EVENT_TYPE_REJECTED,
    EVENT_TYPE_TERMINATED,
)
from custom_components.bticino_intercom.coordinator import ANSWERED_ELSEWHERE_SECONDS

from .conftest import EXTERNAL_UNIT_2_ID, EXTERNAL_UNIT_ID, HOME_ID, SESSION_ID

_AUDIO = "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=mid:0\r\na=setup:actpass\r\n"
# A dashboard that shows the camera, and a card (or the talk button) that answers.
WATCH = f"v=0\r\no=- 9 0 IN IP4 0.0.0.0\r\n{_AUDIO}a=recvonly\r\n"
TALK = f"v=0\r\no=- 9 0 IN IP4 0.0.0.0\r\n{_AUDIO}a=sendrecv\r\n"
DEVICE_OFFER = f"v=0\r\no=- 1 0 IN IP4 0.0.0.0\r\n{_AUDIO}a=sendrecv\r\n"
OTHER_SESSION = "session-of-the-other-entrance"


def _push(push: dict, session_id: str, module_id: str | None = None) -> dict:
    """Return a copy of a push for another call."""
    push = deepcopy(push)
    push["extra_params"]["session_id"] = session_id
    if module_id:
        push["extra_params"]["data"]["session_description"]["module_id"] = module_id
    return push


@pytest.fixture
def home(hass, mock_setup_entry, ws_rtc_offer):
    """The integration as it is set up, with the cloud replaced by mocks."""
    ws_rtc_offer["extra_params"]["data"]["session_description"]["sdp"] = DEVICE_OFFER
    entry_data = hass.data[DOMAIN][mock_setup_entry.entry_id]
    coordinator = entry_data["coordinator"]
    signaling = entry_data["signaling_client"]
    signaling.is_connected = True
    signaling.send_answer = AsyncMock(return_value={})
    signaling.send_player = AsyncMock(return_value={})
    signaling.send_offer = AsyncMock(side_effect=[f"view-{number}" for number in range(1, 9)])
    cameras = {
        camera._module_id: camera
        for camera in hass.data["entity_components"]["camera"].entities
        if "_webrtc_" in str(camera.unique_id)
    }

    async def push(message: dict) -> None:
        await coordinator._handle_websocket_message(message)
        await hass.async_block_till_done()

    def ringing(module_id: str = EXTERNAL_UNIT_ID):
        return next(
            state for state in hass.states.async_all("binary_sensor") if state.attributes.get("module_id") == module_id
        )

    async def open_camera(stream: str, module_id: str = EXTERNAL_UNIT_ID, offer: str = TALK) -> list:
        messages: list = []
        await cameras[module_id].async_handle_async_webrtc_offer(offer, stream, messages.append)
        return messages

    with patch.object(coordinator.history, "_download_image", AsyncMock(return_value=None)):
        yield SimpleNamespace(
            entry=mock_setup_entry,
            coordinator=coordinator,
            signaling=signaling,
            camera=cameras[EXTERNAL_UNIT_ID],
            cameras=cameras,
            push=push,
            ringing=ringing,
            open_camera=open_camera,
            history=lambda session_id=SESSION_ID: coordinator.history.get_event(session_id),
        )


def _errors(messages: list) -> list[str]:
    return [message.code for message in messages if isinstance(message, WebRTCError)]


def _call_events(events: list) -> list[tuple]:
    return [(event.data["type"], event.data["session_id"], event.data.get("reason")) for event in events]


# --- Pushes ------------------------------------------------------------------


@pytest.mark.parametrize("end", ["ws_rtc_terminate", "ws_rtc_rescind", "ws_missed_call"])
async def test_the_end_of_one_call_leaves_the_other_ringing(hass, home, ws_rtc_offer, request, end):
    """A rings, then B: the end of A is about A."""
    await home.push(ws_rtc_offer)
    await home.push(_push(ws_rtc_offer, OTHER_SESSION, EXTERNAL_UNIT_2_ID))
    events = async_capture_events(hass, EVENT_CALL)

    await home.push(request.getfixturevalue(end))

    assert home.ringing(EXTERNAL_UNIT_ID).state == "off"
    assert home.ringing(EXTERNAL_UNIT_2_ID).state == "on"
    assert home.coordinator.active_call["session_id"] == OTHER_SESSION
    assert [event[:2] for event in _call_events(events)] == [("end", SESSION_ID)]
    await home.open_camera("screen", EXTERNAL_UNIT_2_ID)
    assert home.signaling.send_answer.await_args.kwargs["session_id"] == OTHER_SESSION


async def test_a_call_answered_at_one_entrance_leaves_the_other_ringing(home, ws_rtc_offer, ws_accepted_call):
    await home.push(ws_rtc_offer)
    await home.push(_push(ws_rtc_offer, OTHER_SESSION, EXTERNAL_UNIT_2_ID))
    await home.push(ws_accepted_call)

    assert home.ringing().state == "off"
    assert home.ringing(EXTERNAL_UNIT_2_ID).state == "on"
    assert home.history()["answered"]
    assert not home.history(OTHER_SESSION)["answered"]


async def test_hanging_up_at_one_entrance_leaves_the_other_ringing(hass, home, ws_rtc_offer):
    await home.push(ws_rtc_offer)
    await home.push(_push(ws_rtc_offer, OTHER_SESSION, EXTERNAL_UNIT_2_ID))
    await home.open_camera("screen")
    home.camera.close_webrtc_session("screen")
    await hass.async_block_till_done()

    assert home.ringing().state == "off"
    assert home.ringing(EXTERNAL_UNIT_2_ID).state == "on"


async def test_the_end_of_an_older_call_leaves_a_ring_alone(home, ws_rtc_offer, ws_rtc_terminate):
    """An end that names a call this home does not know ends no other call."""
    await home.push(ws_rtc_offer)

    await home.push(_push(ws_rtc_terminate, "yesterday"))

    assert home.ringing().state == "on"
    assert home.coordinator.active_call["session_id"] == SESSION_ID


async def test_an_offer_sent_once_rings_until_the_ring_is_over(hass, home, ws_rtc_offer, freezer):
    """The cloud may send a single copy: nothing else has to keep the ring alive."""
    events = async_capture_events(hass, EVENT_CALL)
    await home.push(ws_rtc_offer)

    freezer.tick(timedelta(seconds=CALL_SENSOR_TIMEOUT - 5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert home.ringing().state == "on"

    freezer.tick(timedelta(seconds=10))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert home.ringing().state == "off"
    assert home.coordinator.active_call is None
    assert _call_events(events) == [("ring", SESSION_ID, None), ("end", SESSION_ID, "timeout")]
    # Nobody can answer it any more: the camera opens a live view.
    await home.open_camera("late")
    home.signaling.send_answer.assert_not_awaited()
    home.signaling.send_offer.assert_awaited_once()


async def test_a_missed_call_ends_the_ring_of_a_bridge_that_sends_no_offer(
    hass, home, ws_incoming_call, ws_missed_call
):
    del home.coordinator.data["modules"][EXTERNAL_UNIT_2_ID]
    events = async_capture_events(hass, EVENT_CALL)
    await home.push(ws_incoming_call)
    await home.push(ws_missed_call)

    assert _call_events(events)[-1] == ("end", SESSION_ID, "missed")
    assert home.coordinator.active_call is None


async def test_a_ring_is_announced_once_and_its_photo_follows(hass, home, ws_rtc_offer, ws_incoming_call):
    events = async_capture_events(hass, EVENT_CALL)
    announced = async_capture_events(hass, EVENT_LOGBOOK_INCOMING_CALL)

    await home.push(ws_rtc_offer)
    await home.push(ws_incoming_call)

    assert [event.data["type"] for event in events] == ["ring", "snapshot"]
    assert events[1].data["snapshot_url"] == "https://example.com/snapshot.jpg"
    assert events[1].data["module_id"] == EXTERNAL_UNIT_ID
    assert [event.data["module_id"] for event in announced] == [EXTERNAL_UNIT_ID]
    assert home.ringing().attributes["ringing"]["snapshot_url"] == "https://example.com/snapshot.jpg"
    assert home.coordinator.data[DATA_LAST_EVENT]["snapshot_url"] == "https://example.com/snapshot.jpg"


@pytest.mark.parametrize("stored", [True, False])
async def test_a_photo_that_was_not_stored_is_not_announced_as_stored(
    hass, home, ws_rtc_offer, ws_incoming_call, stored
):
    """Its link still works for a while, but the snapshot camera does not have it."""
    home.coordinator.history._download_image.return_value = "unit/photo.jpg" if stored else None
    events = async_capture_events(hass, EVENT_CALL)
    await home.push(ws_rtc_offer)
    await home.push(ws_incoming_call)

    assert events[1].data["stored"] is stored
    assert home.ringing().attributes["ringing"]["stored"] is stored
    assert home.ringing().attributes["ringing"]["snapshot_url"] == "https://example.com/snapshot.jpg"


async def test_a_ring_without_a_photo_says_so(hass, home, ws_rtc_offer, ws_incoming_call):
    """Whoever waits for the photo before telling the phones can stop."""
    ws_incoming_call["extra_params"] |= {"snapshot_url": None, "vignette_url": None}
    events = async_capture_events(hass, EVENT_CALL)
    await home.push(ws_rtc_offer)
    await home.push(ws_incoming_call)

    assert [event.data["type"] for event in events] == ["ring", "snapshot"]
    assert home.ringing().attributes["ringing"] == {"session_id": SESSION_ID, "stored": False}


async def test_an_offer_that_names_no_unit_rings_the_only_one(home, ws_rtc_offer):
    del home.coordinator.data["modules"][EXTERNAL_UNIT_2_ID]
    del ws_rtc_offer["extra_params"]["data"]["session_description"]["module_id"]
    await home.push(ws_rtc_offer)
    assert home.ringing().state == "on"
    assert _errors(await home.open_camera("card")) == []
    home.signaling.send_answer.assert_awaited_once()


async def test_a_ring_is_shown_while_the_polls_fail(hass, home, ws_rtc_offer):
    """The pushes come on a connection of their own."""
    home.coordinator.async_set_update_error(ApiError(503, "Unavailable"))
    await hass.async_block_till_done()
    assert home.ringing().state == "off"

    await home.coordinator._process_websocket_event(ws_rtc_offer)
    await hass.async_block_till_done()

    assert home.ringing().state == "on"
    [doorbell] = [
        state for state in hass.states.async_all("event") if state.attributes["module_id"] == EXTERNAL_UNIT_ID
    ]
    assert doorbell.attributes["event_type"] == "ring"
    assert doorbell.state != "unavailable"


async def test_an_offer_after_the_status_push_adds_the_video_to_the_same_ring(
    hass, home, ws_rtc_offer, ws_incoming_call
):
    del home.coordinator.data["modules"][EXTERNAL_UNIT_2_ID]
    events = async_capture_events(hass, EVENT_CALL)
    await home.push(ws_incoming_call)
    await home.push(ws_rtc_offer)

    assert [event.data["type"] for event in events] == ["ring", "snapshot"]
    await home.open_camera("screen")
    home.signaling.send_answer.assert_awaited_once()


async def test_the_bell_rings_before_the_photo_is_downloaded(hass, home, ws_incoming_call):
    """The photo is shown once the camera entities can serve it."""
    del home.coordinator.data["modules"][EXTERNAL_UNIT_2_ID]
    downloaded = asyncio.Event()

    async def slow_download(*_args):
        await downloaded.wait()

    home.coordinator.history._download_image.side_effect = slow_download
    async with asyncio.timeout(1):
        await home.coordinator._handle_websocket_message(ws_incoming_call)
    assert home.ringing().state == "on"
    assert home.ringing().attributes["ringing"] == {"session_id": SESSION_ID}

    downloaded.set()
    await hass.async_block_till_done()
    assert home.ringing().attributes["ringing"]["snapshot_url"] == "https://example.com/snapshot.jpg"


async def test_the_next_push_does_not_wait_for_the_cloud(hass, home, ws_rtc_offer):
    answered = asyncio.Event()
    with patch.object(home.coordinator, "async_request_refresh", side_effect=answered.wait) as refresh:
        async with asyncio.timeout(1):
            await home.coordinator._handle_websocket_message(ws_rtc_offer)
        refresh.assert_called_once()
        answered.set()
        await hass.async_block_till_done()


@pytest.mark.parametrize("event_type", ["connection", "disconnection"])
async def test_the_bridge_going_offline_or_online_is_read_at_once(home, ws_missed_call, event_type):
    push = deepcopy(ws_missed_call)
    push["push_type"] = f"BNC1-{event_type}"
    push["extra_params"]["event_type"] = event_type
    with patch.object(home.coordinator, "async_request_refresh", AsyncMock()) as refresh:
        await home.push(push)
    refresh.assert_awaited_once()


async def test_another_makers_doorbell_does_not_ring_this_one(home, ws_incoming_call):
    """A Netatmo doorbell in the same home: the auto-open blueprint would open this door."""
    del home.coordinator.data["modules"][EXTERNAL_UNIT_2_ID]
    push = deepcopy(ws_incoming_call)
    push["push_type"] = "NDB-incoming_call"
    await home.push(push)

    assert home.ringing().state == "off"
    assert home.history() is None


# --- How a call is remembered --------------------------------------------------


async def test_the_next_ring_does_not_turn_an_answered_call_into_a_missed_one(home, ws_rtc_offer, ws_accepted_call):
    """Some bridges never say that a call is over."""
    await home.push(ws_rtc_offer)
    await home.push(_push(ws_accepted_call, SESSION_ID))
    answered = home.history()
    await home.push(_push(ws_rtc_offer, OTHER_SESSION))

    assert home.history() == answered
    assert answered["answered"] is True
    assert home.coordinator.active_call["session_id"] == OTHER_SESSION


async def test_a_new_ring_leaves_the_conversation_here_alone(hass, home, ws_rtc_offer, ws_rtc_terminate, freezer):
    """The next visitor rings while somebody talks to the first one."""
    await home.push(ws_rtc_offer)
    messages = await _answer(hass, home)
    events = async_capture_events(hass, EVENT_CALL)
    freezer.tick(timedelta(seconds=CALL_SENSOR_TIMEOUT - 1))
    await home.push(_push(ws_rtc_offer, OTHER_SESSION))
    assert _call_events(events) == [("ring", OTHER_SESSION, None)]

    freezer.tick(timedelta(seconds=2))  # The first ring's time is up, not the second's.
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert home.ringing().state == "on"
    assert _errors(messages) == []
    assert _errors(await home.open_camera("second screen")) == ["busy"]

    await home.push(ws_rtc_terminate)
    assert _call_events(events)[1:] == [("end", SESSION_ID, "terminate")]
    assert home.history()["answered"] is True
    assert home.ringing().state == "on"


async def test_a_call_answered_elsewhere_that_nobody_ends_is_over_after_a_while(
    hass, home, ws_rtc_offer, ws_accepted_call, freezer
):
    await home.push(ws_rtc_offer)
    await home.push(_push(ws_accepted_call, SESSION_ID))
    answered = home.history()
    events = async_capture_events(hass, EVENT_CALL)
    for seconds in (CALL_SENSOR_TIMEOUT + 1, ANSWERED_ELSEWHERE_SECONDS):
        assert events == []
        freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

    assert _call_events(events) == [("end", SESSION_ID, "timeout")]
    assert home.coordinator.active_call is None
    assert home.history() == answered


@pytest.mark.parametrize("end", ["ws_rtc_terminate", "ws_missed_call"])
async def test_an_answered_call_stays_answered_when_it_ends(home, ws_rtc_offer, ws_accepted_call, request, end):
    await home.push(ws_rtc_offer)
    await home.push(_push(ws_accepted_call, SESSION_ID))
    await home.push(request.getfixturevalue(end))

    assert home.history()["event_type"] == "answered_elsewhere"
    assert home.history()["answered"] is True
    assert home.coordinator.data[DATA_LAST_EVENT]["type"] == EVENT_TYPE_TERMINATED


async def test_a_visitor_somebody_only_looked_at_on_a_phone_is_a_missed_call(
    home, ws_rtc_offer, ws_rtc_rescind, ws_missed_call
):
    """The rescind says that the video was taken, not that anybody talked."""
    await home.push(ws_rtc_offer)
    await home.push(ws_rtc_rescind)
    assert home.history()["answered"] is True
    await home.push(ws_missed_call)

    assert (home.history()["event_type"], home.history()["answered"]) == (EVENT_TYPE_MISSED_CALL, False)


async def test_a_ring_nobody_answers_is_a_missed_call(hass, home, ws_rtc_offer, freezer):
    await home.push(ws_rtc_offer)
    freezer.tick(timedelta(seconds=CALL_SENSOR_TIMEOUT + 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert (home.history()["event_type"], home.history()["answered"]) == (EVENT_TYPE_MISSED_CALL, False)


async def _answer(hass, home, stream: str = "screen") -> list:
    """Answer the ring from a card: open the camera, then report its media."""
    home.coordinator.incoming_call_event(SESSION_ID).set()
    messages = await home.open_camera(stream)
    home.camera.async_webrtc_connected(stream)
    for _ in range(10):  # The unmute goes out from a background task, and the clock may be frozen.
        await asyncio.sleep(0)
    await hass.async_block_till_done()
    return messages


async def test_a_call_answered_here_is_not_answered_elsewhere(
    hass, home, ws_rtc_offer, ws_rtc_rescind, ws_accepted_call, ws_rtc_terminate
):
    """The cloud tells every device that the call was taken, us included."""
    await home.push(ws_rtc_offer)
    await _answer(hass, home)
    events = async_capture_events(hass, EVENT_CALL)
    await home.push(ws_rtc_rescind)
    await home.push(_push(ws_accepted_call, SESSION_ID))
    assert events == []  # still talking

    home.camera.close_webrtc_session("screen")
    await hass.async_block_till_done()
    await home.push(ws_rtc_terminate)

    home.signaling.send_terminate.assert_awaited_once_with(SESSION_ID)
    assert _call_events(events) == [("end", SESSION_ID, "terminate")]
    assert (home.history()["event_type"], home.history()["answered"]) == ("accepted_call", True)


async def test_looking_and_closing_is_hanging_up(hass, home, ws_rtc_offer, ws_missed_call):
    """Who looks at the visitor and does not open has not missed the call."""
    await home.push(ws_rtc_offer)
    await home.open_camera("screen")
    events = async_capture_events(hass, EVENT_CALL)
    missed = async_capture_events(hass, EVENT_LOGBOOK_MISSED_CALL)

    home.camera.close_webrtc_session("screen")
    await hass.async_block_till_done()
    assert _call_events(events) == [("end", SESSION_ID, "terminate")]
    assert home.ringing().state == "off"

    await home.push(ws_missed_call)  # what the cloud makes of it, seconds later

    assert (home.history()["event_type"], home.history()["answered"]) == (EVENT_TYPE_TERMINATED, False)
    assert home.coordinator.data[DATA_LAST_EVENT]["type"] == EVENT_TYPE_TERMINATED
    assert missed == []


async def test_a_ring_that_runs_out_while_somebody_looks_is_not_missed(hass, home, ws_rtc_offer, ws_missed_call):
    await home.push(ws_rtc_offer)
    await home.open_camera("screen")
    missed = async_capture_events(hass, EVENT_LOGBOOK_MISSED_CALL)

    await home.push(ws_missed_call)

    assert (home.history()["event_type"], home.history()["answered"]) == (EVENT_TYPE_TERMINATED, False)
    assert home.coordinator.active_call is None
    assert missed == []


async def test_the_ring_timer_leaves_a_watched_call_open(hass, home, ws_rtc_offer, freezer):
    await home.push(ws_rtc_offer)
    await home.open_camera("screen")
    events = async_capture_events(hass, EVENT_CALL)
    freezer.tick(timedelta(seconds=CALL_SENSOR_TIMEOUT + 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert home.ringing().state == "off"
    assert events == []
    home.signaling.send_terminate.assert_not_awaited()


async def test_a_call_that_came_without_an_offer_goes_on_when_answered(
    hass, home, ws_incoming_call, ws_accepted_call, freezer
):
    """A BDIY rings with the status push alone."""
    del home.coordinator.data["modules"][EXTERNAL_UNIT_2_ID]
    await home.push(ws_incoming_call)
    await home.push(ws_accepted_call)
    events = async_capture_events(hass, EVENT_CALL)
    freezer.tick(timedelta(seconds=CALL_SENSOR_TIMEOUT + 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert events == []


async def test_a_long_conversation_here_is_not_cut(hass, home, ws_rtc_offer, freezer):
    await home.push(ws_rtc_offer)
    messages = await _answer(hass, home)
    for seconds in (CALL_SENSOR_TIMEOUT + 1, 3600):
        freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert _errors(messages) == []
    assert home.coordinator.active_call["session_id"] == SESSION_ID


# --- Answering -------------------------------------------------------------------


async def test_a_camera_shown_on_a_dashboard_leaves_the_ring_to_everybody(home, ws_rtc_offer, ws_incoming_call):
    """The cloud silences every other client as soon as one takes the video, even just to look."""
    await home.push(ws_rtc_offer)
    await home.push(ws_incoming_call)

    assert _errors(await home.open_camera("dashboard", offer=WATCH)) == ["ringing"]
    home.camera.close_webrtc_session("dashboard")

    home.signaling.send_answer.assert_not_awaited()
    home.signaling.send_offer.assert_not_awaited()
    home.signaling.send_terminate.assert_not_awaited()
    assert home.ringing().state == "on"
    assert home.ringing().attributes["ringing"]["snapshot_url"] == "https://example.com/snapshot.jpg"
    # The ring is still there for whoever answers.
    assert _errors(await home.open_camera("card")) == []
    home.signaling.send_answer.assert_awaited_once()


async def test_a_dashboard_leaves_a_ring_without_an_offer_alone(home, ws_incoming_call):
    """Some bridges never send one here, and on the others the photo can come first."""
    del home.coordinator.data["modules"][EXTERNAL_UNIT_2_ID]
    await home.push(ws_incoming_call)
    assert _errors(await home.open_camera("dashboard", offer=WATCH)) == ["ringing"]
    home.signaling.send_offer.assert_not_awaited()


async def test_a_dashboard_leaves_a_ring_from_an_unknown_entrance_alone(home, ws_rtc_offer):
    del ws_rtc_offer["extra_params"]["data"]["session_description"]["module_id"]
    await home.push(ws_rtc_offer)
    for unit in (EXTERNAL_UNIT_ID, EXTERNAL_UNIT_2_ID):
        assert _errors(await home.open_camera("dashboard", unit, WATCH)) == ["ringing"]
    home.signaling.send_offer.assert_not_awaited()


async def test_a_dashboard_does_not_take_the_video_from_who_answered(home, ws_rtc_offer):
    await home.push(ws_rtc_offer)
    await home.open_camera("card")

    assert _errors(await home.open_camera("dashboard", offer=WATCH)) == ["busy"]
    home.signaling.send_offer.assert_not_awaited()


async def test_a_refused_unmute_reaches_the_screen(hass, home, ws_rtc_offer):
    home.signaling.send_player.return_value = {"error": {"code": 2, "message": "no such session"}}
    await home.push(ws_rtc_offer)

    messages = await _answer(hass, home)

    assert messages[-1].message == "no such session"
    assert home.history()["answered"] is False


async def test_a_refused_answer_leaves_the_call_to_the_next_screen(home, ws_rtc_offer):
    await home.push(ws_rtc_offer)
    home.signaling.send_answer.return_value = {"error": {"code": 2, "message": "Invalid access_token"}}
    assert _errors(await home.open_camera("first")) == ["answer_refused"]
    home.camera.close_webrtc_session("first")
    home.signaling.send_terminate.assert_not_awaited()

    home.signaling.send_answer.return_value = {}
    assert _errors(await home.open_camera("second")) == []
    assert home.signaling.send_answer.await_count == 2


@pytest.mark.parametrize("meanwhile", ["ring over", "rescind"])
async def test_an_answer_refused_when_the_ring_is_over_ends_the_call(
    hass, home, ws_rtc_offer, ws_rtc_rescind, freezer, meanwhile
):
    """Or the camera would say that somebody is at the door until the next ring."""
    await home.push(ws_rtc_offer)

    async def refuse(*_args, **_kwargs):
        if meanwhile == "rescind":  # A phone was quicker; it could have been about our own answer.
            await home.coordinator._handle_websocket_message(ws_rtc_rescind)
        else:
            freezer.tick(timedelta(seconds=CALL_SENSOR_TIMEOUT + 1))
            async_fire_time_changed(hass)
            await asyncio.sleep(0)
        return {"error": {"code": 2, "message": "Invalid access_token"}}

    home.signaling.send_answer.side_effect = refuse
    assert _errors(await home.open_camera("card")) == ["answer_refused"]
    await hass.async_block_till_done()

    assert home.coordinator.active_call is None
    assert _errors(await home.open_camera("dashboard", offer=WATCH)) == []
    assert home.history()["event_type"] == ("answered_elsewhere" if meanwhile == "rescind" else "missed_call")


async def test_an_answer_without_an_ack_gives_the_peer_slot_back(hass, home, ws_rtc_offer):
    """The device may have taken it, and holds one of its few places for us."""
    await home.push(ws_rtc_offer)
    home.signaling.send_answer.side_effect = PyBticinoException("Timeout waiting for the ack")
    assert _errors(await home.open_camera("card")) == ["offer_failed"]
    await hass.async_block_till_done()
    home.signaling.send_terminate.assert_awaited_once_with(SESSION_ID)


async def test_a_call_that_cannot_be_taken_reaches_the_screen(hass, home, ws_rtc_offer):
    """The connection drops before the unmute: the bell goes on, and nobody would know."""
    await home.push(ws_rtc_offer)
    home.signaling.ensure_connected.side_effect = PyBticinoException("no network")
    assert _errors(await _answer(hass, home)) == ["unmute_refused"]
    home.signaling.send_player.assert_not_awaited()


async def test_a_phone_that_answers_first_keeps_the_call(hass, home, ws_rtc_offer, ws_rtc_rescind):
    """Our own answer would cut the conversation, and closing the screen would hang it up."""
    await home.push(ws_rtc_offer)

    async def meanwhile():
        await home.coordinator._handle_websocket_message(ws_rtc_rescind)

    home.signaling.ensure_ready.side_effect = meanwhile
    assert _errors(await home.open_camera("card")) == ["call_ended"]
    home.camera.close_webrtc_session("card")
    await hass.async_block_till_done()

    home.signaling.send_answer.assert_not_awaited()
    home.signaling.send_terminate.assert_not_awaited()
    assert home.history()["event_type"] == "answered_elsewhere"


async def test_a_phone_that_talks_first_keeps_the_call(home, ws_rtc_offer, ws_accepted_call):
    await home.push(ws_rtc_offer)

    async def meanwhile():
        await home.coordinator._handle_websocket_message(_push(ws_accepted_call, SESSION_ID))

    home.signaling.ensure_ready.side_effect = meanwhile
    assert _errors(await home.open_camera("card")) == ["call_ended"]
    home.signaling.send_answer.assert_not_awaited()


# --- Screens and sessions ----------------------------------------------------------


@pytest.mark.parametrize("end", ["ws_rtc_terminate", "ws_missed_call"])
async def test_the_screen_is_told_when_the_call_ends(home, ws_rtc_offer, request, end):
    """The end comes as a push, and the picture would stay frozen."""
    await home.push(ws_rtc_offer)
    messages = await home.open_camera("card")
    await home.push(request.getfixturevalue(end))

    assert _errors(messages) == ["call_ended"]


async def test_two_screens_do_not_push_each_other_out(home, freezer):
    """Home Assistant's player tries again a second after an error."""
    first = await home.open_camera("hall", offer=WATCH)
    second = await home.open_camera("kitchen", offer=WATCH)
    assert _errors(first) == ["replaced"]

    freezer.tick(timedelta(seconds=1))
    assert _errors(await home.open_camera("hall again", offer=WATCH)) == ["replaced"]
    assert _errors(second) == []

    freezer.tick(timedelta(seconds=3))  # somebody opens it there on purpose
    assert _errors(await home.open_camera("hall later", offer=WATCH)) == []


async def test_the_talk_button_works_right_after_taking_the_video_over(home):
    """It closes its own stream and opens another one at once."""
    await home.open_camera("hall", offer=WATCH)
    await home.open_camera("kitchen", offer=WATCH)
    home.camera.close_webrtc_session("kitchen")
    assert _errors(await home.open_camera("kitchen talks")) == []


async def test_a_view_the_intercom_ends_stays_closed(home, ws_rtc_offer, freezer):
    """The player would open it again by itself. A ring can be answered at once."""
    await home.open_camera("hall", offer=WATCH)
    handler = home.signaling.send_offer.await_args.kwargs["handler"]
    await handler.on_event("view-1", "terminate", {})

    freezer.tick(timedelta(seconds=1))
    assert _errors(await home.open_camera("hall again", offer=WATCH)) == ["terminate"]
    await home.push(ws_rtc_offer)
    assert _errors(await home.open_camera("card")) == []


async def test_a_stream_that_could_not_start_can_be_tried_again_at_once(home):
    """The device may only be giving back the slot of the stream before."""
    home.signaling.send_offer.side_effect = [PyBticinoException("Max number of peers reached"), "view-2"]
    assert _errors(await home.open_camera("hall")) == ["offer_failed"]
    assert _errors(await home.open_camera("hall again")) == []


async def test_a_closed_view_is_handed_back_on_a_new_connection(hass, home):
    """The intercom has few places, and a hang-up nobody sends keeps one."""
    order = []
    await home.open_camera("hall")
    home.signaling.ensure_connected.side_effect = lambda: order.append("connect")
    home.signaling.send_terminate.side_effect = lambda session: order.append(session)
    home.camera.close_webrtc_session("hall")
    await hass.async_block_till_done()
    assert order == ["connect", "view-1"]


async def test_answering_closes_the_live_view_of_another_screen(hass, home, ws_rtc_offer):
    watching = await home.open_camera("hall", offer=WATCH)
    await home.push(ws_rtc_offer)
    await home.open_camera("kitchen")
    await hass.async_block_till_done()

    home.signaling.send_terminate.assert_awaited_once_with("view-1")
    assert _errors(watching) == ["replaced"]


async def test_a_second_screen_does_not_end_the_call_of_the_first(hass, home, ws_rtc_offer):
    await home.push(ws_rtc_offer)
    first = await home.open_camera("hall")
    assert _errors(await home.open_camera("kitchen")) == ["busy"]
    home.camera.close_webrtc_session("kitchen")
    await hass.async_block_till_done()

    home.signaling.send_terminate.assert_not_awaited()
    home.signaling.send_offer.assert_not_awaited()
    assert _errors(first) == []


async def test_two_screens_that_open_together_do_not_lose_the_call(hass, home, ws_rtc_offer):
    await home.push(ws_rtc_offer)
    first, second = await asyncio.gather(home.open_camera("hall"), home.open_camera("kitchen"))
    await hass.async_block_till_done()

    home.signaling.send_answer.assert_awaited_once()
    home.signaling.send_terminate.assert_not_awaited()
    assert [type(message) for message in first] == [WebRTCAnswer]
    assert _errors(second) == ["busy"]


async def test_a_reload_hands_open_sessions_back_before_disconnecting(hass, home):
    await home.open_camera("screen")
    order = []
    home.signaling.send_terminate.side_effect = lambda session: order.append(session)
    home.signaling.disconnect.side_effect = lambda: order.append("disconnect")

    await hass.config_entries.async_unload(home.entry.entry_id)
    await hass.async_block_till_done()

    assert order == ["view-1", "disconnect"]


async def test_two_cameras_open_together_each_get_their_own_video(home):
    first = await home.open_camera("one", EXTERNAL_UNIT_ID)
    second = await home.open_camera("two", EXTERNAL_UNIT_2_ID)
    handlers = [call.kwargs["handler"] for call in home.signaling.send_offer.await_args_list]

    await handlers[0].on_answer("view-1", DEVICE_OFFER)
    assert [type(message) for message in first] == [WebRTCAnswer]
    assert second == []

    await handlers[1].on_event("view-2", "terminate", {"data": {"error": {"message": "Max number of peers reached"}}})
    assert [type(message) for message in first] == [WebRTCAnswer]
    assert _errors(second) == ["terminate"]


async def test_a_screen_that_only_listens_gets_sound(home):
    """The device sends sound only to who offers to talk, and the browser takes no answer to that."""
    messages = await home.open_camera("screen", offer=WATCH)
    offer = home.signaling.send_offer.await_args.kwargs
    assert "a=sendrecv" in offer["sdp"]

    await offer["handler"].on_answer("view-1", DEVICE_OFFER)
    assert "a=sendonly" in messages[0].answer
    assert "a=sendrecv" not in messages[0].answer


async def test_an_answer_without_video_is_completed(home):
    """The indoor monitor has no camera, and Chrome refuses an answer with a section less."""
    messages = await home.open_camera(
        "screen", offer=f"{TALK}m=video 9 UDP/TLS/RTP/SAVPF 96\r\na=mid:1\r\na=recvonly\r\n"
    )
    await home.signaling.send_offer.await_args.kwargs["handler"].on_answer("view-1", DEVICE_OFFER)
    assert "m=video 0 " in messages[0].answer


async def test_a_refused_offer_reaches_the_screen(home):
    home.signaling.send_offer.side_effect = PyBticinoException("Offer refused: Max number of peers reached")
    messages = await home.open_camera("screen")
    assert "Max number of peers" in messages[-1].message


async def test_the_connection_is_checked_before_the_offer(home):
    """It can look open and be dead."""
    home.signaling.ensure_ready.side_effect = PyBticinoException("no answer")
    assert _errors(await home.open_camera("screen")) == ["offer_failed"]
    home.signaling.send_offer.assert_not_awaited()


# --- Rejecting ---------------------------------------------------------------------


@pytest.fixture
async def photo_arrives(home, ws_rtc_offer, ws_incoming_call):
    """A ring whose incoming_call push has come: from then on the device can be told no."""
    await home.push(ws_rtc_offer)
    await home.push(ws_incoming_call)


@pytest.mark.usefixtures("photo_arrives")
async def test_reject_checks_the_connection_first(hass, home, ws_rtc_offer):
    """On a dead one the refusal is lost, and the house rings on while Home Assistant says it worked."""
    order = []
    home.signaling.ensure_ready.side_effect = lambda: order.append("connect")
    home.signaling.refuse_call.side_effect = lambda *args: order.append(args)

    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)

    offer = ws_rtc_offer["extra_params"]["data"]["session_description"]["sdp"]
    assert order == ["connect", (SESSION_ID, offer)]
    assert home.coordinator.active_call is None


@pytest.mark.usefixtures("photo_arrives")
async def test_a_reject_without_a_connection_says_so_and_keeps_the_ring(hass, home):
    home.signaling.ensure_ready.side_effect = PyBticinoException("not connected")

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)

    assert home.ringing().state == "on"
    assert home.coordinator.active_call is not None


async def test_a_connection_lost_while_a_reject_waits_keeps_the_ring(hass, home, ws_rtc_offer, ws_incoming_call):
    """The ring is still there to reject again."""
    await home.push(ws_rtc_offer)
    reject = hass.async_create_task(hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True))
    await asyncio.sleep(0.01)
    home.signaling.ensure_ready.side_effect = PyBticinoException("not connected")
    await home.coordinator._handle_websocket_message(ws_incoming_call)
    with pytest.raises(HomeAssistantError):
        await reject
    assert home.ringing().state == "on"

    home.signaling.ensure_ready.side_effect = None
    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    home.signaling.refuse_call.assert_awaited_once()


@pytest.mark.usefixtures("photo_arrives")
async def test_a_refusal_the_device_does_not_take_says_so(hass, home):
    home.signaling.refuse_call.side_effect = PyBticinoException("no ack")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    assert home.ringing().state == "off"


@pytest.mark.usefixtures("photo_arrives")
async def test_the_bell_stops_before_the_device_is_done(hass, home):
    """The refusal takes seconds, and a second tap must not start another one."""
    states = []

    async def refuse(*_args):
        states.append(home.ringing().state)
        await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)

    home.signaling.refuse_call.side_effect = refuse
    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    assert states == ["off"]


async def test_a_reject_waits_for_the_push_the_device_wants_first(hass, home, ws_rtc_offer, ws_incoming_call):
    """An automation can reject before the incoming_call push, and the device would drop it."""
    await home.push(ws_rtc_offer)
    reject = hass.async_create_task(hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True))
    await asyncio.sleep(0.01)
    home.signaling.refuse_call.assert_not_awaited()

    await home.coordinator._handle_websocket_message(ws_incoming_call)
    await reject
    home.signaling.refuse_call.assert_awaited_once()


async def test_reject_goes_on_without_a_push_that_never_comes(hass, home, ws_rtc_offer):
    """An HDL bridge does not send it (#137)."""
    await home.push(ws_rtc_offer)
    with patch("custom_components.bticino_intercom.INCOMING_CALL_WAIT_SECONDS", 0.01):
        await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    home.signaling.refuse_call.assert_awaited_once()


@pytest.mark.usefixtures("photo_arrives")
async def test_reject_ends_the_ring_it_names(hass, home, ws_rtc_offer):
    """Two entrances ring, and the notification belongs to one of them."""
    await home.push(_push(ws_rtc_offer, OTHER_SESSION, EXTERNAL_UNIT_2_ID))
    await hass.services.async_call(DOMAIN, "reject_call", {"session_id": SESSION_ID}, blocking=True)

    assert [call.args[0] for call in home.signaling.refuse_call.await_args_list] == [SESSION_ID]
    assert home.ringing(EXTERNAL_UNIT_ID).state == "off"
    assert home.ringing(EXTERNAL_UNIT_2_ID).state == "on"

    await hass.services.async_call(DOMAIN, "reject_call", {"session_id": "over long ago"}, blocking=True)
    assert home.ringing(EXTERNAL_UNIT_2_ID).state == "on"


@pytest.mark.usefixtures("photo_arrives")
async def test_a_call_that_a_screen_is_answering_goes_on(hass, home):
    """Also before the device knows: whoever pressed answer is about to talk."""
    messages = await home.open_camera("card")
    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    await hass.async_block_till_done()
    assert _errors(messages) == []
    home.signaling.refuse_call.assert_not_awaited()
    home.signaling.send_terminate.assert_not_awaited()


async def test_reject_leaves_a_conversation_alone(hass, home, ws_rtc_offer, ws_accepted_call):
    """Somebody is already talking to the visitor: there is no ring to reject."""
    await home.push(ws_rtc_offer)
    await home.push(_push(ws_accepted_call, SESSION_ID))
    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    home.signaling.refuse_call.assert_not_awaited()


@pytest.mark.usefixtures("photo_arrives")
async def test_a_call_answered_while_the_reject_connects_goes_on(hass, home, ws_accepted_call):
    async def meanwhile():
        await home.coordinator._handle_websocket_message(_push(ws_accepted_call, SESSION_ID))

    home.signaling.ensure_ready.side_effect = meanwhile
    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    home.signaling.refuse_call.assert_not_awaited()
    assert home.coordinator.active_call is not None


@pytest.mark.usefixtures("photo_arrives")
@pytest.mark.parametrize("step", ["ensure_ready", "refuse_call"])
@pytest.mark.parametrize(
    ("push", "reason"), [("ws_rtc_terminate", "terminate"), ("ws_rtc_rescind", "rescind"), ("ws_rtc_offer", "new_call")]
)
async def test_a_call_that_ends_while_the_reject_goes_out_ends_once(hass, home, request, step, push, reason):
    """The push about it can be quicker than the rest of the action."""
    message = request.getfixturevalue(push)
    if reason == "new_call":
        message = _push(message, OTHER_SESSION)
    events = async_capture_events(hass, EVENT_CALL)

    async def meanwhile(*_args):
        await home.coordinator._handle_websocket_message(message)

    getattr(home.signaling, step).side_effect = meanwhile
    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    await hass.async_block_till_done()

    ends = [event for event in _call_events(events) if event[0] == "end"]
    assert ends == [("end", SESSION_ID, reason if step == "ensure_ready" else "rejected")]
    assert home.ringing().state == ("on" if reason == "new_call" else "off")


@pytest.mark.usefixtures("photo_arrives")
async def test_the_pushes_of_our_own_refusal_do_not_make_it_an_answered_call(
    hass, home, ws_rtc_rescind, ws_accepted_call
):
    """The device is told no by taking the call: it reports one that was accepted."""
    accepted = async_capture_events(hass, EVENT_LOGBOOK_ACCEPTED_CALL)

    async def device(*_args):
        await home.coordinator._handle_websocket_message(ws_rtc_rescind)
        await home.coordinator._handle_websocket_message(ws_accepted_call)

    home.signaling.refuse_call.side_effect = device
    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    await hass.async_block_till_done()

    assert accepted == []
    assert home.coordinator.data[DATA_LAST_EVENT]["type"] == EVENT_TYPE_TERMINATED
    assert (home.history()["event_type"], home.history()["answered"]) == (EVENT_TYPE_REJECTED, False)

    polled = {"type": "accepted_call", "session_id": SESSION_ID, "time": home.history()["timestamp"]}
    await home.coordinator._backfill_history(
        [{"module_id": EXTERNAL_UNIT_ID, "time": polled["time"], "subevents": [polled]}], {}
    )
    assert home.history()["event_type"] == EVENT_TYPE_REJECTED


@pytest.mark.usefixtures("photo_arrives")
async def test_reject_finds_the_ring_in_any_account(hass, home):
    idle = {"coordinator": Mock(ringing_call=Mock(return_value=None)), "signaling_client": Mock()}
    with patch.dict(hass.data, {DOMAIN: {"another account": idle, **hass.data[DOMAIN]}}):
        await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    home.signaling.refuse_call.assert_awaited_once()


@pytest.mark.usefixtures("photo_arrives")
async def test_a_rejected_call_is_not_missed(hass, home, ws_missed_call):
    """The cloud reports a call as missed when nobody talked, whoever ended it."""
    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    missed = async_capture_events(hass, EVENT_LOGBOOK_MISSED_CALL)
    await home.push(ws_missed_call)
    assert missed == []
    assert home.history()["event_type"] == EVENT_TYPE_REJECTED


@pytest.mark.usefixtures("photo_arrives")
async def test_a_rejected_call_is_no_longer_the_last_event(hass, home):
    assert home.coordinator.data[DATA_LAST_EVENT]["type"] == EVENT_TYPE_INCOMING_CALL
    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    last_event = home.coordinator.data[DATA_LAST_EVENT]
    assert (last_event["type"], last_event["session_id"]) == (EVENT_TYPE_TERMINATED, SESSION_ID)


@pytest.mark.usefixtures("photo_arrives")
async def test_a_rejected_call_is_not_listed_as_answered(hass, home):
    """Rejecting takes the call, and the cloud says that the intercom accepted it."""
    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    step = {"type": EVENT_TYPE_ACCEPTED_CALL, "time": time.time() + 5, "session_id": SESSION_ID, "message": "Accepted"}
    home.coordinator.data["events_history"] = {HOME_ID: [{"id": "e1", "type": "outdoor", "subevents": [step]}]}
    home.coordinator.async_update_listeners()
    entities = {entry.unique_id: entry.entity_id for entry in er.async_get(hass).entities.values()}
    last = hass.states.get(next(name for uid, name in entities.items() if uid.endswith("last_event_type")))
    assert (last.state, last.attributes.get("message")) == (EVENT_TYPE_TERMINATED, None)
    count = hass.states.get(next(name for uid, name in entities.items() if uid.endswith("call_count")))
    assert (count.state, count.attributes["answered"]) == ("1", 0)


async def test_a_call_hung_up_right_after_the_answer_is_an_answered_one(hass, home, ws_rtc_offer, ws_accepted_call):
    """The cloud's word for it comes after the end of the call."""
    await home.push(ws_rtc_offer)
    await home.open_camera("card")
    home.coordinator.hang_up_call(SESSION_ID)
    await home.push(_push(ws_accepted_call, SESSION_ID))
    assert home.history()["event_type"] == EVENT_TYPE_ACCEPTED_CALL


async def test_an_offer_that_comes_after_somebody_answered_does_not_ring(
    hass, home, ws_rtc_offer, ws_incoming_call, ws_accepted_call
):
    """With two entrances only the offer opens the call, and a phone push can be late."""
    await home.push(_push(ws_incoming_call, SESSION_ID))
    await home.push(_push(ws_accepted_call, SESSION_ID))
    await home.push(ws_rtc_offer)
    assert home.ringing().state == "off"
    assert home.coordinator.active_call is None


# --- An entrance that the cloud does not list (#128) --------------------------------


async def test_a_ring_from_an_unlisted_entrance_rings_at_the_only_one(hass, home, ws_rtc_offer):
    """The inner door of a building rings with an id that is not in the home."""
    del home.coordinator.data["modules"][EXTERNAL_UNIT_2_ID]
    await home.push(_push(ws_rtc_offer, SESSION_ID, "inner-door"))
    assert home.ringing().state == "on"
    await home.open_camera("card")
    home.signaling.send_answer.assert_awaited_once()
    home.signaling.send_offer.assert_not_awaited()


async def test_a_ring_from_an_unlisted_entrance_turns_on_no_wrong_doorbell(hass, home, ws_rtc_offer):
    """With two entrances nothing says which one is meant, and the event still names it."""
    events = async_capture_events(hass, f"{DOMAIN}_call")
    await home.push(_push(ws_rtc_offer, SESSION_ID, "inner-door"))
    assert [home.ringing(unit).state for unit in (EXTERNAL_UNIT_ID, EXTERNAL_UNIT_2_ID)] == ["off", "off"]
    assert [event.data["module_id"] for event in events] == ["inner-door"]


# --- The visitor's picture ---------------------------------------------------------


@pytest.fixture
def pictures(home, tmp_path):
    """Photos on a disk of their own, that arrive when the test says so."""
    history = home.coordinator.history
    history._root = tmp_path
    arrived = asyncio.Event()

    async def download(_module_id: str, event_id: str, kind: str, _url: str) -> str:
        await arrived.wait()
        (tmp_path / f"{event_id}_{kind}.jpg").write_bytes(event_id.encode())
        return f"{event_id}_{kind}.jpg"

    history._download_image.side_effect = download
    return arrived


def _snapshot_camera(hass):
    return next(
        entity
        for entity in hass.data["entity_components"]["camera"].entities
        if str(entity.unique_id).endswith("_last_snapshot")
    )


async def test_the_picture_is_never_of_the_visitor_before(hass, home, pictures, ws_rtc_offer, ws_incoming_call):
    """Even when this ring is over while the photo of another call is still on its way."""
    history = home.coordinator.history
    older = asyncio.create_task(
        history.async_record_call(
            event_id="older",
            module_id=EXTERNAL_UNIT_ID,
            module_name=None,
            snapshot_url="https://example.com/older.jpg",
            vignette_url=None,
            event_timestamp=1,
        )
    )
    await asyncio.sleep(0)
    newer = asyncio.create_task(
        history.async_record_call(
            event_id="newer", module_id=EXTERNAL_UNIT_ID, module_name=None, snapshot_url=None, vignette_url=None
        )
    )
    await asyncio.sleep(0)
    assert home.coordinator.latest_call_id({EXTERNAL_UNIT_ID}) == "newer"
    pictures.set()
    await asyncio.gather(older, newer)


async def test_the_picture_gets_a_new_address_at_the_ring_and_with_the_photo(
    hass, home, pictures, ws_rtc_offer, ws_incoming_call
):
    """A frontend loads it again only then, and the ring comes before the photo."""
    cameras = [home.camera, _snapshot_camera(hass)]

    def addresses() -> list[str]:
        return [hass.states.get(camera.entity_id).attributes["entity_picture"] for camera in cameras]

    seen = [addresses()]
    await home.push(ws_rtc_offer)
    seen.append(addresses())
    pictures.set()
    await home.push(ws_incoming_call)
    seen.append(addresses())
    for before, after in pairwise(seen):
        assert all(old != new for old, new in zip(before, after, strict=True))
    assert [await camera.async_camera_image() for camera in cameras] == [SESSION_ID.encode()] * 2

    home.coordinator.async_update_listeners()  # Nothing new to show.
    await hass.async_block_till_done()
    assert addresses() == seen[-1]


async def test_a_screen_that_asks_early_waits_for_the_photo(hass, home, pictures, ws_rtc_offer, ws_incoming_call):
    await home.push(ws_rtc_offer)
    asked = hass.async_create_task(home.camera.async_camera_image())
    await home.coordinator._handle_websocket_message(ws_incoming_call)
    await asyncio.sleep(0)
    assert not asked.done()
    pictures.set()
    assert await asked == SESSION_ID.encode()


@pytest.mark.parametrize("history", ["on", "off"])
async def test_a_ring_without_a_photo_shows_a_picture_that_says_so(hass, home, ws_rtc_offer, history):
    """Not the previous visitor, and not an error."""
    if history == "off":
        home.coordinator.history = None
    await home.push(ws_rtc_offer)
    with patch.object(camera_platform, "PHOTO_WAIT_SECONDS", 0.05):
        for camera in (home.camera, _snapshot_camera(hass)):
            assert (await camera.async_camera_image()).startswith(b"\x89PNG")
