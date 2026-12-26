"""Tests for the experimental live-view RTP/RTSP relay."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.camera.webrtc import WebRTCAnswer, WebRTCError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.requirements import RequirementsNotFound
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bticino_intercom import RELAY_HUB_KEY
from custom_components.bticino_intercom.const import DOMAIN, OPT_VIDEO_RELAY
from custom_components.bticino_intercom.device_stream import (
    AIORTC_REQUIREMENT,
    AIORTC_VERSION,
    DeviceLiveSession,
    SessionMetrics,
    assert_aiortc_hooks,
    close_peer_connection,
)
from custom_components.bticino_intercom.diagnostics import async_get_config_entry_diagnostics
from custom_components.bticino_intercom.relay import (
    STREAM_IDLE_TIMEOUT_SECONDS,
    RelayHub,
    UnitRelay,
)

from .conftest import (
    BRIDGE_MAC,
    EXTERNAL_UNIT_ID,
    HOME_ID,
    SESSION_ID,
    _setup_integration,
    set_call,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations", "socket_enabled")


@pytest.fixture(autouse=True)
def _loopback_ice():
    """Use 127.0.0.1 for ICE in tests (HA test harness mocks ifaddr to 10.10.10.10)."""
    with patch("aioice.ice.get_host_addresses", return_value=["127.0.0.1"]):
        yield


def _relay_config_entry(*, enabled: bool = True) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Casa Test",
        data={CONF_USERNAME: "user@example.com", CONF_PASSWORD: "secret", "home_id": HOME_ID},
        options={"light_as_lock": False, OPT_VIDEO_RELAY: enabled},
        unique_id="user@example.com",
    )


def _get_camera_entity(hass: HomeAssistant, module_id: str):
    """Return the camera entity for a module_id."""
    comp = hass.data["entity_components"]["camera"]
    for ent in comp.entities:
        if getattr(ent, "_module_id", None) == module_id and hasattr(ent, "async_handle_async_webrtc_offer"):
            return ent
    raise AssertionError(f"Camera for {module_id} not found")


async def _close_pcs(*pcs: object) -> None:
    """Close test RTCPeerConnections and allow aiortc internal connect tasks to exit."""
    await asyncio.gather(*(close_peer_connection(pc) for pc in pcs), return_exceptions=True)
    await asyncio.sleep(0.05)


async def _make_browser_offer(*, sendrecv_audio: bool = False) -> tuple[str, object]:
    """Create a real aiortc browser-side offer SDP (no network needed)."""
    from aiortc import RTCConfiguration, RTCPeerConnection

    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    pc.addTransceiver("audio", direction="sendrecv" if sendrecv_audio else "recvonly")
    pc.addTransceiver("video", direction="recvonly")
    await pc.setLocalDescription(await pc.createOffer())
    return pc.localDescription.sdp, pc


def _wire_fake_device_answer(mock_sig: AsyncMock, session_id: str = "dev-sess-1") -> list[object]:
    """Configure mock SignalingClient.send_offer to answer using a real local aiortc peer."""
    from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

    device_pcs: list[object] = []

    async def _fake_send_offer(*, device_id, sdp, module_id=None, handler=None, **_kwargs):
        dpc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        device_pcs.append(dpc)
        await dpc.setRemoteDescription(RTCSessionDescription(sdp, "offer"))
        for tr in dpc.getTransceivers():
            if tr.kind == "video":
                tr.direction = "sendonly"
            elif tr.kind == "audio":
                tr.direction = "sendrecv"
        await dpc.setLocalDescription(await dpc.createAnswer())
        if handler and handler.on_answer:
            asyncio.get_running_loop().create_task(handler.on_answer(session_id, dpc.localDescription.sdp))
        return session_id

    mock_sig.send_offer.side_effect = _fake_send_offer
    return device_pcs


# --- 1. Option off by default ---


async def test_option_off_by_default_does_not_install_or_import_aiortc(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """When video_relay is off (default), no dependency is installed and direct path stays intact."""
    entry = _relay_config_entry(enabled=False)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock) as req_mock:
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )
    req_mock.assert_not_awaited()
    assert hass.data[DOMAIN][entry.entry_id][RELAY_HUB_KEY] is None

    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    assert await cam.stream_source() is None


# --- 2. Nothing opens a device session unless someone asks to watch ---


async def test_startup_stills_stream_source_and_preload_never_open_device_session(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """Setup, stream_source(), stills, and preload_stream=True never open a device session."""
    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock) as req_mock:
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )
    req_mock.assert_awaited_once_with(hass, DOMAIN, [AIORTC_REQUIREMENT], is_built_in=False)

    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    assert cam.use_stream_for_stills is False

    # Calling stream_source() and async_camera_image() must NOT touch signaling.
    url = await cam.stream_source()
    assert url is not None
    await cam.async_camera_image()
    mock_signaling_client.send_offer.assert_not_awaited()

    # Preload stream pref (even if toggled True) is forced False on async_added_to_hass.
    from homeassistant.components.camera.prefs import get_dynamic_camera_stream_settings

    prefs = await get_dynamic_camera_stream_settings(hass, cam.entity_id)
    prefs.preload_stream = True
    await cam.async_added_to_hass()
    assert prefs.preload_stream is False
    mock_signaling_client.send_offer.assert_not_awaited()

    # Call Home must stay direct and have no stream_source.
    call_home = _get_camera_entity(hass, BRIDGE_MAC)
    assert await call_home.stream_source() is None


# --- 3. Ring rule & untouched direct ring path ---


async def test_ring_refuses_relay_webrtc_and_rtsp_without_touching_device(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """During an untaken ring, watch-only WebRTC and RTSP both refuse without touching the device."""
    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    set_call(coord, {"session_id": SESSION_ID, "module_id": EXTERNAL_UNIT_ID, "sdp": "v=0\r\n"})
    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)

    # Watch-only WebRTC offer is refused with "ringing".
    messages: list[object] = []
    offer_sdp, bpc = await _make_browser_offer(sendrecv_audio=False)
    try:
        await cam.async_handle_async_webrtc_offer(offer_sdp, "ha-watch-1", messages.append)
    finally:
        await bpc.close()
    assert len(messages) == 1
    assert isinstance(messages[0], WebRTCError)
    assert messages[0].code == "ringing"

    # Watch-only RTSP DESCRIBE gets 486 Busy Here.
    rtsp_url = await cam.stream_source()
    assert rtsp_url is not None
    port = int(rtsp_url.split(":")[2].split("/")[0])
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(f"DESCRIBE {rtsp_url} RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
        await writer.drain()
        status_line = (await reader.readline()).decode("latin1")
        assert "486" in status_line
    finally:
        writer.close()
        await writer.wait_closed()

    mock_signaling_client.send_offer.assert_not_awaited()
    mock_signaling_client.send_answer.assert_not_awaited()


async def test_ring_answer_preempts_running_relay_and_uses_direct_path(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """Answering a ring terminates the active relay first and runs today's direct answer path."""
    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    device_pcs = _wire_fake_device_answer(mock_signaling_client, session_id="live-sess-9")
    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    live_msgs: list[object] = []
    live_offer, bpc = await _make_browser_offer(sendrecv_audio=False)
    try:
        await cam.async_handle_async_webrtc_offer(live_offer, "ha-live-1", live_msgs.append)
        assert any(isinstance(m, WebRTCAnswer) for m in live_msgs)

        # Now a ring arrives while the live relay is running.
        ring_sdp = (
            "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\n"
            "a=group:BUNDLE 0 1\r\n"
            "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\nc=IN IP4 0.0.0.0\r\n"
            "a=rtpmap:111 opus/48000/2\r\na=mid:0\r\na=sendrecv\r\na=setup:actpass\r\n"
            "m=video 9 UDP/TLS/RTP/SAVPF 96\r\nc=IN IP4 0.0.0.0\r\n"
            "a=rtpmap:96 H264/90000\r\na=mid:1\r\na=sendonly\r\na=setup:actpass\r\n"
        )
        set_call(coord, {"session_id": SESSION_ID, "module_id": EXTERNAL_UNIT_ID, "sdp": ring_sdp})

        order: list[str] = []
        orig_term = mock_signaling_client.send_terminate

        async def _track_term(sid):
            order.append(f"terminate:{sid}")
            return await orig_term(sid)

        async def _track_ans(*args, **kwargs):
            order.append(f"answer:{kwargs.get('session_id')}")
            return {"status": "ok"}

        mock_signaling_client.send_terminate = AsyncMock(side_effect=_track_term)
        mock_signaling_client.send_answer = AsyncMock(side_effect=_track_ans)

        ans_msgs: list[object] = []
        ans_offer, apc = await _make_browser_offer(sendrecv_audio=True)
        try:
            await cam.async_handle_async_webrtc_offer(ans_offer, "ha-ring-1", ans_msgs.append)
        finally:
            await apc.close()

        assert order == ["terminate:live-sess-9", f"answer:{SESSION_ID}"]
        assert any(isinstance(m, WebRTCAnswer) for m in ans_msgs)
    finally:
        await _close_pcs(bpc, *device_pcs)


