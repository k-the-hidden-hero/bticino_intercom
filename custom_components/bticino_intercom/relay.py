"""Home Assistant media fan-out for BTicino live views.

Bridges one ``DeviceLiveSession`` per external unit to any number of normalised
WebRTC viewers and a loopback-only RTSP server (``127.0.0.1``, free port,
random path) for HLS, Cast, HomeKit Bridge and ``camera.record``.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import struct
from collections.abc import Callable
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit

from homeassistant.components.camera.webrtc import (
    WebRTCAnswer,
    WebRTCCandidate,
    WebRTCError,
    WebRTCSendMessage,
)
from homeassistant.core import HomeAssistant
from pybticino import SignalingClient
from webrtc_models import RTCIceCandidateInit

from .coordinator import BticinoIntercomCoordinator
from .device_stream import (
    DeviceLiveSession,
    build_ice_servers,
    close_peer_connection,
    parse_h264_rtp,
    strip_candidates,
)

_LOGGER = logging.getLogger(__name__)

# Clamps HA Stream idle timeout strictly below 30 s (HA 2026.10 defaults to 300 s).
STREAM_IDLE_TIMEOUT_SECONDS = 25


def _offer_wants_talk(sdp: str) -> bool:
    in_audio = has_audio = False
    for line in sdp.splitlines():
        if line.startswith("m=audio"):
            in_audio = has_audio = True
        elif line.startswith("m="):
            in_audio = False
        elif in_audio and line.strip() in ("a=recvonly", "a=sendonly", "a=inactive"):
            return False
    return has_audio


def _extract_pt(sdp: str, kind: str, codec_name: str) -> int | None:
    in_sec, pat = False, re.compile(rf"^a=rtpmap:(\d+)\s+{re.escape(codec_name)}/", re.IGNORECASE)
    for line in sdp.splitlines():
        if line.startswith(f"m={kind}"):
            in_sec = True
        elif line.startswith("m="):
            in_sec = False
        elif in_sec and (m := pat.match(line)):
            return int(m.group(1))
    return None


def _activate_answer_directions(answer_sdp: str, *, audio_sendrecv: bool) -> str:
    out, kind = [], ""
    for line in answer_sdp.splitlines():
        if line.startswith("m=video"):
            kind = "video"
        elif line.startswith("m=audio"):
            kind = "audio"
        elif line.startswith("m="):
            kind = ""
        if line == "a=inactive" and kind:
            out.append("a=sendonly" if kind == "video" or not audio_sendrecv else "a=sendrecv")
        else:
            out.append(line)
    return "\r\n".join(out) + "\r\n"


class UnitRelay:
    """One live-view ``DeviceLiveSession`` shared across all viewers of one unit."""

    def __init__(self, hub: RelayHub, module_id: str, device_id: str) -> None:
        self.hub = hub
        self.module_id = module_id
        self._sinks: list[Any] = []
        self.session = DeviceLiveSession(
            signaling=hub.signaling,
            device_id=device_id,
            module_id=module_id,
            ice_servers=hub.coordinator.turn_servers,
            on_video=lambda pkt: self._broadcast("on_video_rtp", pkt),
            on_audio=lambda pkt: self._broadcast("on_audio_rtp", pkt),
            on_closed=self._on_device_closed,
            on_no_video=lambda: self._broadcast("on_no_video"),
        )

    @property
    def has_sinks(self) -> bool:
        return bool(self._sinks)

    def add_sink(self, sink: Any) -> None:
        if sink not in self._sinks:
            self._sinks.append(sink)
            self.session.request_keyframe()

    def remove_sink(self, sink: Any) -> int:
        if sink in self._sinks:
            self._sinks.remove(sink)
        return len(self._sinks)

    def _broadcast(self, method: str, *args: Any) -> None:
        for sink in list(self._sinks):
            with suppress(Exception):
                getattr(sink, method)(*args)

    def _on_device_closed(self, reason: str) -> None:
        self.hub.on_unit_relay_closed(self)
        self._broadcast("on_upstream_closed", reason)
        self._sinks.clear()

    async def start(self) -> None:
        await self.session.start()
        self.hub.coordinator.async_set_live_view(self.module_id, True)

    async def stop(self, reason: str) -> None:
        self.hub.coordinator.async_set_live_view(self.module_id, False)
        await self.session.stop(reason)


class WebRTCViewer:
    """Normalised WebRTC downstream peer for one browser session."""

    def __init__(
        self,
        relay: UnitRelay,
        session_id: str,
        send_message: WebRTCSendMessage,
        ice_servers: list[dict[str, Any]] | None = None,
    ) -> None:
        self.relay = relay
        self.session_id = session_id
        self._send_message = send_message
        self._ice_servers = ice_servers
        self._pc: Any = None
        self._senders: dict[str, Any] = {}
        self._pts = {"video": 96, "audio": 111}
        self._seqs = {"video": 1, "audio": 1}
        self._connected = False
        self._closed = False
        self._ext_map: Any = None

    async def accept_offer(self, offer_sdp: str) -> tuple[str, list[str]]:
        """Negotiate the browser's own PTs and attach to the shared UnitRelay."""
        from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
        from aiortc.rtp import HeaderExtensionsMap, RtcpPacket, RtcpPsfbPacket

        self._ext_map = HeaderExtensionsMap()
        pc = self._pc = RTCPeerConnection(RTCConfiguration(iceServers=build_ice_servers(self._ice_servers)))

        @pc.on("connectionstatechange")
        def _on_state() -> None:
            if pc.connectionState == "connected":
                self._connected = True
                self.relay.session.request_keyframe()
            elif pc.connectionState in ("failed", "closed"):
                self._connected = False

        await pc.setRemoteDescription(RTCSessionDescription(offer_sdp, "offer"))
        wants_talk = _offer_wants_talk(offer_sdp)
        for tr in pc.getTransceivers():
            self._senders[tr.kind] = tr.sender
            if tr.kind == "video":
                tr.direction = "sendonly"
            elif tr.kind == "audio":
                tr.direction = "sendrecv" if wants_talk else "sendonly"
                if wants_talk:

                    async def _on_browser_audio(packet: Any, arrival_time_ms: int) -> None:
                        if not self._closed:
                            self.relay.session.push_talk_opus(packet.payload)

                    tr.receiver._handle_rtp_packet = _on_browser_audio

        answer = await pc.createAnswer()
        active_sdp = _activate_answer_directions(answer.sdp, audio_sendrecv=wants_talk)
        await pc.setLocalDescription(RTCSessionDescription(active_sdp, "answer"))
        final_sdp, cands = strip_candidates(pc.localDescription.sdp)
        self._pts["video"] = _extract_pt(final_sdp, "video", "H264") or _extract_pt(offer_sdp, "video", "H264") or 96
        self._pts["audio"] = _extract_pt(final_sdp, "audio", "opus") or _extract_pt(offer_sdp, "audio", "opus") or 111

        if (vs := self._senders.get("video")) and vs.transport:
            dtls, orig_rtcp = vs.transport, vs.transport._handle_rtcp_data

            async def _intercept_rtcp(data: bytes) -> None:
                with suppress(Exception):
                    if any(isinstance(p, RtcpPsfbPacket) for p in RtcpPacket.parse(data)):
                        self.relay.session.request_keyframe()
                await orig_rtcp(data)

            dtls._handle_rtcp_data = _intercept_rtcp

        self.relay.add_sink(self)
        return final_sdp, cands

    async def add_candidate(self, candidate: RTCIceCandidateInit) -> None:
        from aiortc.sdp import candidate_from_sdp

        if self._closed or self._pc is None or not candidate.candidate:
            return
        with suppress(Exception):
            parsed = candidate_from_sdp(candidate.candidate.removeprefix("candidate:"))
            parsed.sdpMLineIndex = candidate.sdp_m_line_index or 0
            await self._pc.addIceCandidate(parsed)

    def _forward(self, kind: str, packet: Any) -> None:
        from aiortc.rtp import RtpPacket

        if self._closed or not self._connected or (sender := self._senders.get(kind)) is None:
            return
        other = self._senders.get("audio" if kind == "video" else "video")
        transport = sender.transport or (other.transport if other else None)
        if not transport or transport.state != "connected":
            return
        seq = self._seqs[kind]
        self._seqs[kind] = (seq + 1) & 0xFFFF
        raw = RtpPacket(
            payload_type=self._pts[kind],
            marker=packet.marker,
            sequence_number=seq,
            timestamp=packet.timestamp,
            ssrc=sender._ssrc,
            payload=packet.payload,
        ).serialize(self._ext_map)

        async def _send() -> None:
            with suppress(Exception):
                await transport._send_rtp(raw)

        asyncio.get_running_loop().create_task(_send())

    def on_video_rtp(self, packet: Any) -> None:
        self._forward("video", packet)

    def on_audio_rtp(self, packet: Any) -> None:
        self._forward("audio", packet)

    def on_no_video(self) -> None:
        if not self._closed:
            self._send_message(WebRTCError(code="no_video", message="No video arrived from the intercom within 10s"))

    def on_upstream_closed(self, reason: str) -> None:
        if not self._closed and reason != "no_video_timeout":
            self._send_message(WebRTCError(code="stream_ended", message="Live stream ended"))

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._connected = False
        if self._pc is not None:
            pc, self._pc = self._pc, None
            await close_peer_connection(pc)


