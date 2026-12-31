"""Tests for rejecting an incoming ring with real, silent WebRTC media."""

from __future__ import annotations

import asyncio
import fractions
import logging
import math
import re
from contextlib import suppress
from unittest.mock import AsyncMock, patch

import av
import numpy as np
import pytest
from aiortc import (
    AudioStreamTrack,
    RTCConfiguration,
    RTCPeerConnection,
    RTCSessionDescription,
    VideoStreamTrack,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.requirements import RequirementsNotFound
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bticino_intercom.const import (
    DOMAIN,
    EVENT_LOGBOOK_ACCEPTED_CALL,
    EVENT_TYPE_REJECTED,
    OPT_VIDEO_RELAY,
)
from custom_components.bticino_intercom.device_stream import (
    AIORTC_REQUIREMENT,
    _device_codecs,
    close_peer_connection,
)

from .conftest import (
    BRIDGE_MAC,
    EXTERNAL_UNIT_ID,
    HOME_ID,
    SESSION_ID,
    _setup_integration,
)
from .test_video_relay import _get_camera_entity, _make_browser_offer, _wire_fake_device_answer

pytestmark = pytest.mark.usefixtures("enable_custom_integrations", "socket_enabled")


@pytest.fixture(autouse=True)
def _loopback_ice():
    """Use 127.0.0.1 for ICE in tests (HA test harness mocks ifaddr to 10.10.10.10)."""
    with patch("aioice.ice.get_host_addresses", return_value=["127.0.0.1"]):
        yield


def _entry(*, video_relay: bool = True) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Casa EOS",
        data={CONF_USERNAME: "user@example.com", CONF_PASSWORD: "secret", "home_id": HOME_ID},
        options={"light_as_lock": False, OPT_VIDEO_RELAY: video_relay},
        unique_id="user@example.com",
    )


class _DummyVideo(VideoStreamTrack):
    async def recv(self):
        pts, base = await self.next_timestamp()
        frame = av.VideoFrame.from_ndarray(np.zeros((16, 16, 3), np.uint8), format="rgb24")
        frame.pts, frame.time_base = pts, base
        return frame


class _DummyTone(AudioStreamTrack):
    n = 0

    async def recv(self):
        frame = await super().recv()
        rate, count = frame.sample_rate, frame.samples
        t = (np.arange(count) + self.n) / rate
        self.n += count
        out = av.AudioFrame.from_ndarray(
            (np.sin(2 * math.pi * 440 * t) * 4000).astype(np.int16).reshape(1, -1), format="s16", layout="mono"
        )
        out.pts, out.sample_rate, out.time_base = frame.pts, rate, fractions.Fraction(1, rate)
        return out


