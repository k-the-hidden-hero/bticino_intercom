"""Tests for the experimental live-view RTP/RTSP relay."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import struct
from contextlib import suppress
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
    assert_aiortc_version,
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
    m = re.fullmatch(r"rtsp://127\.0\.0\.1:(\d+)/live\?auth=([A-Za-z0-9_-]{20,})", url)
    assert m is not None
    port, token = int(m.group(1)), m.group(2)

    # Unknown path / wrong auth returns 404 without opening a device session.
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(f"DESCRIBE rtsp://127.0.0.1:{port}/live?auth=wrong-token RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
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
        ("custom_components.bticino_intercom.device_stream.assert_aiortc_version", RuntimeError("version mismatch")),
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


def test_aiortc_version_check_pinned_and_fails_on_version_change() -> None:
    """Runtime aiortc version check passes on 1.18.0 and raises immediately on drift."""
    import aiortc

    assert aiortc.__version__ == AIORTC_VERSION
    assert_aiortc_version()

    with patch.object(aiortc, "__version__", "9.9.9"), pytest.raises(RuntimeError, match="Expected aiortc"):
        assert_aiortc_version()


# --- 9. Anonymised summary line & 10s no-video WARNING ---


def test_session_summary_format_and_no_secrets() -> None:
    """Summary line carries all required telemetry fields and zero secrets/ids/addresses."""
    m = SessionMetrics()
    m.observe_raw_rtp(96, 1001, 10, 1200, routed=True)
    m.observe_media(is_video=True, marker=False, keyframe=True)
    m.observe_raw_rtp(96, 1001, 13, 800, routed=True)  # 2 lost (seq 11, 12)
    m.observe_media(is_video=True, marker=True, keyframe=False)
    m.observe_raw_rtp(111, 2002, 5, 60, routed=True)
    m.observe_media(is_video=False, marker=False, keyframe=False)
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
            has_taken_call=lambda _m: False,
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


# --- Findings 1-3: RTCP RR, pre-router PT/RTCP counting, >=10 frames + SPS ---


async def test_device_receives_rtcp_receiver_reports_with_growing_sequence(mock_signaling_client) -> None:
    """Finding #1: fake device receives RTCP RR report blocks with real SSRC and growing highest_sequence."""
    from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
    from aiortc.rtp import HeaderExtensionsMap, RtcpPacket, RtcpRrPacket, RtpPacket

    dpc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    rr_history: dict[int, list[int]] = {}
    video_ssrc = 0x11223344
    audio_ssrc = 0x55667788

    async def _send_offer(*, device_id, sdp, module_id=None, handler=None, **_kwargs):
        await dpc.setRemoteDescription(RTCSessionDescription(sdp, "offer"))
        for tr in dpc.getTransceivers():
            tr.direction = "sendonly" if tr.kind == "video" else "sendrecv"
        await dpc.setLocalDescription(await dpc.createAnswer())
        for tr in dpc.getTransceivers():
            dtls = tr.sender.transport
            if dtls is not None and not getattr(dtls, "_rr_spy", False):
                dtls._rr_spy = True
                orig = dtls._handle_rtcp_data

                async def _spy(data: bytes, _orig=orig) -> None:
                    for pkt in RtcpPacket.parse(data):
                        if isinstance(pkt, RtcpRrPacket):
                            for rep in pkt.reports:
                                rr_history.setdefault(rep.ssrc, []).append(rep.highest_sequence)
                    await _orig(data)

                dtls._handle_rtcp_data = _spy
        if handler and handler.on_answer:
            asyncio.get_running_loop().create_task(handler.on_answer("rr-sess-1", dpc.localDescription.sdp))
        return "rr-sess-1"

    mock_signaling_client.send_offer.side_effect = _send_offer
    sess = DeviceLiveSession(
        signaling=mock_signaling_client,
        device_id=BRIDGE_MAC,
        module_id=EXTERNAL_UNIT_ID,
        on_video=lambda _p: None,
        on_audio=lambda _p: None,
    )
    try:
        dpc_connected = asyncio.Event()
        dpc.on("connectionstatechange", lambda: dpc_connected.set() if dpc.connectionState == "connected" else None)
        await sess.start()
        await asyncio.wait_for(asyncio.gather(sess._media_connected.wait(), dpc_connected.wait()), timeout=5.0)
        await asyncio.sleep(0.05)  # let receiver.receive() register PT table
        v_tr = next(t for t in dpc.getTransceivers() if t.kind == "video")
        a_tr = next(t for t in dpc.getTransceivers() if t.kind == "audio")
        ext = HeaderExtensionsMap()
        # aiortc sends a report every 0.5 to 1.5 s, at random: go on until each stream has two, 8 s at most.
        for i in range(1, 161):
            if all(len(rr_history.get(ssrc, [])) >= 2 for ssrc in (video_ssrc, audio_ssrc)):
                break
            vp = RtpPacket(
                payload_type=96,
                marker=1,
                sequence_number=i,
                timestamp=i * 3000,
                ssrc=video_ssrc,
                payload=b"\x65\x00\x01",
            )
            ap = RtpPacket(
                payload_type=111,
                marker=0,
                sequence_number=i,
                timestamp=i * 960,
                ssrc=audio_ssrc,
                payload=b"\xf8\xff\xfe",
            )
            await v_tr.sender.transport._send_rtp(vp.serialize(ext))
            await a_tr.sender.transport._send_rtp(ap.serialize(ext))
            await asyncio.sleep(0.05)

        assert video_ssrc in rr_history, f"No video RR received; got {rr_history}"
        assert audio_ssrc in rr_history, f"No audio RR received; got {rr_history}"
        assert len(rr_history[video_ssrc]) >= 2 and rr_history[video_ssrc][-1] > rr_history[video_ssrc][0], rr_history
        assert len(rr_history[audio_ssrc]) >= 2 and rr_history[audio_ssrc][-1] > rr_history[audio_ssrc][0], rr_history
    finally:
        await sess.stop("test_done")
        await _close_pcs(dpc)


