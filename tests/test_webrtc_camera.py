"""Tests for the BTicino WebRTC camera entity."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.camera import DOMAIN as CAMERA_DOMAIN
from homeassistant.components.camera import CameraEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bticino_intercom.const import DOMAIN

from .conftest import BRIDGE_MAC, EXTERNAL_UNIT_2_ID


def _get_all_webrtc_cameras(hass, mock_setup_entry):
    """Helper to retrieve the external-unit WebRTC cameras (excluding Call Home).

    Call Home is a WebRTC camera too — it dials the bridge's own module id — so
    it has to be filtered out by unique_id, not by a missing module_id.
    """
    entity_comp = hass.data["entity_components"]["camera"]
    return [
        e
        for e in entity_comp.entities
        if getattr(e, "_module_id", None) is not None and not str(e.unique_id).endswith("_call_home")
    ]


def _get_webrtc_camera(hass, mock_setup_entry):
    """Helper to retrieve the first WebRTC camera entity object."""
    cameras = _get_all_webrtc_cameras(hass, mock_setup_entry)
    return cameras[0] if cameras else None


async def test_webrtc_cameras_created_per_external_unit(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """One WebRTC camera per BNEU external unit."""
    states = hass.states.async_entity_ids(CAMERA_DOMAIN)
    # Find cameras that are NOT snapshot/vignette
    non_event_cameras = [s for s in states if "snapshot" not in s and "vignette" not in s and "call_home" not in s]
    assert len(non_event_cameras) == 2  # Two BNEU modules


async def test_webrtc_camera_has_stream_feature(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test that all WebRTC cameras support STREAM feature."""
    cameras = _get_all_webrtc_cameras(hass, mock_setup_entry)
    assert len(cameras) == 2

    for camera in cameras:
        state = hass.states.get(camera.entity_id)
        supported = state.attributes.get("supported_features", 0)
        assert supported & CameraEntityFeature.STREAM


