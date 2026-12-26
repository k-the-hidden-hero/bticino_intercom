"""Incoming SDP compatibility, based on the sanitized 2026-11-18 capture."""

import pytest

from custom_components.bticino_intercom.camera import BticinoWebRTCCamera

from .conftest import session_handler, set_call

SESSION = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\n"
DEVICE_VIDEO = (
    "m=video 9 UDP/TLS/RTP/SAVPF 96\r\na=mid:video0\r\na=setup:actpass\r\na=sendonly\r\na=rtpmap:96 H264/90000\r\n"
)
DEVICE_AUDIO = (
    "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=mid:audio1\r\na=setup:actpass\r\na=sendrecv\r\na=rtpmap:111 opus/48000/2\r\n"
)
BROWSER_AUDIO = DEVICE_AUDIO.replace("audio1", "0")
BROWSER_VIDEO = DEVICE_VIDEO.replace("video0", "1").replace("96", "102").replace("sendonly", "recvonly")
DEVICE_OFFER = SESSION + "a=group:BUNDLE video0 audio1\r\n" + DEVICE_VIDEO + DEVICE_AUDIO
BROWSER_OFFER = SESSION + "a=group:BUNDLE 0 1\r\n" + BROWSER_AUDIO + BROWSER_VIDEO


def test_incoming_media_order_mids_bundle_and_line_endings_match_browser():
    """Reordering alone leaves audio1/video0 where the browser expects 0/1."""
    answer, indexes = BticinoWebRTCCamera._align_incoming_sdp(DEVICE_OFFER, BROWSER_OFFER)
    assert answer == SESSION + "a=group:BUNDLE 0 1\r\n" + DEVICE_AUDIO.replace("audio1", "0") + DEVICE_VIDEO.replace(
        "video0", "1"
    )
    assert indexes == {0: 1, 1: 0}
    assert "\r\n\r\n" not in answer
    assert answer.endswith("\r\n")


def test_browser_sdp_is_aligned_to_device_offer_in_the_other_direction():
    answer, indexes = BticinoWebRTCCamera._align_incoming_sdp(BROWSER_OFFER, DEVICE_OFFER)
    assert answer == SESSION + "a=group:BUNDLE video0 audio1\r\n" + BROWSER_VIDEO.replace(
        "a=mid:1", "a=mid:video0"
    ) + BROWSER_AUDIO.replace("a=mid:0", "a=mid:audio1")
    assert indexes == {0: 1, 1: 0}


def test_matching_media_order_still_requires_mid_mapping():
    source = SESSION + "a=group:BUNDLE audio1 video0\r\n" + DEVICE_AUDIO + DEVICE_VIDEO
    answer, indexes = BticinoWebRTCCamera._align_incoming_sdp(source, BROWSER_OFFER)
    assert "a=mid:audio1" not in answer and "a=mid:video0" not in answer
    assert "a=group:BUNDLE 0 1\r\n" in answer
    assert indexes == {0: 0, 1: 1}


def test_audio_only_browser_offer_drops_device_video_and_its_bundle_reference():
    offer = SESSION + "a=group:BUNDLE 0\r\n" + BROWSER_AUDIO
    answer, indexes = BticinoWebRTCCamera._align_incoming_sdp(DEVICE_OFFER, offer)
    assert answer == SESSION + "a=group:BUNDLE 0\r\n" + DEVICE_AUDIO.replace("audio1", "0")
    assert indexes == {0: 1}


def test_missing_device_video_is_rejected_and_not_bundled_or_given_ice():
    answer, indexes = BticinoWebRTCCamera._align_incoming_sdp(
        SESSION + "a=group:BUNDLE audio1\r\n" + DEVICE_AUDIO, BROWSER_OFFER
    )
    assert "a=group:BUNDLE 0\r\n" in answer
    assert "m=video 0 UDP/TLS/RTP/SAVPF 102\r\nc=IN IP4 0.0.0.0\r\na=inactive\r\na=mid:1\r\n" in answer
    assert indexes == {0: 0}


def test_repeated_media_types_are_matched_by_mid_before_falling_back_to_type():
    source = SESSION + DEVICE_AUDIO.replace("audio1", "b") + DEVICE_AUDIO.replace("audio1", "a")
    target = SESSION + BROWSER_AUDIO.replace("a=mid:0", "a=mid:a") + BROWSER_AUDIO.replace("a=mid:0", "a=mid:b")
    answer, indexes = BticinoWebRTCCamera._align_incoming_sdp(source, target)
    assert indexes == {0: 1, 1: 0}
    assert answer.index("a=mid:a") < answer.index("a=mid:b")