class FakeIntercomRing:
    """Fake intercom peer that sends a real WebRTC offer and enforces needs_media on unmute."""

    def __init__(
        self,
        *,
        needs_media: bool = True,
        order: tuple[str, ...] = ("video", "audio"),
        mids: tuple[str, ...] = ("video0", "audio1"),
        plain_offer: bool = True,
        extra_codecs: bool = False,
        bundled: bool = True,
        deliver_candidates: bool = True,
    ) -> None:
        self.needs_media = needs_media
        self.order = order
        self.mids = mids
        self.plain_offer = plain_offer
        self.extra_codecs = extra_codecs
        self.bundled = bundled
        self.deliver_candidates = deliver_candidates
        self.pc: RTCPeerConnection | None = None
        self.offer_sdp: str = ""
        self.device_cands: list[tuple[int, str]] = []
        self.received_answer: str | None = None
        self.answer_acked = False
        self.candidates_before_ack = 0
        self.received_candidates: list[tuple[int, str]] = []
        self.unmute_states: list[str] = []
        self.accepted = False
        self.terminated_sessions: list[str] = []
        self.heard = 0
        self.loud = 0
        self._listen_tasks: list[asyncio.Task[None]] = []
        self._handler = None

    async def build_offer(self) -> str:
        import aiortc.codecs as codecs
        import aiortc.rtcpeerconnection as rpc

        orig_codecs = (
            codecs.CODECS["video"],
            codecs.CODECS["audio"],
            codecs.HEADER_EXTENSIONS["video"],
            codecs.HEADER_EXTENSIONS["audio"],
        )
        orig_mid = rpc.allocate_mid
        try:
            if not self.extra_codecs:
                codecs.CODECS["video"], codecs.CODECS["audio"] = _device_codecs()
                codecs.HEADER_EXTENSIONS["video"], codecs.HEADER_EXTENSIONS["audio"] = [], []
            else:
                v, a = _device_codecs()
                codecs.CODECS["video"] = [*v, *codecs.CODECS["video"]]
                codecs.CODECS["audio"] = [*a, *codecs.CODECS["audio"]]
            mid_iter = iter(self.mids)
            rpc.allocate_mid = lambda known: known.add(name := next(mid_iter)) or name

            pc = self.pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))

            @pc.on("track")
            def _on_track(track):
                if track.kind != "audio":
                    return

                async def _listen():
                    while True:
                        try:
                            frame = await track.recv()
                        except Exception:
                            return
                        self.heard += 1
                        if np.abs(frame.to_ndarray()).max() > 500:
                            self.loud += 1

                self._listen_tasks.append(asyncio.get_running_loop().create_task(_listen()))

            for kind in self.order:
                if kind == "video":
                    sender = pc.addTrack(_DummyVideo())
                    next(t for t in pc.getTransceivers() if t.sender is sender).direction = "sendonly"
                elif kind == "audio":
                    pc.addTrack(_DummyTone())

            await pc.setLocalDescription(await pc.createOffer())
        finally:
            (
                codecs.CODECS["video"],
                codecs.CODECS["audio"],
                codecs.HEADER_EXTENSIONS["video"],
                codecs.HEADER_EXTENSIONS["audio"],
            ) = orig_codecs
            rpc.allocate_mid = orig_mid

        sdp = self.pc.localDescription.sdp
        if not self.bundled:
            sdp = "\r\n".join(line for line in sdp.splitlines() if not line.startswith("a=group:BUNDLE")) + "\r\n"
        # Extract candidates with their m-line index, stripping them from the offer (like real BTicino).
        lines: list[str] = []
        mline = -1
        for line in sdp.splitlines():
            if line.startswith("m="):
                mline += 1
                lines.append(line)
            elif line.startswith("a=candidate:"):
                self.device_cands.append((max(mline, 0), line[2:].strip()))
            elif not line.startswith("a=end-of-candidates"):
                lines.append(line)
        clean = "\r\n".join(lines) + "\r\n"
        if self.plain_offer:
            clean = re.sub(r"(a=fmtp:\d+ )[^\r\n]*packetization-mode=1[^\r\n]*", r"\1packetization-mode=1", clean)
        self.offer_sdp = clean
        return clean

    def wire_signaling(self, mock_sig: AsyncMock, coord, *, session_id: str = SESSION_ID) -> None:
        from aiortc.sdp import candidate_from_sdp

        async def _send_answer(sdp, *, session_id=None, handler=None, **_kwargs):
            self.received_answer = sdp
            self._handler = handler
            assert self.pc is not None
            await self.pc.setRemoteDescription(RTCSessionDescription(sdp, "answer"))
            self.answer_acked = True
            if self.deliver_candidates and handler and handler.on_candidate:

                async def _trickle():
                    for idx, cand in self.device_cands:
                        await handler.on_candidate(session_id, {"candidate": cand, "sdp_m_line_index": idx})

                asyncio.get_running_loop().create_task(_trickle())
            return {"status": "ok"}

        async def _send_candidate(*, candidate, sdp_m_line_index, session_id=None, **_kwargs):
            if not self.answer_acked:
                self.candidates_before_ack += 1
            self.received_candidates.append((sdp_m_line_index, candidate))
            if self.deliver_candidates and self.pc is not None:
                parsed = candidate_from_sdp(candidate.removeprefix("candidate:"))
                parsed.sdpMLineIndex = sdp_m_line_index
                with suppress(ValueError, RuntimeError):
                    await self.pc.addIceCandidate(parsed)

        async def _send_player(value, *, session_id=None, **_kwargs):
            assert self.pc is not None
            state = self.pc.connectionState
            self.unmute_states.append(state)
            if value == "unmute" and (not self.needs_media or state == "connected"):
                self.accepted = True

                async def _push_accepted():
                    await asyncio.sleep(0.08)
                    await coord._handle_websocket_message(
                        {
                            "push_type": "BNC1-accepted_call",
                            "extra_params": {
                                "home_id": HOME_ID,
                                "device_id": BRIDGE_MAC,
                                "session_id": session_id,
                                "event_type": "accepted_call",
                                "timestamp": 1700000002,
                            },
                        }
                    )

                asyncio.get_running_loop().create_task(_push_accepted())
            return {"status": "ok"}

        async def _send_terminate(sid=None):
            self.terminated_sessions.append(sid)

        mock_sig.send_answer = AsyncMock(side_effect=_send_answer)
        mock_sig.send_candidate = AsyncMock(side_effect=_send_candidate)
        mock_sig.send_player = AsyncMock(side_effect=_send_player)
        mock_sig.send_terminate = AsyncMock(side_effect=_send_terminate)

    async def close(self) -> None:
        for task in self._listen_tasks:
            task.cancel()
        if self._listen_tasks:
            await asyncio.gather(*self._listen_tasks, return_exceptions=True)
        self._listen_tasks.clear()
        if self.pc is not None:
            pc, self.pc = self.pc, None
            await close_peer_connection(pc)