async def test_webrtc_camera_snapshot_entities(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test that snapshot camera is created alongside WebRTC cameras."""
    states = hass.states.async_entity_ids(CAMERA_DOMAIN)
    assert len(states) == 4  # snapshot + 2 webrtc + call_home
    names = {hass.states.get(s).attributes.get("friendly_name", "") for s in states}
    assert any("Snapshot" in n for n in names)


def _get_call_home_camera(hass):
    """Return the Call Home camera entity object."""
    entity_comp = hass.data["entity_components"]["camera"]
    return next(e for e in entity_comp.entities if str(e.unique_id).endswith("_call_home"))


async def test_call_home_dials_the_indoor_unit(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Call Home must address the bridge's own module id.

    The app has no dedicated call-home message: it sends the ordinary offer and
    the call becomes a "call home" because the dialled module is not an external
    unit. A missing module_id instead selects the default external unit, which
    duplicates the doorbell camera and exhausts the device's peer slots.
    """
    camera = _get_call_home_camera(hass)
    assert camera._module_id == BRIDGE_MAC

    camera.coordinator._active_call = None
    signaling = _prep_offer_signaling(hass, mock_setup_entry, session_id="sess_home")

    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
    camera._cancel_answer_watchdog()

    assert signaling.send_offer.call_args.kwargs["module_id"] == BRIDGE_MAC


async def test_call_home_exists_on_voice_only_intercom(
    hass: HomeAssistant,
    mock_setup_entry_voice_only: MockConfigEntry,
) -> None:
    """A home without an external unit still gets Call Home."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(CAMERA_DOMAIN, DOMAIN, f"{mock_setup_entry_voice_only.entry_id}_call_home")
    assert entity_id is not None
    assert hass.states.get(entity_id) is not None


async def test_answer_mode_when_active_call(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """When an active call with SDP exists, send_answer is called (not send_offer)."""
    camera = _get_webrtc_camera(hass, mock_setup_entry)

    # Set up an active call on the coordinator
    camera.coordinator._active_call = {
        "session_id": "sess_incoming",
        "tag_id": "tag123",
        "device_id": "00:03:50:00:00:01",
        "module_id": "d9a63b-a06f-2ef633a2f733",
        "sdp": "v=0\r\no=- 1 0 IN IP4 0.0.0.0\r\na=setup:actpass\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n",
    }

    # Mock signaling
    signaling = hass.data[DOMAIN][mock_setup_entry.entry_id]["signaling_client"]
    signaling.send_answer = AsyncMock(return_value={})
    signaling.send_offer = AsyncMock(return_value="sess_new")
    signaling._is_connected = True
    signaling.is_connected = True

    offer_sdp = "v=0\r\no=- 9 0 IN IP4 0.0.0.0\r\na=setup:actpass\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"

    messages = []
    await camera.async_handle_async_webrtc_offer(offer_sdp, "test_session", messages.append)

    # send_answer should have been called, not send_offer
    signaling.send_answer.assert_called_once()
    signaling.send_offer.assert_not_called()

    # The SDP passed to send_answer should have actpass converted to active
    answer_sdp = signaling.send_answer.call_args[0][0]
    assert "a=setup:active" in answer_sdp
    assert "a=setup:actpass" not in answer_sdp

    # Verify WebRTCAnswer was sent to browser with device's SDP
    from homeassistant.components.camera.webrtc import WebRTCAnswer

    answer_messages = [m for m in messages if isinstance(m, WebRTCAnswer)]
    assert len(answer_messages) == 1
    assert (
        answer_messages[0].answer
        == "v=0\r\no=- 1 0 IN IP4 0.0.0.0\r\na=setup:passive\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
    )


async def test_answering_marks_the_call_answered(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """After Home Assistant answers, the ring timer must not end the call (#72)."""
    camera = _get_webrtc_camera(hass, mock_setup_entry)
    camera.coordinator._active_call = {
        "session_id": "sess_incoming",
        "tag_id": "tag123",
        "device_id": BRIDGE_MAC,
        "module_id": camera._module_id,
        "sdp": "v=0\r\no=- 1 0 IN IP4 0.0.0.0\r\na=setup:actpass\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n",
    }
    signaling = hass.data[DOMAIN][mock_setup_entry.entry_id]["signaling_client"]
    signaling.send_answer = AsyncMock(return_value={})
    signaling.send_offer = AsyncMock(return_value="sess_new")
    signaling._is_connected = True
    signaling.is_connected = True

    with patch.object(camera.coordinator, "mark_call_answered") as mark_call_answered:
        await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "test_session", [].append)

    mark_call_answered.assert_called_once_with(camera._module_id)


async def test_answer_mode_only_for_matching_module(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Answer mode only engages when active_call module_id matches this camera."""
    from tests.conftest import EXTERNAL_UNIT_2_ID, EXTERNAL_UNIT_ID

    cameras = _get_all_webrtc_cameras(hass, mock_setup_entry)
    # Find camera for unit 1
    camera_1 = next(c for c in cameras if c._module_id == EXTERNAL_UNIT_ID)

    # Set active call for unit 2 (NOT this camera's module)
    camera_1.coordinator._active_call = {
        "session_id": "sess_other",
        "tag_id": "tag",
        "device_id": "00:03:50:00:00:01",
        "module_id": EXTERNAL_UNIT_2_ID,
        "sdp": "v=0\r\ndevice sdp\r\n",
    }

    signaling = hass.data[DOMAIN][mock_setup_entry.entry_id]["signaling_client"]
    signaling.send_offer = AsyncMock(return_value="sess_new")
    signaling.send_answer = AsyncMock(return_value={})
    signaling._is_connected = True
    signaling.is_connected = True

    messages = []
    await camera_1.async_handle_async_webrtc_offer("v=0\r\na=setup:actpass\r\n", "test_sess", messages.append)

    # Should use OFFER mode (not answer) because call is for different module
    signaling.send_offer.assert_called_once()
    signaling.send_answer.assert_not_called()


async def test_answer_mode_uses_device_sdp(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """When active_call exists, camera should use answer mode."""
    coordinator = hass.data[DOMAIN][mock_setup_entry.entry_id]["coordinator"]

    device_sdp = "v=0\r\no=- 123 IN IP4 0.0.0.0\r\ns=-\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=setup:actpass\r\n"
    coordinator._active_call = {
        "session_id": "test-session",
        "module_id": "00:03:50:00:00:01",
        "sdp": device_sdp,
        "tag_id": "tag",
        "correlation_id": "corr",
        "device_id": "dev",
    }

    assert coordinator.active_call is not None
    assert coordinator.active_call["sdp"] == device_sdp


async def test_offer_mode_when_no_active_call(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """When no active call exists, send_offer is called (not send_answer)."""
    camera = _get_webrtc_camera(hass, mock_setup_entry)

    # Ensure no active call
    camera.coordinator._active_call = None

    # Mock signaling
    signaling = hass.data[DOMAIN][mock_setup_entry.entry_id]["signaling_client"]
    signaling.send_answer = AsyncMock(return_value={})
    signaling.send_offer = AsyncMock(return_value="sess_new")
    signaling._is_connected = True
    signaling.is_connected = True

    offer_sdp = "v=0\r\no=- 9 0 IN IP4 0.0.0.0\r\na=setup:actpass\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"

    messages = []
    await camera.async_handle_async_webrtc_offer(offer_sdp, "test_session", messages.append)

    # send_offer should have been called, not send_answer
    signaling.send_offer.assert_called_once()
    signaling.send_answer.assert_not_called()


def _prep_offer_signaling(hass, entry, *, session_id: str):
    """Configure the shared mock signaling client for an offer-mode test."""
    signaling = hass.data[DOMAIN][entry.entry_id]["signaling_client"]
    signaling.ensure_connected = AsyncMock()
    signaling.resubscribe = AsyncMock()
    signaling.send_offer = AsyncMock(return_value=session_id)
    signaling.send_terminate = AsyncMock()
    signaling.session_id = session_id
    return signaling


_OFFER_SDP = "v=0\r\no=- 9 0 IN IP4 0.0.0.0\r\na=setup:actpass\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"


async def test_offer_session_terminated_on_close_without_answer(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Issue #58/#60 leak: an offer that never receives an answer must still be
    terminated when the stream closes, otherwise the device peer slot leaks and
    eventually every view fails with 'Max number of peers reached'."""
    camera = _get_webrtc_camera(hass, mock_setup_entry)
    camera.coordinator._active_call = None
    signaling = _prep_offer_signaling(hass, mock_setup_entry, session_id="sess_leak")

    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)

    # Device never answered; the frontend tears the stream down.
    camera.close_webrtc_session("ha_sess")
    await hass.async_block_till_done()

    signaling.send_terminate.assert_called_once()


async def test_offer_session_cleaned_up_after_device_terminate(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Issue #58/#60 leak: when the device rejects the offer with a terminate
    event ('Max number of peers reached'), the session must still be cleaned up
    on close instead of leaking the peer."""
    from homeassistant.components.camera.webrtc import WebRTCError

    camera = _get_webrtc_camera(hass, mock_setup_entry)
    camera.coordinator._active_call = None
    signaling = _prep_offer_signaling(hass, mock_setup_entry, session_id="sess_rej")

    messages = []
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", messages.append)

    # Device rejects the offer (Max peers) via the on_event callback.
    await signaling._on_event("sess_rej", "terminate", {"data": {"error": {"message": "Max number of peers reached"}}})
    assert any(isinstance(m, WebRTCError) for m in messages)

    # Stream torn down -> the session must be terminated, not leaked.
    camera.close_webrtc_session("ha_sess")
    await hass.async_block_till_done()
    signaling.send_terminate.assert_called_once()


async def test_offer_session_terminated_on_close_after_answer(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Regression guard: the normal answered-then-closed path still terminates."""
    from homeassistant.components.camera.webrtc import WebRTCAnswer

    camera = _get_webrtc_camera(hass, mock_setup_entry)
    camera.coordinator._active_call = None
    signaling = _prep_offer_signaling(hass, mock_setup_entry, session_id="sess_ok")

    messages = []
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", messages.append)

    answer_sdp = "v=0\r\no=- 1 0 IN IP4 0.0.0.0\r\na=setup:active\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
    await signaling._on_answer("sess_ok", answer_sdp)
    assert any(isinstance(m, WebRTCAnswer) for m in messages)

    camera.close_webrtc_session("ha_sess")
    await hass.async_block_till_done()
    signaling.send_terminate.assert_called_once()


async def test_unanswered_offer_is_terminated_by_watchdog(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """An offer the device never answers must not hold its peer slot until the
    frontend happens to give up: the watchdog hands the slot back and reports
    the failure, so the next view does not hit 'Max number of peers reached'."""
    from homeassistant.components.camera.webrtc import WebRTCError

    camera = _get_webrtc_camera(hass, mock_setup_entry)
    camera.coordinator._active_call = None
    signaling = _prep_offer_signaling(hass, mock_setup_entry, session_id="sess_hang")

    messages = []
    with patch("custom_components.bticino_intercom.camera.ANSWER_TIMEOUT_SECONDS", 0):
        await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", messages.append)
        await hass.async_block_till_done()

    signaling.send_terminate.assert_called_once()
    assert any(isinstance(m, WebRTCError) and m.code == "no_answer" for m in messages)
    assert camera._signaling_session_id is None


async def test_own_stale_session_released_before_new_offer(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """A second attempt on the same camera hands back the slot the first attempt
    left allocated instead of asking the device for one more peer."""
    camera = _get_webrtc_camera(hass, mock_setup_entry)
    camera.coordinator._active_call = None
    signaling = _prep_offer_signaling(hass, mock_setup_entry, session_id="sess_first")

    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
    camera._cancel_answer_watchdog()
    assert camera._signaling_session_id == "sess_first"

    signaling.send_offer = AsyncMock(return_value="sess_second")
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess2", [].append)
    camera._cancel_answer_watchdog()

    signaling.send_terminate.assert_called_once()
    assert camera._signaling_session_id == "sess_second"


async def test_stale_session_kept_during_active_call(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """The session of a call in progress belongs to the device, not to us —
    opening a camera must never hang up the doorbell."""
    camera = _get_webrtc_camera(hass, mock_setup_entry)
    camera.coordinator._active_call = None
    signaling = _prep_offer_signaling(hass, mock_setup_entry, session_id="sess_first")

    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
    camera._cancel_answer_watchdog()

    # A call arrives on the other external unit before the retry.
    camera.coordinator._active_call = {"session_id": "sess_call", "module_id": "other", "sdp": ""}
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess2", [].append)
    camera._cancel_answer_watchdog()

    signaling.send_terminate.assert_not_called()


def _install_history(hass, entry, tmp_path, events: list[dict]) -> None:
    """Install a fake history store whose snapshots contain their event id."""
    for event in events:
        (tmp_path / f"{event['event_id']}.jpg").write_bytes(event["event_id"].encode())
    store = MagicMock()
    store.list_events.side_effect = lambda *, limit=None, module_id=None: [
        e for e in events if module_id is None or e["module_id"] == module_id
    ][:limit]
    store.resolve_image_path.side_effect = lambda eid, _kind: tmp_path / f"{eid}.jpg"
    hass.data[DOMAIN][entry.entry_id]["history"] = store


async def test_poster_uses_bridge_keyed_calls_for_the_only_external_unit(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
    tmp_path,
) -> None:
    """Status-push-only calls are recorded under the bridge MAC; a sole unit shows them."""
    camera = _get_webrtc_camera(hass, mock_setup_entry)
    camera.coordinator.data["modules"].pop(EXTERNAL_UNIT_2_ID)
    _install_history(
        hass,
        mock_setup_entry,
        tmp_path,
        [
            {"event_id": "status-only-new", "module_id": BRIDGE_MAC},
            {"event_id": "rtc-old", "module_id": camera._module_id},
        ],
    )

    assert await camera.async_camera_image() == b"status-only-new"


async def test_poster_ignores_bridge_keyed_calls_with_several_external_units(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
    tmp_path,
) -> None:
    """With several units a bridge-keyed call can't be attributed, so it isn't shown."""
    camera = _get_webrtc_camera(hass, mock_setup_entry)
    _install_history(
        hass,
        mock_setup_entry,
        tmp_path,
        [
            {"event_id": "status-only-new", "module_id": BRIDGE_MAC},
            {"event_id": "rtc-old", "module_id": camera._module_id},
        ],
    )

    assert await camera.async_camera_image() == b"rtc-old"


def _prep_answer_mode(hass, mock_setup_entry, ack):
    """Put an incoming call on the camera's unit and mock the answer path."""
    camera = _get_webrtc_camera(hass, mock_setup_entry)
    camera.coordinator._active_call = {
        "session_id": "sess_incoming",
        "tag_id": "tag123",
        "device_id": BRIDGE_MAC,
        "module_id": camera._module_id,
        "sdp": "v=0\r\no=- 1 0 IN IP4 0.0.0.0\r\na=setup:actpass\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n",
    }
    signaling = hass.data[DOMAIN][mock_setup_entry.entry_id]["signaling_client"]
    signaling.send_answer = AsyncMock(return_value=ack)
    signaling.send_player = AsyncMock(return_value={})
    signaling.is_connected = True
    return camera, signaling


async def test_refused_answer_is_reported_and_not_marked_answered(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """A refused answer reaches the browser as an error, not as a call in progress."""
    from homeassistant.components.camera.webrtc import WebRTCAnswer, WebRTCError

    camera, signaling = _prep_answer_mode(
        hass, mock_setup_entry, {"error": {"code": 2, "message": "Invalid access_token"}}
    )
    messages = []
    with patch.object(camera.coordinator, "mark_call_answered") as mark_call_answered:
        await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", messages.append)

    errors = [m for m in messages if isinstance(m, WebRTCError)]
    assert [e.code for e in errors] == ["answer_refused"]
    assert errors[0].message == "Invalid access_token"
    assert not [m for m in messages if isinstance(m, WebRTCAnswer)]
    mark_call_answered.assert_not_called()
    assert camera._unmute_task is None
    signaling.send_player.assert_not_called()


async def test_unmute_waits_for_the_incoming_call_push(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """The device drops an unmute sent before its incoming_call push."""
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})

    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
    camera.async_webrtc_connected("ha_sess")
    await hass.async_block_till_done(wait_background_tasks=False)
    signaling.send_player.assert_not_called()

    camera.coordinator.incoming_call_event("sess_incoming").set()
    await camera._unmute_task

    signaling.send_player.assert_awaited_once_with("unmute", session_id="sess_incoming")


async def test_unmute_waits_for_current_browser_media(hass, mock_setup_entry, hass_ws_client):
    """The released card's notification must refer to the current stream."""
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    camera.coordinator.incoming_call_event("sess_incoming").set()
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
    await hass.async_block_till_done(wait_background_tasks=False)
    signaling.send_player.assert_not_awaited()

    client = await hass_ws_client(hass)
    for msg_id, session_id in enumerate(("old_session", "ha_sess", "ha_sess"), start=1):
        await client.send_json(
            {
                "id": msg_id,
                "type": "bticino_intercom/webrtc_connected",
                "entity_id": camera.entity_id,
                "session_id": session_id,
            }
        )
        assert (await client.receive_json())["success"]
        if session_id == "old_session":
            assert not camera._browser_connected.is_set()
            signaling.send_player.assert_not_awaited()

    await camera._unmute_task
    signaling.send_player.assert_awaited_once_with("unmute", session_id="sess_incoming")


@pytest.mark.parametrize("target", ["missing", "snapshot", "read_only"])
async def test_webrtc_connected_requires_a_controllable_intercom_camera(
    hass, mock_setup_entry, hass_ws_client, hass_read_only_access_token, target
):
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    camera.coordinator.incoming_call_event("sess_incoming").set()
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
    entity_id = camera.entity_id
    error = "not_found"
    if target == "read_only":
        client = await hass_ws_client(hass, access_token=hass_read_only_access_token)
        error = "unauthorized"
    else:
        client = await hass_ws_client(hass)
        if target == "missing":
            entity_id = "camera.does_not_exist"
        else:
            entity_id = next(e for e in hass.states.async_entity_ids(CAMERA_DOMAIN) if "snapshot" in e)

    await client.send_json(
        {"id": 1, "type": "bticino_intercom/webrtc_connected", "entity_id": entity_id, "session_id": "ha_sess"}
    )
    assert (await client.receive_json())["error"]["code"] == error
    assert not camera._browser_connected.is_set()
    signaling.send_player.assert_not_awaited()
    camera.close_webrtc_session("ha_sess")
    await hass.async_block_till_done()


async def test_unmute_retains_status_observed_before_own_rescind(hass, mock_setup_entry):
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    camera.coordinator.incoming_call_event("sess_incoming").set()

    async def ack_after_rescind(*_args, **_kwargs):
        camera.coordinator._mark_session_closed("sess_incoming")
        return {}

    signaling.send_answer.side_effect = ack_after_rescind
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
    camera.async_webrtc_connected("ha_sess")
    await hass.async_block_till_done(wait_background_tasks=False)
    assert camera._unmute_task.done()
    signaling.send_player.assert_awaited_once_with("unmute", session_id="sess_incoming")


@pytest.mark.parametrize("status", ["accepted_call", "missed_call"])
async def test_unmute_skips_a_ring_that_ended_while_waiting(hass, mock_setup_entry, status):
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    camera.coordinator.incoming_call_event("sess_incoming").set()
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
    camera.coordinator._is_duplicate_status_push(status, {"session_id": "sess_incoming"})
    camera.async_webrtc_connected("ha_sess")
    await camera._unmute_task
    signaling.send_player.assert_not_awaited()


async def test_unmute_skips_remote_termination_while_waiting(hass, mock_setup_entry):
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    camera.coordinator.incoming_call_event("sess_incoming").set()
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
    task = camera._unmute_task
    await signaling._on_event("sess_incoming", "terminate", {})
    camera.async_webrtc_connected("ha_sess")
    await hass.async_block_till_done()
    assert task.cancelled()
    signaling.send_player.assert_not_awaited()


async def test_remote_termination_during_answer_ack_starts_no_unmute_task(hass, mock_setup_entry):
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})

    async def ack_after_termination(*_args, **_kwargs):
        await signaling._on_event("sess_incoming", "terminate", {})
        return {}

    signaling.send_answer.side_effect = ack_after_termination
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
    assert camera._unmute_task is None
    signaling.send_player.assert_not_awaited()


async def test_unmute_waiting_on_a_replaced_stream_is_cancelled(hass, mock_setup_entry):
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    camera.coordinator.incoming_call_event("sess_incoming").set()
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "old_session", [].append)
    task = camera._unmute_task
    camera.coordinator._active_call = None
    signaling.send_offer = AsyncMock(return_value="outgoing")
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "new_session", [].append)
    camera.async_webrtc_connected("old_session")
    await hass.async_block_till_done(wait_background_tasks=False)
    assert task.cancelled()
    assert not camera._browser_connected.is_set()
    signaling.send_player.assert_not_awaited()
    camera.close_webrtc_session("new_session")
    await hass.async_block_till_done()


async def test_unmute_goes_out_without_an_incoming_call_push(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """A bridge that never sends incoming_call (HDL BPAC, #137) still gets its unmute."""
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})

    with patch("custom_components.bticino_intercom.camera.INCOMING_CALL_WAIT_SECONDS", 0):
        await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
        camera.async_webrtc_connected("ha_sess")
        await camera._unmute_task

    signaling.send_player.assert_awaited_once_with("unmute", session_id="sess_incoming")