def test_missing_source_mid_is_added_without_copying_a_bundle_the_browser_did_not_offer():
    source = DEVICE_OFFER.replace("a=mid:audio1\r\n", "")
    answer, indexes = BticinoWebRTCCamera._align_incoming_sdp(source, SESSION + BROWSER_AUDIO)
    assert "a=mid:0\r\n" in answer
    assert "a=group:BUNDLE" not in answer
    assert indexes == {0: 1}


@pytest.mark.parametrize("source,target", [(SESSION, BROWSER_OFFER), (DEVICE_OFFER, SESSION)])
def test_no_matching_media_is_reported_instead_of_returning_a_broken_answer(source, target):
    with pytest.raises(ValueError, match="matching media"):
        BticinoWebRTCCamera._align_incoming_sdp(source, target)


@pytest.fixture
async def incoming_camera(hass, mock_setup_entry):
    from unittest.mock import AsyncMock

    from .test_webrtc_camera import _get_webrtc_camera

    camera = _get_webrtc_camera(hass, mock_setup_entry)
    set_call(
        camera.coordinator,
        {
            "session_id": "ring-1",
            "tag_id": "tag-1",
            "correlation_id": "1234",
            "module_id": camera._module_id,
            "device_id": camera.coordinator.main_device_id,
            "sdp": DEVICE_OFFER,
        },
    )
    signaling = camera._signaling
    signaling.ensure_connected = AsyncMock()
    signaling.send_answer = AsyncMock(return_value={})
    signaling.send_player = AsyncMock(return_value={})
    camera.coordinator.incoming_call_event("ring-1").set()
    signaling.send_offer = AsyncMock(return_value="outgoing-1")
    signaling.send_candidate = AsyncMock()
    signaling.send_terminate = AsyncMock()
    yield camera, signaling
    if camera._viewer:
        camera.close_webrtc_session(camera._viewer.session_id)
    await hass.async_block_till_done()


async def test_incoming_exchange_uses_each_peers_mid_namespace_and_complementary_dtls_roles(incoming_camera):
    from homeassistant.components.camera.webrtc import WebRTCAnswer

    camera, signaling = incoming_camera
    messages = []
    await camera.async_handle_async_webrtc_offer(BROWSER_OFFER, "ha-1", messages.append)
    device_answer = signaling.send_answer.call_args.args[0]
    assert "a=group:BUNDLE video0 audio1\r\n" in device_answer
    assert device_answer.index("m=video") < device_answer.index("m=audio")
    assert device_answer.count("a=setup:active") == 2
    assert "a=setup:actpass" not in device_answer
    browser_answer = next(message.answer for message in messages if isinstance(message, WebRTCAnswer))
    assert "a=group:BUNDLE 0 1\r\n" in browser_answer
    assert browser_answer.index("m=audio") < browser_answer.index("m=video")
    assert "a=mid:audio1" not in browser_answer and "a=mid:video0" not in browser_answer
    assert browser_answer.count("a=setup:passive") == 2
    assert "a=setup:actpass" not in browser_answer
    signaling.send_offer.assert_not_awaited()


async def test_the_device_gets_only_the_formats_it_offered(incoming_camera):
    """After any other answer a BNC1 sends video that the browser cannot use."""
    camera, signaling = incoming_camera
    number_of_the_device = "a=rtpmap:96 H264/90000\r\na=extmap:1 urn:ietf:params:rtp-hdrext:toffset\r\n"
    offer = BROWSER_OFFER.replace("SAVPF 102", "SAVPF 102 96") + number_of_the_device
    await camera.async_handle_async_webrtc_offer(offer, "ha-1", lambda _message: None)

    video = signaling.send_answer.call_args.args[0].split("m=video", 1)[1].split("m=audio", 1)[0]
    assert video.startswith(" 9 UDP/TLS/RTP/SAVPF 96\r\n")
    assert "102" not in video
    assert "extmap" not in video