async def test_unrouted_unexpected_pt_and_incoming_rtcp_counted_in_summary(
    caplog: pytest.LogCaptureFixture, mock_signaling_client
) -> None:
    """Finding #2: RTP packets with unexpected PT and incoming RTCP SRs appear in the summary."""
    from aiortc.rtp import HeaderExtensionsMap, RtcpSenderInfo, RtcpSrPacket, RtpPacket

    caplog.set_level(logging.INFO)
    device_pcs = _wire_fake_device_answer(mock_signaling_client, session_id="unrouted-1")
    sess = DeviceLiveSession(
        signaling=mock_signaling_client,
        device_id=BRIDGE_MAC,
        module_id=EXTERNAL_UNIT_ID,
        on_video=lambda _p: None,
        on_audio=lambda _p: None,
    )
    try:
        await sess.start()
        dtls = sess._pc.getTransceivers()[0].receiver.transport
        ext = HeaderExtensionsMap()
        # Deliver 3 RTP packets with unexpected PT 105 directly into DTLS handler (pre-router).
        for seq in (1, 2, 3):
            raw = RtpPacket(
                payload_type=105,
                marker=1,
                sequence_number=seq,
                timestamp=seq * 3000,
                ssrc=0x9988,
                payload=b"\x01\x02\x03\x04",
            ).serialize(ext)
            await dtls._handle_rtp_data(raw, arrival_time_ms=seq * 40)
        # Deliver 1 RTCP Sender Report from the device.
        sr = RtcpSrPacket(
            ssrc=0x9988,
            sender_info=RtcpSenderInfo(ntp_timestamp=1, rtp_timestamp=3000, packet_count=3, octet_count=12),
        )
        await dtls._handle_rtcp_data(bytes(sr))
        await sess.stop("test_done")
    finally:
        await _close_pcs(*device_pcs)

    summaries = [r.message for r in caplog.records if "BTicino relay session ended" in r.message]
    assert len(summaries) == 1
    assert "105:3" in summaries[0]
    assert "unrouted_by_pt={105:3}" in summaries[0]
    assert "rtcp_sr=1" in summaries[0]


async def test_ten_second_check_fails_below_ten_frames_and_counts_sps(
    caplog: pytest.LogCaptureFixture, mock_signaling_client
) -> None:
    """Finding #3: 3 small packets (SPS+PPS+1 frame) still trigger no_video_timeout and report sps=1."""
    from aiortc.rtp import HeaderExtensionsMap, RtpPacket

    caplog.set_level(logging.INFO)
    device_pcs = _wire_fake_device_answer(mock_signaling_client, session_id="sps-only-1")
    no_video_called = False

    def _on_no_video() -> None:
        nonlocal no_video_called
        no_video_called = True

    sess = DeviceLiveSession(
        signaling=mock_signaling_client,
        device_id=BRIDGE_MAC,
        module_id=EXTERNAL_UNIT_ID,
        on_video=lambda _p: None,
        on_audio=lambda _p: None,
        on_no_video=_on_no_video,
        no_video_timeout=0.15,
    )
    try:
        await sess.start()
        await asyncio.wait_for(sess._media_connected.wait(), timeout=5.0)
        await asyncio.sleep(0.05)
        dtls = sess._pc.getTransceivers()[0].receiver.transport
        ext = HeaderExtensionsMap()
        # Simulate the April Firefox failure: SPS (nal 7), PPS (nal 8), 1 small IDR (nal 5) -> 1 frame (< 10).
        for seq, payload, marker in ((1, b"\x67\x42\xe0\x1f", 0), (2, b"\x68\xce\x3c\x80", 0), (3, b"\x65\x88\x84", 1)):
            raw = RtpPacket(
                payload_type=96, marker=marker, sequence_number=seq, timestamp=3000, ssrc=0x4242, payload=payload
            ).serialize(ext)
            await dtls._handle_rtp_data(raw, arrival_time_ms=seq * 10)
        await asyncio.sleep(0.30)
    finally:
        await sess.stop("cleanup")
        await _close_pcs(*device_pcs)

    assert no_video_called is True
    mock_signaling_client.send_terminate.assert_awaited_once_with("sps-only-1")
    warn_lines = [
        r.message for r in caplog.records if r.levelno == logging.WARNING and "BTicino relay session ended" in r.message
    ]
    assert len(warn_lines) == 1
    assert "ended_by=no_video_timeout" in warn_lines[0]
    assert "sps=1" in warn_lines[0]


# --- Findings 4-8: Call busy, abort starting relay, close-during-start, failed viewer, acquire/release race ---