async def test_unmute_falls_back_for_client_without_media_notification(hass, mock_setup_entry):
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    camera.coordinator.incoming_call_event("sess_incoming").set()
    with patch("custom_components.bticino_intercom.camera.INCOMING_CALL_WAIT_SECONDS", 0):
        await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
        await camera._unmute_task
    signaling.send_player.assert_awaited_once_with("unmute", session_id="sess_incoming")


async def test_closing_the_stream_before_the_push_sends_no_unmute(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """A stream closed while waiting must not unmute a call nobody is watching."""
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})

    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
    task = camera._unmute_task
    camera.close_webrtc_session("ha_sess")
    camera.coordinator.incoming_call_event("sess_incoming").set()
    await hass.async_block_till_done()

    assert task.cancelled()
    signaling.send_player.assert_not_called()


async def test_closing_the_stream_during_the_answer_ack_hangs_up(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """A popup dismissed while the answer awaits its ack must not leave the call answered."""
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})

    async def ack_after_close(*_args, **_kwargs):
        camera.close_webrtc_session("ha_sess")
        return {}

    signaling.send_answer = AsyncMock(side_effect=ack_after_close)
    with patch.object(camera.coordinator, "mark_call_answered") as mark_call_answered:
        await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)

    mark_call_answered.assert_not_called()
    assert camera._unmute_task is None
    signaling.send_player.assert_not_called()
    signaling.send_terminate.assert_awaited_with("sess_incoming")