async def test_buffered_and_live_ice_use_the_bundle_transport_on_both_peers(incoming_camera):
    from homeassistant.components.camera.webrtc import WebRTCCandidate
    from webrtc_models import RTCIceCandidateInit

    camera, signaling = incoming_camera
    messages = []

    async def while_sending_answer(*_args, **_kwargs):
        await camera.async_on_webrtc_candidate(
            "ha-1", RTCIceCandidateInit(candidate="candidate:audio", sdp_m_line_index=0)
        )
        await camera.async_on_webrtc_candidate(
            "ha-1", RTCIceCandidateInit(candidate="candidate:video", sdp_m_line_index=1)
        )
        signaling.send_candidate.assert_not_awaited()
        return {}

    signaling.send_answer.side_effect = while_sending_answer
    await camera.async_handle_async_webrtc_offer(BROWSER_OFFER, "ha-1", messages.append)
    assert [(c.kwargs["candidate"], c.kwargs["sdp_m_line_index"]) for c in signaling.send_candidate.call_args_list] == [
        ("candidate:audio", 0),
        ("candidate:video", 0),
    ]
    assert all(c.kwargs["session_id"] == "ring-1" for c in signaling.send_candidate.call_args_list)
    await camera.async_on_webrtc_candidate("ha-1", RTCIceCandidateInit(candidate="candidate:later", sdp_m_line_index=0))
    assert signaling.send_candidate.call_args.kwargs["sdp_m_line_index"] == 0
    await session_handler(signaling.send_answer).on_candidate(
        "ring-1", {"candidate": "candidate:device-video", "sdp_m_line_index": 0}
    )
    await session_handler(signaling.send_answer).on_candidate(
        "ring-1", {"candidate": "candidate:device-audio", "sdpMLineIndex": 1}
    )
    remote = [m.candidate for m in messages if isinstance(m, WebRTCCandidate)]
    assert [(c.candidate, c.sdp_m_line_index) for c in remote] == [
        ("candidate:device-video", 0),
        ("candidate:device-audio", 0),
    ]


async def test_audio_only_answer_keeps_ice_on_the_omitted_videos_shared_transport(incoming_camera):
    from homeassistant.components.camera.webrtc import WebRTCCandidate
    from webrtc_models import RTCIceCandidateInit

    camera, signaling = incoming_camera
    messages = []
    await camera.async_handle_async_webrtc_offer(
        SESSION + "a=group:BUNDLE 0\r\n" + BROWSER_AUDIO, "ha-1", messages.append
    )
    await session_handler(signaling.send_answer).on_candidate(
        "ring-1", {"candidate": "shared-transport", "sdp_m_line_index": 0}
    )
    assert isinstance(messages[-1], WebRTCCandidate)
    assert messages[-1].candidate.sdp_m_line_index == 0
    await camera.async_on_webrtc_candidate("ha-1", RTCIceCandidateInit(candidate="ignored-section", sdp_m_line_index=1))
    signaling.send_candidate.assert_not_awaited()
    await session_handler(signaling.send_answer).on_candidate(
        "ring-1", {"candidate": "remote-audio", "sdp_m_line_index": 1}
    )
    assert messages[-1].candidate.sdp_m_line_index == 0
    count = len(messages)
    await session_handler(signaling.send_answer).on_candidate(
        "ring-1", {"candidate": "unknown-section", "sdp_m_line_index": 2}
    )
    assert len(messages) == count


async def test_a_later_outgoing_call_does_not_reuse_incoming_ice_mapping(incoming_camera, hass):
    from webrtc_models import RTCIceCandidateInit

    camera, signaling = incoming_camera
    await camera.async_handle_async_webrtc_offer(BROWSER_OFFER, "ha-1", [].append)
    assert camera._viewer.candidate_mlines == {0: 0, 1: 0}
    camera.close_webrtc_session("ha-1")
    assert camera._viewer is None
    await hass.async_block_till_done()
    await camera.async_handle_async_webrtc_offer(BROWSER_OFFER, "ha-2", [].append)
    await session_handler(signaling.send_offer).on_answer("outgoing-1", BROWSER_OFFER.replace("actpass", "active"))
    await camera.async_on_webrtc_candidate("ha-2", RTCIceCandidateInit(candidate="new-video", sdp_m_line_index=1))
    assert signaling.send_candidate.call_args.kwargs == {
        "candidate": "new-video",
        "sdp_m_line_index": 1,
        "session_id": "outgoing-1",
    }