class _RTSPSink:
    """TCP-interleaved RTSP consumer attached to a ``UnitRelay``."""

    def __init__(self, relay: UnitRelay, writer: asyncio.StreamWriter) -> None:
        self.relay = relay
        self.writer = writer
        self.channels: dict[str, int | None] = {"video": None, "audio": None}
        self.playing = False
        self.closed = False
        self._seqs = {"video": 1, "audio": 1}
        self._seen_kf = False

    def _write(self, kind: str, pt: int, ssrc: int, packet: Any) -> None:
        if not self.playing or self.closed or self.writer.is_closing() or (ch := self.channels[kind]) is None:
            return
        seq = self._seqs[kind]
        self._seqs[kind] = (seq + 1) & 0xFFFF
        raw = (
            struct.pack(
                "!BBHII",
                0x80,
                ((0x80 if packet.marker else 0) | (pt & 0x7F)),
                seq,
                packet.timestamp & 0xFFFFFFFF,
                ssrc,
            )
            + packet.payload
        )
        try:
            self.writer.write(struct.pack("!BBH", 0x24, ch, len(raw)) + raw)
        except Exception:
            self.closed = True

    def on_video_rtp(self, packet: Any) -> None:
        if not self._seen_kf:
            if not parse_h264_rtp(packet.payload)[0]:
                return
            self._seen_kf = True
        self._write("video", 96, 0x52545301, packet)

    def on_audio_rtp(self, packet: Any) -> None:
        self._write("audio", 97, 0x52545302, packet)

    def on_no_video(self) -> None:
        self.on_upstream_closed("no_video_timeout")

    def on_upstream_closed(self, _reason: str) -> None:
        self.closed = True
        if not self.writer.is_closing():
            self.writer.close()