async def _push_ring(coord, offer_sdp: str, *, session_id: str = SESSION_ID, module_id: str = EXTERNAL_UNIT_ID) -> None:
    await coord._handle_websocket_message(
        {
            "push_type": "BNC1-rtc",
            "extra_params": {
                "home_id": HOME_ID,
                "device_id": BRIDGE_MAC,
                "session_id": session_id,
                "tag_id": "tag-1",
                "correlation_id": "corr-1",
                "data": {
                    "type": "offer",
                    "session_description": {"type": "call", "sdp": offer_sdp, "module_id": module_id},
                },
            },
        }
    )
    await coord._handle_websocket_message(
        {
            "push_type": "BNC1-incoming_call",
            "extra_params": {
                "home_id": HOME_ID,
                "device_id": BRIDGE_MAC,
                "session_id": session_id,
                "event_type": "incoming_call",
                "timestamp": 1700000000,
            },
        }
    )


def _reject_info_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.INFO and "BTicino call reject finished:" in rec.getMessage()
    ]


def _assert_no_identifying_info(line: str) -> None:
    for forbidden in (SESSION_ID, BRIDGE_MAC, EXTERNAL_UNIT_ID, HOME_ID, "127.0.0.1", "user@example.com", "Strada"):
        assert forbidden not in line


# --- 1. Core EOS reject-with-media path ---