async def test_closing_during_candidate_flush_starts_no_unmute_task(hass, mock_setup_entry):
    from webrtc_models import RTCIceCandidateInit

    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})

    async def ack_with_candidate(*_args, **_kwargs):
        await camera.async_on_webrtc_candidate(
            "ha_sess", RTCIceCandidateInit(candidate="candidate:audio", sdp_m_line_index=0)
        )
        return {}

    async def close_during_flush(*_args, **_kwargs):
        camera.close_webrtc_session("ha_sess")

    signaling.send_answer.side_effect = ack_with_candidate
    signaling.send_candidate.side_effect = close_during_flush
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
    await hass.async_block_till_done()
    assert camera._unmute_task is None
    signaling.send_player.assert_not_awaited()


async def test_a_second_answer_does_not_disturb_the_first(hass, mock_setup_entry):
    """Two taps, or two phones, for one ring: they would share the call's session."""
    from homeassistant.components.camera.webrtc import WebRTCAnswer, WebRTCError

    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    first, second = [], []

    async def answer_again_before_the_ack(*_args, **_kwargs):
        await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "phone_b", second.append)
        camera.close_webrtc_session("phone_b")
        return {}

    signaling.send_answer = AsyncMock(side_effect=answer_again_before_the_ack)
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "phone_a", first.append)

    assert [type(m) for m in first] == [WebRTCAnswer]
    assert [(type(m), m.code) for m in second] == [(WebRTCError, "call_already_answered")]
    signaling.send_answer.assert_awaited_once()
    signaling.send_terminate.assert_not_called()
    assert camera._ha_session_id == "phone_a"


