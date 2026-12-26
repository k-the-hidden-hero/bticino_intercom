"""Device-side WebRTC live-view peer for BTicino intercoms (no HA imports)."""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from pybticino import SessionHandler, SignalingClient

_LOGGER = logging.getLogger(__name__)

AIORTC_VERSION = "1.18.0"
AIORTC_REQUIREMENT = f"aiortc=={AIORTC_VERSION}"
H264_PT, H264_BASELINE_PT, OPUS_PT = 96, 102, 111
OPUS_SILENCE_FRAME = b"\xf8\xff\xfe"  # 20 ms 48 kHz Opus silence
ANSWER_TIMEOUT_SECONDS = 20.0
NO_VIDEO_TIMEOUT_SECONDS = 10.0
MIN_VIDEO_FRAMES = 10


def assert_aiortc_version() -> None:
    """Verify the exact pinned aiortc version is installed."""
    import aiortc

    if aiortc.__version__ != AIORTC_VERSION:
        raise RuntimeError(f"Expected aiortc=={AIORTC_VERSION}, found {aiortc.__version__}")


def parse_h264_rtp(payload: bytes) -> tuple[bool, bytes | None, bytes | None]:
    """Return (is_idr_keyframe, sps_nalu, pps_nalu) for an H264 RTP payload."""
    if not payload:
        return False, None, None
    nal = payload[0] & 0x1F
    if nal == 5:
        return True, None, None
    if nal == 7:
        return False, payload, None
    if nal == 8:
        return False, None, payload
    if nal == 28 and len(payload) >= 2:  # FU-A start fragment of IDR
        return bool(payload[1] & 0x80) and (payload[1] & 0x1F) == 5, None, None
    if nal == 24:  # STAP-A
        kf, sps, pps, i = False, None, None, 1
        while i + 2 <= len(payload):
            size = int.from_bytes(payload[i : i + 2], "big")
            i += 2
            if size == 0 or i + size > len(payload):
                break
            unit, utype = payload[i : i + size], payload[i] & 0x1F
            kf = kf or utype == 5
            if utype == 7:
                sps = unit
            elif utype == 8:
                pps = unit
            i += size
        return kf, sps, pps
    return False, None, None


async def close_peer_connection(pc: Any) -> None:
    """Close an aiortc RTCPeerConnection and cancel any late aioice consent task."""
    ices = set(getattr(pc, "_RTCPeerConnection__iceTransports", ()) or ())
    for tr in pc.getTransceivers():
        for ep in (getattr(tr, "receiver", None), getattr(tr, "sender", None)):
            if (ice := getattr(getattr(ep, "transport", None), "transport", None)) is not None:
                ices.add(ice)
    with suppress(OSError, RuntimeError):
        await pc.close()
    for delay in (0, 0.01, 0.03):
        await asyncio.sleep(delay)
        for ice in ices:
            with suppress(OSError, RuntimeError):
                await ice.stop()
            task = getattr(getattr(ice, "_connection", None), "_query_consent_task", None)
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task


async def add_ice_candidate(pc: Any, raw: str, mline: int | None) -> None:
    """Parse one SDP candidate line and add it to ``pc``."""
    from aiortc.sdp import candidate_from_sdp

    if not raw:
        return
    with suppress(ValueError, RuntimeError):
        parsed = candidate_from_sdp(raw.removeprefix("candidate:"))
        parsed.sdpMLineIndex = mline or 0
        await pc.addIceCandidate(parsed)


def strip_candidates(sdp: str) -> tuple[str, list[str]]:
    """Remove candidate lines from SDP and return (clean_sdp, candidates)."""
    lines, cands = [], []
    for line in sdp.splitlines():
        if line.startswith("a=candidate:"):
            cands.append(line[2:].strip())
        elif not line.startswith("a=end-of-candidates"):
            lines.append(line)
    return "\r\n".join(lines) + "\r\n", cands


def build_ice_servers(raw_servers: list[dict[str, Any]] | None) -> list[Any]:
    """Convert Netatmo TURN dicts to aiortc RTCIceServer objects (UDP only)."""
    from aiortc import RTCIceServer

    out = []
    for entry in raw_servers or []:
        urls = entry.get("urls", entry.get("url", []))
        udp = [
            u
            for u in ([urls] if isinstance(urls, str) else urls)
            if not u.startswith("turns:") and "transport=tcp" not in u
        ]
        if udp:
            out.append(RTCIceServer(urls=udp, username=entry.get("username"), credential=entry.get("credential")))
    return out