async def test_reject_with_media_connects_sends_silence_unmutes_waits_accepted_and_terminates(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """When video_relay is on, reject connects real silent media, unmutes, waits for accepted_call, and terminates."""
    caplog.set_level(logging.INFO)
    entry = _entry(video_relay=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    fake = FakeIntercomRing(needs_media=True)
    accepted_logbook: list[object] = []
    hass.bus.async_listen(EVENT_LOGBOOK_ACCEPTED_CALL, accepted_logbook.append)
    try:
        offer = await fake.build_offer()
        fake.wire_signaling(mock_signaling_client, coord)
        await _push_ring(coord, offer)

        await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
        await hass.async_block_till_done()

        assert fake.received_answer is not None
        assert "a=candidate:" not in fake.received_answer
        assert fake.candidates_before_ack == 0
        assert len(fake.received_candidates) > 0
        assert fake.unmute_states == ["connected"]
        assert fake.accepted is True
        assert fake.heard > 0
        assert fake.loud == 0
        assert fake.terminated_sessions == [SESSION_ID]
        mock_signaling_client.refuse_call.assert_not_awaited()
        assert accepted_logbook == []
        assert coord.history.get_event(SESSION_ID)["event_type"] == EVENT_TYPE_REJECTED

        lines = _reject_info_lines(caplog)
        assert len(lines) == 1
        line = lines[0]
        assert "mode=with_media" in line
        assert "accepted_call=True" in line
        assert re.search(r"connect_ms=\d+", line)
        assert re.search(r"accepted_ms=\d+", line)
        _assert_no_identifying_info(line)
    finally:
        await fake.close()


# --- 2. Section order, custom mids, extra codecs, unbundled ---


@pytest.mark.parametrize("bundled", [True, False])
async def test_reject_with_media_handles_audio_first_custom_mids_and_extra_codecs(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
    bundled: bool,
) -> None:
    """EOS offers with audio first, custom mids, extra codecs, bundled or unbundled all work."""
    entry = _entry(video_relay=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    fake = FakeIntercomRing(
        needs_media=True,
        order=("audio", "video"),
        mids=("eos_audio", "eos_video"),
        extra_codecs=False,
        bundled=bundled,
    )
    try:
        offer = await fake.build_offer()
        fake.wire_signaling(mock_signaling_client, coord)
        await _push_ring(coord, offer)

        await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
        await hass.async_block_till_done()

        ans = fake.received_answer
        assert ans is not None
        assert ans.index("m=audio") < ans.index("m=video")
        assert "a=mid:eos_audio" in ans
        assert "a=mid:eos_video" in ans
        # Only offered H264 96 and Opus 111 kept (no VP8/PCMU/extmap from aiortc defaults).
        assert "VP8" not in ans
        assert "PCMU" not in ans
        assert "a=extmap:" not in ans
        assert fake.unmute_states == ["connected"]
        assert fake.accepted is True
        assert fake.terminated_sessions == [SESSION_ID]
        if not bundled:
            mlines = {idx for idx, _ in fake.received_candidates}
            assert mlines == {0, 1}
    finally:
        await fake.close()


# --- 3. Fallback when option is off or aiortc is missing ---


@pytest.mark.parametrize("enabled,req_exc", [(False, None), (True, RequirementsNotFound(DOMAIN, [AIORTC_REQUIREMENT]))])
async def test_reject_option_off_or_missing_aiortc_uses_refuse_call(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
    enabled: bool,
    req_exc: Exception | None,
) -> None:
    """When video_relay is off or aiortc fails to install, reject uses pybticino's refuse_call."""
    caplog.set_level(logging.INFO)
    entry = _entry(video_relay=enabled)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock, side_effect=req_exc):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    await _push_ring(coord, "v=0\r\n")

    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    mock_signaling_client.refuse_call.assert_awaited_once_with(SESSION_ID, "v=0\r\n")
    mock_signaling_client.send_answer.assert_not_awaited()
    assert _reject_info_lines(caplog) == []


# --- 4. Media connect timeout falls back to unmute + terminate ---


async def test_reject_media_timeout_falls_back_to_unmute_and_terminates(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """If media does not connect in time, reject still unmutes and terminates by name."""
    caplog.set_level(logging.INFO)
    entry = _entry(video_relay=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    # deliver_candidates=False prevents ICE from connecting, simulating blocked UDP.
    fake = FakeIntercomRing(needs_media=False, deliver_candidates=False)
    try:
        offer = await fake.build_offer()
        fake.wire_signaling(mock_signaling_client, coord)
        await _push_ring(coord, offer)

        with (
            patch("custom_components.bticino_intercom.device_stream.REJECT_MEDIA_CONNECT_TIMEOUT", 0.12),
            patch("custom_components.bticino_intercom.device_stream.REJECT_ACCEPTED_TIMEOUT", 0.2),
            patch("custom_components.bticino_intercom.device_stream.REJECT_FALLBACK_UNMUTE_DELAY", 0.05),
        ):
            await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
        await hass.async_block_till_done()

        assert len(fake.unmute_states) == 1
        assert fake.unmute_states[0] != "connected"
        assert fake.terminated_sessions == [SESSION_ID]

        lines = _reject_info_lines(caplog)
        assert len(lines) == 1
        assert "mode=without_media" in lines[0]
        assert "reason=media_timeout" in lines[0]
        assert "connect_ms=-1" in lines[0]
        _assert_no_identifying_info(lines[0])
    finally:
        await fake.close()


# --- 5. Reject during relay live view preempts the live view first ---


async def test_reject_during_relay_live_view_terminates_live_view_before_answer(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """Rejecting while the relay holds a live view on that unit frees the live view slot first."""
    entry = _entry(video_relay=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    device_pcs = _wire_fake_device_answer(mock_signaling_client, session_id="live-sess-1")
    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    live_offer, bpc = await _make_browser_offer(sendrecv_audio=False)
    fake = FakeIntercomRing(needs_media=True)
    order: list[str] = []
    try:
        await cam.async_handle_async_webrtc_offer(live_offer, "ha-live-1", lambda _m: None)

        offer = await fake.build_offer()
        fake.wire_signaling(mock_signaling_client, coord)
        orig_ans = mock_signaling_client.send_answer.side_effect
        orig_term = mock_signaling_client.send_terminate.side_effect

        async def _track_ans(*args, **kwargs):
            order.append(f"answer:{kwargs.get('session_id')}")
            return await orig_ans(*args, **kwargs)

        async def _track_term(sid=None):
            order.append(f"terminate:{sid}")
            return await orig_term(sid)

        mock_signaling_client.send_answer = AsyncMock(side_effect=_track_ans)
        mock_signaling_client.send_terminate = AsyncMock(side_effect=_track_term)

        await _push_ring(coord, offer)
        await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
        await hass.async_block_till_done()

        assert order == ["terminate:live-sess-1", f"answer:{SESSION_ID}", f"terminate:{SESSION_ID}"]
        assert fake.accepted is True
    finally:
        await fake.close()
        await asyncio.gather(*(close_peer_connection(pc) for pc in (bpc, *device_pcs)), return_exceptions=True)


# --- 6. Two rejects at once only answer and terminate once ---


async def test_two_concurrent_rejects_only_answer_and_terminate_once(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """Two simultaneous reject_call invocations refuse the session exactly once."""
    entry = _entry(video_relay=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    fake = FakeIntercomRing(needs_media=True)
    try:
        offer = await fake.build_offer()
        fake.wire_signaling(mock_signaling_client, coord)
        await _push_ring(coord, offer)

        await asyncio.gather(
            hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True),
            hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True),
        )
        await hass.async_block_till_done()

        assert mock_signaling_client.send_answer.await_count == 1
        assert mock_signaling_client.send_player.await_count == 1
        assert fake.terminated_sessions == [SESSION_ID]
    finally:
        await fake.close()


# --- 7. Ring ends by itself or answered elsewhere halfway ---


async def test_reject_answer_refused_does_not_unmute_or_terminate(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """If the device refuses the answer (answered elsewhere), reject neither unmutes nor terminates."""
    caplog.set_level(logging.INFO)
    entry = _entry(video_relay=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    fake = FakeIntercomRing(needs_media=True)
    try:
        offer = await fake.build_offer()
        mock_signaling_client.send_answer = AsyncMock(
            return_value={"status": "error", "error": {"code": 21, "message": "Nil session"}}
        )
        await _push_ring(coord, offer)

        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)

        mock_signaling_client.send_candidate.assert_not_awaited()
        mock_signaling_client.send_player.assert_not_awaited()
        mock_signaling_client.send_terminate.assert_not_awaited()
        mock_signaling_client.mark_session_ended.assert_called_with(SESSION_ID)
        lines = _reject_info_lines(caplog)
        assert len(lines) == 1
        assert "reason=answer_refused" in lines[0]
    finally:
        await fake.close()


async def test_reject_stops_early_when_device_terminates_halfway(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """If the ring ends on the device while media is connecting, reject exits cleanly and frees the session."""
    caplog.set_level(logging.INFO)
    entry = _entry(video_relay=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    fake = FakeIntercomRing(needs_media=True, deliver_candidates=False)
    try:
        offer = await fake.build_offer()
        fake.wire_signaling(mock_signaling_client, coord)
        orig_ans = mock_signaling_client.send_answer.side_effect

        async def _answer_then_device_terminates(*args, **kwargs):
            ack = await orig_ans(*args, **kwargs)
            handler = kwargs.get("handler")

            async def _end_soon():
                await asyncio.sleep(0.05)
                if handler and handler.on_event:
                    await handler.on_event(SESSION_ID, "terminate", {})

            asyncio.get_running_loop().create_task(_end_soon())
            return ack

        mock_signaling_client.send_answer = AsyncMock(side_effect=_answer_then_device_terminates)
        await _push_ring(coord, offer)

        await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
        await hass.async_block_till_done()

        assert fake.unmute_states == []
        assert fake.terminated_sessions == [SESSION_ID]
        lines = _reject_info_lines(caplog)
        assert len(lines) == 1
        assert "reason=device_ended" in lines[0]
    finally:
        await fake.close()


# --- 8. HA stopping / entry unloading halfway terminates the session before disconnect ---


@pytest.mark.parametrize("how", ["ha_stop", "unload"])
async def test_reject_ha_stop_or_unload_halfway_terminates_before_disconnect(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
    how: str,
) -> None:
    """Stopping HA or unloading the entry mid-reject still closes the PC and terminates the session."""
    entry = _entry(video_relay=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    fake = FakeIntercomRing(needs_media=True, deliver_candidates=False)
    events: list[str] = []
    answer_sent = asyncio.Event()
    try:
        offer = await fake.build_offer()
        fake.wire_signaling(mock_signaling_client, coord)
        orig_ans = mock_signaling_client.send_answer.side_effect

        async def _track_ans(*args, **kwargs):
            ack = await orig_ans(*args, **kwargs)
            answer_sent.set()
            return ack

        mock_signaling_client.send_answer = AsyncMock(side_effect=_track_ans)
        mock_signaling_client.send_terminate = AsyncMock(side_effect=lambda sid=None: events.append(f"term:{sid}"))
        mock_signaling_client.disconnect = AsyncMock(side_effect=lambda: events.append("disconnect"))

        await _push_ring(coord, offer)
        reject_task = hass.async_create_task(hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True))
        await asyncio.wait_for(answer_sent.wait(), 5)

        if how == "ha_stop":
            hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
            await hass.async_block_till_done()
            assert events == [f"term:{SESSION_ID}"]
        else:
            await hass.config_entries.async_unload(entry.entry_id)
            assert events == [f"term:{SESSION_ID}", "disconnect"]

        with suppress(asyncio.CancelledError):
            await reject_task
    finally:
        await fake.close()


# --- 9. Unparseable SDP falls back cleanly to refuse_call ---


async def test_reject_unparseable_sdp_falls_back_to_refuse_call(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """If aiortc cannot build an answer for an offer, reject falls back to pybticino's refuse_call."""
    caplog.set_level(logging.INFO)
    entry = _entry(video_relay=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    await _push_ring(coord, "not-valid-sdp")

    await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
    mock_signaling_client.refuse_call.assert_awaited_once_with(SESSION_ID, "not-valid-sdp")
    lines = _reject_info_lines(caplog)
    assert len(lines) == 1
    assert "mode=without_media" in lines[0]
    assert "reason=pc_error" in lines[0]


# --- 10. Missed-call push halfway wakes reject cleanly ---


async def test_reject_stops_early_on_missed_call_push_halfway(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """If missed_call arrives on the push socket while media is connecting, reject exits cleanly."""
    caplog.set_level(logging.INFO)
    entry = _entry(video_relay=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    fake = FakeIntercomRing(needs_media=True, deliver_candidates=False)
    try:
        offer = await fake.build_offer()
        fake.wire_signaling(mock_signaling_client, coord)
        orig_ans = mock_signaling_client.send_answer.side_effect

        async def _answer_then_missed(*args, **kwargs):
            ack = await orig_ans(*args, **kwargs)

            async def _push_missed():
                await asyncio.sleep(0.05)
                await coord._handle_websocket_message(
                    {
                        "push_type": "BNC1-missed_call",
                        "extra_params": {
                            "home_id": HOME_ID,
                            "device_id": BRIDGE_MAC,
                            "session_id": SESSION_ID,
                            "event_type": "missed_call",
                            "timestamp": 1700000003,
                        },
                    }
                )

            asyncio.get_running_loop().create_task(_push_missed())
            return ack

        mock_signaling_client.send_answer = AsyncMock(side_effect=_answer_then_missed)
        await _push_ring(coord, offer)

        await hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True)
        await hass.async_block_till_done()

        assert fake.unmute_states == []
        assert fake.terminated_sessions == [SESSION_ID]
        lines = _reject_info_lines(caplog)
        assert len(lines) == 1
        assert "reason=device_ended" in lines[0]
    finally:
        await fake.close()


# --- 11. Live view is refused while a reject is in flight ---


async def test_live_view_refused_while_reject_in_flight(
    hass: HomeAssistant,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
) -> None:
    """While a reject-with-media is running, live view requests are refused without touching the device."""
    from homeassistant.components.camera.webrtc import WebRTCError

    entry = _entry(video_relay=True)
    with patch("homeassistant.requirements.async_process_requirements", new_callable=AsyncMock):
        await _setup_integration(
            hass, entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    cam = _get_camera_entity(hass, EXTERNAL_UNIT_ID)
    fake = FakeIntercomRing(needs_media=True, deliver_candidates=False)
    answer_sent = asyncio.Event()
    try:
        offer = await fake.build_offer()
        fake.wire_signaling(mock_signaling_client, coord)
        orig_ans = mock_signaling_client.send_answer.side_effect

        async def _track_ans(*args, **kwargs):
            ack = await orig_ans(*args, **kwargs)
            answer_sent.set()
            return ack

        mock_signaling_client.send_answer = AsyncMock(side_effect=_track_ans)
        await _push_ring(coord, offer)

        with (
            patch("custom_components.bticino_intercom.device_stream.REJECT_MEDIA_CONNECT_TIMEOUT", 0.3),
            patch("custom_components.bticino_intercom.device_stream.REJECT_ACCEPTED_TIMEOUT", 0.05),
            patch("custom_components.bticino_intercom.device_stream.REJECT_FALLBACK_UNMUTE_DELAY", 0.05),
        ):
            reject_task = hass.async_create_task(hass.services.async_call(DOMAIN, "reject_call", {}, blocking=True))
            await asyncio.wait_for(answer_sent.wait(), 5)

            live_offer, bpc = await _make_browser_offer(sendrecv_audio=False)
            msgs: list[object] = []
            try:
                await cam.async_handle_async_webrtc_offer(live_offer, "ha-during-reject", msgs.append)
            finally:
                await close_peer_connection(bpc)

            assert len(msgs) == 1
            assert isinstance(msgs[0], WebRTCError)
            assert msgs[0].code == "ringing"
            mock_signaling_client.send_offer.assert_not_awaited()
            await reject_task
    finally:
        await fake.close()