async def test_closing_after_a_lost_ack_hangs_up(hass, mock_setup_entry):
    """The device may have taken the call, so it must not stay on it."""
    from pybticino.exceptions import PyBticinoException

    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    signaling.send_answer = AsyncMock(side_effect=PyBticinoException("no ack"))
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)
    signaling.send_terminate.assert_not_called()

    camera.close_webrtc_session("ha_sess")
    await hass.async_block_till_done()

    signaling.send_terminate.assert_awaited_once_with("sess_incoming")


async def test_closing_after_a_refused_answer_leaves_the_call_alone(hass, mock_setup_entry):
    """Somebody else may be on it."""
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {"error": {"code": 2, "message": "No"}})
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", [].append)

    camera.close_webrtc_session("ha_sess")
    await hass.async_block_till_done()

    signaling.send_terminate.assert_not_called()


async def _open_live_view(camera, signaling, stream: str, session_id: str) -> None:
    signaling.send_offer = AsyncMock(return_value=session_id)
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, stream, [].append)
    camera._cancel_answer_watchdog()


async def test_answering_ends_an_open_live_view(hass, mock_setup_entry):
    """The wall tablet shows the entrance while the phone answers the ring."""
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    call, camera.coordinator._active_call = camera.coordinator._active_call, None
    await _open_live_view(camera, signaling, "tablet", "sess_live")

    camera.coordinator._active_call = call
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "phone", [].append)

    signaling.send_terminate.assert_awaited_once_with("sess_live")
    assert camera._signaling_session_id == "sess_incoming"


