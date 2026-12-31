"""Home Assistant media fan-out for BTicino live views.

Shares one ``DeviceLiveSession`` per external unit across normalised WebRTC
viewers and a loopback-only RTSP server (``127.0.0.1``, ``/live?auth=<token>``).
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
from urllib.parse import parse_qs, urlsplit

from homeassistant.components.camera.webrtc import WebRTCAnswer, WebRTCCandidate, WebRTCError, WebRTCSendMessage
from homeassistant.core import HomeAssistant
from pybticino import PyBticinoException, SignalingClient
from webrtc_models import RTCIceCandidateInit

from .coordinator import BticinoIntercomCoordinator
from .device_stream import (
    DeviceLiveSession,
    add_ice_candidate,
    build_ice_servers,
    close_peer_connection,
    parse_h264_rtp,
    refuse_call_with_media,
    strip_candidates,
)

_LOGGER = logging.getLogger(__name__)
STREAM_IDLE_TIMEOUT_SECONDS = 25
RTSP_MAX_WRITE_BUFFER_BYTES = 512 * 1024
_CALL_ERRORS = {
    "ringing": "Somebody is at the door: answer to see the video",
    "busy": "The call was answered on another screen",
}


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


class UnitRelay:
    """One live-view ``DeviceLiveSession`` shared across all sinks of one unit."""

    def __init__(self, hub: RelayHub, module_id: str, device_id: str) -> None:
        self.hub, self.module_id = hub, module_id
        self._sinks: list[Any] = []
        self.start_task: asyncio.Task[None] | None = None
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

    def add_sink(self, sink: Any) -> None:
        sink.relay = self
        if sink not in self._sinks:
            self._sinks.append(sink)

    def remove_sink(self, sink: Any) -> bool:
        if sink in self._sinks:
            self._sinks.remove(sink)
        if getattr(sink, "can_talk", False) and self.session._active_talker is sink:
            self.session.set_talker(next((s for s in reversed(self._sinks) if getattr(s, "can_talk", False)), None))
        return bool(self._sinks)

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
    """Normalised WebRTC downstream sink for one browser session."""

    def __init__(
        self,
        session_id: str,
        send_message: WebRTCSendMessage,
        ice_servers: list[dict[str, Any]] | None = None,
        on_failed: Callable[[], None] | None = None,
    ) -> None:
        self.session_id = session_id
        self.relay: UnitRelay | None = None
        self.can_talk = self.closed = self._connected = self._answered = False
        self._send_message, self._ice_servers, self._on_failed = send_message, ice_servers, on_failed
        self._pc: Any = None
        self._senders: dict[str, Any] = {}
        self._pts = {"video": 96, "audio": 111}
        self._ext_map: Any = None
        self._send_queue: asyncio.Queue[tuple[Any, bytes]] = asyncio.Queue(maxsize=128)
        self._send_task: asyncio.Task[None] | None = None

    async def accept_offer(self, offer_sdp: str) -> tuple[str, list[str]]:
        """Negotiate the browser's native PTs and start the FIFO RTP sender task."""
        from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
        from aiortc.rtp import HeaderExtensionsMap, RtcpPacket, RtcpPsfbPacket

        assert self.relay is not None
        self._ext_map = HeaderExtensionsMap()
        pc = self._pc = RTCPeerConnection(RTCConfiguration(iceServers=build_ice_servers(self._ice_servers)))

        @pc.on("connectionstatechange")
        def _on_state() -> None:
            if pc.connectionState == "connected":
                self._connected = True
                if self.relay is not None:
                    self.relay.session.request_keyframe()
            elif pc.connectionState in ("failed", "closed"):
                self._connected = False
                if pc.connectionState == "failed" and not self.closed and self._on_failed is not None:
                    self._on_failed()

        await pc.setRemoteDescription(RTCSessionDescription(offer_sdp, "offer"))
        self.can_talk = _offer_wants_talk(offer_sdp)
        for tr in pc.getTransceivers():
            self._senders[tr.kind] = tr.sender
            if tr.kind == "video":
                tr.direction = "sendonly"
            elif tr.kind == "audio":
                tr.direction = "sendrecv" if self.can_talk else "sendonly"
                if self.can_talk:

                    async def _on_browser_audio(packet: Any, arrival_time_ms: int) -> None:
                        self._handle_browser_audio(packet)

                    tr.receiver._handle_rtp_packet = _on_browser_audio

        await pc.setLocalDescription(await pc.createAnswer())
        final_sdp, cands = strip_candidates(pc.localDescription.sdp)
        self._pts["video"] = _extract_pt(final_sdp, "video", "H264") or _extract_pt(offer_sdp, "video", "H264") or 96
        self._pts["audio"] = _extract_pt(final_sdp, "audio", "opus") or _extract_pt(offer_sdp, "audio", "opus") or 111
        if self.can_talk:
            self.relay.session.set_talker(self)

        if (vs := self._senders.get("video")) and vs.transport:
            dtls, orig_rtcp = vs.transport, vs.transport._handle_rtcp_data

            async def _intercept_rtcp(data: bytes) -> None:
                with suppress(ValueError):
                    if self.relay is not None and any(
                        isinstance(p, RtcpPsfbPacket) and p.fmt in (1, 4) for p in RtcpPacket.parse(data)
                    ):
                        self.relay.session.request_keyframe()
                await orig_rtcp(data)

            dtls._handle_rtcp_data = _intercept_rtcp

        self._send_task = asyncio.get_running_loop().create_task(self._run_sender())
        return final_sdp, cands

    def _handle_browser_audio(self, packet: Any) -> None:
        if not self.closed and self.relay is not None and packet.payload_type == self._pts["audio"]:
            self.relay.session.push_talk_opus(self, packet.payload)

    async def _run_sender(self) -> None:
        try:
            while not self.closed:
                transport, raw = await self._send_queue.get()
                with suppress(ConnectionError, OSError, RuntimeError):
                    await transport._send_rtp(raw)
        except asyncio.CancelledError:
            pass

    async def add_candidate(self, candidate: RTCIceCandidateInit) -> None:
        if not self.closed and self._pc is not None:
            await add_ice_candidate(self._pc, candidate.candidate, candidate.sdp_m_line_index)

    def _forward(self, kind: str, packet: Any) -> None:
        from aiortc.rtp import RtpPacket

        if self.closed or not self._connected or (sender := self._senders.get(kind)) is None:
            return
        other = self._senders.get("audio" if kind == "video" else "video")
        transport = sender.transport or (other.transport if other else None)
        if not transport or transport.state != "connected":
            return
        raw = RtpPacket(
            payload_type=self._pts[kind],
            marker=packet.marker,
            sequence_number=packet.sequence_number,
            timestamp=packet.timestamp,
            ssrc=sender._ssrc,
            payload=packet.payload,
        ).serialize(self._ext_map)
        if self._send_queue.full():
            with suppress(asyncio.QueueEmpty):
                self._send_queue.get_nowait()
        with suppress(asyncio.QueueFull):
            self._send_queue.put_nowait((transport, raw))

    def on_video_rtp(self, packet: Any) -> None:
        self._forward("video", packet)

    def on_audio_rtp(self, packet: Any) -> None:
        self._forward("audio", packet)

    def on_no_video(self) -> None:
        self.send_error("no_video", "No video arrived from the intercom within 10s")

    def send_error(self, code: str, message: str) -> None:
        if not self.closed:
            self._send_message(WebRTCError(code=code, message=message))

    def on_upstream_closed(self, reason: str) -> None:
        if self._answered and reason != "no_video_timeout":
            self.send_error("stream_ended", "Live stream ended")

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._connected = False
        if self._send_task is not None:
            task, self._send_task = self._send_task, None
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if self._pc is not None:
            pc, self._pc = self._pc, None
            await close_peer_connection(pc)


