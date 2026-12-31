"""Platform for camera integration."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.camera.webrtc import (
    WebRTCAnswer,
    WebRTCCandidate,
    WebRTCClientConfiguration,
    WebRTCError,
    WebRTCSendMessage,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util.dt import utc_from_timestamp, utcnow
from pybticino import PyBticinoException, SessionHandler, SignalingClient
from pybticino.sdp import answer_with_offered
from webrtc_models import RTCConfiguration, RTCIceCandidateInit, RTCIceServer

try:  # Home Assistant 2026.11 and later
    from homeassistant.components.camera import CameraEntityCapabilities
except ImportError:  # older releases have no native two-way audio
    CameraEntityCapabilities = None

from .const import (
    DOMAIN,
    INCOMING_CALL_WAIT_SECONDS,
    OPT_PLACEHOLDER_COLOR,
    PLACEHOLDER_AUTOMATIC,
    SUBTYPE_EXTERNAL_UNIT,
)
from .coordinator import BticinoIntercomCoordinator
from .entity import BticinoEntity
from .history import draw_placeholder
from .utils import format_timestamp_iso, get_module_subtype

_LOGGER = logging.getLogger(__name__)

# How long to wait for the device SDP answer before giving the peer slot back.
# An offer the device never answers keeps a slot allocated on the device until
# something terminates the session; until then every further stream is refused
# with "Max number of peers reached" (#58, #60, #70, #72).
ANSWER_TIMEOUT_SECONDS = 20

# Call Home is answered by a person walking to the monitor, not by firmware, so
# it needs far longer than a live-view offer. The device rings for ~30s (the
# push events carry expiry=30); allow for that plus the pick-up.
CALL_HOME_ANSWER_TIMEOUT_SECONDS = 60

# Home Assistant's player answers every error by opening the stream again after a
# second. A view that was ended on purpose stays closed for this long, or two
# screens would keep taking the video from each other.
REOPEN_BLOCK = timedelta(seconds=3)

# The visitor's photo comes in about a second. A screen that asks for it when
# the bell rings waits this long, then is told that there is none.
PHOTO_WAIT_SECONDS = 2

# Live view offers trim video to H264 to stay under the BNC1 ~8 KB SDP limit.
DEFAULT_VIDEO_CODECS = frozenset({"H264"})


@dataclass
class _Viewer:
    """A browser stream, and the device's session behind it."""

    session_id: str
    send_message: WebRTCSendMessage
    # The call this stream answers; None for a live view.
    call: dict[str, Any] | None = None
    # Known once the device's side exists; a closed viewer gives it back.
    device_session: str | None = None
    # ICE candidates wait until the device can take them.
    ready: bool = False
    pending_candidates: list[RTCIceCandidateInit] = field(default_factory=list)
    candidate_mlines: dict[int, int] | None = None
    # Set when the browser reports that its media connection is up.
    connected: asyncio.Event = field(default_factory=asyncio.Event)
    # What is still to come: the answer watchdog, or the unmute.
    task: asyncio.Task | None = None

    def cancel_task(self) -> None:
        """Stop waiting for whatever was still to come."""
        if self.task is not None and self.task is not asyncio.current_task():
            self.task.cancel()
        self.task = None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the BTicino camera platform."""
    coordinator: BticinoIntercomCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    # Only add cameras if the bridge is identified
    if not coordinator.main_device_id:
        _LOGGER.warning("No bridge device ID found, cannot set up cameras.")
        return

    entry_data = hass.data[DOMAIN][entry.entry_id]
    signaling_client: SignalingClient = entry_data["signaling_client"]
    relay_hub = entry_data.get("relay_hub")

    entities: list[Camera] = [BticinoSnapshotCamera(coordinator)]

    # Create one WebRTC camera per external unit (BNEU module)
    external_units = [
        (mid, mdata)
        for mid, mdata in coordinator.data.get("modules", {}).items()
        if get_module_subtype(mdata) == SUBTYPE_EXTERNAL_UNIT
    ]
    for mid, mdata in external_units:
        entities.append(
            BticinoWebRTCCamera(
                coordinator,
                signaling_client,
                module_id=mid,
                module_name=mdata.get("name", mid),
                relay_hub=relay_hub,
            )
        )

    # Call Home rings the indoor monitor: same offer as any other camera, but
    # addressed to the bridge's own module id instead of an external unit.
    entities.append(BticinoCallHomeCamera(coordinator, signaling_client))

    async_add_entities(entities)


class _VisitorCamera(BticinoEntity, Camera):
    """A camera whose still picture is the visitor of the latest call."""

    # The call the picture shows, and whether its photo is there.
    _picture: tuple[str | None, bool] = (None, False)

    def _calling_module_ids(self) -> set[str] | None:
        """Return the units whose calls this camera shows; None for all of them."""
        return None

    def _latest_picture(self) -> tuple[str | None, bool]:
        """Return the latest call, and whether its photo is there."""
        call_id = self.coordinator.latest_call_id(self._calling_module_ids())
        history = self.coordinator.history
        return call_id, bool(call_id and history and history.has_photo(call_id))

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        """Return the visitor's photo, or a picture that says that there is none.

        Never the photo of an earlier call: it would show the wrong visitor.
        It is read from the disk, because the cloud's addresses expire.
        """
        call_id, has_photo = self._latest_picture()
        if call_id is None:
            return None
        deadline = self.hass.loop.time() + PHOTO_WAIT_SECONDS
        while not has_photo and self.coordinator.is_waiting(call_id) and self.hass.loop.time() < deadline:
            await asyncio.sleep(0.1)
            call_id, has_photo = self._latest_picture()
        if has_photo and (path := self.coordinator.history.resolve_image_path(call_id, "snapshot")):
            try:
                return await self.hass.async_add_executor_job(path.read_bytes)
            except OSError as err:
                _LOGGER.debug("Could not read the photo of the latest call: %s", err)
        return await self._async_draw_placeholder(self.coordinator.calling_unit_name(call_id))

    async def _async_draw_placeholder(self, name: str) -> bytes:
        """Draw the picture of a unit without a photo, in the colour the user chose."""
        color = self.coordinator.entry.options.get(OPT_PLACEHOLDER_COLOR, PLACEHOLDER_AUTOMATIC)
        return await self.hass.async_add_executor_job(draw_placeholder, name, color)

    async def async_added_to_hass(self) -> None:
        """Remember what the picture shows from the start."""
        await super().async_added_to_hass()
        self._picture = self._latest_picture()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Change the picture's address when it shows something else.

        A frontend loads it again only then, and the ring comes before the photo.
        """
        picture = self._latest_picture()
        if picture != self._picture:
            self._picture = picture
            self.async_update_token()
        super()._handle_coordinator_update()