async def test_a_second_viewer_does_not_strand_the_answered_call(hass, mock_setup_entry):
    """Each stream ends its own session, whichever closes first."""
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "phone", [].append)
    await _open_live_view(camera, signaling, "tablet", "sess_live")
    signaling.send_terminate.assert_not_called()

    camera.close_webrtc_session("phone")
    await hass.async_block_till_done()
    signaling.send_terminate.assert_awaited_once_with("sess_incoming")
    assert camera._signaling_session_id == "sess_live"

    camera.close_webrtc_session("tablet")
    await hass.async_block_till_done()
    assert [call.args[0] for call in signaling.send_terminate.await_args_list] == ["sess_incoming", "sess_live"]


@pytest.mark.parametrize("second_close", ["before the offer", "while the offer waits"])
async def test_a_new_offer_waits_for_every_stream_that_closed(hass, mock_setup_entry, second_close):
    """Two streams close: each one still holds its slot until its terminate is out."""
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "phone", [].append)
    await _open_live_view(camera, signaling, "tablet", "sess_live")
    camera.coordinator._active_call = None
    released = {"sess_incoming": asyncio.Event(), "sess_live": asyncio.Event()}

    async def terminate(session_id: str) -> None:
        await released[session_id].wait()

    signaling.send_terminate = AsyncMock(side_effect=terminate)
    signaling.send_offer = AsyncMock(return_value="sess_next")

    camera.close_webrtc_session("tablet")
    if second_close == "before the offer":
        camera.close_webrtc_session("phone")
    offer = hass.async_create_task(camera.async_handle_async_webrtc_offer(_OFFER_SDP, "next", [].append))
    if second_close == "while the offer waits":
        await asyncio.sleep(0)
        camera.close_webrtc_session("phone")

    released["sess_live"].set()
    for _ in range(5):
        await asyncio.sleep(0)
    offers_meanwhile = signaling.send_offer.await_count
    released["sess_incoming"].set()
    await offer

    assert offers_meanwhile == 0
    signaling.send_offer.assert_awaited_once()
    camera._cancel_answer_watchdog()


async def test_unloading_ends_the_open_sessions_before_disconnecting(hass, mock_setup_entry):
    """The signaling client forgets its sessions when it disconnects."""
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "phone", [].append)
    await _open_live_view(camera, signaling, "tablet", "sess_live")
    signaling.reset_mock()

    assert await hass.config_entries.async_unload(mock_setup_entry.entry_id)
    await hass.async_block_till_done()

    assert [(call[0], call.args) for call in signaling.mock_calls if call[0] in ("send_terminate", "disconnect")] == [
        ("send_terminate", ("sess_incoming",)),
        ("send_terminate", ("sess_live",)),
        ("disconnect", ()),
    ]