@dataclass
class SessionMetrics:
    """Anonymised counters for the one-line session summary."""

    started_at: float = field(default_factory=time.monotonic)
    pkts_by_pt: Counter[int] = field(default_factory=Counter)
    bytes_by_pt: Counter[int] = field(default_factory=Counter)
    unrouted_by_pt: Counter[int] = field(default_factory=Counter)
    rtcp_sr: int = 0
    rtcp_in: int = 0
    frames: int = 0
    keyframes: int = 0
    sps_count: int = 0
    first_pkt_at: float | None = None
    first_keyframe_at: float | None = None
    pli_sent: int = 0
    pli_pending_at: float | None = None
    pli_response_ms: list[int] = field(default_factory=list)
    _last_seq: dict[tuple[int, int], int] = field(default_factory=dict)
    packets_lost: int = 0
    srtp_profile: str = "none"
    ice_types: str = "none"
    audio_received: bool = False

    def observe_raw_rtp(self, pt: int, ssrc: int, seq: int, size: int, *, routed: bool) -> None:
        """Count every incoming RTP packet before the router (including unknown PTs)."""
        if self.first_pkt_at is None:
            self.first_pkt_at = time.monotonic()
        self.pkts_by_pt[pt] += 1
        self.bytes_by_pt[pt] += size
        if not routed:
            self.unrouted_by_pt[pt] += 1
        if (prev := self._last_seq.get((pt, ssrc))) is not None:
            delta = (seq - prev) & 0xFFFF
            if 1 < delta < 0x8000:
                self.packets_lost += delta - 1
            elif delta == 0 or delta >= 0x8000:
                seq = prev
        self._last_seq[(pt, ssrc)] = seq

    def observe_media(self, *, is_video: bool, marker: bool, keyframe: bool, has_sps: bool = False) -> None:
        """Record routed video/audio RTP counters."""
        if not is_video:
            self.audio_received = True
            return
        self.frames += int(marker)
        self.sps_count += int(has_sps)
        if keyframe:
            now = time.monotonic()
            self.keyframes += 1
            if self.first_keyframe_at is None:
                self.first_keyframe_at = now
            if self.pli_pending_at is not None:
                self.pli_response_ms.append(round((now - self.pli_pending_at) * 1000))
                self.pli_pending_at = None

    def format_summary(self, ended_by: str) -> str:
        """Return a single anonymised log line (no ids, names, addresses or tokens)."""

        def _fmt(c: Counter[int]) -> str:
            return ",".join(f"{k}:{v}" for k, v in sorted(c.items())) or "none"

        elapsed = round(time.monotonic() - self.started_at, 2)
        first_pkt = round((self.first_pkt_at - self.started_at) * 1000) if self.first_pkt_at is not None else -1
        first_kf = (
            round((self.first_keyframe_at - self.started_at) * 1000) if self.first_keyframe_at is not None else -1
        )
        pli = ",".join(str(ms) for ms in self.pli_response_ms[:10]) or "none"
        return (
            f"BTicino relay session ended: seconds={elapsed} pkts_by_pt={{{_fmt(self.pkts_by_pt)}}} "
            f"bytes_by_pt={{{_fmt(self.bytes_by_pt)}}} unrouted_by_pt={{{_fmt(self.unrouted_by_pt)}}} "
            f"rtcp_sr={self.rtcp_sr} rtcp_in={self.rtcp_in} frames={self.frames} keyframes={self.keyframes} "
            f"sps={self.sps_count} first_pkt_ms={first_pkt} first_keyframe_ms={first_kf} "
            f"pli_sent={self.pli_sent} pli_response_ms=[{pli}] packets_lost={self.packets_lost} "
            f"srtp_profile={self.srtp_profile} ice_types={self.ice_types} "
            f"audio_received={self.audio_received} ended_by={ended_by}"
        )


def _device_codecs() -> tuple[list[Any], list[Any]]:
    from aiortc.rtcrtpparameters import RTCRtcpFeedback, RTCRtpCodecParameters

    fb = [RTCRtcpFeedback(type="nack"), RTCRtcpFeedback(type="nack", parameter="pli")]
    video = [
        RTCRtpCodecParameters(
            mimeType="video/H264",
            clockRate=90000,
            payloadType=pt,
            parameters={"level-asymmetry-allowed": "1", "packetization-mode": "1", "profile-level-id": prof},
            rtcpFeedback=fb,
        )
        for pt, prof in ((H264_PT, "42e01f"), (H264_BASELINE_PT, "42001f"))
    ]
    return video, [RTCRtpCodecParameters(mimeType="audio/opus", clockRate=48000, channels=2, payloadType=OPUS_PT)]