class BticinoBaseEventCamera(_VisitorCamera):
    """Base class for cameras showing the latest event image."""

    _attr_entity_registry_enabled_default = True  # Changed to True
    _attr_supported_features = CameraEntityFeature(0)  # No streaming, no controls
    _unrecorded_attributes = frozenset({"image_url", "expires_at_iso", "event_time_iso"})

    def __init__(
        self,
        coordinator: BticinoIntercomCoordinator,
        image_type: str,  # 'snapshot' or 'vignette'
    ) -> None:
        """Initialize the base event camera."""
        super().__init__(coordinator, coordinator.main_device_id)
        Camera.__init__(self)
        self._image_type = image_type
        self._attr_unique_id = f"{coordinator.entry.entry_id}_last_{image_type}"
        # Set name in subclasses
        self._image_url: str | None = None
        self._image_expires_at: datetime | None = None
        self._event_time: datetime | None = None
        self._update_state()  # Initial update

    @property
    def available(self) -> bool:
        """Return True if the coordinator succeeded and we have something to show."""
        if not self.coordinator.last_update_success:
            return False
        if self._image_url is not None:
            return True
        last_event = self.coordinator.data.get("last_event")
        return bool(last_event and last_event.get("type"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        attrs = {
            "image_url": self._image_url,
            "expires_at_iso": format_timestamp_iso(self._image_expires_at),
            "event_time_iso": format_timestamp_iso(self._event_time),
        }
        return {k: v for k, v in attrs.items() if v is not None}

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._update_state()
        super()._handle_coordinator_update()

    def _extract_image_from_event(self, event: dict) -> tuple[str | None, int | float | None, int | float | None]:
        """Extract image URL, expiry, and event time from an event dict.

        Supports two formats:
        - WS status events: snapshot_url/vignette_url directly in the event dict
        - API history events: subevents[0].snapshot.url / subevents[0].vignette.url

        Returns (image_url, expires_at_ts, event_time_ts) or (None, None, time) if no image.
        """
        event_time_ts = event.get("time") or event.get("timestamp")

        # Format B (WS status events): direct URL fields
        url_key = f"{self._image_type}_url"  # "snapshot_url" or "vignette_url"
        direct_url = event.get(url_key)
        if direct_url:
            return direct_url, None, event_time_ts

        # Format from API history: nested in subevents
        subevents = event.get("subevents")
        if subevents and isinstance(subevents, list) and len(subevents) > 0:
            first_subevent = subevents[0] if isinstance(subevents[0], dict) else {}
            event_time_ts = first_subevent.get("time") or event_time_ts
            image_data = first_subevent.get(self._image_type)
            if isinstance(image_data, dict) and image_data.get("url"):
                return image_data["url"], image_data.get("expires_at"), event_time_ts

        return None, None, event_time_ts

    def _update_state(self) -> None:
        """Update internal state from coordinator data."""
        image_url = None
        expires_at_ts = None
        event_time_ts = None

        last_event = self.coordinator.data.get("last_event")
        if last_event:
            image_url, expires_at_ts, event_time_ts = self._extract_image_from_event(last_event)

        # Only fall back to API event history if there's no active/recent call.
        # When a call is active, showing an old snapshot from a different
        # module would be misleading.
        if not image_url and not last_event:
            events = self.coordinator.data.get("events_history", {}).get(self.coordinator.home_id, [])
            for event in events:
                url, exp, evt_time = self._extract_image_from_event(event)
                if url:
                    image_url, expires_at_ts, event_time_ts = url, exp, evt_time
                    break

        self._image_url = image_url
        self._image_expires_at = (
            utc_from_timestamp(expires_at_ts) if isinstance(expires_at_ts, int | float) and expires_at_ts > 0 else None
        )
        self._event_time = (
            utc_from_timestamp(event_time_ts) if isinstance(event_time_ts, int | float) and event_time_ts > 0 else None
        )


class BticinoSnapshotCamera(BticinoBaseEventCamera):
    """Representation of the Last Event Snapshot Camera."""

    _attr_name = "Last Event Snapshot"

    def __init__(self, coordinator: BticinoIntercomCoordinator) -> None:
        """Initialize the snapshot camera."""
        super().__init__(coordinator, image_type="snapshot")


class BticinoWebRTCCamera(_VisitorCamera):
    """BTicino WebRTC camera for live video from the intercom.

    Uses HA's native async WebRTC support. When the frontend requests a stream,
    this entity sends an SDP offer to the BTicino device via the Netatmo
    signaling WebSocket and returns the answer SDP for peer connection setup.

    ICE candidates from the browser are buffered until the signaling session
    is established (the ack from the server can take 1-2 seconds).

    Browser compatibility:
        Chrome/Chromium: Full support (video + audio).
        Firefox: NOT SUPPORTED. The device sends Opus with Chrome's payload
        type number (111) whatever the SDP says, and Firefox drops what it
        did not negotiate. See docs/firefox-webrtc-investigation.md.
    """

    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_entity_registry_enabled_default = True
    _attr_use_stream_for_stills = False
    if CameraEntityCapabilities is not None:
        # The device plays the audio it receives, so the 2026.11 frontend can
        # show its own talk button (Labs > Two-way audio, over HTTPS only).
        _attr_camera_entity_capabilities = CameraEntityCapabilities(two_way_audio=True)

    # Seconds to wait for the device's answer; None means ANSWER_TIMEOUT_SECONDS.
    _answer_timeout: float | None = None

    def __init__(
        self,
        coordinator: BticinoIntercomCoordinator,
        signaling_client: SignalingClient,
        module_id: str | None,
        module_name: str,
        relay_hub: Any = None,
    ) -> None:
        """Initialize the WebRTC camera."""
        super().__init__(coordinator, module_id)
        Camera.__init__(self)
        self._signaling = signaling_client
        self._relay_hub = relay_hub
        self._attr_unique_id = f"{coordinator.entry.entry_id}_webrtc_{module_id}"
        self._attr_name = module_name
        # The device streams to one client at a time, so a camera has one viewer.
        self._viewer: _Viewer | None = None
        # Terminates on their way; the next offer waits for them, so the device
        # has its peer slot back before being asked again.
        self._terminates: set[asyncio.Task] = set()
        # Why the last view was ended on purpose, and until when that stands.
        self._ended: tuple[datetime, WebRTCError] | None = None
        if relay_hub is not None and module_id is not None:
            relay_hub.register_stream_stopper(module_id, self._async_stop_ha_stream)

    async def async_added_to_hass(self) -> None:
        """Disable HA preload_stream so startup never opens a device session."""
        await super().async_added_to_hass()
        if self._relay_hub is not None and self.entity_id:
            with suppress(Exception):
                from homeassistant.components.camera.prefs import get_dynamic_camera_stream_settings

                prefs = await get_dynamic_camera_stream_settings(self.hass, self.entity_id)
                if prefs.preload_stream:
                    prefs.preload_stream = False

    async def stream_source(self) -> str | None:
        """Return the loopback RTSP address when the experimental relay is active."""
        if self._relay_hub is None or self._module_id is None:
            return None
        return self._relay_hub.rtsp_url(self._module_id)

    async def async_create_stream(self):
        """Create HA's Stream with a <=25s idle timeout and preload disabled."""
        stream = await super().async_create_stream()
        if stream is None or self._relay_hub is None:
            return stream
        if not getattr(stream, "_bticino_idle_wrapped", False):
            from .relay import STREAM_IDLE_TIMEOUT_SECONDS

            orig_add_provider = stream.add_provider

            def _add_provider_short_idle(fmt: str, timeout: int | None = None):
                if fmt == "recorder":
                    return orig_add_provider(fmt, timeout=timeout)
                clamped = (
                    min(timeout, STREAM_IDLE_TIMEOUT_SECONDS) if timeout is not None else STREAM_IDLE_TIMEOUT_SECONDS
                )
                return orig_add_provider(fmt, timeout=clamped)

            stream.add_provider = _add_provider_short_idle
            stream._bticino_idle_wrapped = True
        return stream

    async def _async_stop_ha_stream(self) -> None:
        """Stop HA's Stream worker so it drops its RTSP connection immediately."""
        if self.stream is not None:
            await self.stream.stop()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the module this camera belongs to.

        Every entity of the home shares the bridge device, so a frontend has
        no other way to tell which external unit a camera, a doorbell sensor
        or a lock belong to.
        """
        return {"module_id": self._module_id}

    @property
    def available(self) -> bool:
        """Return True if the coordinator has data and bridge is known."""
        return self.coordinator.last_update_success and self.coordinator.main_device_id is not None

    def _calling_module_ids(self) -> set[str]:
        """Return the history module ids whose calls belong to this unit.

        Calls announced by an RTC offer are recorded under the external unit's
        id, but calls that only arrive as a status push are recorded under the
        bridge MAC, the only id that push carries. Those belong to this unit
        when it is the home's only external unit — the same rule
        ``_resolve_calling_module`` applies to the push itself.
        """
        module_ids = {self._module_id}
        external_units = [
            module_id
            for module_id, module_data in self.coordinator.data.get("modules", {}).items()
            if get_module_subtype(module_data) == SUBTYPE_EXTERNAL_UNIT
        ]
        if external_units == [self._module_id] and self.coordinator.main_device_id:
            module_ids.add(self.coordinator.main_device_id)
        return module_ids

    # --- SDP manipulation methods ---
    #
    # The BTicino device requires specific SDP attributes to enable audio.
    # The browser and device see DIFFERENT SDPs — we act as a translator:
    #
    #   Browser offer              What we send to device     Device answer           What browser sees
    #   ─────────────              ──────────────────────     ─────────────           ─────────────────
    #   audio: recvonly    ──►     audio: sendrecv            audio: sendrecv   ──►   audio: sendonly
    #   video: recvonly    ──►     video: recvonly             video: sendonly   ──►   video: sendonly
    #   setup: actpass     ──►     setup: actpass              setup: active    ──►   setup: active
    #
    # When the browser natively sends sendrecv (e.g., two-way audio card),
    # no rewriting is needed — the SDP passes through unchanged in both directions.
    #
    # Why this matters:
    # - The device only transmits audio if it sees "sendrecv" in the offer
    #   (discovered by comparing with the official BTicino/Netatmo mobile app)
    # - But the browser rejects an answer with "sendrecv" when its offer said
    #   "recvonly" (RFC 3264: direction mismatch → "Incompatible send direction")
    # - So we tell the device "sendrecv" to activate audio, then rewrite the
    #   answer back to "sendonly" before the browser sees it
    #
    # Methods:
    # - _enable_audio_sendrecv():      browser offer → device (recvonly → sendrecv)
    # - _inject_audio_ssrc():          browser offer → device (add synthetic sender SSRC)
    # - _filter_video_codecs():        browser offer → device (H264 only; size limit)
    # - _fix_answer_audio_direction(): device answer → browser (sendrecv → sendonly)
    # - _align_answer_with_offer():    device answer → browser (restore missing m-sections)
    # - convert_offer_to_answer_sdp(): DTLS role for answer mode (actpass → active)
    #
    # Two more rewrites, each with its own consequence:
    #
    # _filter_video_codecs() trims the offer to H264 because above ~8 KB of SDP
    # the firmware drops off the cloud and reboots (#74). It only removes
    # payload types, never renumbers them, so the device's answer stays a subset
    # of the browser's original offer and needs no reverse mapping. Consequence:
    # rtx is dropped with everything else, so lost video packets are not
    # retransmitted — a robustness cost accepted to stop rebooting the hardware.
    #
    # _align_answer_with_offer() rebuilds m-sections the device left out, as
    # rejected sections (port 0 + a=inactive). RFC 8829 requires one answer
    # section per offered section, in order; the indoor monitor has no camera,
    # so its Call Home answer carries audio only and Chrome refuses the lot.
    # It is aligned against the *browser's* offer, captured before any of the
    # rewrites above — the answer has to match what the browser sent, not the
    # copy that went to the device.

    @staticmethod
    def _enable_audio_sendrecv(sdp: str) -> str:
        """Change audio direction from recvonly to sendrecv in the outgoing SDP offer.

        Applied to the browser's offer BEFORE sending to the BTicino device.
        Only modifies the audio m-section; video stays recvonly.

        Without this: device responds with sendonly but transmits no audio data.
        With this: device sees sendrecv, enables audio transmission.
        """
        lines = sdp.split("\r\n")
        result = []
        in_audio = False
        for line in lines:
            if line.startswith("m=audio"):
                in_audio = True
            elif line.startswith("m="):
                in_audio = False

            if in_audio and line == "a=recvonly":
                result.append("a=sendrecv")
            else:
                result.append(line)
        return "\r\n".join(result)

    @staticmethod
    def _inject_audio_ssrc(sdp: str) -> str:
        """Inject a synthetic audio SSRC into the SDP if none exists.

        The BTicino device requires a local audio SSRC in the offer to
        enable audio transmission. The official mobile app adds a real
        audio track (with microphone) which generates a natural SSRC.
        Since the HA browser player doesn't have mic access, we inject
        a synthetic one.

        The SSRC value (1000) is arbitrary — the device just needs to see
        a valid sender endpoint. The cname follows the app's format.

        Only injects into the audio m-section, and only if no SSRC is
        already present (to avoid duplicates when a two-way audio card
        provides its own track).
        """
        lines = sdp.split("\r\n")

        # Check if audio section already has an SSRC
        in_audio = False
        for line in lines:
            if line.startswith("m=audio"):
                in_audio = True
            elif line.startswith("m="):
                in_audio = False
            if in_audio and line.startswith("a=ssrc:"):
                return sdp  # Already has SSRC, don't duplicate

        # Inject SSRC at end of audio section
        result = []
        in_audio = False
        for line in lines:
            if line.startswith("m=audio"):
                in_audio = True
            elif line.startswith("m=") and in_audio:
                # End of audio section — inject before next m-line
                result.append("a=ssrc:1000 cname:bticino-ha")
                result.append("a=ssrc:1000 msid:bticino-intercom audio0")
                in_audio = False
            result.append(line)

        # If audio was the last section
        if in_audio:
            if result and result[-1] == "":
                result.insert(-1, "a=ssrc:1000 cname:bticino-ha")
                result.insert(-1, "a=ssrc:1000 msid:bticino-intercom audio0")
            else:
                result.append("a=ssrc:1000 cname:bticino-ha")
                result.append("a=ssrc:1000 msid:bticino-intercom audio0")

        return "\r\n".join(result)

    @classmethod
    def _offered_video_codecs(cls, sdp: str) -> frozenset[str]:
        """Return the upper-case video codec names advertised in active video sections."""
        _, sections = cls._split_sdp_sections(sdp)
        return frozenset(
            match.group(1).upper()
            for section in sections
            if section[0].startswith("m=video") and section[0].split()[1] != "0"
            for line in section[1:]
            if (match := re.match(r"a=rtpmap:\d+ ([^/]+)/", line)) and match.group(1).upper() != "RTX"
        )

    @staticmethod
    def _filter_video_codecs(sdp: str, keep: frozenset[str] = DEFAULT_VIDEO_CODECS) -> str:
        """Strip every video codec except `keep` from the outgoing offer.

        The BNC1/BNDL firmware drops its cloud connection and reboots when the
        offer SDP exceeds roughly 8 KB. A modern Chrome offers 43 video payload
        types (VP8, VP9, AV1, H265, rtx, red, ulpfec, flexfec); together with an
        audio m-section that pushes the offer past 9.5 KB. Keeping only H264 —
        the sole codec these devices decode — brings it back to ~6.3 KB.

        Only removal is performed, never renumbering, so the device's answer is
        always a subset of what the browser originally offered and remains valid
        for setRemoteDescription without any reverse mapping.
        """
        lines = sdp.split("\r\n")
        try:
            start = next(i for i, line in enumerate(lines) if line.startswith("m=video"))
        except StopIteration:
            return sdp

        end = len(lines)
        for i in range(start + 1, len(lines)):
            if lines[i].startswith("m="):
                end = i
                break

        section = lines[start:end]
        keep_pts = {
            match.group(1)
            for line in section
            if (match := re.match(r"a=rtpmap:(\d+) ([^/]+)/", line)) and match.group(2).upper() in keep
        }
        if not keep_pts:
            _LOGGER.warning("No %s payload type in offer, leaving SDP untouched", ",".join(sorted(keep)))
            return sdp

        header = section[0].split()
        section[0] = " ".join(header[:3] + [pt for pt in header[3:] if pt in keep_pts])

        filtered = [section[0]]
        for line in section[1:]:
            match = re.match(r"a=(?:rtpmap|fmtp|rtcp-fb):(\d+)\b", line)
            if match and match.group(1) not in keep_pts:
                continue
            filtered.append(line)

        result = "\r\n".join(lines[:start] + filtered + lines[end:])
        _LOGGER.debug(
            "Filtered video codecs to %s: %d -> %d bytes (%d payload types)",
            ",".join(sorted(keep)),
            len(sdp),
            len(result),
            len(keep_pts),
        )
        return result

    @staticmethod
    def _fix_answer_audio_direction(answer_sdp: str) -> str:
        """Rewrite audio direction in the device's answer for browser compatibility.

        Applied to the device's answer BEFORE forwarding to the browser.
        Only modifies the audio m-section; video is left unchanged.

        The browser's original offer has recvonly for audio. The device may
        respond with sendrecv ("I send and receive") or recvonly ("I receive").
        Neither is compatible with the browser's recvonly offer — the browser
        rejects any answer that implies receiving audio it didn't offer to send.

        Fix: force audio to sendonly in the answer, which is the only direction
        compatible with the browser's recvonly offer per RFC 3264.
        """
        lines = answer_sdp.split("\r\n")
        result = []
        in_audio = False
        for line in lines:
            if line.startswith("m=audio"):
                in_audio = True
            elif line.startswith("m="):
                in_audio = False

            if in_audio and line in ("a=sendrecv", "a=recvonly"):
                result.append("a=sendonly")
            else:
                result.append(line)
        return "\r\n".join(result)

    @staticmethod
    def _split_sdp_sections(sdp: str) -> tuple[list[str], list[list[str]]]:
        """Split an SDP into its session-level lines and its m-sections."""
        session: list[str] = []
        sections: list[list[str]] = []
        for line in sdp.split("\r\n"):
            if line.startswith("m="):
                sections.append([line])
            elif sections:
                sections[-1].append(line)
            else:
                session.append(line)
        # Drop the trailing empty line produced by the final CRLF; it is
        # re-added when the SDP is rebuilt, so it cannot end up mid-message.
        if sections and sections[-1] and sections[-1][-1] == "":
            sections[-1].pop()
        elif session and session[-1] == "":
            session.pop()
        return session, sections

    @staticmethod
    def _section_key(section: list[str]) -> tuple[str, str]:
        """Return (media type, mid) identifying an m-section."""
        media = section[0].split()[0].removeprefix("m=")
        mid = next((line.removeprefix("a=mid:") for line in section if line.startswith("a=mid:")), "")
        return media, mid

    @classmethod
    def _align_answer_with_offer(cls, answer_sdp: str, offer_sdp: str) -> str:
        """Make the answer's m-sections match the offer's, one for one, in order.

        RFC 8829 requires an answer to carry exactly as many m-sections as the
        offer, in the same order; a section the answerer does not want is kept
        but rejected with port 0. The Call Home target is the indoor monitor,
        which has no camera, so its answer can come back without the video
        section the browser offered — and Chrome then refuses the whole answer,
        which tears the call down the instant it is picked up.

        Anything missing is rebuilt as a rejected section. An answer that
        already lines up is returned untouched.
        """
        _, offer_sections = cls._split_sdp_sections(offer_sdp)
        answer_session, answer_sections = cls._split_sdp_sections(answer_sdp)

        if len(offer_sections) == len(answer_sections) and all(
            cls._section_key(o) == cls._section_key(a) for o, a in zip(offer_sections, answer_sections, strict=True)
        ):
            return answer_sdp

        remaining = list(answer_sections)
        rebuilt: list[list[str]] = []
        for offer_section in offer_sections:
            media, mid = cls._section_key(offer_section)
            match = next((a for a in remaining if cls._section_key(a) == (media, mid)), None)
            if match is None:
                # Fall back to the first unused section of the same media type:
                # some firmware answers without repeating the mid.
                match = next((a for a in remaining if cls._section_key(a)[0] == media), None)
            if match is not None:
                remaining.remove(match)
                rebuilt.append(match)
                continue

            header = offer_section[0].split()
            rejected = [" ".join([header[0], "0", *header[2:]]), "c=IN IP4 0.0.0.0", "a=inactive"]
            if mid:
                rejected.append(f"a=mid:{mid}")
            _LOGGER.debug("Answer has no %s section; adding a rejected one (mid=%s)", media, mid or "?")
            rebuilt.append(rejected)

        lines = list(answer_session)
        for section in rebuilt:
            lines.extend(section)
        lines.append("")  # final CRLF
        return "\r\n".join(lines)

    @staticmethod
    def convert_offer_to_answer_sdp(offer_sdp: str) -> str:
        """Convert a browser SDP offer to be usable as an answer to the device.

        Used in answer mode (incoming call): the browser's offer is sent to
        the device as an "answer" to the device's original call offer.
        The DTLS setup role must change from actpass (offerer) to active (answerer).
        """
        return offer_sdp.replace("a=setup:actpass", "a=setup:active")

    @classmethod
    def _align_incoming_sdp(cls, sdp: str, offer_sdp: str) -> tuple[str, dict[int, int]]:
        """Match incoming media sections, MIDs and BUNDLE to the peer's offer.

        The two independent offers use different MID namespaces (for example
        video0/audio1 and 0/1). Reordering alone fails the browser's MID check.
        Return output-to-input media indexes too. ICE must additionally resolve
        these to the negotiated BUNDLE transport, not just the media section.
        Codec payload numbers and transport credentials are left intact.
        """
        session, sections = cls._split_sdp_sections(sdp)
        offer_session, offer_sections = cls._split_sdp_sections(offer_sdp)
        remaining = list(enumerate(sections))
        rebuilt: list[list[str]] = []
        indexes: dict[int, int] = {}
        mids: dict[str, str] = {}
        for output_index, offered in enumerate(offer_sections):
            media, mid = cls._section_key(offered)
            match = next((item for item in remaining if cls._section_key(item[1]) == (media, mid)), None)
            if match is None:
                match = next((item for item in remaining if cls._section_key(item[1])[0] == media), None)
            if match is None:
                header = offered[0].split()
                section = [" ".join([header[0], "0", *header[2:]]), "c=IN IP4 0.0.0.0", "a=inactive"]
                if mid:
                    section.append(f"a=mid:{mid}")
            else:
                remaining.remove(match)
                input_index, original = match
                old_mid = cls._section_key(original)[1]
                section = [
                    f"a=mid:{mid}" if line.startswith("a=mid:") else line
                    for line in original
                    if not line.startswith("a=mid:") or mid
                ]
                if mid and not old_mid:
                    section.append(f"a=mid:{mid}")
                if original[0].split()[1] != "0":
                    indexes[output_index] = input_index
                    if old_mid and mid:
                        mids[old_mid] = mid
            rebuilt.append(section)
        if not indexes:
            raise ValueError("Incoming SDP has no matching media sections")

        offered_bundle = [
            mid for line in offer_session if line.startswith("a=group:BUNDLE ") for mid in line.split()[1:]
        ]
        lines: list[str] = []
        for line in session:
            if line.startswith("a=group:BUNDLE "):
                members = {mids[mid] for mid in line.split()[1:] if mid in mids}
                bundle = [mid for mid in offered_bundle if mid in members]
                if bundle:
                    lines.append("a=group:BUNDLE " + " ".join(bundle))
            else:
                lines.append(line)
        for section in rebuilt:
            lines.extend(section)
        return "\r\n".join(lines) + "\r\n", indexes

    @classmethod
    def _incoming_ice_indexes(cls, source_sdp: str, target_sdp: str, media_indexes: dict[int, int]) -> dict[int, int]:
        """Map candidates to the receiver's shared transport after SDP rewriting.

        Chromium silently ignores candidates on non-tag BUNDLE sections. A
        source's shared transport also remains usable when one of its media
        sections was omitted, provided a bundled sibling is still negotiated.
        """

        def transports(sdp: str) -> dict[int, int]:
            session, sections = cls._split_sdp_sections(sdp)
            active = {i: i for i, section in enumerate(sections) if section[0].split()[1] != "0"}
            mids = {cls._section_key(section)[1]: i for i, section in enumerate(sections)}
            for line in session:
                if not line.startswith("a=group:BUNDLE "):
                    continue
                members = line.split()[1:]
                if not members:
                    continue
                tag = mids.get(members[0])
                if tag not in active:
                    continue
                for mid in members:
                    index = mids.get(mid)
                    if index in active:
                        active[index] = tag
            return active

        source = transports(source_sdp)
        target = transports(target_sdp)
        shared = {}
        for source_index, target_index in media_indexes.items():
            if source_index not in source or target_index not in target:
                continue
            source_transport, target_transport = source[source_index], target[target_index]
            if source_transport in shared and shared[source_transport] != target_transport:
                raise ValueError("Cannot map bundled ICE to separate transports")
            shared[source_transport] = target_transport
        return {index: shared[transport] for index, transport in source.items() if transport in shared}

    @classmethod
    def _wants_to_talk(cls, offer_sdp: str) -> bool:
        """Whether an offer comes from somebody answering, and not just watching.

        The BTicino cards always offer audio both ways, with silence when there
        is no microphone, and Home Assistant's own player does it once its talk
        button is pressed. A player that only watches offers ``recvonly``.
        """
        _session, sections = cls._split_sdp_sections(offer_sdp)
        # An audio section without a direction goes both ways (RFC 3264).
        one_way = {"a=recvonly", "a=sendonly", "a=inactive"}
        return any(section[0].startswith("m=audio") and one_way.isdisjoint(section) for section in sections)

    async def _send_browser_candidate(self, viewer: _Viewer, candidate: RTCIceCandidateInit) -> None:
        """Translate browser m-line indexes when answering a device offer."""
        index = candidate.sdp_m_line_index or 0
        if viewer.candidate_mlines is not None:
            if index not in viewer.candidate_mlines:
                return  # No device transport for a rejected/omitted section.
            index = viewer.candidate_mlines[index]
        await self._signaling.send_candidate(
            candidate=candidate.candidate,
            sdp_m_line_index=index,
            session_id=viewer.device_session,
        )

    async def _start_candidates(self, viewer: _Viewer) -> None:
        """Send the ICE candidates buffered until the device could take them."""
        viewer.ready = True
        pending, viewer.pending_candidates = viewer.pending_candidates, []
        for candidate in pending:
            await self._send_browser_candidate(viewer, candidate)

    async def _terminate(self, device_session: str) -> None:
        """Give a session's peer slot back to the device."""
        try:
            await self._signaling.ensure_connected()  # It may have dropped meanwhile.
            await self._signaling.send_terminate(device_session)
        except Exception as err:
            _LOGGER.debug("Terminate for session %s failed: %s", device_session, err)

    async def _async_finish_terminates(self) -> None:
        """Wait for the terminates of the streams closed so far."""
        if self._terminates:
            await asyncio.wait(self._terminates)

    async def async_handle_async_webrtc_offer(
        self,
        offer_sdp: str,
        session_id: str,
        send_message: WebRTCSendMessage,
    ) -> None:
        """Handle a WebRTC offer from the HA frontend.

        The device streams to one client at a time. While it rings, the video
        belongs to whoever answers: the cloud stops the ringing of every other
        client as soon as one takes the call, even just to look (#72). So a
        player that only watches is refused until the ring is over, and the
        visitor's photo is what everybody gets meanwhile.
        """
        device_id = self.coordinator.main_device_id
        if not device_id:
            send_message(WebRTCError(code="no_device", message="No bridge device found"))
            return

        call = self.coordinator.answerable_call(self._module_id)
        # A ring that does not say where it comes from is kept under the bridge.
        ringing = self.coordinator.untaken_call(self._module_id) or self.coordinator.untaken_call(device_id)
        if ringing and not self._wants_to_talk(offer_sdp):
            send_message(WebRTCError(code="ringing", message="Somebody is at the door: answer to see the video"))
            return
        if call is None and self._ended and utcnow() < self._ended[0]:
            send_message(self._ended[1])
            return
        if current := self._viewer:
            if current.call and self.coordinator.is_open(current.call["session_id"]):
                send_message(WebRTCError(code="busy", message="The call was answered on another screen"))
                return
            if call is None and self._relay_hub is not None:
                self._fail(current, "replaced", "The video was opened on another screen", on_purpose=True)
        if call is None and self._relay_hub is not None:
            await self._relay_hub.async_handle_webrtc_offer(self._module_id, offer_sdp, session_id, send_message)
            return
        if current := self._viewer:
            self._fail(current, "replaced", "The video was opened on another screen", on_purpose=True)

        viewer = self._viewer = _Viewer(session_id, send_message, call)
        try:
            if call and self._relay_hub is not None:
                # Let go of the device before the direct ring answer claims it.
                await self._relay_hub.async_release_device(self._module_id, "ring_preempt")
            # The 2026.11 talk button closes the stream and re-offers at once;
            # the closed session has to be gone before we ask for a new one.
            await self._async_finish_terminates()
            await self._signaling.ensure_ready()
            if self._viewer is not viewer:
                return  # Closed or replaced while we were waiting.
            if call:
                await self._async_answer_call(viewer, offer_sdp)
            else:
                await self._async_open_live_view(viewer, offer_sdp, device_id)
        except Exception as err:
            if self._viewer is not viewer:
                return
            _LOGGER.warning("Failed to handle WebRTC offer: %s", err, exc_info=not isinstance(err, PyBticinoException))
            self._fail(viewer, "offer_failed", str(err))

    def _prepare_offer(self, offer_sdp: str, video_codecs: frozenset[str] = DEFAULT_VIDEO_CODECS) -> str:
        """Adapt the browser's offer to what the device's firmware needs."""
        # The device only sends real audio when it sees sendrecv + a local SSRC
        # in the offer (like the mobile app).
        offer_sdp = self._inject_audio_ssrc(self._enable_audio_sendrecv(offer_sdp))
        # Keep the offer under the firmware's ~8 KB SDP limit. Above it the
        # device drops off the cloud and reboots instead of answering.
        offer_sdp = self._filter_video_codecs(offer_sdp, keep=video_codecs)
        if len(offer_sdp) > 8000:
            _LOGGER.warning(
                "Offer SDP is %d bytes; the device may drop the connection above ~8 KB",
                len(offer_sdp),
            )
        return offer_sdp

    def _session_handler(
        self,
        viewer: _Viewer,
        on_answer: Callable[[str, str], Awaitable[None]] | None = None,
        candidate_mlines: dict[int, int] | None = None,
    ) -> SessionHandler:
        """Return what the signaling client calls with the messages of one session."""

        async def on_candidate(_device_session: str, ice: dict) -> None:
            index = ice.get("sdp_m_line_index", ice.get("sdpMLineIndex", 0)) or 0
            if candidate_mlines is not None:
                if index not in candidate_mlines:
                    return
                index = candidate_mlines[index]
            if self._viewer is viewer:
                viewer.send_message(
                    WebRTCCandidate(RTCIceCandidateInit(candidate=ice.get("candidate", ""), sdp_m_line_index=index))
                )

        async def on_event(device_session: str, event_type: str, data: dict) -> None:
            if self._viewer is not viewer:
                return
            error = data.get("data", {}).get("error") or {}
            message = error.get("message", event_type)
            _LOGGER.warning("Signaling event %s: %s", event_type, message)
            viewer.device_session = device_session
            # A view the device refused can be tried again at once.
            self._fail(viewer, event_type, message, on_purpose=not error)

        return SessionHandler(on_answer=on_answer, on_candidate=on_candidate, on_event=on_event)

    async def _async_open_live_view(self, viewer: _Viewer, offer_sdp: str, device_id: str) -> None:
        """Ask the device for its video."""

        async def on_answer(device_session: str, sdp: str) -> None:
            if self._viewer is not viewer:
                return
            _LOGGER.info("Received answer SDP for session %s", device_session)
            viewer.device_session = device_session
            viewer.cancel_task()
            if not self._wants_to_talk(offer_sdp):
                # We asked for sendrecv on behalf of a player that only listens.
                sdp = self._fix_answer_audio_direction(sdp)
            # A camera-less target answers without a video section; Chrome
            # rejects such an answer outright, so restore the shape.
            viewer.send_message(WebRTCAnswer(answer=self._align_answer_with_offer(sdp, offer_sdp)))
            if self._module_id != device_id:  # Call Home is no entrance.
                self.coordinator.async_set_live_view(self._module_id, True)
            # Device has processed our offer and replied — safe to send ICE candidates now
            await self._start_candidates(viewer)

        _LOGGER.info("Sending WebRTC offer to device %s (module=%s)", device_id, self._module_id)
        device_session = await self._signaling.send_offer(
            device_id=device_id,
            sdp=self._prepare_offer(offer_sdp),
            module_id=self._module_id,
            handler=self._session_handler(viewer, on_answer),
        )
        if self._viewer is not viewer:
            # Closed or replaced while the offer awaited its ack: nobody will
            # use this session, give it back (#58, #60).
            if viewer.device_session is None:
                await self._terminate(device_session)
            return
        viewer.device_session = device_session
        if not viewer.ready:
            viewer.task = self.hass.async_create_background_task(
                self._async_answer_watchdog(viewer), f"{DOMAIN} answer watchdog {device_session}"
            )

    async def _async_answer_call(self, viewer: _Viewer, offer_sdp: str) -> None:
        """Answer the device's own offer: the call it is ringing for."""
        call_session = viewer.call["session_id"]
        device_offer = viewer.call["sdp"]
        if not self.coordinator.is_waiting(call_session):
            # Another client was quicker. Our answer would cut that conversation.
            self._fail(viewer, "call_ended", "The call was answered elsewhere, or it is over", on_purpose=True)
            return
        # Keep the event for this ring even if our own answer causes the push
        # coordinator to remove its entry.
        incoming_status = self.coordinator.incoming_call_event(call_session)
        _LOGGER.info("Answering incoming call (session=%s, module=%s)", call_session, self._module_id)

        device_sdp, browser_to_device_media = self._align_incoming_sdp(device_offer, offer_sdp)
        prepared_offer = self._prepare_offer(
            offer_sdp, video_codecs=self._offered_video_codecs(device_offer) or DEFAULT_VIDEO_CODECS
        )
        answer_sdp, device_to_browser_media = self._align_incoming_sdp(prepared_offer, device_offer)
        device_to_browser_ice = self._incoming_ice_indexes(
            device_offer, device_sdp, {device: browser for browser, device in browser_to_device_media.items()}
        )
        # BUNDLE in the browser's offer is only a proposal; the negotiated
        # transports follow the answer returned to the browser (device_sdp).
        browser_to_device_ice = self._incoming_ice_indexes(
            device_sdp, answer_sdp, {browser: device for device, browser in device_to_browser_media.items()}
        )

        # From here on, closing the viewer ends the session on the device. Also
        # when no ack comes: the device may have the answer all the same.
        viewer.device_session = call_session
        self.coordinator.take_call(call_session)
        ack = await self._signaling.send_answer(
            answer_with_offered(self.convert_offer_to_answer_sdp(answer_sdp), device_offer),
            session_id=call_session,
            handler=self._session_handler(viewer, candidate_mlines=device_to_browser_ice),
        )
        if self._viewer is not viewer:
            return  # Closed while the answer awaited its ack, and hung up by that.
        if error := (ack or {}).get("error"):
            viewer.device_session = None  # Not answered: another screen can try.
            self._fail(viewer, "answer_refused", str(error.get("message", error)))
            return

        viewer.candidate_mlines = browser_to_device_ice
        # Present the device's offer to the browser with the complementary DTLS
        # role to the one sent to the device.
        viewer.send_message(WebRTCAnswer(answer=device_sdp.replace("a=setup:actpass", "a=setup:passive")))
        await self._start_candidates(viewer)
        if self._viewer is viewer:
            viewer.task = self.hass.async_create_background_task(
                self._async_unmute_answered_call(viewer, incoming_status), f"{DOMAIN} unmute {call_session}"
            )

    @property
    def answer_timeout(self) -> float:
        """Seconds to wait for the device answer before releasing the peer slot."""
        return ANSWER_TIMEOUT_SECONDS if self._answer_timeout is None else self._answer_timeout

    async def _async_answer_watchdog(self, viewer: _Viewer) -> None:
        """Terminate the session if the device never answers the offer.

        The frontend can keep a failed stream open indefinitely, and the card
        retries several times per click.  Each unanswered offer holds one of the
        device's few peer slots, so without this the slots run out and every
        later stream fails with "Max number of peers reached".

        The budget must outlast a legitimate answer: a live view is answered by
        firmware in about a second, but Call Home waits for a person to reach
        the monitor — cutting that short hangs up a call that was going fine.
        """
        timeout = self.answer_timeout
        await asyncio.sleep(timeout)
        _LOGGER.warning(
            "No SDP answer for session %s after %ss (module=%s); terminating to free the device peer slot",
            viewer.device_session,
            timeout,
            self._module_id,
        )
        self._fail(viewer, "no_answer", f"Device did not answer within {timeout}s")

    @callback
    def async_webrtc_connected(self, session_id: str) -> None:
        """Record media readiness reported by the current browser session."""
        viewer = self._viewer
        if viewer and viewer.session_id == session_id and not viewer.connected.is_set():
            viewer.connected.set()
            _LOGGER.info("Browser media connected for session %s", session_id)

    async def _async_unmute_answered_call(self, viewer: _Viewer, incoming_status: asyncio.Event) -> None:
        """Take the call Home Assistant just answered off hold.

        Until it gets ``unmute`` the device keeps ringing with its microphone
        and speaker closed. It drops an ``unmute`` sent before its own
        incoming_call push, and a second one would mute the call again.
        On some installations an early unmute may also be ignored while WebRTC
        media is still connecting. The card reports when its connection is up.
        """
        call_session = viewer.device_session
        try:
            async with asyncio.timeout(INCOMING_CALL_WAIT_SECONDS):
                await incoming_status.wait()
                await viewer.connected.wait()
        except TimeoutError:
            # Preserve support for bridges without incoming_call and clients
            # which do not report media connectivity.
            _LOGGER.info(
                "Unmute readiness wait timed out (incoming_call=%s, browser_connected=%s)",
                incoming_status.is_set(),
                viewer.connected.is_set(),
            )
        if not self.coordinator.is_waiting(call_session):
            return  # The ring ended, or somebody else was quicker.
        try:
            await self._signaling.ensure_connected()  # It may have dropped meanwhile.
        except PyBticinoException as err:
            self._fail(viewer, "unmute_refused", f"The call could not be taken: {err}")
            return
        try:
            ack = await self._signaling.send_player("unmute", session_id=call_session)
        except PyBticinoException as err:
            # It may have arrived all the same: the accepted_call push will tell.
            _LOGGER.warning("Could not take call %s off hold: %s", call_session, err)
            return
        if error := (ack or {}).get("error"):
            _LOGGER.warning("The device refused to take call %s off hold: %s", call_session, error)
            self._fail(viewer, "unmute_refused", str(error.get("message", error)))
            return
        self.coordinator.mark_call_answered(call_session)

    async def async_on_webrtc_candidate(self, session_id: str, candidate: RTCIceCandidateInit) -> None:
        """Forward an ICE candidate from the HA frontend to the device.

        If the signaling session isn't ready yet, buffer the candidate
        and send it once the session is established.
        """
        if self._relay_hub is not None and self._relay_hub.has_viewer(session_id):
            await self._relay_hub.async_on_webrtc_candidate(session_id, candidate)
            return
        viewer = self._viewer
        if viewer is None or viewer.session_id != session_id:
            return  # A candidate of a stream this camera no longer serves.
        if viewer.ready:
            await self._send_browser_candidate(viewer, candidate)
        else:
            viewer.pending_candidates.append(candidate)

    @callback
    def _async_get_webrtc_client_configuration(self) -> WebRTCClientConfiguration:
        """Return WebRTC client configuration with TURN servers."""
        ice_servers = [
            RTCIceServer(
                urls=server.get("urls", server.get("url", [])),
                username=server.get("username"),
                credential=server.get("credential"),
            )
            for server in self.coordinator.turn_servers or []
        ]
        return WebRTCClientConfiguration(configuration=RTCConfiguration(ice_servers=ice_servers))

    @callback
    def _handle_coordinator_update(self) -> None:
        """Close the video of a call that is over: its end comes as a push."""
        viewer = self._viewer
        if viewer and viewer.call and not self.coordinator.is_open(viewer.call["session_id"]):
            self._fail(viewer, "call_ended", "The call is over", on_purpose=True)
        super()._handle_coordinator_update()

    @callback
    def close_webrtc_session(self, session_id: str) -> None:
        """Close the stream a frontend no longer shows."""
        if self._relay_hub is not None and self._relay_hub.has_viewer(session_id):
            self.hass.async_create_task(self._relay_hub.async_close_webrtc_session(session_id))
            return
        if self._viewer and self._viewer.session_id == session_id:
            self._ended = None  # Whoever watched is in charge, and may open it again.
            self._close(self._viewer)
        else:
            _LOGGER.debug("Ignoring close of superseded WebRTC session %s", session_id)

    @callback
    def _close(self, viewer: _Viewer) -> None:
        """Stop serving a viewer and give its peer slot back to the device.

        An offer still waiting for its ack has no session id yet; the offer
        path terminates it as soon as the ack arrives (issue #58 / #60).
        """
        _LOGGER.info("Closing WebRTC session for %s (signaling_session=%s)", self._module_id, viewer.device_session)
        self._viewer = None
        viewer.cancel_task()
        self.coordinator.async_set_live_view(self._module_id, False)
        if viewer.device_session:
            task = self.hass.async_create_task(self._terminate(viewer.device_session))
            self._terminates.add(task)
            task.add_done_callback(self._terminates.discard)
        if viewer.call and viewer.device_session:
            self.coordinator.hang_up_call(viewer.call["session_id"])
        elif viewer.call:
            self.coordinator.release_call(viewer.call["session_id"])

    @callback
    def _fail(self, viewer: _Viewer, code: str, message: str, *, on_purpose: bool = False) -> None:
        """Close a stream and tell its frontend why.

        ``on_purpose`` is for a view that worked and has to stay closed.
        """
        if self._viewer is viewer:
            self._close(viewer)
            error = WebRTCError(code=code, message=message)
            if on_purpose:
                self._ended = (utcnow() + REOPEN_BLOCK, error)
            viewer.send_message(error)

    async def async_will_remove_from_hass(self) -> None:
        """Hand the open session back while the signaling connection is still there."""
        await self._async_stop_ha_stream()
        if self._relay_hub is not None and self._module_id is not None:
            await self._relay_hub.async_release_device(self._module_id, "entity_removed")
        if self._viewer:
            self._close(self._viewer)
        await self._async_finish_terminates()
        await super().async_will_remove_from_hass()


class BticinoCallHomeCamera(BticinoWebRTCCamera):
    """Voice call to the indoor monitor — the app's "call home" feature.

    The Home+Security app has no separate call-home message: it sends the same
    `{"type": "call", "module_id": ..., "sdp": ...}` offer used for live view
    and lets the *target module* decide what the call is. Decompiling
    com.netatmo.camera 4.1.1.3 shows the app classifying its own outgoing call
    purely from the product type of the module it dialled:

        BNEU  (Classe 100X/300X external unit) -> Autoswitch  (live view)
        BFIO  (IP DES external unit)           -> Autoswitch
        BNTVCC (TVCC camera)                   -> CCTV
        anything else                          -> CallHome

    The indoor monitor is itself a module (type BNC1, "BticinoClasse100X"), and
    it is the bridge, so dialling the bridge's own module id lands in the
    "anything else" branch and rings the monitor.

    Omitting module_id, which this entity used to do, is not the call-home
    format: the protocol reads a missing module_id as the default external unit
    (pybticino `docs/webrtc-signaling.md`), so it duplicated the doorbell camera
    and fought it for the device's single peer slot.
    """

    _attr_name = "Call Home"
    _attr_icon = "mdi:phone-classic"
    _answer_timeout = CALL_HOME_ANSWER_TIMEOUT_SECONDS

    def __init__(
        self,
        coordinator: BticinoIntercomCoordinator,
        signaling_client: SignalingClient,
    ) -> None:
        """Initialize the Call Home camera."""
        super().__init__(
            coordinator,
            signaling_client,
            # Dial the bridge itself: its product type is not an external unit,
            # which is exactly what makes the call a "call home".
            module_id=coordinator.main_device_id,
            module_name="Call Home",
        )
        self._attr_unique_id = f"{coordinator.entry.entry_id}_call_home"
        self._poster: bytes | None = None

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        """Return a static picture: the indoor monitor has no camera."""
        if self._poster is None:
            self._poster = await self._async_draw_placeholder("Call Home")
        return self._poster
