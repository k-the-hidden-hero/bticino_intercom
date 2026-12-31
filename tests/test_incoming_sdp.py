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


UNBUNDLED_AUDIO = (
    "m=audio 14250 UDP/TLS/RTP/SAVPF 0 8 101\r\n"
    "c=IN IP4 192.0.2.10\r\n"
    "a=ice-ufrag:audu\r\n"
    "a=ice-pwd:audiopassword1234567890ab\r\n"
    "a=fingerprint:sha-256 00:11:22:33:44:55:66:77:88:99:AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99:AA:BB:CC:DD:EE:FF\r\n"
    "a=mid:0\r\n"
    "a=setup:actpass\r\n"
    "a=sendrecv\r\n"
    "a=rtcp-mux\r\n"
    "a=rtpmap:0 PCMU/8000\r\n"
    "a=rtpmap:8 PCMA/8000\r\n"
    "a=rtpmap:101 telephone-event/8000\r\n"
    "a=candidate:1 1 udp 2113937151 192.0.2.10 14250 typ host\r\n"
)
UNBUNDLED_VIDEO_VP8 = (
    "m=video 17282 UDP/TLS/RTP/SAVPF 96\r\n"
    "c=IN IP4 192.0.2.10\r\n"
    "a=ice-ufrag:vidu\r\n"
    "a=ice-pwd:videopassword1234567890ab\r\n"
    "a=fingerprint:sha-256 00:11:22:33:44:55:66:77:88:99:AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99:AA:BB:CC:DD:EE:FF\r\n"
    "a=mid:1\r\n"
    "a=setup:actpass\r\n"
    "a=sendonly\r\n"
    "a=rtcp-mux\r\n"
    "a=framerate:1.00\r\n"
    "a=rtpmap:96 VP8/90000\r\n"
    "a=candidate:2 1 udp 2113937151 192.0.2.10 17282 typ host\r\n"
)
HDL_OFFER = SESSION + UNBUNDLED_AUDIO + UNBUNDLED_VIDEO_VP8

CHROME_AUDIO = (
    "m=audio 9 UDP/TLS/RTP/SAVPF 111 0 8 101\r\n"
    "a=mid:0\r\n"
    "a=setup:actpass\r\n"
    "a=sendrecv\r\n"
    "a=rtpmap:111 opus/48000/2\r\n"
    "a=rtpmap:0 PCMU/8000\r\n"
    "a=rtpmap:8 PCMA/8000\r\n"
    "a=rtpmap:101 telephone-event/8000\r\n"
    "a=ssrc:4242 cname:browser-test\r\n"
)
CHROME_VIDEO = (
    "m=video 9 UDP/TLS/RTP/SAVPF 96 97 102 103 98\r\n"
    "a=mid:1\r\n"
    "a=setup:actpass\r\n"
    "a=recvonly\r\n"
    "a=extmap:1 urn:ietf:params:rtp-hdrext:toffset\r\n"
    "a=rtpmap:96 VP8/90000\r\n"
    "a=rtcp-fb:96 nack\r\n"
    "a=rtpmap:97 rtx/90000\r\n"
    "a=fmtp:97 apt=96\r\n"
    "a=rtpmap:102 H264/90000\r\n"
    "a=fmtp:102 level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f\r\n"
    "a=rtpmap:103 rtx/90000\r\n"
    "a=fmtp:103 apt=102\r\n"
    "a=rtpmap:98 VP9/90000\r\n"
)
CHROME_OFFER = SESSION + "a=group:BUNDLE 0 1\r\n" + CHROME_AUDIO + CHROME_VIDEO
# The card swaps PT 96 and H264 so BNC1 rings decode; VP8 moves to 102.
CARD_OFFER = (
    SESSION
    + "a=group:BUNDLE 0 1\r\n"
    + CHROME_AUDIO
    + CHROME_VIDEO.replace("SAVPF 96 97 102 103 98", "SAVPF 102 97 96 103 98")
    .replace("a=rtpmap:96 VP8/90000", "a=rtpmap:102 VP8/90000")
    .replace("a=rtcp-fb:96 nack", "a=rtcp-fb:102 nack")
    .replace("apt=96", "apt=102")
    .replace("a=rtpmap:102 H264/90000", "a=rtpmap:96 H264/90000")
    .replace("a=fmtp:102 ", "a=fmtp:96 ")
    .replace("apt=102", "apt=96")
)


def _set_device_offer(camera, sdp: str) -> None:
    set_call(
        camera.coordinator,
        {
            "session_id": "ring-1",
            "tag_id": "tag-1",
            "correlation_id": "1234",
            "module_id": camera._module_id,
            "device_id": camera.coordinator.main_device_id,
            "sdp": sdp,
        },
    )