class _RTSPSink:
    """TCP-interleaved RTSP sink attached to a ``UnitRelay``."""

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.relay: UnitRelay | None = None
        self.writer = writer
        self.channels: dict[str, int | None] = {"video": None, "audio": None}
        self.playing = self.closed = self._seen_kf = False

    def _write(self, kind: str, pt: int, ssrc: int, packet: Any) -> None:
        if not self.playing or self.closed or self.writer.is_closing() or (ch := self.channels[kind]) is None:
            return
        if self.writer.transport and self.writer.transport.get_write_buffer_size() > RTSP_MAX_WRITE_BUFFER_BYTES:
            self.closed = True
            self.writer.close()
            return
        hdr = struct.pack(
            "!BBHII",
            0x80,
            ((0x80 if packet.marker else 0) | (pt & 0x7F)),
            packet.sequence_number & 0xFFFF,
            packet.timestamp & 0xFFFFFFFF,
            ssrc,
        )
        raw = hdr + packet.payload
        try:
            self.writer.write(struct.pack("!BBH", 0x24, ch, len(raw)) + raw)
        except (OSError, RuntimeError):
            self.closed = True

    def on_video_rtp(self, packet: Any) -> None:
        if not self.playing or self.closed:
            return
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
    """Loopback-only TCP-interleaved RTSP server with ``?auth=`` tokens."""

    def __init__(self, hub: RelayHub) -> None:
        self._hub, self._server, self._port = hub, None, 0
        self._token_to_module: dict[str, str] = {}
        self._module_to_token: dict[str, str] = {}
        self._clients: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        if self._server is None:
            self._server = await asyncio.start_server(self._on_client, host="127.0.0.1", port=0)
            self._port = self._server.sockets[0].getsockname()[1]

    def url_for(self, module_id: str) -> str | None:
        if self._port == 0:
            return None
        if (token := self._module_to_token.get(module_id)) is None:
            token = secrets.token_urlsafe(24)
            self._module_to_token[module_id], self._token_to_module[token] = token, module_id
        return f"rtsp://127.0.0.1:{self._port}/live?auth={token}"

    def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.get_running_loop().create_task(self._handle_client(reader, writer))
        self._clients.add(task)
        task.add_done_callback(self._clients.discard)

    async def stop(self) -> None:
        server, self._server, self._port = self._server, None, 0
        if server is not None:
            server.close()
        for task in list(self._clients):
            task.cancel()
        if self._clients:
            await asyncio.gather(*self._clients, return_exceptions=True)
        self._clients.clear()
        if server is not None:
            await server.wait_closed()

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
        sid, sink = secrets.token_hex(8), None
        try:
            while first := await reader.read(1):
                if first == b"$":
                    _, length = struct.unpack("!BH", await reader.readexactly(3))
                    await reader.readexactly(length)
                    continue
                parts = (first + await reader.readline()).decode("latin1").strip().split()
                if len(parts) < 3:
                    break
                method, req_url, headers = parts[0], parts[1], {}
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
                    parsed = urlsplit(req_url)
                    auth = parse_qs(parsed.query).get("auth", [""])[0]
                    if parsed.path.rstrip("/") != "/live" or (module_id := self._token_to_module.get(auth)) is None:
                        self._resp(writer, 404, "Not Found", cseq)
                        break
                    old_sink, new_sink = sink, _RTSPSink(writer)
                    try:
                        relay = await self._hub.acquire(module_id, new_sink)
                    except PermissionError:
                        self._resp(writer, 486, "Busy Here", cseq)
                        break
                    except Exception:  # pylint: disable=broad-except
                        self._resp(writer, 503, "Service Unavailable", cseq)
                        break
                    sink = new_sink
                    if old_sink is not None:
                        await self._hub.release(old_sink)
                    for _ in range(15):
                        if relay.session.sprop_parameter_sets or relay.session.is_closed or writer.is_closing():
                            break
                        await asyncio.sleep(0.1)
                    fmtp = "packetization-mode=1;profile-level-id=42e01f" + (
                        f";sprop-parameter-sets={sprop}" if (sprop := relay.session.sprop_parameter_sets) else ""
                    )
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
                        {"Content-Type": "application/sdp", "Content-Base": f"rtsp://127.0.0.1:{self._port}/live/"},
                        sdp,
                    )
                elif method == "SETUP":
                    if sink is None:
                        self._resp(writer, 454, "Session Not Found", cseq)
                        break
                    if (m := re.search(r"interleaved=(\d+)-(\d+)", headers.get("transport", ""))) is None:
                        self._resp(writer, 461, "Unsupported Transport", cseq)
                        continue
                    ch0, ch1 = int(m.group(1)), int(m.group(2))
                    if req_url.endswith("track0"):
                        sink.channels["video"] = ch0
                    elif req_url.endswith("track1"):
                        sink.channels["audio"] = ch0
                    self._resp(
                        writer,
                        200,
                        "OK",
                        cseq,
                        {"Session": sid, "Transport": f"RTP/AVP/TCP;unicast;interleaved={ch0}-{ch1}"},
                    )
                elif method == "PLAY":
                    if sink is None or sink.relay is None:
                        self._resp(writer, 454, "Session Not Found", cseq)
                        break
                    sink._seen_kf, sink.playing = False, True
                    sink.relay.session.request_keyframe()
                    self._resp(writer, 200, "OK", cseq, {"Session": sid, "Range": "npt=0.000-"})
                elif method in ("GET_PARAMETER", "TEARDOWN"):
                    self._resp(writer, 200, "OK", cseq, {"Session": sid})
                    if method == "TEARDOWN":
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
            if sink is not None:
                await self._hub.release(sink)