class LocalRTSPServer:
    """Loopback-only TCP-interleaved RTSP server with random path tokens."""

    def __init__(self, hub: RelayHub) -> None:
        self._hub = hub
        self._server: asyncio.Server | None = None
        self._port = 0
        self._token_to_module: dict[str, str] = {}
        self._module_to_token: dict[str, str] = {}
        self._clients: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        if self._server is None:
            self._server = await asyncio.start_server(self._on_client, host="127.0.0.1", port=0)
            self._port = self._server.sockets[0].getsockname()[1]

    def url_for(self, module_id: str) -> str | None:
        """Return the loopback RTSP URL for ``module_id`` (never log this)."""
        if self._port == 0:
            return None
        if (token := self._module_to_token.get(module_id)) is None:
            token = secrets.token_urlsafe(24)
            self._module_to_token[module_id] = token
            self._token_to_module[token] = module_id
        return f"rtsp://127.0.0.1:{self._port}/{token}"

    def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.get_running_loop().create_task(self._handle_client(reader, writer))
        self._clients.add(task)
        task.add_done_callback(self._clients.discard)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        self._port = 0
        for task in list(self._clients):
            task.cancel()
        if self._clients:
            await asyncio.gather(*self._clients, return_exceptions=True)
        self._clients.clear()

    @staticmethod
    def _resp(
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        cseq: str,
        hdrs: dict[str, str] | None = None,
        body: bytes = b"",
    ) -> None:
        lines = [f"RTSP/1.0 {status} {reason}", f"CSeq: {cseq}", *(f"{k}: {v}" for k, v in (hdrs or {}).items())]
        if body:
            lines.append(f"Content-Length: {len(body)}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode() + body)

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        session_id, relay, sink = secrets.token_hex(8), None, None
        try:
            while first := await reader.read(1):
                if first == b"$":
                    _, length = struct.unpack("!BH", await reader.readexactly(3))
                    await reader.readexactly(length)
                    continue
                parts = (first + await reader.readline()).decode("latin1").strip().split()
                if len(parts) < 3:
                    break
                method, req_url = parts[0], parts[1]
                headers: dict[str, str] = {}
                while hline := (await reader.readline()).decode("latin1").strip():
                    if ":" in hline:
                        k, v = hline.split(":", 1)
                        headers[k.strip().lower()] = v.strip()
                cseq = headers.get("cseq", "1")
                if clen := int(headers.get("content-length", "0") or 0):
                    await reader.readexactly(clen)

                if method == "OPTIONS":
                    self._resp(
                        writer, 200, "OK", cseq, {"Public": "OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER"}
                    )
                elif method == "DESCRIBE":
                    segs = [p for p in urlsplit(req_url).path.split("/") if p]
                    if not segs or (module_id := self._token_to_module.get(segs[0])) is None:
                        self._resp(writer, 404, "Not Found", cseq)
                        break
                    try:
                        relay = await self._hub.acquire_unit_relay(module_id)
                    except PermissionError:
                        self._resp(writer, 486, "Busy Here", cseq)
                        break
                    except Exception:
                        self._resp(writer, 503, "Service Unavailable", cseq)
                        break
                    sink = _RTSPSink(relay, writer)
                    relay.add_sink(sink)
                    for _ in range(15):
                        if relay.session.sprop_parameter_sets or relay.session.is_closed:
                            break
                        await asyncio.sleep(0.1)
                    fmtp = "packetization-mode=1;profile-level-id=42e01f"
                    if sprop := relay.session.sprop_parameter_sets:
                        fmtp += f";sprop-parameter-sets={sprop}"
                    sdp = (
                        f"v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=BTicino\r\nc=IN IP4 0.0.0.0\r\nt=0 0\r\n"
                        f"m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=fmtp:96 {fmtp}\r\na=control:track0\r\n"
                        f"m=audio 0 RTP/AVP 97\r\na=rtpmap:97 opus/48000/2\r\na=control:track1\r\n"
                    ).encode()
                    self._resp(
                        writer,
                        200,
                        "OK",
                        cseq,
                        {"Content-Type": "application/sdp", "Content-Base": f"{req_url.rstrip('/')}/"},
                        sdp,
                    )
                elif method == "SETUP":
                    if sink is None:
                        self._resp(writer, 454, "Session Not Found", cseq)
                        break
                    m = re.search(r"interleaved=(\d+)-(\d+)", headers.get("transport", ""))
                    ch0, ch1 = (int(m.group(1)), int(m.group(2))) if m else (0, 1)
                    if req_url.endswith("track0"):
                        sink.channels["video"] = ch0
                    elif req_url.endswith("track1"):
                        sink.channels["audio"] = ch0
                    self._resp(
                        writer,
                        200,
                        "OK",
                        cseq,
                        {"Session": session_id, "Transport": f"RTP/AVP/TCP;unicast;interleaved={ch0}-{ch1}"},
                    )
                elif method == "PLAY":
                    if sink is None or relay is None:
                        self._resp(writer, 454, "Session Not Found", cseq)
                        break
                    sink.playing = True
                    relay.session.request_keyframe()
                    self._resp(writer, 200, "OK", cseq, {"Session": session_id, "Range": "npt=0.000-"})
                elif method == "GET_PARAMETER":
                    self._resp(writer, 200, "OK", cseq, {"Session": session_id})
                elif method == "TEARDOWN":
                    self._resp(writer, 200, "OK", cseq, {"Session": session_id})
                    break
                else:
                    self._resp(writer, 501, "Not Implemented", cseq)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        finally:
            if sink is not None:
                sink.closed = True
            if not writer.is_closing():
                writer.close()
            if relay is not None and sink is not None:
                await self._hub.release_sink(relay.module_id, sink)


class RelayHub:
    """Entry-level coordinator for normalised WebRTC viewers and local RTSP."""

    def __init__(
        self, hass: HomeAssistant, coordinator: BticinoIntercomCoordinator, signaling: SignalingClient
    ) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.signaling = signaling
        self._relays: dict[str, UnitRelay] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._viewers: dict[str, WebRTCViewer] = {}
        self._rtsp = LocalRTSPServer(self)
        self._stop_streams: dict[str, Callable[[], Any]] = {}

    async def async_start(self) -> None:
        await self._rtsp.start()

    def register_stream_stopper(self, module_id: str, stopper: Callable[[], Any]) -> None:
        self._stop_streams[module_id] = stopper

    def rtsp_url(self, module_id: str) -> str | None:
        return self._rtsp.url_for(module_id)

    def has_viewer(self, session_id: str) -> bool:
        return session_id in self._viewers

    def _lock(self, module_id: str) -> asyncio.Lock:
        return self._locks.setdefault(module_id, asyncio.Lock())

    def is_untaken_ring(self, module_id: str) -> bool:
        device_id = self.coordinator.main_device_id
        return bool(
            self.coordinator.untaken_call(module_id) or (device_id and self.coordinator.untaken_call(device_id))
        )

    def on_unit_relay_closed(self, unit_relay: UnitRelay) -> None:
        if self._relays.get(unit_relay.module_id) is unit_relay:
            self._relays.pop(unit_relay.module_id, None)
        self.coordinator.async_set_live_view(unit_relay.module_id, False)

    async def acquire_unit_relay(self, module_id: str) -> UnitRelay:
        async with self._lock(module_id):
            if self.is_untaken_ring(module_id):
                raise PermissionError("ringing")
            if (relay := self._relays.get(module_id)) is not None and not relay.session.is_closed:
                return relay
            if not (device_id := self.coordinator.main_device_id):
                raise RuntimeError("No bridge device found")
            relay = self._relays[module_id] = UnitRelay(self, module_id, device_id)
            try:
                await relay.start()
            except Exception:
                if self._relays.get(module_id) is relay:
                    self._relays.pop(module_id, None)
                raise
            return relay

    async def release_sink(self, module_id: str, sink: Any, reason: str = "last_viewer_left") -> None:
        async with self._lock(module_id):
            relay = self._relays.get(module_id)
            if relay is None or relay is not sink.relay:
                return
            if relay.remove_sink(sink) == 0:
                self._relays.pop(module_id, None)
                await relay.stop(reason)

    async def async_handle_webrtc_offer(
        self, module_id: str, offer_sdp: str, session_id: str, send_message: WebRTCSendMessage
    ) -> None:
        if self.is_untaken_ring(module_id):
            send_message(WebRTCError(code="ringing", message="Somebody is at the door: answer to see the video"))
            return
        relay: UnitRelay | None = None
        viewer: WebRTCViewer | None = None
        try:
            relay = await self.acquire_unit_relay(module_id)
            viewer = self._viewers[session_id] = WebRTCViewer(
                relay, session_id, send_message, self.coordinator.turn_servers
            )
            ans_sdp, cands = await viewer.accept_offer(offer_sdp)
            send_message(WebRTCAnswer(answer=ans_sdp))
            for cand in cands:
                send_message(WebRTCCandidate(RTCIceCandidateInit(candidate=cand, sdp_m_line_index=0)))
        except PermissionError:
            send_message(WebRTCError(code="ringing", message="Somebody is at the door: answer to see the video"))
        except Exception as err:
            self._viewers.pop(session_id, None)
            if viewer is not None:
                await viewer.close()
            if relay is not None:
                if viewer is not None:
                    relay.remove_sink(viewer)
                if not relay.has_sinks:
                    async with self._lock(module_id):
                        if self._relays.get(module_id) is relay and not relay.has_sinks:
                            self._relays.pop(module_id, None)
                            await relay.stop("viewer_offer_error")
            _LOGGER.warning("Relay WebRTC offer failed: %s", err)
            send_message(WebRTCError(code="offer_failed", message=str(err)))

    async def async_on_webrtc_candidate(self, session_id: str, candidate: RTCIceCandidateInit) -> None:
        if viewer := self._viewers.get(session_id):
            await viewer.add_candidate(candidate)

    async def async_close_webrtc_session(self, session_id: str) -> None:
        if (viewer := self._viewers.pop(session_id, None)) is None:
            return
        await viewer.close()
        await self.release_sink(viewer.relay.module_id, viewer, "last_viewer_left")

    async def async_release_device(self, module_id: str, reason: str = "ring_preempt") -> None:
        """Stop HA Stream and release the device session on ``module_id`` before a direct ring answer."""
        if stopper := self._stop_streams.get(module_id):
            with suppress(Exception):
                if asyncio.iscoroutine(res := stopper()):
                    await res
        for sid, viewer in list(self._viewers.items()):
            if viewer.relay.module_id == module_id:
                self._viewers.pop(sid, None)
                await viewer.close()
        async with self._lock(module_id):
            if (relay := self._relays.pop(module_id, None)) is not None:
                await relay.stop(reason)

    async def async_shutdown(self, reason: str = "unload") -> None:
        """Close all viewers, terminate all device sessions, and stop the RTSP server."""
        for module_id in list(self._relays) + list(self._stop_streams):
            await self.async_release_device(module_id, reason)
        for sid in list(self._viewers):
            if viewer := self._viewers.pop(sid, None):
                await viewer.close()
        await self._rtsp.stop()