class DeviceLiveSession:
    """Single WebRTC live-view peer session to one BTicino external unit."""

    def __init__(
        self,
        signaling: SignalingClient,
        device_id: str,
        module_id: str,
        *,
        ice_servers: list[dict[str, Any]] | None = None,
        on_video: Callable[[Any], None],
        on_audio: Callable[[Any], None],
        on_closed: Callable[[str], None] | None = None,
        on_no_video: Callable[[], None] | None = None,
        no_video_timeout: float = NO_VIDEO_TIMEOUT_SECONDS,
        answer_timeout: float = ANSWER_TIMEOUT_SECONDS,
    ) -> None:
        self._signaling, self._device_id, self._module_id = signaling, device_id, module_id
        self._ice_servers = ice_servers
        self._on_video, self._on_audio = on_video, on_audio
        self._on_closed, self._on_no_video = on_closed, on_no_video
        self._no_video_timeout, self._answer_timeout = no_video_timeout, answer_timeout
        self.metrics = SessionMetrics()
        self.device_session: str | None = None
        self._pc: Any = None
        self._video_rx: Any = None
        self._audio_tx: Any = None
        self._last_video_ssrc: int | None = None
        self._sps: bytes | None = None
        self._pps: bytes | None = None
        self._active_talker: Any = None
        self._talk_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=32)
        self._media_connected = asyncio.Event()
        self._answer_received = asyncio.Event()
        self._stop_done = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._last_pli_at = 0.0
        self._closed = False

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def sprop_parameter_sets(self) -> str | None:
        if self._sps and self._pps:
            return f"{base64.b64encode(self._sps).decode()},{base64.b64encode(self._pps).decode()}"
        return None

    def set_talker(self, talker: Any) -> None:
        """Designate the single viewer allowed to send audio to the device."""
        if talker is not self._active_talker:
            self._active_talker = talker
            while not self._talk_queue.empty():
                with suppress(asyncio.QueueEmpty):
                    self._talk_queue.get_nowait()

    def push_talk_opus(self, talker: Any, payload: bytes) -> None:
        """Queue an Opus RTP payload from the active talker only."""
        if self._closed or talker is not self._active_talker:
            return
        if self._talk_queue.full():
            with suppress(asyncio.QueueEmpty):
                self._talk_queue.get_nowait()
        with suppress(asyncio.QueueFull):
            self._talk_queue.put_nowait(payload)

    def request_keyframe(self) -> None:
        """Send RTCP PLI to the device, throttled to at most once per second."""
        if self._closed or self._video_rx is None or self._last_video_ssrc is None:
            return
        now = time.monotonic()
        if now - self._last_pli_at < 1.0:
            return
        self._last_pli_at = now
        self.metrics.pli_sent += 1
        if self.metrics.pli_pending_at is None:
            self.metrics.pli_pending_at = now
        ssrc = self._last_video_ssrc

        async def _send() -> None:
            with suppress(ConnectionError, OSError, RuntimeError):
                await self._video_rx._send_rtcp_pli(ssrc)

        asyncio.get_running_loop().create_task(_send())

    def _capture_transport_info(self) -> None:
        if self._pc is None:
            return
        for tr in self._pc.getTransceivers():
            if not (dtls := getattr(tr.receiver, "transport", None) or getattr(tr.sender, "transport", None)):
                continue
            with suppress(AttributeError, RuntimeError):
                if (ssl_obj := getattr(dtls, "_ssl", None)) and (prof := ssl_obj.get_selected_srtp_profile()):
                    self.metrics.srtp_profile = prof.decode() if isinstance(prof, bytes) else str(prof)
            with suppress(AttributeError, RuntimeError):
                if conn := getattr(getattr(dtls, "transport", None), "_connection", None):
                    for pair in conn.get_statistics():
                        if pair.selected:
                            self.metrics.ice_types = f"{pair.local_candidate.type}->{pair.remote_candidate.type}"
                            break

    async def start(self) -> None:
        """Open a live-view session with the intercom via SignalingClient."""
        import aiortc.codecs as codecs
        from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

        pc = self._pc = RTCPeerConnection(RTCConfiguration(iceServers=build_ice_servers(self._ice_servers)))

        @pc.on("connectionstatechange")
        def _on_state() -> None:
            if pc.connectionState == "connected":
                self._capture_transport_info()
                self._media_connected.set()
            elif pc.connectionState in ("failed", "closed") and not self._closed:
                asyncio.get_running_loop().create_task(self.stop(f"device_{pc.connectionState}"))

        async def _add_ice(ice: dict[str, Any]) -> None:
            await add_ice_candidate(pc, ice.get("candidate", ""), ice.get("sdp_m_line_index", ice.get("sdpMLineIndex")))

        try:
            pc.addTransceiver("audio", direction="sendrecv")
            pc.addTransceiver("video", direction="recvonly")
            self._hook_receivers(pc)
            orig = (
                codecs.CODECS["video"],
                codecs.CODECS["audio"],
                codecs.HEADER_EXTENSIONS["video"],
                codecs.HEADER_EXTENSIONS["audio"],
            )
            try:
                codecs.CODECS["video"], codecs.CODECS["audio"] = _device_codecs()
                codecs.HEADER_EXTENSIONS["video"], codecs.HEADER_EXTENSIONS["audio"] = [], []
                offer = await pc.createOffer()
            finally:
                (
                    codecs.CODECS["video"],
                    codecs.CODECS["audio"],
                    codecs.HEADER_EXTENSIONS["video"],
                    codecs.HEADER_EXTENSIONS["audio"],
                ) = orig
            await pc.setLocalDescription(offer)

            offer_sdp, local_cands = strip_candidates(pc.localDescription.sdp)
            answer_sdp, remote_cands, sig_err = [], [], []

            async def on_answer(dev_sess: str, sdp: str) -> None:
                self.device_session = dev_sess
                answer_sdp.append(sdp)
                self._answer_received.set()

            async def on_candidate(_dev_sess: str, ice: dict[str, Any]) -> None:
                if not self._closed:
                    await _add_ice(ice) if answer_sdp else remote_cands.append(ice)

            async def on_event(dev_sess: str, event_type: str, data: dict[str, Any]) -> None:
                self.device_session = dev_sess
                sig_err.append(str((data.get("data", {}).get("error") or {}).get("message", event_type)))
                self._answer_received.set()
                if not self._closed:
                    asyncio.get_running_loop().create_task(self.stop(f"signaling_{event_type}"))

            await self._signaling.ensure_ready()
            if self._closed:
                raise RuntimeError("Session closed during start")
            self.device_session = await self._signaling.send_offer(
                device_id=self._device_id,
                sdp=offer_sdp,
                module_id=self._module_id,
                handler=SessionHandler(on_answer=on_answer, on_candidate=on_candidate, on_event=on_event),
            )
            if self._closed:
                raise RuntimeError("Session closed during start")

            async with asyncio.timeout(self._answer_timeout):
                await self._answer_received.wait()
            if sig_err:
                raise RuntimeError(sig_err[0])
            if not answer_sdp or self._closed:
                raise RuntimeError("No SDP answer received")

            await pc.setRemoteDescription(RTCSessionDescription(answer_sdp[0], "answer"))
            self._hook_dtls_counters(pc)
            for cand in local_cands:
                await self._signaling.send_candidate(candidate=cand, sdp_m_line_index=0, session_id=self.device_session)
            for ice in remote_cands:
                await _add_ice(ice)

            loop = asyncio.get_running_loop()
            self._tasks = [
                loop.create_task(self._run_outgoing_audio()),
                loop.create_task(self._run_no_video_watchdog()),
            ]
        except BaseException:
            await self.stop("start_error", warn=True)
            raise

    def _hook_dtls_counters(self, pc: Any) -> None:
        from aiortc.rtp import RtcpPacket, RtcpSrPacket, RtpPacket

        seen: set[int] = set()
        for tr in pc.getTransceivers():
            dtls = getattr(tr.receiver, "transport", None)
            if dtls is None or id(dtls) in seen:
                continue
            seen.add(id(dtls))
            orig_rtp, orig_rtcp = dtls._handle_rtp_data, dtls._handle_rtcp_data

            async def _count_rtp(data: bytes, arrival_time_ms: int, _dtls=dtls, _orig=orig_rtp) -> None:
                if not self._closed:
                    with suppress(ValueError):
                        pkt = RtpPacket.parse(data, _dtls._rtp_header_extensions_map)
                        self.metrics.observe_raw_rtp(
                            pkt.payload_type,
                            pkt.ssrc,
                            pkt.sequence_number,
                            len(pkt.payload),
                            routed=_dtls._rtp_router.route_rtp(pkt) is not None,
                        )
                await _orig(data, arrival_time_ms)

            async def _count_rtcp(data: bytes, _orig=orig_rtcp) -> None:
                if not self._closed:
                    with suppress(ValueError):
                        for pkt in RtcpPacket.parse(data):
                            self.metrics.rtcp_in += 1
                            self.metrics.rtcp_sr += int(isinstance(pkt, RtcpSrPacket))
                await _orig(data)

            dtls._handle_rtp_data, dtls._handle_rtcp_data = _count_rtp, _count_rtcp

    def _hook_receivers(self, pc: Any) -> None:
        from aiortc.rtcrtpreceiver import StreamStatistics

        def _feed(rx: Any, pkt: Any, rate: int) -> None:
            streams = rx._RTCRtpReceiver__remote_streams
            streams.setdefault(pkt.ssrc, StreamStatistics(rate)).add(pkt)

        for tr in pc.getTransceivers():
            if tr.kind == "video":
                self._video_rx = rx = tr.receiver

                async def _on_video(packet: Any, arrival_time_ms: int, _rx=rx) -> None:
                    if self._closed:
                        return
                    _feed(_rx, packet, 90000)
                    self._last_video_ssrc = packet.ssrc
                    kf, sps, pps = parse_h264_rtp(packet.payload)
                    self._sps, self._pps = sps or self._sps, pps or self._pps
                    self.metrics.observe_media(
                        is_video=True, marker=bool(packet.marker), keyframe=kf, has_sps=sps is not None
                    )
                    self._on_video(packet)

                rx._handle_rtp_packet = _on_video
            elif tr.kind == "audio":
                self._audio_tx, rx = tr.sender, tr.receiver

                async def _on_audio(packet: Any, arrival_time_ms: int, _rx=rx) -> None:
                    if self._closed:
                        return
                    _feed(_rx, packet, 48000)
                    self.metrics.observe_media(is_video=False, marker=False, keyframe=False)
                    self._on_audio(packet)

                rx._handle_rtp_packet = _on_audio

    async def _run_outgoing_audio(self) -> None:
        from aiortc.rtp import HeaderExtensionsMap, RtpPacket

        try:
            await self._media_connected.wait()
            if (sender := self._audio_tx) is None:
                return
            ext_map, seq, ts, ssrc, next_tick = HeaderExtensionsMap(), 1, 0, sender._ssrc, time.monotonic()
            while not self._closed:
                if not (transport := sender.transport) or transport.state != "connected":
                    await asyncio.sleep(0.02)
                    continue
                try:
                    payload = self._talk_queue.get_nowait()
                except asyncio.QueueEmpty:
                    payload = OPUS_SILENCE_FRAME
                pkt = RtpPacket(payload_type=OPUS_PT, sequence_number=seq, timestamp=ts, ssrc=ssrc, payload=payload)
                with suppress(ConnectionError, OSError, RuntimeError):
                    await transport._send_rtp(pkt.serialize(ext_map))
                seq, ts, next_tick = (seq + 1) & 0xFFFF, (ts + 960) & 0xFFFFFFFF, next_tick + 0.02
                if (delay := next_tick - time.monotonic()) > 0:
                    await asyncio.sleep(delay)
                else:
                    next_tick = time.monotonic()
        except asyncio.CancelledError:
            pass

    async def _run_no_video_watchdog(self) -> None:
        try:
            await asyncio.sleep(self._no_video_timeout)
            if not self._closed and self.metrics.frames < MIN_VIDEO_FRAMES:
                if self._on_no_video is not None:
                    self._on_no_video()
                await self.stop("no_video_timeout", warn=True)
        except asyncio.CancelledError:
            pass

    async def stop(self, reason: str = "stopped", *, warn: bool = False) -> None:
        """Tear down the peer connection, log the summary, and terminate the device session."""
        if self._closed:
            await self._stop_done.wait()
            return
        self._closed = True
        self._answer_received.set()
        self._media_connected.set()
        try:
            current = asyncio.current_task()
            for task in self._tasks:
                if task is not current and not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
            self._tasks.clear()
            self._capture_transport_info()
            (_LOGGER.warning if warn or self.metrics.frames < MIN_VIDEO_FRAMES else _LOGGER.info)(
                "%s", self.metrics.format_summary(reason)
            )
            if self._pc is not None:
                pc, self._pc = self._pc, None
                await close_peer_connection(pc)
            if session_id := self.device_session:
                self.device_session = None
                try:
                    await self._signaling.ensure_connected()
                    await self._signaling.send_terminate(session_id)
                except Exception as err:  # pylint: disable=broad-except
                    _LOGGER.debug("Terminate for relay session failed: %s", type(err).__name__)
            if self._on_closed is not None:
                cb, self._on_closed = self._on_closed, None
                cb(reason)
        finally:
            self._stop_done.set()