async def test_unbundled_vp8_ring_keeps_separate_transports_and_vp8_only(incoming_camera):
    """An unbundled HDL BPAC offer (PCMU/PCMA + VP8, no BUNDLE) negotiates cleanly."""
    from homeassistant.components.camera.webrtc import WebRTCAnswer, WebRTCCandidate
    from webrtc_models import RTCIceCandidateInit

    camera, signaling = incoming_camera
    _set_device_offer(camera, HDL_OFFER)
    messages = []
    await camera.async_handle_async_webrtc_offer(CHROME_OFFER, "ha-1", messages.append)

    device_answer = signaling.send_answer.call_args.args[0]
    assert "a=group:BUNDLE" not in device_answer
    assert device_answer.count("a=setup:active") == 2
    audio_part, video_part = device_answer.split("m=video", 1)
    assert "m=audio 9 UDP/TLS/RTP/SAVPF 0 8 101\r\n" in audio_part
    assert "111" not in audio_part
    assert video_part.startswith(" 9 UDP/TLS/RTP/SAVPF 96\r\n")
    assert "a=rtpmap:96 VP8/90000\r\n" in video_part
    assert "H264" not in video_part
    assert "VP9" not in video_part
    assert "extmap" not in video_part

    browser_answer = next(m.answer for m in messages if isinstance(m, WebRTCAnswer))
    assert "a=group:BUNDLE" not in browser_answer
    assert browser_answer.count("a=setup:passive") == 2
    assert "192.0.2.10 14250" in browser_answer
    assert "192.0.2.10 17282" in browser_answer

    await camera.async_on_webrtc_candidate("ha-1", RTCIceCandidateInit(candidate="cand-audio", sdp_m_line_index=0))
    await camera.async_on_webrtc_candidate("ha-1", RTCIceCandidateInit(candidate="cand-video", sdp_m_line_index=1))
    assert [(c.kwargs["candidate"], c.kwargs["sdp_m_line_index"]) for c in signaling.send_candidate.call_args_list] == [
        ("cand-audio", 0),
        ("cand-video", 1),
    ]

    handler = session_handler(signaling.send_answer)
    await handler.on_candidate("ring-1", {"candidate": "dev-audio", "sdp_m_line_index": 0})
    await handler.on_candidate("ring-1", {"candidate": "dev-video", "sdp_m_line_index": 1})
    remote = [m.candidate for m in messages if isinstance(m, WebRTCCandidate)]
    assert [(c.candidate, c.sdp_m_line_index) for c in remote] == [("dev-audio", 0), ("dev-video", 1)]


async def test_unbundled_vp8_ring_with_card_swapped_payload_types_keeps_vp8_not_h264(incoming_camera):
    """When the card moves VP8 off PT 96 to give 96 to H264, a VP8-only device still gets VP8."""
    camera, signaling = incoming_camera
    _set_device_offer(camera, HDL_OFFER)
    await camera.async_handle_async_webrtc_offer(CARD_OFFER, "ha-1", lambda _m: None)

    device_answer = signaling.send_answer.call_args.args[0]
    video_part = device_answer.split("m=video", 1)[1]
    assert video_part.startswith(" 9 UDP/TLS/RTP/SAVPF 102\r\n")
    assert "a=rtpmap:102 VP8/90000\r\n" in video_part
    assert "H264" not in video_part
    assert "VP9" not in video_part


async def test_unbundled_video_first_device_offer_swaps_ice_indexes_both_ways(incoming_camera):
    from homeassistant.components.camera.webrtc import WebRTCAnswer, WebRTCCandidate
    from webrtc_models import RTCIceCandidateInit

    camera, signaling = incoming_camera
    video_first = (
        SESSION + UNBUNDLED_VIDEO_VP8.replace("a=mid:1", "a=mid:0") + UNBUNDLED_AUDIO.replace("a=mid:0", "a=mid:1")
    )
    _set_device_offer(camera, video_first)
    messages = []
    await camera.async_handle_async_webrtc_offer(CHROME_OFFER, "ha-1", messages.append)

    device_answer = signaling.send_answer.call_args.args[0]
    assert "a=group:BUNDLE" not in device_answer
    assert device_answer.index("m=video") < device_answer.index("m=audio")
    browser_answer = next(m.answer for m in messages if isinstance(m, WebRTCAnswer))
    assert browser_answer.index("m=audio") < browser_answer.index("m=video")

    await camera.async_on_webrtc_candidate("ha-1", RTCIceCandidateInit(candidate="browser-audio", sdp_m_line_index=0))
    await camera.async_on_webrtc_candidate("ha-1", RTCIceCandidateInit(candidate="browser-video", sdp_m_line_index=1))
    assert [(c.kwargs["candidate"], c.kwargs["sdp_m_line_index"]) for c in signaling.send_candidate.call_args_list] == [
        ("browser-audio", 1),
        ("browser-video", 0),
    ]

    handler = session_handler(signaling.send_answer)
    await handler.on_candidate("ring-1", {"candidate": "dev-video", "sdp_m_line_index": 0})
    await handler.on_candidate("ring-1", {"candidate": "dev-audio", "sdp_m_line_index": 1})
    remote = [m.candidate for m in messages if isinstance(m, WebRTCCandidate)]
    assert [(c.candidate, c.sdp_m_line_index) for c in remote] == [("dev-video", 1), ("dev-audio", 0)]