async def test_answered_call_blocks_relay_webrtc_and_rtsp(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """Finding #4: an open call answered here blocks BOTH new relay WebRTC and RTSP DESCRIBE."""
    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    ring_sdp = (
        "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\n"
        "a=group:BUNDLE 0 1\r\n"
        "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\nc=IN IP4 0.0.0.0\r\n"
        "a=rtpmap:111 opus/48000/2\r\na=mid:0\r\na=sendrecv\r\na=setup:actpass\r\n"
        "m=video 9 UDP/TLS/RTP/SAVPF 96\r\nc=IN IP4 0.0.0.0\r\n"
        "a=rtpmap:96 H264/90000\r\na=mid:1\r\na=sendonly\r\na=setup:actpass\r\n"
    )
    set_call(coord, {"session_id": SESSION_ID, "module_id": EXTERNAL_UNIT_ID, "sdp": ring_sdp})
    mock_signaling_client.send_answer = AsyncMock(return_value={"status": "ok"})

    # Screen 1 answers the call (direct path).
    ans_offer, apc = await _make_browser_offer(sendrecv_audio=True)
    live_offer, bpc = await _make_browser_offer(sendrecv_audio=False)
    try:
        await cam.async_handle_async_webrtc_offer(ans_offer, "screen-1-call", lambda _m: None)
        # Call is now taken (answerable_call and untaken_call are both None).
        assert coord.answerable_call(EXTERNAL_UNIT_ID) is None
        assert coord.untaken_call(EXTERNAL_UNIT_ID) is None

        # Screen 2 tries to open a live view -> MUST be refused with "busy", NOT start a relay!
        msgs2: list[object] = []
        await cam.async_handle_async_webrtc_offer(live_offer, "screen-2-live", msgs2.append)
        assert len(msgs2) == 1 and isinstance(msgs2[0], WebRTCError) and msgs2[0].code == "busy"

        # RTSP client tries DESCRIBE -> MUST get 486 Busy Here!
        rtsp_url = await cam.stream_source()
        assert rtsp_url is not None
        port = int(rtsp_url.split(":")[2].split("/")[0])
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(f"DESCRIBE {rtsp_url} RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
            await writer.drain()
            assert "486" in (await reader.readline()).decode("latin1")
        finally:
            writer.close()
            await writer.wait_closed()

        mock_signaling_client.send_offer.assert_not_awaited()
    finally:
        await _close_pcs(apc, bpc)


async def test_ring_answer_aborts_slow_starting_relay_immediately(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """Finding #5: answering a ring aborts a relay still awaiting its SDP answer instead of waiting 20 s."""
    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    offer_sent = asyncio.Event()

    async def _hanging_send_offer(*, device_id, sdp, module_id=None, handler=None, **_kwargs):
        offer_sent.set()
        return "slow-live-sess"  # never invokes handler.on_answer -> would wait 20 s

    mock_signaling_client.send_offer.side_effect = _hanging_send_offer
    mock_signaling_client.send_answer = AsyncMock(return_value={"status": "ok"})

    live_offer, bpc = await _make_browser_offer(sendrecv_audio=False)
    ans_offer, apc = await _make_browser_offer(sendrecv_audio=True)
    live_task = asyncio.create_task(cam.async_handle_async_webrtc_offer(live_offer, "slow-v1", lambda _m: None))
    try:
        await asyncio.wait_for(offer_sent.wait(), timeout=2.0)
        await asyncio.sleep(0.02)

        ring_sdp = (
            "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\n"
            "a=group:BUNDLE 0 1\r\n"
            "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\nc=IN IP4 0.0.0.0\r\n"
            "a=rtpmap:111 opus/48000/2\r\na=mid:0\r\na=sendrecv\r\na=setup:actpass\r\n"
            "m=video 9 UDP/TLS/RTP/SAVPF 96\r\nc=IN IP4 0.0.0.0\r\n"
            "a=rtpmap:96 H264/90000\r\na=mid:1\r\na=sendonly\r\na=setup:actpass\r\n"
        )
        set_call(coord, {"session_id": SESSION_ID, "module_id": EXTERNAL_UNIT_ID, "sdp": ring_sdp})

        # Must finish well under 1 s (NOT block 20 s on the slow live start!).
        ans_msgs: list[object] = []
        await asyncio.wait_for(
            cam.async_handle_async_webrtc_offer(ans_offer, "fast-ring-ans", ans_msgs.append),
            timeout=1.5,
        )
        await asyncio.wait_for(live_task, timeout=1.5)
        assert any(isinstance(m, WebRTCAnswer) for m in ans_msgs)
        mock_signaling_client.send_terminate.assert_awaited_once_with("slow-live-sess")
    finally:
        if not live_task.done():
            live_task.cancel()
        await _close_pcs(bpc, apc)


async def test_viewer_closing_during_start_releases_device_session(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """Finding #6: close_webrtc_session arriving while relay is still starting releases the session."""
    from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    offer_sent = asyncio.Event()
    release_answer = asyncio.Event()
    dpc = RTCPeerConnection(RTCConfiguration(iceServers=[]))

    async def _delayed_send_offer(*, device_id, sdp, module_id=None, handler=None, **_kwargs):
        await dpc.setRemoteDescription(RTCSessionDescription(sdp, "offer"))
        for tr in dpc.getTransceivers():
            tr.direction = "sendonly" if tr.kind == "video" else "sendrecv"
        await dpc.setLocalDescription(await dpc.createAnswer())
        offer_sent.set()

        async def _later():
            await release_answer.wait()
            await handler.on_answer("early-close-sess", dpc.localDescription.sdp)

        asyncio.get_running_loop().create_task(_later())
        return "early-close-sess"

    mock_signaling_client.send_offer.side_effect = _delayed_send_offer
    offer, bpc = await _make_browser_offer(sendrecv_audio=False)
    task = asyncio.create_task(cam.async_handle_async_webrtc_offer(offer, "v-early-leave", lambda _m: None))
    try:
        await asyncio.wait_for(offer_sent.wait(), timeout=2.0)
        # Viewer closes tab BEFORE answer arrives!
        cam.close_webrtc_session("v-early-leave")
        release_answer.set()
        await asyncio.wait_for(task, timeout=3.0)
        await hass.async_block_till_done()
        mock_signaling_client.send_terminate.assert_awaited_once_with("early-close-sess")
    finally:
        await asyncio.sleep(0.05)
        await _close_pcs(bpc, dpc)


async def test_failed_viewer_connection_releases_device_session(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """Finding #7: a viewer whose PeerConnection reaches 'failed' is released and terminates the device."""
    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    device_pcs = _wire_fake_device_answer(mock_signaling_client, session_id="fail-viewer-sess")
    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    hub = hass.data[DOMAIN][entry.entry_id][RELAY_HUB_KEY]
    offer, bpc = await _make_browser_offer(sendrecv_audio=False)
    try:
        await cam.async_handle_async_webrtc_offer(offer, "v-vanish", lambda _m: None)
        viewer = hub._viewers["v-vanish"]
        # Simulate browser vanishing -> aiortc emits connectionstatechange with state == 'failed'.
        with patch.object(type(viewer._pc), "connectionState", new="failed"):
            viewer._pc.emit("connectionstatechange")
        await asyncio.sleep(0.15)
        await hass.async_block_till_done()
        assert not hub.has_viewer("v-vanish")
        mock_signaling_client.send_terminate.assert_awaited_once_with("fail-viewer-sess")
    finally:
        await _close_pcs(bpc, *device_pcs)


async def test_last_viewer_leaving_while_next_viewer_attaches_keeps_relay_alive(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """Finding #8: if viewer 1 leaves between viewer 2's acquire and add_sink, the relay stays alive."""
    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    device_pcs = _wire_fake_device_answer(mock_signaling_client, session_id="handoff-sess")
    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    hub = hass.data[DOMAIN][entry.entry_id][RELAY_HUB_KEY]
    offer1, pc1 = await _make_browser_offer(sendrecv_audio=False)
    _offer2, pc2 = await _make_browser_offer(sendrecv_audio=False)
    try:
        await cam.async_handle_async_webrtc_offer(offer1, "v-old", lambda _m: None)
        # Viewer 2 acquires the relay as a sink immediately; before it connects, viewer 1 leaves!
        sink2 = SimpleNamespace(
            relay=None,
            on_video_rtp=lambda _p: None,
            on_audio_rtp=lambda _p: None,
            on_upstream_closed=lambda _r: None,
            on_no_video=lambda: None,
        )
        relay = await hub.acquire(EXTERNAL_UNIT_ID, sink2)
        await hub.async_close_webrtc_session("v-old")
        # Relay MUST still be open and NOT terminated because sink2 is already in relay._sinks.
        assert not relay.session.is_closed
        mock_signaling_client.send_terminate.assert_not_awaited()
        # Releasing sink2 terminates the device session cleanly.
        await hub.release(sink2)
        mock_signaling_client.send_terminate.assert_awaited_once_with("handoff-sess")
    finally:
        await _close_pcs(pc1, pc2, *device_pcs)


# --- Findings 9-15: RTSP stop hang, ?auth= redaction, seq passthrough, PLI/REMB, slow RTSP, codec scope, replaced ---


async def test_rtsp_server_stop_does_not_hang_with_open_client(hass: HomeAssistant, mock_signaling_client) -> None:
    """Finding #9: LocalRTSPServer.stop() finishes promptly even with an open TCP client connected."""
    hub = RelayHub(
        hass,
        MagicMock(
            main_device_id=BRIDGE_MAC,
            turn_servers=[],
            untaken_call=lambda _m: False,
            has_taken_call=lambda _m: False,
            async_set_live_view=lambda _m, _v: None,
        ),
        mock_signaling_client,
    )
    await hub.async_start()
    url = hub.rtsp_url(EXTERNAL_UNIT_ID)
    assert url is not None
    port = int(url.split(":")[2].split("/")[0])
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(f"OPTIONS {url} RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
        await writer.drain()
        assert "200" in (await reader.readline()).decode("latin1")
        # Keep the client socket OPEN while stopping the server: must NOT hang on wait_closed().
        await asyncio.wait_for(hub._rtsp.stop(), timeout=1.0)
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()


async def test_rtsp_url_uses_auth_query_param_redacted_by_ha_stream(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """Finding #10: RTSP secret lives in ?auth= so HA stream redact_credentials hides it in ERROR logs."""
    from homeassistant.components.stream.worker import redact_credentials

    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    url = await cam.stream_source()
    assert url is not None
    m = re.fullmatch(r"rtsp://127\.0\.0\.1:(\d+)/live\?auth=([A-Za-z0-9_-]{20,})", url)
    assert m is not None, f"Expected /live?auth=<token>, got {url}"
    port, token = int(m.group(1)), m.group(2)

    redacted = redact_credentials(url)
    assert token not in redacted
    assert "auth=****" in redacted

    # Wrong auth token returns 404.
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(f"DESCRIBE rtsp://127.0.0.1:{port}/live?auth=wrong RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
        await writer.drain()
        assert "404" in (await reader.readline()).decode("latin1")
    finally:
        writer.close()
        await writer.wait_closed()


async def test_sequence_numbers_passed_through_unchanged_preserving_gaps() -> None:
    """Finding #11: both WebRTCViewer and _RTSPSink preserve the device's own RTP sequence numbers."""
    from aiortc.rtp import HeaderExtensionsMap, RtpPacket

    from custom_components.bticino_intercom.relay import WebRTCViewer, _RTSPSink

    # 1) _RTSPSink
    written: list[bytes] = []
    fake_writer = MagicMock()
    fake_writer.is_closing.return_value = False
    fake_writer.transport.get_write_buffer_size.return_value = 0
    fake_writer.write.side_effect = written.append
    sink = _RTSPSink(fake_writer)
    sink.playing = True
    sink.channels["video"] = 0
    for seq in (10, 11, 15):
        pkt = RtpPacket(
            payload_type=96, marker=1, sequence_number=seq, timestamp=seq * 3000, ssrc=1, payload=b"\x65\x01"
        )
        sink.on_video_rtp(pkt)
    rtsp_seqs = [struct.unpack("!H", frame[6:8])[0] for frame in written]
    assert rtsp_seqs == [10, 11, 15]

    # 2) WebRTCViewer
    sent_raw: list[bytes] = []

    async def _cap_send(data: bytes) -> None:
        sent_raw.append(data)

    viewer = WebRTCViewer("s1", lambda _m: None)
    viewer._connected = True
    viewer._ext_map = HeaderExtensionsMap()
    viewer._send_task = asyncio.create_task(viewer._run_sender())
    fake_transport = SimpleNamespace(state="connected", _send_rtp=_cap_send)
    viewer._senders["video"] = SimpleNamespace(transport=fake_transport, _ssrc=999)
    try:
        for seq in (10, 11, 15):
            pkt = RtpPacket(
                payload_type=96, marker=1, sequence_number=seq, timestamp=seq * 3000, ssrc=1, payload=b"\x65\x01"
            )
            viewer.on_video_rtp(pkt)
        await asyncio.sleep(0.02)
        webrtc_seqs = [RtpPacket.parse(raw).sequence_number for raw in sent_raw]
        assert webrtc_seqs == [10, 11, 15]
    finally:
        await viewer.close()


async def test_remb_ignored_and_pli_fir_throttled_to_one_per_second(mock_signaling_client) -> None:
    """Finding #12: REMB (fmt 15) does not request a keyframe; PLI (1) and FIR (4) throttle to <=1/s."""
    from aiortc.rtp import RtcpPsfbPacket

    from custom_components.bticino_intercom.relay import WebRTCViewer

    sess = DeviceLiveSession(
        signaling=mock_signaling_client,
        device_id=BRIDGE_MAC,
        module_id=EXTERNAL_UNIT_ID,
        on_video=lambda _p: None,
        on_audio=lambda _p: None,
    )
    sess._video_rx = SimpleNamespace(_send_rtcp_pli=AsyncMock())
    sess._last_video_ssrc = 12345

    relay = SimpleNamespace(session=sess)
    viewer = WebRTCViewer("v-rtcp", lambda _m: None)
    viewer.relay = relay
    offer, bpc = await _make_browser_offer(sendrecv_audio=False)
    try:
        await viewer.accept_offer(offer)
        dtls = viewer._senders["video"].transport
        # Send REMB (fmt=15): must NOT trigger PLI.
        remb = RtcpPsfbPacket(fmt=15, ssrc=1, media_ssrc=0, fci=b"REMB\x01\x00\x00\x00\x00\x00\x00\x01")
        await dtls._handle_rtcp_data(bytes(remb))
        assert sess.metrics.pli_sent == 0

        # Send PLI (fmt=1) + FIR (fmt=4) + PLI (fmt=1) back-to-back: at most 1/s!
        pli = RtcpPsfbPacket(fmt=1, ssrc=1, media_ssrc=12345)
        fir = RtcpPsfbPacket(fmt=4, ssrc=1, media_ssrc=12345, fci=b"\x00\x00\x30\x39\x01\x00\x00\x00")
        await dtls._handle_rtcp_data(bytes(pli))
        await dtls._handle_rtcp_data(bytes(fir))
        await dtls._handle_rtcp_data(bytes(pli))
        assert sess.metrics.pli_sent == 1
    finally:
        await viewer.close()
        await _close_pcs(bpc)


def test_slow_rtsp_client_dropped_above_write_buffer_limit() -> None:
    """Finding #13: _RTSPSink closes a slow client whose write buffer exceeds the cap."""
    from aiortc.rtp import RtpPacket

    from custom_components.bticino_intercom.relay import _RTSPSink

    fake_writer = MagicMock()
    fake_writer.is_closing.return_value = False
    fake_writer.transport.get_write_buffer_size.return_value = 2 * 1024 * 1024  # 2 MiB backlog
    sink = _RTSPSink(fake_writer)
    sink.playing = True
    sink.channels["video"] = 0
    pkt = RtpPacket(payload_type=96, marker=1, sequence_number=1, timestamp=3000, ssrc=1, payload=b"\x65\x01")
    sink.on_video_rtp(pkt)

    assert sink.closed is True
    fake_writer.close.assert_called_once()
    fake_writer.write.assert_not_called()


async def test_global_codecs_not_replaced_during_ice_gathering(mock_signaling_client) -> None:
    """Finding #14: codecs.CODECS is already restored before setLocalDescription (ICE gathering)."""
    import aiortc.codecs as codecs
    from aiortc import RTCPeerConnection

    orig_audio = list(codecs.CODECS["audio"])
    seen_during_sld: list[bool] = []
    orig_sld = RTCPeerConnection.setLocalDescription

    async def _spy_sld(self, desc):
        seen_during_sld.append(codecs.CODECS["audio"] == orig_audio)
        return await orig_sld(self, desc)

    device_pcs = _wire_fake_device_answer(mock_signaling_client, session_id="codec-scope-1")
    sess = DeviceLiveSession(
        signaling=mock_signaling_client,
        device_id=BRIDGE_MAC,
        module_id=EXTERNAL_UNIT_ID,
        on_video=lambda _p: None,
        on_audio=lambda _p: None,
    )
    try:
        with patch.object(RTCPeerConnection, "setLocalDescription", _spy_sld):
            await sess.start()
        assert seen_during_sld and all(seen_during_sld)
    finally:
        await sess.stop("test_done")
        await _close_pcs(*device_pcs)


async def test_viewers_receive_replaced_error_when_ring_answer_preempts_relay(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """Finding #15: viewers watching a live relay get WebRTCError(code='replaced') when a ring answer preempts it."""
    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    device_pcs = _wire_fake_device_answer(mock_signaling_client, session_id="preempt-msg-sess")
    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    live_msgs: list[object] = []
    live_offer, bpc = await _make_browser_offer(sendrecv_audio=False)
    ans_offer, apc = await _make_browser_offer(sendrecv_audio=True)
    try:
        await cam.async_handle_async_webrtc_offer(live_offer, "live-viewer", live_msgs.append)
        ring_sdp = (
            "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\n"
            "a=group:BUNDLE 0 1\r\n"
            "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\nc=IN IP4 0.0.0.0\r\n"
            "a=rtpmap:111 opus/48000/2\r\na=mid:0\r\na=sendrecv\r\na=setup:actpass\r\n"
            "m=video 9 UDP/TLS/RTP/SAVPF 96\r\nc=IN IP4 0.0.0.0\r\n"
            "a=rtpmap:96 H264/90000\r\na=mid:1\r\na=sendonly\r\na=setup:actpass\r\n"
        )
        set_call(coord, {"session_id": SESSION_ID, "module_id": EXTERNAL_UNIT_ID, "sdp": ring_sdp})
        mock_signaling_client.send_answer = AsyncMock(return_value={"status": "ok"})

        await cam.async_handle_async_webrtc_offer(ans_offer, "ring-answerer", lambda _m: None)
        errors = [m for m in live_msgs if isinstance(m, WebRTCError)]
        assert any(e.code == "replaced" for e in errors), f"Expected 'replaced' error, got {live_msgs}"
    finally:
        await _close_pcs(bpc, apc, *device_pcs)


# --- Second review (FINDINGS-2): faults 1-10 + subprocess Option-OFF check ---


async def test_f2_1_ring_answer_does_not_wait_for_slow_ha_stream_stopper(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """FINDINGS-2 #1: async_release_device terminates the relay first and does NOT wait for slow Stream.stop()."""
    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    device_pcs = _wire_fake_device_answer(mock_signaling_client, session_id="slow-stream-sess")
    hub = hass.data[DOMAIN][entry.entry_id][RELAY_HUB_KEY]
    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    stop_started = asyncio.Event()
    stop_release = asyncio.Event()
    order: list[str] = []

    async def _slow_stopper() -> None:
        order.append("stream_stop_start")
        stop_started.set()
        await stop_release.wait()

    hub.register_stream_stopper(EXTERNAL_UNIT_ID, _slow_stopper)
    orig_term = mock_signaling_client.send_terminate

    async def _track_term(sid: str):
        order.append(f"terminate:{sid}")
        return await orig_term(sid)

    mock_signaling_client.send_terminate = AsyncMock(side_effect=_track_term)
    offer, bpc = await _make_browser_offer(sendrecv_audio=False)
    try:
        await cam.async_handle_async_webrtc_offer(offer, "v-slow-stream", lambda _m: None)
        # Must return well under 0.5 s even while Stream.stop() is blocked!
        await asyncio.wait_for(hub.async_release_device(EXTERNAL_UNIT_ID, "ring_preempt"), timeout=0.5)
        assert order[0] == "terminate:slow-stream-sess", f"Expected terminate before stream stop, got {order}"
        stop_release.set()
        await asyncio.sleep(0.05)
    finally:
        stop_release.set()
        await _close_pcs(bpc, *device_pcs)


async def test_f2_2_concurrent_stop_waits_for_in_flight_terminate(mock_signaling_client) -> None:
    """FINDINGS-2 #2 (F5): a second stop() awaits the first stop()'s in-flight send_terminate before returning."""
    device_pcs = _wire_fake_device_answer(mock_signaling_client, session_id="inflight-term-sess")
    term_entered = asyncio.Event()
    term_finish = asyncio.Event()

    async def _slow_terminate(sid: str) -> None:
        term_entered.set()
        await term_finish.wait()

    mock_signaling_client.send_terminate = AsyncMock(side_effect=_slow_terminate)
    sess = DeviceLiveSession(
        signaling=mock_signaling_client,
        device_id=BRIDGE_MAC,
        module_id=EXTERNAL_UNIT_ID,
        on_video=lambda _p: None,
        on_audio=lambda _p: None,
    )
    try:
        await sess.start()
        bg_stop = asyncio.create_task(sess.stop("device_failed"))
        await asyncio.wait_for(term_entered.wait(), timeout=2.0)

        second_stop = asyncio.create_task(sess.stop("ring_preempt"))
        await asyncio.sleep(0.05)
        assert not second_stop.done(), "Second stop() returned before in-flight terminate finished!"

        term_finish.set()
        await asyncio.wait_for(asyncio.gather(bg_stop, second_stop), timeout=2.0)
        mock_signaling_client.send_terminate.assert_awaited_once_with("inflight-term-sess")
    finally:
        term_finish.set()
        await _close_pcs(*device_pcs)


def test_f2_3_sps_and_pps_are_not_counted_as_keyframes() -> None:
    """FINDINGS-2 #3 (F10): only IDR (NAL 5 / FU-A 5 / STAP-A containing 5) is a keyframe; SPS/PPS are not."""
    from custom_components.bticino_intercom.device_stream import parse_h264_rtp

    kf_sps, sps, _ = parse_h264_rtp(b"\x67\x42\xe0\x1f")
    kf_pps, _, pps = parse_h264_rtp(b"\x68\xce\x3c\x80")
    kf_idr, _, _ = parse_h264_rtp(b"\x65\x88\x84")
    kf_fua_idr, _, _ = parse_h264_rtp(b"\x7c\x85\x00\x01")
    kf_p, _, _ = parse_h264_rtp(b"\x41\x9a\x01")

    assert kf_sps is False and sps is not None
    assert kf_pps is False and pps is not None
    assert kf_idr is True
    assert kf_fua_idr is True
    assert kf_p is False


def test_f2_4_rtsp_keyframe_gate_does_not_open_before_play() -> None:
    """FINDINGS-2 #4 (F8): packets arriving before PLAY must not latch _seen_kf and leak P-frames first."""
    from aiortc.rtp import RtpPacket

    from custom_components.bticino_intercom.relay import _RTSPSink

    written: list[bytes] = []
    fake_writer = MagicMock()
    fake_writer.is_closing.return_value = False
    fake_writer.transport.get_write_buffer_size.return_value = 0
    fake_writer.write.side_effect = written.append

    sink = _RTSPSink(fake_writer)
    sink.channels["video"] = 0
    # IDR arrives while playing=False (during DESCRIBE/SETUP).
    sink.on_video_rtp(
        RtpPacket(payload_type=96, marker=1, sequence_number=1, timestamp=3000, ssrc=1, payload=b"\x65\x01")
    )
    assert written == []

    # Now PLAY starts; a P-frame arrives first -> MUST be dropped until a post-PLAY IDR arrives!
    sink.playing = True
    sink.on_video_rtp(
        RtpPacket(payload_type=96, marker=1, sequence_number=2, timestamp=6000, ssrc=1, payload=b"\x41\x01")
    )
    assert written == [], "P-frame leaked before post-PLAY IDR!"
    sink.on_video_rtp(
        RtpPacket(payload_type=96, marker=1, sequence_number=3, timestamp=9000, ssrc=1, payload=b"\x65\x02")
    )
    assert len(written) == 1


async def test_f2_5_cancellation_during_start_cleans_hub_pc_and_terminates_once(
    hass: HomeAssistant, mock_signaling_client
) -> None:
    """FINDINGS-2 #5 (F3): cancelling a task mid-start leaves nothing in _relays, closes PC, terminates once."""
    offer_sent = asyncio.Event()

    async def _hanging_offer(*, device_id, sdp, module_id=None, handler=None, **_kwargs):
        offer_sent.set()
        return "cancel-start-sess"

    mock_signaling_client.send_offer.side_effect = _hanging_offer
    hub = RelayHub(
        hass,
        MagicMock(
            main_device_id=BRIDGE_MAC,
            turn_servers=[],
            untaken_call=lambda _m: False,
            has_taken_call=lambda _m: False,
            async_set_live_view=lambda _m, _v: None,
        ),
        mock_signaling_client,
    )
    await hub.async_start()
    try:
        dummy_sink = SimpleNamespace(
            relay=None,
            on_video_rtp=lambda _p: None,
            on_audio_rtp=lambda _p: None,
            on_upstream_closed=lambda _r: None,
            on_no_video=lambda: None,
        )
        task = asyncio.create_task(hub.acquire(EXTERNAL_UNIT_ID, dummy_sink))
        await asyncio.wait_for(offer_sent.wait(), timeout=2.0)
        relay = hub._relays[EXTERNAL_UNIT_ID]
        pc = relay.session._pc
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)

        assert EXTERNAL_UNIT_ID not in hub._relays
        assert pc is not None and pc.connectionState == "closed"
        mock_signaling_client.send_terminate.assert_awaited_once_with("cancel-start-sess")

        # Also prove DeviceLiveSession.start() itself cleans up on direct CancelledError.
        offer_sent.clear()
        mock_signaling_client.send_terminate.reset_mock()
        direct = DeviceLiveSession(
            signaling=mock_signaling_client,
            device_id=BRIDGE_MAC,
            module_id=EXTERNAL_UNIT_ID,
            on_video=lambda _p: None,
            on_audio=lambda _p: None,
        )
        direct_task = asyncio.create_task(direct.start())
        await asyncio.wait_for(offer_sent.wait(), timeout=2.0)
        direct_pc = direct._pc
        direct_task.cancel()
        with suppress(asyncio.CancelledError):
            await direct_task
        assert direct.is_closed
        assert direct_pc is not None and direct_pc.connectionState == "closed"
        mock_signaling_client.send_terminate.assert_awaited_once_with("cancel-start-sess")
    finally:
        await hub.async_shutdown()


async def test_f2_6_camera_record_duration_not_clamped_to_25s(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """FINDINGS-2 #6 (F11): camera.record ('recorder' provider) keeps its full duration while HLS is clamped."""
    entry = _relay_config_entry(enabled=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    calls: list[tuple[str, int | None]] = []
    fake_stream = SimpleNamespace(
        dynamic_stream_settings=SimpleNamespace(preload_stream=False),
        add_provider=lambda fmt, timeout=None: calls.append((fmt, timeout)),
        stop=AsyncMock(),
    )
    with patch(
        "homeassistant.components.camera.Camera.async_create_stream", new_callable=AsyncMock, return_value=fake_stream
    ):
        stream = await cam.async_create_stream()

    stream.add_provider("recorder", timeout=30)
    stream.add_provider("recorder", timeout=120)
    stream.add_provider("hls", timeout=300)
    assert calls == [("recorder", 30), ("recorder", 120), ("hls", STREAM_IDLE_TIMEOUT_SECONDS)]


async def test_f2_7_failed_setup_does_not_leak_rtsp_server(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """FINDINGS-2 #7 (F14): ConfigEntryNotReady during first_refresh must not start or leak an RTSP server."""
    from pybticino.exceptions import ApiError

    entry = _relay_config_entry(enabled=True)
    mock_account.async_update_topology.side_effect = ApiError(500, "cloud down")
    servers_started: list[object] = []
    orig_start_server = asyncio.start_server

    async def _spy_start_server(*args, **kwargs):
        srv = await orig_start_server(*args, **kwargs)
        servers_started.append(srv)
        return srv

    with (
        patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock),
        patch("asyncio.start_server", side_effect=_spy_start_server),
    ):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert servers_started == [], f"Leaked RTSP server socket on setup retry: {servers_started}"


async def test_f2_8_duplicate_describe_releases_first_sink_and_udp_setup_returns_461(
    hass: HomeAssistant, mock_signaling_client
) -> None:
    """FINDINGS-2 #8 (F16): second DESCRIBE releases first sink; UDP SETUP without interleaved returns 461."""
    device_pcs = _wire_fake_device_answer(mock_signaling_client, session_id="rtsp-f16-sess")
    hub = RelayHub(
        hass,
        MagicMock(
            main_device_id=BRIDGE_MAC,
            turn_servers=[],
            untaken_call=lambda _m: False,
            has_taken_call=lambda _m: False,
            async_set_live_view=lambda _m, _v: None,
        ),
        mock_signaling_client,
    )
    await hub.async_start()
    url = hub.rtsp_url(EXTERNAL_UNIT_ID)
    assert url is not None
    port = int(url.split(":")[2].split("/")[0])
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:

        async def _req(req_str: str) -> str:
            writer.write(req_str.encode())
            await writer.drain()
            status = (await reader.readline()).decode("latin1")
            clen = 0
            while hline := (await reader.readline()).decode("latin1").strip():
                if hline.lower().startswith("content-length:"):
                    clen = int(hline.split(":", 1)[1].strip())
            if clen:
                await reader.readexactly(clen)
            return status

        assert "200" in await _req(f"DESCRIBE {url} RTSP/1.0\r\nCSeq: 1\r\n\r\n")
        assert "200" in await _req(f"DESCRIBE {url} RTSP/1.0\r\nCSeq: 2\r\n\r\n")
        # UDP SETUP without interleaved -> must answer 461 Unsupported Transport!
        udp_status = await _req(
            f"SETUP rtsp://127.0.0.1:{port}/live/track0 RTSP/1.0\r\nCSeq: 3\r\nTransport: RTP/AVP;unicast;client_port=5000-5001\r\n\r\n"
        )
        assert "461" in udp_status, f"Expected 461 for UDP SETUP, got {udp_status!r}"
        writer.close()
        await writer.wait_closed()
        await asyncio.sleep(0.15)
        # First sink MUST have been released on second DESCRIBE -> closing socket terminates device!
        mock_signaling_client.send_terminate.assert_awaited_once_with("rtsp-f16-sess")
    finally:
        await hub.async_shutdown()
        await _close_pcs(*device_pcs)


def test_f2_9_single_active_talker_and_negotiated_opus_pt_only(mock_signaling_client) -> None:
    """FINDINGS-2 #9 (F12b + Suspicion 5): only last talking viewer feeds _talk_queue, and non-Opus PT is ignored."""
    from aiortc.rtp import RtpPacket

    from custom_components.bticino_intercom.relay import WebRTCViewer

    sess = DeviceLiveSession(
        signaling=mock_signaling_client,
        device_id=BRIDGE_MAC,
        module_id=EXTERNAL_UNIT_ID,
        on_video=lambda _p: None,
        on_audio=lambda _p: None,
    )
    v1 = WebRTCViewer("v1", lambda _m: None)
    v2 = WebRTCViewer("v2", lambda _m: None)
    sess.set_talker(v1)
    sess.set_talker(v2)  # v2 is now the sole active talker

    sess.push_talk_opus(v1, b"SILENCE_FROM_V1")
    sess.push_talk_opus(v2, b"VOICE_FROM_V2")
    assert sess._talk_queue.qsize() == 1
    assert sess._talk_queue.get_nowait() == b"VOICE_FROM_V2"

    # Non-Opus PT (e.g. telephone-event PT 101 when negotiated Opus is 111) is dropped by WebRTCViewer.
    v2.relay = SimpleNamespace(session=sess)
    v2._pts["audio"] = 111
    v2._handle_browser_audio(RtpPacket(payload_type=101, sequence_number=1, timestamp=960, ssrc=1, payload=b"DTMF"))
    v2._handle_browser_audio(RtpPacket(payload_type=111, sequence_number=2, timestamp=1920, ssrc=1, payload=b"OPUS"))
    assert sess._talk_queue.qsize() == 1
    assert sess._talk_queue.get_nowait() == b"OPUS"


async def test_f2_10_unexpected_exception_text_not_leaked_to_viewer_or_warning(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    mock_signaling_client,
) -> None:
    """FINDINGS-2 #10 (Suspicion 6): raw unexpected exception text stays out of WARNING log and WebRTCError."""
    caplog.set_level(logging.WARNING)
    hub = RelayHub(
        hass,
        MagicMock(
            main_device_id=BRIDGE_MAC,
            turn_servers=[],
            untaken_call=lambda _m: False,
            has_taken_call=lambda _m: False,
            async_set_live_view=lambda _m, _v: None,
        ),
        mock_signaling_client,
    )
    await hub.async_start()
    secret = "turn-secret-host.internal:3478/tok123"
    mock_signaling_client.ensure_ready.side_effect = OSError(f"boom {secret}")
    msgs: list[object] = []
    offer, bpc = await _make_browser_offer(sendrecv_audio=False)
    try:
        await hub.async_handle_webrtc_offer(EXTERNAL_UNIT_ID, offer, "v-err", msgs.append)
    finally:
        await hub.async_shutdown()
        await _close_pcs(bpc)

    assert len(msgs) == 1 and isinstance(msgs[0], WebRTCError)
    assert secret not in msgs[0].message
    assert secret not in caplog.text
    assert "OSError" in caplog.text


def test_f2_option_off_subprocess_imports_no_aiortc() -> None:
    """FINDINGS-2 Tests: in a clean subprocess, importing integration/camera/config_flow loads zero aiortc modules."""
    import subprocess
    import sys

    code = """
import sys
for blocked in ("aiortc", "aioice", "pylibsrtp"):
    sys.modules[blocked] = None
import custom_components.bticino_intercom
import custom_components.bticino_intercom.camera
import custom_components.bticino_intercom.config_flow
import custom_components.bticino_intercom.diagnostics
leaked = [m for m in sys.modules if m.startswith(("custom_components.bticino_intercom.relay", "custom_components.bticino_intercom.device_stream"))]
assert not leaked, f"Relay modules loaded with option off: {leaked}"
"""
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr


def test_aiortc_private_hooks_match_pinned_version() -> None:
    """FINDINGS-2 Less code: full signature/attribute check of every aiortc private hook used lives in tests."""
    import inspect

    import aiortc
    import aiortc.codecs as codecs
    from aiortc import RTCDtlsTransport, RTCPeerConnection, RTCRtpReceiver, RTCRtpSender
    from aiortc.rtcrtpreceiver import StreamStatistics
    from aiortc.rtp import RtcpPacket, RtcpPsfbPacket, RtcpSrPacket

    assert aiortc.__version__ == AIORTC_VERSION
    assert list(inspect.signature(RTCRtpReceiver._handle_rtp_packet).parameters) == [
        "self",
        "packet",
        "arrival_time_ms",
    ]
    assert list(inspect.signature(RTCRtpReceiver._send_rtcp_pli).parameters) == ["self", "media_ssrc"]
    for obj, attr in (
        (RTCDtlsTransport, "_send_rtp"),
        (RTCDtlsTransport, "_handle_rtp_data"),
        (RTCDtlsTransport, "_handle_rtcp_data"),
        (RtcpPacket, "parse"),
        (StreamStatistics, "add"),
    ):
        assert callable(getattr(obj, attr, None))
    assert RtcpPsfbPacket is not None and RtcpSrPacket is not None
    assert "_ssrc" in inspect.getsource(RTCRtpSender.__init__)
    assert "__remote_streams" in inspect.getsource(RTCRtpReceiver.__init__)
    assert "__iceTransports" in inspect.getsource(RTCPeerConnection.__init__)
    assert "_ssl" in inspect.getsource(RTCDtlsTransport._setup_srtp)
    assert "_query_consent_task" in inspect.getsource(__import__("aioice.ice", fromlist=["Connection"]).Connection)
    assert isinstance(codecs.CODECS, dict) and isinstance(codecs.HEADER_EXTENSIONS, dict)
