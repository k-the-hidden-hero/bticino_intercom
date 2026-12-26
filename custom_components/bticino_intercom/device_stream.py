"""Device-side WebRTC live-view peer for BTicino intercoms (no HA imports).

Terminates one raw-RTP WebRTC live-view session with the intercom using
H264 (96/102) and Opus (111), sends continuous 20 ms Opus silence (or talker
audio), records anonymised session telemetry, and always sends ``terminate``.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import logging
import time
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from pybticino import SessionHandler, SignalingClient

_LOGGER = logging.getLogger(__name__)

# Exact aiortc version whose private hooks we rely on.
AIORTC_VERSION = "1.18.0"
AIORTC_REQUIREMENT = f"aiortc=={AIORTC_VERSION}"

H264_PT = 96
H264_BASELINE_PT = 102
OPUS_PT = 111
OPUS_SILENCE_FRAME = b"\xf8\xff\xfe"  # 20 ms 48 kHz Opus silence

ANSWER_TIMEOUT_SECONDS = 20.0
NO_VIDEO_TIMEOUT_SECONDS = 10.0

_CODEC_LOCK = asyncio.Lock()


def assert_aiortc_hooks() -> None:
    """Verify the pinned aiortc version and every private hook we rely on."""
    import aiortc
    import aiortc.codecs as codecs
    from aiortc import RTCDtlsTransport, RTCIceTransport, RTCRtpReceiver, RTCRtpSender
    from aiortc.rtp import RtcpPacket, RtcpPsfbPacket

    if aiortc.__version__ != AIORTC_VERSION:
        raise RuntimeError(f"Expected aiortc=={AIORTC_VERSION}, found {aiortc.__version__}")
    if list(inspect.signature(RTCRtpReceiver._handle_rtp_packet).parameters) != ["self", "packet", "arrival_time_ms"]:
        raise RuntimeError("RTCRtpReceiver._handle_rtp_packet signature changed")
    if list(inspect.signature(RTCRtpReceiver._send_rtcp_pli).parameters) != ["self", "media_ssrc"]:
        raise RuntimeError("RTCRtpReceiver._send_rtcp_pli signature changed")
    for obj, attr in (
        (RTCDtlsTransport, "_send_rtp"),
        (RTCDtlsTransport, "_handle_rtcp_data"),
        (RTCDtlsTransport, "_setup_srtp"),
        (RTCIceTransport, "start"),
        (RtcpPacket, "parse"),
    ):
        if not callable(getattr(obj, attr, None)):
            raise RuntimeError(f"{obj.__name__}.{attr} missing")
    if RtcpPsfbPacket is None or "_ssrc" not in inspect.getsource(RTCRtpSender.__init__):
        raise RuntimeError("aiortc RTP sender/RTCP hooks changed")
    if not isinstance(codecs.CODECS, dict) or not isinstance(codecs.HEADER_EXTENSIONS, dict):
        raise RuntimeError("aiortc.codecs registries changed")


def parse_h264_rtp(payload: bytes) -> tuple[bool, bytes | None, bytes | None]:
    """Return (is_keyframe, sps_nalu, pps_nalu) for an H264 RTP payload."""
    if not payload:
        return False, None, None
    nal = payload[0] & 0x1F
    if nal == 7:
        return True, payload, None
    if nal == 8:
        return True, None, payload
    if nal == 5:
        return True, None, None
    if nal == 28 and len(payload) >= 2:  # FU-A start fragment of IDR
        return bool(payload[1] & 0x80) and (payload[1] & 0x1F) == 5, None, None
    if nal == 24:  # STAP-A
        kf, sps, pps, i = False, None, None, 1
        while i + 2 <= len(payload):
            size = int.from_bytes(payload[i : i + 2], "big")
            i += 2
            if size == 0 or i + size > len(payload):
                break
            unit = payload[i : i + size]
            utype = unit[0] & 0x1F
            if utype in (5, 7, 8):
                kf = True
            if utype == 7:
                sps = unit
            elif utype == 8:
                pps = unit
            i += size
        return kf, sps, pps
    return False, None, None


async def close_peer_connection(pc: Any) -> None:
    """Close an aiortc RTCPeerConnection and cancel any late aioice consent task."""
    ice_transports = set(getattr(pc, "_RTCPeerConnection__iceTransports", ()) or ())
    for tr in pc.getTransceivers():
        for ep in (getattr(tr, "receiver", None), getattr(tr, "sender", None)):
            if (ice := getattr(getattr(ep, "transport", None), "transport", None)) is not None:
                ice_transports.add(ice)
    with suppress(Exception):
        await pc.close()
    for delay in (0, 0.01):
        await asyncio.sleep(delay)
        for ice in ice_transports:
            with suppress(Exception):
                await ice.stop()
            task = getattr(getattr(ice, "_connection", None), "_query_consent_task", None)
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task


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
        urls = [urls] if isinstance(urls, str) else list(urls)
        udp = [u for u in urls if not u.startswith("turns:") and "transport=tcp" not in u]
        if udp:
            out.append(RTCIceServer(urls=udp, username=entry.get("username"), credential=entry.get("credential")))
    return out


@dataclass
class SessionMetrics:
    """Anonymised counters for the one-line session summary."""

    started_at: float = field(default_factory=time.monotonic)
    pkts_by_pt: Counter[int] = field(default_factory=Counter)
    bytes_by_pt: Counter[int] = field(default_factory=Counter)
    frames: int = 0
    keyframes: int = 0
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
    video_received: bool = False

    def observe_packet(
        self, pt: int, ssrc: int, seq: int, size: int, *, is_video: bool, marker: bool, keyframe: bool
    ) -> None:
        now = time.monotonic()
        if self.first_pkt_at is None:
            self.first_pkt_at = now
        self.pkts_by_pt[pt] += 1
        self.bytes_by_pt[pt] += size
        key = (pt, ssrc)
        if (prev := self._last_seq.get(key)) is not None:
            delta = (seq - prev) & 0xFFFF
            if 1 < delta < 0x8000:
                self.packets_lost += delta - 1
            elif delta == 0 or delta >= 0x8000:
                seq = prev  # Duplicate or out-of-order.
        self._last_seq[key] = seq
        if is_video:
            self.video_received = True
            if marker:
                self.frames += 1
            if keyframe:
                self.keyframes += 1
                if self.first_keyframe_at is None:
                    self.first_keyframe_at = now
                if self.pli_pending_at is not None:
                    self.pli_response_ms.append(round((now - self.pli_pending_at) * 1000))
                    self.pli_pending_at = None
        else:
            self.audio_received = True

    def format_summary(self, ended_by: str) -> str:
        """Return a single anonymised log line (no ids, names, addresses or tokens)."""
        elapsed = round(time.monotonic() - self.started_at, 2)
        first_pkt = round((self.first_pkt_at - self.started_at) * 1000) if self.first_pkt_at is not None else -1
        first_kf = (
            round((self.first_keyframe_at - self.started_at) * 1000) if self.first_keyframe_at is not None else -1
        )
        pkts = ",".join(f"{pt}:{n}" for pt, n in sorted(self.pkts_by_pt.items())) or "none"
        nbytes = ",".join(f"{pt}:{n}" for pt, n in sorted(self.bytes_by_pt.items())) or "none"
        pli_resp = ",".join(str(ms) for ms in self.pli_response_ms[:10]) or "none"
        return (
            f"BTicino relay session ended: seconds={elapsed} pkts_by_pt={{{pkts}}} bytes_by_pt={{{nbytes}}} "
            f"frames={self.frames} keyframes={self.keyframes} first_pkt_ms={first_pkt} "
            f"first_keyframe_ms={first_kf} pli_sent={self.pli_sent} pli_response_ms=[{pli_resp}] "
            f"packets_lost={self.packets_lost} srtp_profile={self.srtp_profile} "
            f"ice_types={self.ice_types} audio_received={self.audio_received} ended_by={ended_by}"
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
    audio = [RTCRtpCodecParameters(mimeType="audio/opus", clockRate=48000, channels=2, payloadType=OPUS_PT)]
    return video, audio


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
        self._signaling = signaling
        self._device_id = device_id
        self._module_id = module_id
        self._ice_servers = ice_servers
        self._on_video = on_video
        self._on_audio = on_audio
        self._on_closed = on_closed
        self._on_no_video = on_no_video
        self._no_video_timeout = no_video_timeout
        self._answer_timeout = answer_timeout

        self.metrics = SessionMetrics()
        self.device_session: str | None = None
        self._pc: Any = None
        self._video_rx: Any = None
        self._audio_tx: Any = None
        self._last_video_ssrc: int | None = None
        self._sps: bytes | None = None
        self._pps: bytes | None = None
        self._talk_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=32)
        self._media_connected = asyncio.Event()
        self._answer_received = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._closed = False
        self._stopping = False
        self._summary_logged = False

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def sprop_parameter_sets(self) -> str | None:
        if self._sps and self._pps:
            return f"{base64.b64encode(self._sps).decode()},{base64.b64encode(self._pps).decode()}"
        return None

    def push_talk_opus(self, payload: bytes) -> None:
        if self._closed:
            return
        if self._talk_queue.full():
            with suppress(asyncio.QueueEmpty):
                self._talk_queue.get_nowait()
        with suppress(asyncio.QueueFull):
            self._talk_queue.put_nowait(payload)

    def request_keyframe(self) -> None:
        if self._closed or self._video_rx is None or self._last_video_ssrc is None:
            return
        self.metrics.pli_sent += 1
        if self.metrics.pli_pending_at is None:
            self.metrics.pli_pending_at = time.monotonic()
        ssrc = self._last_video_ssrc

        async def _send() -> None:
            with suppress(Exception):
                await self._video_rx._send_rtcp_pli(ssrc)

        asyncio.get_running_loop().create_task(_send())

    def _capture_transport_info(self) -> None:
        if self._pc is None:
            return
        for tr in self._pc.getTransceivers():
            dtls = getattr(tr.receiver, "transport", None) or getattr(tr.sender, "transport", None)
            if dtls is None:
                continue
            with suppress(Exception):
                if (ssl_obj := getattr(dtls, "_ssl", None)) and (prof := ssl_obj.get_selected_srtp_profile()):
                    self.metrics.srtp_profile = prof.decode() if isinstance(prof, bytes) else str(prof)
            with suppress(Exception):
                if conn := getattr(getattr(dtls, "transport", None), "_connection", None):
                    for pair in conn.get_statistics():
                        if pair.selected:
                            self.metrics.ice_types = f"{pair.local_candidate.type}->{pair.remote_candidate.type}"
                            break

    async def start(self) -> None:
        """Open a live-view session with the intercom via SignalingClient."""
        import aiortc.codecs as codecs
        from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
        from aiortc.sdp import candidate_from_sdp

        assert_aiortc_hooks()
        pc = self._pc = RTCPeerConnection(RTCConfiguration(iceServers=build_ice_servers(self._ice_servers)))

        @pc.on("connectionstatechange")
        def _on_state() -> None:
            if pc.connectionState == "connected":
                self._capture_transport_info()
                self._media_connected.set()
            elif pc.connectionState in ("failed", "closed", "disconnected") and not self._closed:
                asyncio.get_running_loop().create_task(self.stop(f"device_{pc.connectionState}"))

        async def _add_ice(ice: dict[str, Any]) -> None:
            if raw := ice.get("candidate", ""):
                with suppress(Exception):
                    parsed = candidate_from_sdp(raw.removeprefix("candidate:"))
                    parsed.sdpMLineIndex = ice.get("sdp_m_line_index", ice.get("sdpMLineIndex", 0)) or 0
                    await pc.addIceCandidate(parsed)

        try:
            async with _CODEC_LOCK:
                orig = (
                    codecs.CODECS["video"],
                    codecs.CODECS["audio"],
                    codecs.HEADER_EXTENSIONS["video"],
                    codecs.HEADER_EXTENSIONS["audio"],
                )
                try:
                    codecs.CODECS["video"], codecs.CODECS["audio"] = _device_codecs()
                    codecs.HEADER_EXTENSIONS["video"], codecs.HEADER_EXTENSIONS["audio"] = [], []
                    pc.addTransceiver("audio", direction="sendrecv")
                    pc.addTransceiver("video", direction="recvonly")
                    self._hook_receivers(pc)
                    await pc.setLocalDescription(await pc.createOffer())
                finally:
                    (
                        codecs.CODECS["video"],
                        codecs.CODECS["audio"],
                        codecs.HEADER_EXTENSIONS["video"],
                        codecs.HEADER_EXTENSIONS["audio"],
                    ) = orig

            offer_sdp, local_cands = strip_candidates(pc.localDescription.sdp)
            answer_sdp: list[str] = []
            remote_cands: list[dict[str, Any]] = []
            sig_err: list[str] = []

            async def on_answer(dev_sess: str, sdp: str) -> None:
                self.device_session = dev_sess
                answer_sdp.append(sdp)
                self._answer_received.set()

            async def on_candidate(_dev_sess: str, ice: dict[str, Any]) -> None:
                if not self._closed:
                    if answer_sdp:
                        await _add_ice(ice)
                    else:
                        remote_cands.append(ice)

            async def on_event(dev_sess: str, event_type: str, data: dict[str, Any]) -> None:
                self.device_session = dev_sess
                sig_err.append(str((data.get("data", {}).get("error") or {}).get("message", event_type)))
                self._answer_received.set()
                if not self._closed:
                    asyncio.get_running_loop().create_task(self.stop(f"signaling_{event_type}"))

            await self._signaling.ensure_ready()
            if self._closed:
                return
            self.device_session = await self._signaling.send_offer(
                device_id=self._device_id,
                sdp=offer_sdp,
                module_id=self._module_id,
                handler=SessionHandler(on_answer=on_answer, on_candidate=on_candidate, on_event=on_event),
            )
            if self._closed:
                await self._terminate_session()
                return

            async with asyncio.timeout(self._answer_timeout):
                await self._answer_received.wait()
            if sig_err:
                raise RuntimeError(sig_err[0])
            if not answer_sdp or self._closed:
                raise RuntimeError("No SDP answer received")

            async with _CODEC_LOCK:
                orig_v, orig_a = codecs.CODECS["video"], codecs.CODECS["audio"]
                try:
                    codecs.CODECS["video"], codecs.CODECS["audio"] = _device_codecs()
                    await pc.setRemoteDescription(RTCSessionDescription(answer_sdp[0], "answer"))
                finally:
                    codecs.CODECS["video"], codecs.CODECS["audio"] = orig_v, orig_a

            for cand in local_cands:
                await self._signaling.send_candidate(candidate=cand, sdp_m_line_index=0, session_id=self.device_session)
            for ice in remote_cands:
                await _add_ice(ice)

            loop = asyncio.get_running_loop()
            self._tasks = [
                loop.create_task(self._run_outgoing_audio()),
                loop.create_task(self._run_no_video_watchdog()),
            ]
        except Exception:
            await self.stop("start_error", warn=True)
            raise

    def _hook_receivers(self, pc: Any) -> None:
        for tr in pc.getTransceivers():
            if tr.kind == "video":
                self._video_rx = tr.receiver

                async def _on_video_rtp(packet: Any, arrival_time_ms: int) -> None:
                    if self._closed:
                        return
                    self._last_video_ssrc = packet.ssrc
                    kf, sps, pps = parse_h264_rtp(packet.payload)
                    if sps:
                        self._sps = sps
                    if pps:
                        self._pps = pps
                    self.metrics.observe_packet(
                        packet.payload_type,
                        packet.ssrc,
                        packet.sequence_number,
                        len(packet.payload),
                        is_video=True,
                        marker=bool(packet.marker),
                        keyframe=kf,
                    )
                    self._on_video(packet)

                tr.receiver._handle_rtp_packet = _on_video_rtp
            elif tr.kind == "audio":
                self._audio_tx = tr.sender

                async def _on_audio_rtp(packet: Any, arrival_time_ms: int) -> None:
                    if self._closed:
                        return
                    self.metrics.observe_packet(
                        packet.payload_type,
                        packet.ssrc,
                        packet.sequence_number,
                        len(packet.payload),
                        is_video=False,
                        marker=False,
                        keyframe=False,
                    )
                    self._on_audio(packet)

                tr.receiver._handle_rtp_packet = _on_audio_rtp

    async def _run_outgoing_audio(self) -> None:
        from aiortc.rtp import HeaderExtensionsMap, RtpPacket

        try:
            await self._media_connected.wait()
            if (sender := self._audio_tx) is None:
                return
            ext_map, seq, ts, ssrc, next_tick = HeaderExtensionsMap(), 1, 0, sender._ssrc, time.monotonic()
            while not self._closed:
                transport = sender.transport
                if not transport or transport.state != "connected":
                    await asyncio.sleep(0.02)
                    continue
                try:
                    payload = self._talk_queue.get_nowait()
                except asyncio.QueueEmpty:
                    payload = OPUS_SILENCE_FRAME
                pkt = RtpPacket(payload_type=OPUS_PT, sequence_number=seq, timestamp=ts, ssrc=ssrc, payload=payload)
                with suppress(Exception):
                    await transport._send_rtp(pkt.serialize(ext_map))
                seq, ts = (seq + 1) & 0xFFFF, (ts + 960) & 0xFFFFFFFF
                next_tick += 0.02
                if (delay := next_tick - time.monotonic()) > 0:
                    await asyncio.sleep(delay)
                else:
                    next_tick = time.monotonic()
        except asyncio.CancelledError:
            pass

    async def _run_no_video_watchdog(self) -> None:
        try:
            await asyncio.sleep(self._no_video_timeout)
            if not self._closed and not self.metrics.video_received:
                if self._on_no_video is not None:
                    self._on_no_video()
                await self.stop("no_video_timeout", warn=True)
        except asyncio.CancelledError:
            pass

    async def _terminate_session(self) -> None:
        if not (session_id := self.device_session):
            return
        self.device_session = None
        try:
            await self._signaling.ensure_connected()
            await self._signaling.send_terminate(session_id)
        except Exception as err:
            _LOGGER.debug("Terminate for relay session failed: %s", err)

    async def stop(self, reason: str = "stopped", *, warn: bool = False) -> None:
        """Tear down the peer connection, log the summary, and terminate the device session."""
        if self._stopping:
            return
        self._stopping = self._closed = True
        self._answer_received.set()
        self._media_connected.set()

        current = asyncio.current_task()
        for task in self._tasks:
            if task is not current and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        self._tasks.clear()

        if not self._summary_logged:
            self._summary_logged = True
            self._capture_transport_info()
            line = self.metrics.format_summary(reason)
            (_LOGGER.warning if warn or not self.metrics.video_received else _LOGGER.info)("%s", line)

        if self._pc is not None:
            pc, self._pc = self._pc, None
            await close_peer_connection(pc)

        await self._terminate_session()

        if self._on_closed is not None:
            cb, self._on_closed = self._on_closed, None
            cb(reason)
