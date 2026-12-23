"""Regression tests for token rejection while answering an incoming call."""

import json
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.camera.webrtc import WebRTCAnswer, WebRTCError
from pybticino.signaling import SignalingClient
from webrtc_models import RTCIceCandidateInit
from websockets.protocol import State

from .test_webrtc_camera import _OFFER_SDP, _prep_answer_mode

_TOKEN_REFUSAL = {"error": {"code": 2, "message": "Invalid access_token"}}
_OTHER_REFUSAL = {"error": {"code": 13, "message": "Other error"}}


async def test_retry_renews_subscription_and_preserves_sessions(hass, mock_setup_entry):
    """Use the released SDK's actual answer and subscribe ack handling."""
    camera, _ = _prep_answer_mode(hass, mock_setup_entry, {})
    auth = AsyncMock()
    auth.get_access_token.side_effect = ["old-token", "new-token"]
    signaling = SignalingClient(auth)
    signaling.set_session_from_push("sess_incoming", "tag123", "123", "bridge")
    signaling.set_session_from_push("other_session", "other-tag", "456", "bridge")
    signaling._is_connected = True
    signaling._websocket = AsyncMock()
    signaling._websocket.state = State.OPEN
    camera._signaling = signaling
    sent = []
    messages = []

    async def send(payload):
        message = json.loads(payload)
        sent.append(message)
        if message["action"] == "subscribe":
            await signaling._handle_ack({"correlation_id": "0", "status": "ok"})
        elif message["data"]["type"] == "answer":
            assert not camera._session_ready
            assert not messages
            assert camera._unmute_task is None
            await camera.async_on_webrtc_candidate(
                "ha_sess", RTCIceCandidateInit(candidate="candidate:audio", sdp_m_line_index=0)
            )
            ack = {"correlation_id": "123", "status": "ok"}
            if len(sent) == 2:
                ack.update(status="error", **_TOKEN_REFUSAL)
            await signaling._handle_ack(ack)

    signaling._websocket.send.side_effect = send
    with patch.object(camera.coordinator, "mark_call_answered") as mark_answered:
        await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", messages.append)
        mark_answered.assert_called_once_with(camera._module_id)

    assert [message.get("data", {}).get("type", message["action"]) for message in sent] == [
        "subscribe",
        "answer",
        "subscribe",
        "answer",
        "candidate",
        "candidate",
    ]
    assert sent[0]["access_token"] == "old-token"
    assert sent[2]["access_token"] == "new-token"
    assert sent[1] == sent[3]
    assert signaling._sessions["sess_incoming"].tag_id == "tag123"
    assert signaling._sessions["other_session"].tag_id == "other-tag"
    assert camera._session_ready
    assert len(messages) == 1 and isinstance(messages[0], WebRTCAnswer)
    camera.close_webrtc_session("ha_sess")
    await hass.async_block_till_done()


@pytest.mark.parametrize("acks", [[_OTHER_REFUSAL], [_TOKEN_REFUSAL, _TOKEN_REFUSAL], [_TOKEN_REFUSAL, _OTHER_REFUSAL]])
async def test_refused_answer_does_not_retry_other_errors_or_retry_twice(hass, mock_setup_entry, acks):
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    signaling.send_answer.side_effect = acks
    messages = []
    with patch.object(camera.coordinator, "mark_call_answered") as mark_answered:
        await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", messages.append)
        mark_answered.assert_not_called()
    assert signaling.send_answer.await_count == len(acks)
    assert signaling.resubscribe.await_count == len(acks)
    assert len(messages) == 1 and isinstance(messages[0], WebRTCError)
    assert messages[0].code == "answer_refused"
    assert messages[0].message == acks[-1]["error"]["message"]
    assert not camera._session_ready
    assert camera._unmute_task is None
    signaling.send_candidate.assert_not_awaited()
    signaling.send_player.assert_not_awaited()