class RelayHub:
    """Entry-level coordinator for normalised WebRTC viewers and local RTSP."""

    def __init__(
        self, hass: HomeAssistant, coordinator: BticinoIntercomCoordinator, signaling: SignalingClient
    ) -> None:
        self.hass, self.coordinator, self.signaling = hass, coordinator, signaling
        self._relays: dict[str, UnitRelay] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._viewers: dict[str, WebRTCViewer] = {}
        self._rtsp = LocalRTSPServer(self)
        self._stop_streams: dict[str, Callable[[], Any]] = {}
        self._reject_tasks: set[asyncio.Task[None]] = set()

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

    def _call_check(self, module_id: str, attr: str) -> bool:
        fn, dev = getattr(self.coordinator, attr), self.coordinator.main_device_id
        return bool(fn(module_id) or (dev and fn(dev)))

    def is_untaken_ring(self, module_id: str) -> bool:
        return bool(self._reject_tasks) or self._call_check(module_id, "untaken_call")

    def is_answered_call_open(self, module_id: str) -> bool:
        return self._call_check(module_id, "has_taken_call")

    def on_unit_relay_closed(self, unit_relay: UnitRelay) -> None:
        if self._relays.get(unit_relay.module_id) is unit_relay:
            self._relays.pop(unit_relay.module_id, None)
        self.coordinator.async_set_live_view(unit_relay.module_id, False)

    async def acquire(self, module_id: str, sink: Any) -> UnitRelay:
        """Attach ``sink`` to ``module_id``'s relay before awaiting start."""
        async with self._lock(module_id):
            if self.is_untaken_ring(module_id):
                raise PermissionError("ringing")
            if self.is_answered_call_open(module_id):
                raise PermissionError("busy")
            relay = self._relays.get(module_id)
            if relay is None or relay.session.is_closed:
                if not (device_id := self.coordinator.main_device_id):
                    raise RuntimeError("No bridge device found")
                relay = self._relays[module_id] = UnitRelay(self, module_id, device_id)
                relay.start_task = asyncio.get_running_loop().create_task(relay.start())
            relay.add_sink(sink)
            start_task = relay.start_task

        if start_task is not None and not start_task.done():
            try:
                await asyncio.shield(start_task)
            except asyncio.CancelledError as err:
                preempted = start_task.cancelled()
                await self.release(sink, "start_cancelled")
                if preempted:
                    raise RuntimeError("Live stream was replaced while starting") from err
                raise
            except BaseException:
                await self.release(sink, "start_error")
                raise
        if relay.session.is_closed:
            await self.release(sink, "start_error")
            raise RuntimeError("Live stream closed before start completed")
        return relay

    async def release(self, sink: Any, reason: str = "last_viewer_left") -> None:
        """Remove ``sink`` from its relay; stop the device session when the last sink leaves."""
        if (relay := getattr(sink, "relay", None)) is None:
            return
        async with self._lock(relay.module_id):
            if self._relays.get(relay.module_id) is not relay or relay.remove_sink(sink):
                return
            self._relays.pop(relay.module_id, None)
            start_task = relay.start_task
        if start_task is not None and not start_task.done():
            start_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await start_task
        await relay.stop(reason)

    async def async_handle_webrtc_offer(
        self, module_id: str, offer_sdp: str, session_id: str, send_message: WebRTCSendMessage
    ) -> None:
        for code, blocked in (
            ("ringing", self.is_untaken_ring(module_id)),
            ("busy", self.is_answered_call_open(module_id)),
        ):
            if blocked:
                send_message(WebRTCError(code=code, message=_CALL_ERRORS[code]))
                return
        viewer = self._viewers[session_id] = WebRTCViewer(
            session_id,
            send_message,
            self.coordinator.turn_servers,
            on_failed=lambda sid=session_id: asyncio.get_running_loop().create_task(
                self.async_close_webrtc_session(sid)
            ),
        )
        try:
            await self.acquire(module_id, viewer)
            if viewer.closed:
                await self.release(viewer)
                return
            ans_sdp, cands = await viewer.accept_offer(offer_sdp)
            if viewer.closed:
                await self.release(viewer)
                return
            viewer._answered = True
            send_message(WebRTCAnswer(answer=ans_sdp))
            for cand in cands:
                send_message(WebRTCCandidate(RTCIceCandidateInit(candidate=cand, sdp_m_line_index=0)))
        except Exception as err:  # pylint: disable=broad-except
            was_closed = viewer.closed
            self._viewers.pop(session_id, None)
            await viewer.close()
            await self.release(viewer, "viewer_offer_error")
            if was_closed:
                return
            if isinstance(err, PermissionError):
                code = "busy" if str(err) == "busy" else "ringing"
                send_message(WebRTCError(code=code, message=_CALL_ERRORS[code]))
            elif isinstance(err, PyBticinoException):
                _LOGGER.warning("Relay WebRTC offer failed: %s", err)
                send_message(WebRTCError(code="offer_failed", message=str(err)))
            else:
                _LOGGER.warning("Relay WebRTC offer failed (%s)", type(err).__name__)
                _LOGGER.debug("Relay WebRTC offer failure details", exc_info=True)
                send_message(WebRTCError(code="offer_failed", message="Could not start live video"))

    async def async_on_webrtc_candidate(self, session_id: str, candidate: RTCIceCandidateInit) -> None:
        if viewer := self._viewers.get(session_id):
            await viewer.add_candidate(candidate)

    async def async_close_webrtc_session(self, session_id: str) -> None:
        if (viewer := self._viewers.pop(session_id, None)) is None:
            return
        await viewer.close()
        await self.release(viewer, "last_viewer_left")

    async def async_release_device(self, module_id: str, reason: str = "ring_preempt") -> None:
        """Stop the device relay FIRST (waking RTSP sockets), then stop HA Stream in background."""
        for sid, viewer in list(self._viewers.items()):
            if viewer.relay is not None and viewer.relay.module_id == module_id:
                self._viewers.pop(sid, None)
                if reason == "ring_preempt":
                    viewer.send_error("replaced", "The video was opened on another screen")
                await viewer.close()
        async with self._lock(module_id):
            relay = self._relays.pop(module_id, None)
        if relay is not None:
            if relay.start_task is not None and not relay.start_task.done():
                relay.start_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await relay.start_task
            await relay.stop(reason)
        if stopper := self._stop_streams.get(module_id):

            async def _stop_bg() -> None:
                with suppress(Exception):
                    if asyncio.iscoroutine(res := stopper()):
                        await res

            self.hass.async_create_task(_stop_bg())

    async def async_reject_call(
        self,
        session_id: str,
        offer_sdp: str,
        *,
        module_id: str | None = None,
        accepted_event: asyncio.Event | None = None,
        ended_event: asyncio.Event | None = None,
    ) -> None:
        """Reject a ring with brief silent WebRTC media, preempting any live view first."""
        if module_id:
            await self.async_release_device(module_id, "ring_preempt")
        task = asyncio.get_running_loop().create_task(
            refuse_call_with_media(
                self.signaling,
                session_id,
                offer_sdp,
                ice_servers=self.coordinator.turn_servers,
                accepted_event=accepted_event,
                ended_event=ended_event,
            )
        )
        self._reject_tasks.add(task)
        task.add_done_callback(self._reject_tasks.discard)
        try:
            await task
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            raise

    async def async_shutdown(self, reason: str = "unload") -> None:
        """Close all viewers, terminate all device sessions, and stop the RTSP server."""
        if self._reject_tasks:
            tasks = list(self._reject_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for module_id in set(self._relays) | set(self._stop_streams):
            await self.async_release_device(module_id, reason)
        for sid in list(self._viewers):
            if viewer := self._viewers.pop(sid, None):
                await viewer.close()
        await self._rtsp.stop()