# --- 4. <= 30s idle cleanup + multi-viewer fanout + guaranteed terminate ---


async def test_ha_stream_provider_idle_timeout_clamped_below_30s(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """HA Stream providers are clamped to <=25s idle timeout and preload_stream is forced False."""
    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    recorded_timeouts: list[int | None] = []

    fake_stream = SimpleNamespace(
        dynamic_stream_settings=SimpleNamespace(preload_stream=True),
        add_provider=lambda fmt, timeout=None: recorded_timeouts.append(timeout),
        stop=AsyncMock(),
    )
    with patch(
        "homeassistant.components.camera.Camera.async_create_stream", new_callable=AsyncMock, return_value=fake_stream
    ):
        stream = await cam.async_create_stream()

    assert stream is fake_stream
    assert stream.dynamic_stream_settings.preload_stream is False
    stream.add_provider("hls")
    stream.add_provider("hls", timeout=300)
    stream.add_provider("hls", timeout=10)
    assert recorded_timeouts == [STREAM_IDLE_TIMEOUT_SECONDS, STREAM_IDLE_TIMEOUT_SECONDS, 10]
    assert STREAM_IDLE_TIMEOUT_SECONDS < 30


async def test_two_viewers_share_one_device_session_and_last_viewer_terminates(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """Two viewers share 1 device session; closing the first keeps it open, closing the last terminates it."""
    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    device_pcs = _wire_fake_device_answer(mock_signaling_client, session_id="shared-sess-1")
    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)

    offer1, pc1 = await _make_browser_offer(sendrecv_audio=False)
    offer2, pc2 = await _make_browser_offer(sendrecv_audio=False)
    msgs1: list[object] = []
    msgs2: list[object] = []
    try:
        await cam.async_handle_async_webrtc_offer(offer1, "v1", msgs1.append)
        await cam.async_handle_async_webrtc_offer(offer2, "v2", msgs2.append)
        assert mock_signaling_client.send_offer.await_count == 1
        assert any(isinstance(m, WebRTCAnswer) for m in msgs1)
        assert any(isinstance(m, WebRTCAnswer) for m in msgs2)

        cam.close_webrtc_session("v1")
        await hass.async_block_till_done()
        mock_signaling_client.send_terminate.assert_not_awaited()

        cam.close_webrtc_session("v2")
        await hass.async_block_till_done()
        mock_signaling_client.send_terminate.assert_awaited_once_with("shared-sess-1")
    finally:
        await _close_pcs(pc1, pc2, *device_pcs)


# --- 5. Guaranteed terminate on error halfway through start, unload, and HA stop ---


async def test_terminate_on_start_error_unload_and_ha_stop(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """Every failure/lifecycle exit calls send_terminate(session_id) naming its own session."""
    # 5a) Error halfway through start (answer timeout after send_offer returned a session id).
    mock_signaling_client.send_offer.return_value = "half-started-sess"
    sess = DeviceLiveSession(
        signaling=mock_signaling_client,
        device_id=BRIDGE_MAC,
        module_id=EXTERNAL_UNIT_ID,
        on_video=lambda _p: None,
        on_audio=lambda _p: None,
        answer_timeout=0.05,
    )
    with pytest.raises(TimeoutError):
        await sess.start()
    mock_signaling_client.send_terminate.assert_awaited_once_with("half-started-sess")
    mock_signaling_client.send_terminate.reset_mock()

    # 5b) Entry unload terminates open relay session BEFORE signaling.disconnect().
    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )
    device_pcs = _wire_fake_device_answer(mock_signaling_client, session_id="unload-sess-1")
    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    offer, bpc = await _make_browser_offer(sendrecv_audio=False)
    try:
        await cam.async_handle_async_webrtc_offer(offer, "v-unload", lambda _m: None)
        events: list[str] = []
        mock_signaling_client.send_terminate = AsyncMock(side_effect=lambda sid: events.append(f"term:{sid}"))
        mock_signaling_client.disconnect = AsyncMock(side_effect=lambda: events.append("disconnect"))
        await hass.config_entries.async_unload(entry.entry_id)
        assert events == ["term:unload-sess-1", "disconnect"]
    finally:
        await _close_pcs(bpc, *device_pcs)

    # 5c) EVENT_HOMEASSISTANT_STOP terminates open relay session.
    entry2 = _relay_config_entry(enabled=True)
    mock_signaling_client.send_terminate = AsyncMock()
    mock_signaling_client.disconnect = AsyncMock()
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry2, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )
    device_pcs2 = _wire_fake_device_answer(mock_signaling_client, session_id="stop-sess-1")
    cam2 = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    offer2, bpc2 = await _make_browser_offer(sendrecv_audio=False)
    try:
        await cam2.async_handle_async_webrtc_offer(offer2, "v-stop", lambda _m: None)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
        mock_signaling_client.send_terminate.assert_awaited_once_with("stop-sess-1")
    finally:
        await _close_pcs(bpc2, *device_pcs2)