@pytest.mark.parametrize("during", ["answer", "resubscribe"])
@pytest.mark.parametrize("change", ["closed", "replaced", "superseded", "terminate"])
async def test_no_retry_after_ring_or_browser_changes(hass, mock_setup_entry, during, change):
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, _TOKEN_REFUSAL)
    call = camera.coordinator.active_call
    messages = []

    async def change_state():
        if change == "closed":
            camera.coordinator._active_call = None
        elif change == "replaced":
            camera.coordinator._active_call = {**call, "session_id": "new_ring"}
        elif change == "superseded":
            camera.close_webrtc_session("ha_sess")
        else:
            await signaling._on_event("sess_incoming", "terminate", {})

    async def refuse(*args, **kwargs):
        if during == "answer":
            await change_state()
        return _TOKEN_REFUSAL

    async def resubscribe():
        if during == "resubscribe" and signaling.resubscribe.await_count == 2:
            await change_state()

    signaling.send_answer.side_effect = refuse
    signaling.resubscribe.side_effect = resubscribe
    with patch.object(camera.coordinator, "mark_call_answered") as mark_answered:
        await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", messages.append)
        mark_answered.assert_not_called()
    signaling.send_answer.assert_awaited_once()
    assert signaling.resubscribe.await_count == (1 if during == "answer" else 2)
    assert [message.code for message in messages] == (
        [] if change == "superseded" else ["terminate" if change == "terminate" else "call_ended"]
    )
    assert camera._unmute_task is None
    assert not camera._session_ready


@pytest.mark.parametrize("change", ["rescind_push", "replaced", "terminate", "closed"])
async def test_ring_changes_while_waiting_for_retry_ack(hass, mock_setup_entry, change):
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, {})
    call = camera.coordinator.active_call
    messages = []

    async def answer(*args, **kwargs):
        if signaling.send_answer.await_count == 1:
            return _TOKEN_REFUSAL
        if change == "rescind_push":
            camera.coordinator._active_call = None
        elif change == "replaced":
            camera.coordinator._active_call = {**call, "session_id": "new_ring"}
        elif change == "terminate":
            await signaling._on_event("sess_incoming", "terminate", {})
        else:
            camera.close_webrtc_session("ha_sess")
        return {}

    signaling.send_answer.side_effect = answer
    with patch.object(camera.coordinator, "mark_call_answered") as mark_answered:
        await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", messages.append)
        if change == "rescind_push":
            mark_answered.assert_called_once_with(camera._module_id)
        else:
            mark_answered.assert_not_called()
    assert signaling.send_answer.await_count == 2
    if change == "rescind_push":
        assert len(messages) == 1 and isinstance(messages[0], WebRTCAnswer)
        camera.close_webrtc_session("ha_sess")
        await hass.async_block_till_done()
    else:
        assert [message.code for message in messages] == (
            [] if change == "closed" else ["terminate" if change == "terminate" else "call_ended"]
        )
        assert camera._unmute_task is None
        assert not camera._session_ready
        if change in ("closed", "replaced"):
            signaling.send_terminate.assert_awaited_once_with("sess_incoming")


@pytest.mark.parametrize("during", ["answer", "resubscribe"])
@pytest.mark.parametrize("closed", [False, True])
async def test_failed_answer_or_token_renewal_is_not_retried(hass, mock_setup_entry, during, closed):
    camera, signaling = _prep_answer_mode(hass, mock_setup_entry, _TOKEN_REFUSAL)
    messages = []

    async def fail():
        if closed:
            camera.close_webrtc_session("ha_sess")
        raise TimeoutError("No ack received")

    async def answer(*args, **kwargs):
        if during == "answer":
            await fail()
        return _TOKEN_REFUSAL

    async def resubscribe():
        if during == "resubscribe" and signaling.resubscribe.await_count == 2:
            await fail()

    signaling.send_answer.side_effect = answer
    signaling.resubscribe.side_effect = resubscribe
    await camera.async_handle_async_webrtc_offer(_OFFER_SDP, "ha_sess", messages.append)
    signaling.send_answer.assert_awaited_once()
    assert signaling.resubscribe.await_count == (1 if during == "answer" else 2)
    assert [message.code for message in messages] == ([] if closed else ["offer_failed"])
    assert not camera._session_ready
    assert camera._unmute_task is None
