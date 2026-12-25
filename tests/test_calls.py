"""Calls from the push to the last screen that closes: who rings, who answers, how it ends."""

import asyncio
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.camera.webrtc import WebRTCAnswer, WebRTCError
from homeassistant.exceptions import HomeAssistantError
from pybticino import PyBticinoException
from pytest_homeassistant_custom_component.common import async_capture_events, async_fire_time_changed

from custom_components.bticino_intercom.const import (
    CALL_SENSOR_TIMEOUT,
    DATA_LAST_EVENT,
    DOMAIN,
    EVENT_CALL,
    EVENT_LOGBOOK_INCOMING_CALL,
    EVENT_LOGBOOK_MISSED_CALL,
    EVENT_TYPE_MISSED_CALL,
    EVENT_TYPE_TERMINATED,
)

from .conftest import EXTERNAL_UNIT_2_ID, EXTERNAL_UNIT_ID, SESSION_ID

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


# --- How a call is remembered --------------------------------------------------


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
    await asyncio.sleep(0.01)  # the unmute goes out from a background task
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


# --- Screens and sessions ----------------------------------------------------------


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


async def test_a_refused_offer_reaches_the_screen(home):
    home.signaling.send_offer.side_effect = PyBticinoException("Offer refused: Max number of peers reached")
    messages = await home.open_camera("screen")
    assert "Max number of peers" in messages[-1].message


async def test_a_dead_connection_is_replaced_before_the_offer(home):
    """The connection can look open and be dead: the subscription is what finds out."""

    async def dead():
        home.signaling.is_connected = False
        raise PyBticinoException("no answer")

    home.signaling.resubscribe.side_effect = dead
    home.signaling.ensure_connected.reset_mock()
    assert _errors(await home.open_camera("screen")) == []
    assert home.signaling.ensure_connected.await_count == 2
    home.signaling.send_offer.assert_awaited_once()


# --- Rejecting ---------------------------------------------------------------------


async def test_reject_connects_first(hass, home, ws_rtc_offer):
    """The signaling connection opens on demand: after a restart it is closed."""
    order = []
    home.signaling.ensure_connected.side_effect = lambda: order.append("connect")
    home.signaling.send_terminate.side_effect = lambda **_kwargs: order.append("terminate")
    await home.push(ws_rtc_offer)

    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)

    assert order == ["connect", "terminate"]
    assert home.coordinator.active_call is None


async def test_a_failed_reject_says_so_and_keeps_the_ring(hass, home, ws_rtc_offer):
    home.signaling.send_terminate.side_effect = PyBticinoException("not connected")
    await home.push(ws_rtc_offer)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)

    assert home.ringing().state == "on"
    assert home.coordinator.active_call is not None


async def test_reject_leaves_a_conversation_alone(hass, home, ws_rtc_offer, ws_accepted_call):
    """Somebody is already talking to the visitor: there is no ring to reject."""
    await home.push(ws_rtc_offer)
    await home.push(_push(ws_accepted_call, SESSION_ID))
    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    home.signaling.send_terminate.assert_not_awaited()