# --- 6. RTSP loopback-only, free port, random path, never leaked ---


async def test_rtsp_loopback_random_path_and_never_leaked(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """RTSP binds 127.0.0.1:<free>/<random>, rejects wrong paths, and never leaks in logs/diag/attrs."""
    caplog.set_level(logging.DEBUG)
    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    url = await cam.stream_source()
    assert url is not None
    m = re.fullmatch(r"rtsp://127\.0\.0\.1:(\d+)/([A-Za-z0-9_-]{20,})", url)
    assert m is not None
    port, token = int(m.group(1)), m.group(2)

    # Unknown path returns 404 without opening a device session.
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(f"DESCRIBE rtsp://127.0.0.1:{port}/wrong-path RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
        await writer.drain()
        assert "404" in (await reader.readline()).decode("latin1")
    finally:
        writer.close()
        await writer.wait_closed()

    # Never appears in entity attributes, diagnostics, or logs (even at DEBUG).
    attrs_json = json.dumps(cam.extra_state_attributes, default=str)
    diag_json = json.dumps(await async_get_config_entry_diagnostics(hass, entry), default=str)
    for text in (attrs_json, diag_json, caplog.text):
        assert "rtsp://" not in text
        assert token not in text


# --- 7. Graceful fallback when aiortc cannot install / import / start ---


@pytest.mark.parametrize(
    "failure_target,exc",
    [
        ("homeassistant.requirements.async_process_requirements", RequirementsNotFound(DOMAIN, [AIORTC_REQUIREMENT])),
        ("custom_components.bticino_intercom.device_stream.assert_aiortc_hooks", RuntimeError("hook mismatch")),
    ],
)
async def test_missing_or_broken_aiortc_falls_back_to_direct_path(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
    failure_target: str,
    exc: Exception,
) -> None:
    """Relay setup failure logs a clear warning, keeps integration LOADED, and uses direct WebRTC."""
    caplog.set_level(logging.WARNING)
    entry = _relay_config_entry(enabled=True)
    with (
        patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock),
        patch(failure_target, side_effect=exc),
    ):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    assert entry.state is ConfigEntryState.LOADED
    assert hass.data[DOMAIN][entry.entry_id][RELAY_HUB_KEY] is None
    assert "Experimental video relay unavailable" in caplog.text
    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    assert await cam.stream_source() is None


# --- 8. Exact aiortc version pin & private hook contract ---


def test_aiortc_hooks_pinned_and_fails_on_version_or_signature_change() -> None:
    """Pinned aiortc hooks pass on 1.18.0 and raise immediately when version or signatures change."""
    import aiortc
    from aiortc import RTCRtpReceiver

    assert aiortc.__version__ == AIORTC_VERSION
    assert_aiortc_hooks()

    with patch.object(aiortc, "__version__", "9.9.9"), pytest.raises(RuntimeError, match="Expected aiortc"):
        assert_aiortc_hooks()

    def _bad_rtp_sig(self, packet):  # missing arrival_time_ms
        pass

    with (
        patch.object(RTCRtpReceiver, "_handle_rtp_packet", _bad_rtp_sig),
        pytest.raises(RuntimeError, match="_handle_rtp_packet signature changed"),
    ):
        assert_aiortc_hooks()


# --- 9. Anonymised summary line & 10s no-video WARNING ---


def test_session_summary_format_and_no_secrets() -> None:
    """Summary line carries all required telemetry fields and zero secrets/ids/addresses."""
    m = SessionMetrics()
    m.observe_packet(96, 1001, 10, 1200, is_video=True, marker=False, keyframe=True)
    m.observe_packet(96, 1001, 13, 800, is_video=True, marker=True, keyframe=False)  # 2 lost (seq 11, 12)
    m.observe_packet(111, 2002, 5, 60, is_video=False, marker=False, keyframe=False)
    m.srtp_profile = "SRTP_AEAD_AES_256_GCM"
    m.ice_types = "host->srflx"
    line = m.format_summary("last_viewer_left")

    for field in (
        "seconds=",
        "pkts_by_pt={96:2,111:1}",
        "bytes_by_pt={96:2000,111:60}",
        "frames=1",
        "keyframes=1",
        "first_pkt_ms=",
        "first_keyframe_ms=",
        "pli_sent=0",
        "pli_response_ms=[none]",
        "packets_lost=2",
        "srtp_profile=SRTP_AEAD_AES_256_GCM",
        "ice_types=host->srflx",
        "audio_received=True",
        "ended_by=last_viewer_left",
    ):
        assert field in line
    assert not re.search(r"@|://|([0-9a-f]{2}:){5}|\d+\.\d+\.\d+\.\d+", line, re.IGNORECASE)


async def test_no_video_timeout_logs_warning_notifies_viewer_and_terminates(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """If no video arrives within timeout, summary logs at WARNING, viewer gets an error, and device terminates."""
    caplog.set_level(logging.INFO)
    device_pcs = _wire_fake_device_answer(mock_signaling_client, session_id="silent-dev-1")
    viewer_errors: list[WebRTCError] = []

    hub = RelayHub(
        hass,
        MagicMock(
            main_device_id=BRIDGE_MAC,
            turn_servers=[],
            untaken_call=lambda _m: False,
            async_set_live_view=lambda _m, _v: None,
        ),
        mock_signaling_client,
    )
    await hub.async_start()
    try:
        with patch("custom_components.bticino_intercom.device_stream.NO_VIDEO_TIMEOUT_SECONDS", 0.15):
            # Build UnitRelay directly so no_video_timeout uses patched default
            unit = UnitRelay(hub, EXTERNAL_UNIT_ID, BRIDGE_MAC)
            unit.session._no_video_timeout = 0.15
            hub._relays[EXTERNAL_UNIT_ID] = unit
            await unit.start()

            offer, bpc = await _make_browser_offer(sendrecv_audio=False)
            try:
                await hub.async_handle_webrtc_offer(
                    EXTERNAL_UNIT_ID,
                    offer,
                    "v-novid",
                    lambda msg: viewer_errors.append(msg) if isinstance(msg, WebRTCError) else None,
                )
                await asyncio.sleep(0.35)
            finally:
                await bpc.close()

        assert any(e.code == "no_video" for e in viewer_errors)
        mock_signaling_client.send_terminate.assert_awaited_once_with("silent-dev-1")
        warn_records = [
            r for r in caplog.records if r.levelno == logging.WARNING and "BTicino relay session ended" in r.message
        ]
        assert len(warn_records) == 1
        assert "ended_by=no_video_timeout" in warn_records[0].message
        assert BRIDGE_MAC not in warn_records[0].message
        assert EXTERNAL_UNIT_ID not in warn_records[0].message
    finally:
        await hub.async_shutdown()
        await _close_pcs(*device_pcs)