async def test_audio_only_unbundled_device_offer_rejects_browser_video_and_drops_its_ice(incoming_camera):
    from homeassistant.components.camera.webrtc import WebRTCAnswer, WebRTCCandidate
    from webrtc_models import RTCIceCandidateInit

    camera, signaling = incoming_camera
    _set_device_offer(camera, SESSION + UNBUNDLED_AUDIO)
    messages = []
    await camera.async_handle_async_webrtc_offer(CHROME_OFFER, "ha-1", messages.append)

    device_answer = signaling.send_answer.call_args.args[0]
    assert "a=group:BUNDLE" not in device_answer
    assert "m=video" not in device_answer
    browser_answer = next(m.answer for m in messages if isinstance(m, WebRTCAnswer))
    assert "m=video 0 " in browser_answer
    assert "a=group:BUNDLE" not in browser_answer

    await camera.async_on_webrtc_candidate("ha-1", RTCIceCandidateInit(candidate="browser-audio", sdp_m_line_index=0))
    await camera.async_on_webrtc_candidate("ha-1", RTCIceCandidateInit(candidate="browser-video", sdp_m_line_index=1))
    assert [(c.kwargs["candidate"], c.kwargs["sdp_m_line_index"]) for c in signaling.send_candidate.call_args_list] == [
        ("browser-audio", 0),
    ]

    await session_handler(signaling.send_answer).on_candidate(
        "ring-1", {"candidate": "dev-audio", "sdp_m_line_index": 0}
    )
    remote = [m.candidate for m in messages if isinstance(m, WebRTCCandidate)]
    assert [(c.candidate, c.sdp_m_line_index) for c in remote] == [("dev-audio", 0)]


async def test_single_section_bundle_with_unbundled_sibling_maps_each_transport(incoming_camera):
    """A device offer that bundles only one of two sections still has two separate transports."""
    from homeassistant.components.camera.webrtc import WebRTCAnswer
    from webrtc_models import RTCIceCandidateInit

    camera, signaling = incoming_camera
    one_bundled = SESSION + "a=group:BUNDLE 0\r\n" + UNBUNDLED_AUDIO + UNBUNDLED_VIDEO_VP8
    _set_device_offer(camera, one_bundled)
    messages = []
    await camera.async_handle_async_webrtc_offer(CHROME_OFFER, "ha-1", messages.append)

    device_answer = signaling.send_answer.call_args.args[0]
    assert "a=group:BUNDLE 0\r\n" in device_answer
    browser_answer = next(m.answer for m in messages if isinstance(m, WebRTCAnswer))
    assert "a=group:BUNDLE 0\r\n" in browser_answer

    await camera.async_on_webrtc_candidate("ha-1", RTCIceCandidateInit(candidate="cand-audio", sdp_m_line_index=0))
    await camera.async_on_webrtc_candidate("ha-1", RTCIceCandidateInit(candidate="cand-video", sdp_m_line_index=1))
    assert [(c.kwargs["candidate"], c.kwargs["sdp_m_line_index"]) for c in signaling.send_candidate.call_args_list] == [
        ("cand-audio", 0),
        ("cand-video", 1),
    ]


async def test_bundled_vp8_device_gets_vp8_instead_of_h264(incoming_camera):
    """Answering a ring keeps the video codec the device offered instead of hardcoding H264."""
    camera, signaling = incoming_camera
    vp8_bundled = DEVICE_OFFER.replace("H264/90000", "VP8/90000")
    _set_device_offer(camera, vp8_bundled)
    await camera.async_handle_async_webrtc_offer(CHROME_OFFER, "ha-1", lambda _m: None)

    video_part = signaling.send_answer.call_args.args[0].split("m=video", 1)[1].split("m=audio", 1)[0]
    assert video_part.startswith(" 9 UDP/TLS/RTP/SAVPF 96\r\n")
    assert "a=rtpmap:96 VP8/90000\r\n" in video_part
    assert "H264" not in video_part


async def test_bundled_h264_device_receives_exact_same_answer_sdp(incoming_camera):
    """Bundled H264 devices keep the exact byte-for-byte answer SDP."""
    camera, signaling = incoming_camera
    await camera.async_handle_async_webrtc_offer(CARD_OFFER, "ha-1", lambda _m: None)

    expected = (
        SESSION
        + "a=group:BUNDLE video0 audio1\r\n"
        + "m=video 9 UDP/TLS/RTP/SAVPF 96\r\n"
        + "a=mid:video0\r\n"
        + "a=setup:active\r\n"
        + "a=recvonly\r\n"
        + "a=rtpmap:96 H264/90000\r\n"
        + "a=fmtp:96 level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f\r\n"
        + "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
        + "a=mid:audio1\r\n"
        + "a=setup:active\r\n"
        + "a=sendrecv\r\n"
        + "a=rtpmap:111 opus/48000/2\r\n"
        + "a=ssrc:4242 cname:browser-test\r\n"
    )
    assert signaling.send_answer.call_args.args[0] == expected
