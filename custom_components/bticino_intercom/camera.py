"""Platform for camera integration."""

import asyncio
import logging
import re
from collections import deque
from contextlib import suppress
from datetime import datetime
from typing import Any
from uuid import uuid4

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
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util.dt import utc_from_timestamp, utcnow
from pybticino import AsyncAccount, PyBticinoException, SignalingClient
from webrtc_models import RTCConfiguration, RTCIceCandidateInit, RTCIceServer

try:  # Home Assistant 2026.11 and later
    from homeassistant.components.camera import CameraEntityCapabilities
except ImportError:  # older releases have no native two-way audio
    CameraEntityCapabilities = None

from .const import DOMAIN, IMAGE_CACHE_SECONDS, SUBTYPE_EXTERNAL_UNIT
from .coordinator import BticinoIntercomCoordinator
from .utils import cleanup_orphaned_entities, format_timestamp_iso, get_module_subtype

_LOGGER = logging.getLogger(__name__)

# How long to cache the image locally after fetching (seconds)
# Prevents re-downloading the same image repeatedly between coordinator updates

# How long to wait for the device SDP answer before giving the peer slot back.
# An offer the device never answers keeps a slot allocated on the device until
# something terminates the session; until then every further stream is refused
# with "Max number of peers reached" (#58, #60, #70, #72).
ANSWER_TIMEOUT_SECONDS = 20

# Call Home is answered by a person walking to the monitor, not by firmware, so
# it needs far longer than a live-view offer. The device rings for ~30s (the
# push events carry expiry=30); allow for that plus the pick-up.
CALL_HOME_ANSWER_TIMEOUT_SECONDS = 60

# How long an answered call waits for the incoming_call push and the browser's
# media connection. Some devices (#137) and clients never report one of them.
INCOMING_CALL_WAIT_SECONDS = 5

# Sessions this camera terminated, remembered so the device's own terminate for
# one of them, arriving after the next offer went out, is not taken for the new
# session's. A few are enough: they are only ever the last ones closed.
ENDED_SESSIONS_REMEMBERED = 4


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

    account: AsyncAccount = hass.data[DOMAIN][entry.entry_id]["account"]
    signaling_client: SignalingClient = hass.data[DOMAIN][entry.entry_id]["signaling_client"]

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
                account,
                signaling_client,
                module_id=mid,
                module_name=mdata.get("name", mid),
            )
        )

    # Call Home rings the indoor monitor: same offer as any other camera, but
    # addressed to the bridge's own module id instead of an external unit.
    entities.append(BticinoCallHomeCamera(coordinator, account, signaling_client))

    cleanup_orphaned_entities(hass, entry.entry_id, "camera", entities)
    async_add_entities(entities)


class BticinoBaseEventCamera(CoordinatorEntity[BticinoIntercomCoordinator], Camera):
    """Base class for cameras showing the latest event image."""

    _attr_entity_registry_enabled_default = True  # Changed to True
    _attr_has_entity_name = True
    _attr_supported_features = CameraEntityFeature(0)  # No streaming, no controls
    _unrecorded_attributes = frozenset({"image_url", "expires_at_iso", "event_time_iso"})

    def __init__(
        self,
        coordinator: BticinoIntercomCoordinator,
        image_type: str,  # 'snapshot' or 'vignette'
    ) -> None:
        """Initialize the base event camera."""
        super().__init__(coordinator)
        Camera.__init__(self)  # Initialize base Camera class
        self._image_type = image_type
        self._attr_unique_id = f"{coordinator.entry.entry_id}_last_{image_type}"
        # Set name in subclasses
        self._image_url: str | None = None
        self._image_expires_at: datetime | None = None
        self._event_time: datetime | None = None
        self._cached_image: bytes | None = None
        self._cached_image_time: datetime | None = None
        self._last_event_module_name: str | None = None
        self._update_state()  # Initial update

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info linking to the main bridge device."""
        if not self.coordinator.main_device_id:
            return DeviceInfo(identifiers={(DOMAIN, self.coordinator.entry.entry_id)})
        device_name = (
            f"BTicino Intercom - {self.coordinator.home_name}" if self.coordinator.home_name else "BTicino Intercom"
        )
        # Extract bridge module data to potentially get model info
        bridge_module_data = self.coordinator.data.get("modules", {}).get(self.coordinator.main_device_id)
        model = bridge_module_data.get("type") if bridge_module_data else None

        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.main_device_id)},
            name=device_name,  # Use dynamic name
            manufacturer="BTicino",
            model=model,  # Add model if available
        )

    @property
    def available(self) -> bool:
        """Return True if the coordinator succeeded and we have something to show."""
        if not self.coordinator.last_update_success:
            return False
        if self._image_url is not None or self._cached_image is not None:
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
        old_url = self._image_url
        old_module = self._last_event_module_name
        self._update_state()
        if self._image_url != old_url or self._last_event_module_name != old_module:
            self._cached_image = None
            self._cached_image_time = None
        self.async_write_ha_state()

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

    def _update_state_internal(self) -> None:
        """Update internal state variables from coordinator data."""
        image_url = None
        expires_at_ts = None
        event_time_ts = None

        last_event = self.coordinator.data.get("last_event")
        if last_event:
            image_url, expires_at_ts, event_time_ts = self._extract_image_from_event(last_event)
            # Store the module name for voice-only placeholder generation
            self._last_event_module_name = last_event.get("module_name")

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

    def _update_state(self) -> None:
        """Update internal state from coordinator data."""
        self._update_state_internal()

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        """Return bytes of camera image from local history store.

        Images are downloaded to disk when the incoming_call push arrives,
        so we always read locally — never from Azure SAS URLs (which expire).
        """
        now = utcnow()

        if (
            self._cached_image is not None
            and self._cached_image_time is not None
            and (now - self._cached_image_time).total_seconds() < IMAGE_CACHE_SECONDS
        ):
            return self._cached_image

        return await self._read_from_history()

    async def _read_from_history(self) -> bytes | None:
        """Read the latest image from the local history store."""
        from .history import EventHistoryStore

        store: EventHistoryStore | None = (
            self.hass.data.get(DOMAIN, {}).get(self.coordinator.entry.entry_id, {}).get("history")
        )
        if store is None:
            return None

        events = store.list_events(limit=1)
        if not events:
            return None

        path = store.resolve_image_path(events[0].get("event_id"), self._image_type)
        if path is None:
            return None

        try:
            data = await self.hass.async_add_executor_job(path.read_bytes)
            self._cached_image = data
            self._cached_image_time = utcnow()
            return data
        except OSError:
            return None


class BticinoSnapshotCamera(BticinoBaseEventCamera):
    """Representation of the Last Event Snapshot Camera."""

    _attr_name = "Last Event Snapshot"

    def __init__(self, coordinator: BticinoIntercomCoordinator) -> None:
        """Initialize the snapshot camera."""
        super().__init__(coordinator, image_type="snapshot")


class BticinoWebRTCCamera(CoordinatorEntity[BticinoIntercomCoordinator], Camera):
    """BTicino WebRTC camera for live video from the intercom.

    Uses HA's native async WebRTC support. When the frontend requests a stream,
    this entity sends an SDP offer to the BTicino device via the Netatmo
    signaling WebSocket and returns the answer SDP for peer connection setup.

    ICE candidates from the browser are buffered until the signaling session
    is established (the ack from the server can take 1-2 seconds).

    Browser compatibility:
        Chrome/Chromium: Full support (video + audio).
        Firefox: NOT SUPPORTED. The BTicino device firmware uses hardcoded
        Chrome-compatible RTP payload type numbers (PT=111 for Opus, PT=109
        for H264) regardless of what is negotiated in the SDP. Firefox uses
        different PT assignments (PT=109 for Opus, PT=126 for H264) and
        drops packets with unrecognized PTs. This causes video to never
        render despite ICE connecting and DTLS/SRTP completing successfully.
        This is a device firmware limitation, not fixable from the integration
        side. See docs/firefox-webrtc-investigation.md for full analysis.
    """

    _attr_has_entity_name = True
    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_entity_registry_enabled_default = True
    if CameraEntityCapabilities is not None:
        # The device plays the audio it receives, so the 2026.11 frontend can
        # show its own talk button (Labs > Two-way audio, over HTTPS only).
        _attr_camera_entity_capabilities = CameraEntityCapabilities(two_way_audio=True)

    # Seconds to wait for the device's answer; None means ANSWER_TIMEOUT_SECONDS.
    _answer_timeout: float | None = None

    def __init__(
        self,
        coordinator: BticinoIntercomCoordinator,
        account: AsyncAccount,
        signaling_client: SignalingClient,
        module_id: str | None,
        module_name: str,
    ) -> None:
        """Initialize the WebRTC camera."""
        super().__init__(coordinator)
        Camera.__init__(self)
        self._account = account
        self._signaling = signaling_client
        self._module_id = module_id
        self._attr_unique_id = f"{coordinator.entry.entry_id}_webrtc_{module_id}"
        self._attr_name = module_name
        self._turn_servers: list[RTCIceServer] = []
        # Buffer for ICE candidates that arrive before session is ready
        self._pending_candidates: list[RTCIceCandidateInit] = []
        self._incoming_candidate_mlines: dict[int, int] | None = None
        self._session_ready = False
        # The browser stream this camera currently serves, and the signaling
        # session the device opened for it. One camera serves one stream: a
        # new offer releases the previous session (_release_stale_session).
        self._ha_session_id: str | None = None
        self._browser_connected = asyncio.Event()
        self._signaling_session_id: str | None = None
        self._ended_sessions: deque[str] = deque(maxlen=ENDED_SESSIONS_REMEMBERED)
        # Terminate started by close_webrtc_session; the next offer waits for
        # it, so the device has its peer slot back before being asked again.
        self._pending_terminates: set[asyncio.Task[None]] = set()
        # Sessions left open when a newer stream took their place during a
        # call, by browser stream: each one ends when its own stream closes.
        self._replaced_streams: dict[str, str] = {}
        # Incoming call already answered: the device's offer cannot be reused.
        self._answered_call_session: str | None = None
        # An answer to the incoming call is waiting for its ack.
        self._answer_in_progress = False
        # Watchdog that frees the device peer slot when no answer ever arrives
        self._answer_watchdog: asyncio.Task | None = None
        self._unmute_task: asyncio.Task | None = None
        self._poster_event_id: str | None = None
        self._poster_bytes: bytes | None = None

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info linking to the main bridge device."""
        device_name = (
            f"BTicino Intercom - {self.coordinator.home_name}" if self.coordinator.home_name else "BTicino Intercom"
        )
        bridge_data = self.coordinator.data.get("modules", {}).get(self.coordinator.main_device_id)
        model = bridge_data.get("type") if bridge_data else None
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.main_device_id)},
            name=device_name,
            manufacturer="BTicino",
            model=model,
        )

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

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        """Return the most recent snapshot for this module from local history."""
        from .history import EventHistoryStore

        store: EventHistoryStore | None = (
            self.hass.data.get(DOMAIN, {}).get(self.coordinator.entry.entry_id, {}).get("history")
        )

        if store is not None:
            events = [e for e in store.list_events() if e.get("module_id") in self._poster_module_ids()][:1]
            if events:
                event = events[0]
                eid = event.get("event_id")
                if eid == self._poster_event_id and self._poster_bytes:
                    return self._poster_bytes
                path = store.resolve_image_path(eid, "snapshot")
                if path is not None:
                    try:
                        data = await self.hass.async_add_executor_job(path.read_bytes)
                        self._poster_event_id = eid
                        self._poster_bytes = data
                        return data
                    except OSError:
                        _LOGGER.debug("Failed to read poster from %s", path)

        return None

    def _poster_module_ids(self) -> set[str]:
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

    @staticmethod
    def _filter_video_codecs(sdp: str, keep: str = "H264") -> str:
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
            if (match := re.match(r"a=rtpmap:(\d+) ([^/]+)/", line)) and match.group(2).upper() == keep.upper()
        }
        if not keep_pts:
            _LOGGER.warning("No %s payload type in offer, leaving SDP untouched", keep)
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
            keep,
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

    async def _send_browser_candidate(self, candidate: RTCIceCandidateInit) -> None:
        """Translate browser m-line indexes when answering a device offer."""
        index = candidate.sdp_m_line_index or 0
        if self._incoming_candidate_mlines is not None:
            if index not in self._incoming_candidate_mlines:
                return  # No device transport for a rejected/omitted section.
            index = self._incoming_candidate_mlines[index]
        await self._signaling.send_candidate(
            candidate=candidate.candidate,
            sdp_m_line_index=index,
            session_id=self._signaling_session_id,
        )

    async def _flush_pending_candidates(self) -> None:
        """Send all buffered ICE candidates now that the session is ready."""
        if not self._pending_candidates:
            return
        _LOGGER.debug("Flushing %d buffered ICE candidates", len(self._pending_candidates))
        for candidate in self._pending_candidates:
            await self._send_browser_candidate(candidate)
        self._pending_candidates.clear()

    def _is_foreign_session(self, sig_session_id: str | None) -> bool:
        """Return True if a signaling message belongs to another session.

        The shared client delivers every session's messages to the callbacks of
        the latest offer, so a late terminate for the session this camera just
        closed would otherwise end the stream that replaced it.
        """
        if not sig_session_id:
            return False
        if sig_session_id in self._ended_sessions:
            return True
        return self._signaling_session_id is not None and sig_session_id != self._signaling_session_id

    async def _terminate(self, sig_session_id: str) -> None:
        """Terminate one of this camera's signaling sessions."""
        self._ended_sessions.append(sig_session_id)
        try:
            await self._signaling.send_terminate(sig_session_id)
        except Exception as err:
            _LOGGER.debug("Terminate for session %s failed: %s", sig_session_id, err)

    @callback
    def _start_terminate(self, sig_session_id: str) -> None:
        """Terminate a session whose stream has closed, without waiting for it."""
        task = self.hass.async_create_task(self._terminate(sig_session_id))
        self._pending_terminates.add(task)
        task.add_done_callback(self._pending_terminates.discard)

    async def _await_pending_terminates(self) -> None:
        """Wait for the terminates that earlier closes started, if any still runs.

        Every offer that arrives meanwhile waits for them, and for those of the
        streams that close during the wait. An offer cancelled while waiting
        must not cancel a terminate and leak the slot, and asyncio.wait leaves
        the tasks it waits for running.
        """
        while self._pending_terminates:
            await asyncio.wait(self._pending_terminates)

    async def async_handle_web_rtc_offer(self, offer_sdp: str) -> str | None:
        """Handle a sync WebRTC offer (used by go2rtc proxy).

        go2rtc uses the older sync protocol: send offer, get answer string back.
        This wraps our async implementation by collecting the answer via an Event.
        """
        answer_event = asyncio.Event()
        answer_sdp: list[str] = []

        def collect_message(msg: WebRTCAnswer | WebRTCCandidate | WebRTCError) -> None:
            if isinstance(msg, WebRTCAnswer):
                answer_sdp.append(msg.answer)
                answer_event.set()
            elif isinstance(msg, WebRTCError):
                _LOGGER.warning("go2rtc sync offer error: %s", msg.message)
                answer_event.set()

        # A distinct id per offer, so a newer go2rtc offer supersedes this one.
        await self.async_handle_async_webrtc_offer(offer_sdp, f"go2rtc-{uuid4().hex}", collect_message)

        try:
            await asyncio.wait_for(answer_event.wait(), timeout=30)
        except TimeoutError:
            _LOGGER.error("Timeout waiting for WebRTC answer (go2rtc sync)")
            return None

        return answer_sdp[0] if answer_sdp else None

    async def async_handle_async_webrtc_offer(
        self,
        offer_sdp: str,
        session_id: str,
        send_message: WebRTCSendMessage,
    ) -> None:
        """Handle a WebRTC offer from the HA frontend.

        Sends the browser's SDP offer to the BTicino device via the signaling
        WebSocket. The device responds with an SDP answer (or a terminate error
        if it's not accepting connections).
        """
        device_id = self.coordinator.main_device_id
        if not device_id:
            send_message(WebRTCError(code="no_device", message="No bridge device found"))
            return

        if self._answer_in_progress:
            # Two taps, or two phones, for the same ring. Both would use the
            # call's own session, so the second one must not touch the first.
            send_message(WebRTCError(code="call_already_answered", message="This call is already being answered"))
            return

        previous_stream = self._ha_session_id
        self._ha_session_id = session_id
        self._browser_connected = asyncio.Event()
        self._cancel_unmute_task()
        self._session_ready = False
        self._incoming_candidate_mlines = None
        self._pending_candidates.clear()
        # Keep the browser's own offer: the answer we hand back has to line up
        # with it, not with the rewritten copy we send to the device.
        browser_offer_sdp = offer_sdp

        try:
            # The 2026.11 talk button closes the stream and re-offers at once;
            # the closed session has to be gone before we ask for a new one.
            await self._await_pending_terminates()

            # Ensure signaling is connected with a fresh token
            await self._signaling.ensure_connected()
            await self._signaling.resubscribe()

            if self._ha_session_id != session_id:
                # A newer offer (or a close) arrived while we were waiting; it
                # owns the camera now, so this one must not touch the callbacks.
                return

            incoming_device_to_browser: dict[int, int] | None = None

            # Set up callbacks for this session
            async def on_answer(sig_session_id: str, sdp: str) -> None:
                if self._is_foreign_session(sig_session_id):
                    _LOGGER.debug("Ignoring answer for another session %s", sig_session_id)
                    return
                _LOGGER.info("Received answer SDP for session %s", sig_session_id)
                self._cancel_answer_watchdog()
                self._signaling_session_id = sig_session_id
                # Only fix audio direction if we rewrote the offer from recvonly to sendrecv.
                # If the browser natively sent sendrecv (e.g., two-way audio card),
                # the answer's sendrecv is correct and must not be downgraded.
                if audio_was_rewritten:
                    sdp = self._fix_answer_audio_direction(sdp)
                # A camera-less target answers without a video section; Chrome
                # rejects such an answer outright, so restore the shape.
                sdp = self._align_answer_with_offer(sdp, browser_offer_sdp)
                send_message(WebRTCAnswer(answer=sdp))
                # Device has processed our offer and replied — safe to send ICE candidates now
                self._session_ready = True
                await self._flush_pending_candidates()

            async def on_candidate(sig_session_id: str, ice: dict) -> None:
                if self._is_foreign_session(sig_session_id):
                    return
                candidate_str = ice.get("candidate", "")
                sdp_m_line_index = ice.get("sdp_m_line_index", ice.get("sdpMLineIndex", 0)) or 0
                if incoming_device_to_browser is not None:
                    if sdp_m_line_index not in incoming_device_to_browser:
                        return
                    sdp_m_line_index = incoming_device_to_browser[sdp_m_line_index]
                _LOGGER.debug("Received remote ICE candidate (m=%d)", sdp_m_line_index)
                send_message(
                    WebRTCCandidate(
                        RTCIceCandidateInit(
                            candidate=candidate_str,
                            sdp_m_line_index=sdp_m_line_index,
                        )
                    )
                )

            async def on_event(sig_session_id: str, event_type: str, data: dict) -> None:
                if self._is_foreign_session(sig_session_id):
                    _LOGGER.debug("Ignoring %s for another session %s", event_type, sig_session_id)
                    return
                error = data.get("data", {}).get("error", {})
                error_msg = error.get("message", event_type) if error else event_type
                _LOGGER.warning("Signaling event %s: %s", event_type, error_msg)
                # The device already dropped the session — no answer is coming.
                if sig_session_id:
                    self._ended_sessions.append(sig_session_id)
                self._cancel_answer_watchdog()
                self._cancel_unmute_task()
                send_message(WebRTCError(code=event_type, message=error_msg))

            self._signaling._on_answer = on_answer
            self._signaling._on_candidate = on_candidate
            self._signaling._on_event = on_event

            # Enable bidirectional audio — the device only sends real audio when
            # it sees sendrecv + a local SSRC in the offer (like the mobile app)
            modified_offer = self._enable_audio_sendrecv(offer_sdp)
            audio_was_rewritten = modified_offer != offer_sdp
            offer_sdp = modified_offer

            # Inject synthetic audio SSRC — the device needs a sender endpoint
            offer_sdp = self._inject_audio_ssrc(offer_sdp)

            # Keep the offer under the firmware's ~8 KB SDP limit. Above it the
            # device drops off the cloud and reboots instead of answering.
            offer_sdp = self._filter_video_codecs(offer_sdp)
            if len(offer_sdp) > 8000:
                _LOGGER.warning(
                    "Offer SDP is %d bytes; the device may drop the connection above ~8 KB",
                    len(offer_sdp),
                )

            active_call = self.coordinator.active_call
            answer_call = (
                active_call
                if active_call
                and active_call.get("sdp")
                and active_call.get("module_id") == self._module_id
                # Once answered, the device's offer is spent: a stream restarted
                # by the talk button opens a live view instead.
                and active_call.get("session_id") != self._answered_call_session
                else None
            )
            if answer_call:
                # --- Answer mode: respond to the device's incoming call ---
                call_session = answer_call.get("session_id")
                # Keep the event for this ring even if our own answer causes
                # the push coordinator to remove its entry on a rescind.
                incoming_status = self.coordinator.incoming_call_event(call_session)
                browser_connected = self._browser_connected
                _LOGGER.info(
                    "Answering incoming call (session=%s, device=%s)",
                    call_session,
                    device_id,
                )
                device_sdp, browser_to_device_media = self._align_incoming_sdp(answer_call["sdp"], browser_offer_sdp)
                incoming_device_to_browser = self._incoming_ice_indexes(
                    answer_call["sdp"],
                    device_sdp,
                    {device: browser for browser, device in browser_to_device_media.items()},
                )
                answer_sdp, device_to_browser_media = self._align_incoming_sdp(offer_sdp, answer_call["sdp"])
                browser_to_device_ice = self._incoming_ice_indexes(
                    browser_offer_sdp,
                    answer_sdp,
                    {browser: device for device, browser in device_to_browser_media.items()},
                )
                answer_sdp = self.convert_offer_to_answer_sdp(answer_sdp)
                self._answer_in_progress = True
                try:
                    await self._release_previous_session(call_session)
                    # Known before the ack: the device may take the call and
                    # its ack get lost, and closing the stream has to hang up.
                    self._signaling_session_id = call_session
                    ack = await self._signaling.send_answer(answer_sdp, session_id=call_session)
                finally:
                    self._answer_in_progress = False
                if ack and ack.get("error"):
                    error = ack["error"]
                    if self._signaling_session_id == call_session:
                        # Not our call, so closing the stream must not end it.
                        self._signaling_session_id = None
                    send_message(WebRTCError(code="answer_refused", message=str(error.get("message", error))))
                    return
                if self._ha_session_id != session_id:
                    # Closed while the answer awaited its ack: the device took a
                    # call nobody is listening to, so hang it up.
                    if call_session not in self._ended_sessions:
                        await self._terminate(call_session)
                    return
                if call_session in self._ended_sessions:
                    return
                self._answered_call_session = call_session
                self.coordinator.mark_call_answered(self._module_id)

                self._incoming_candidate_mlines = browser_to_device_ice
                # Present the device's offer to the browser with the
                # complementary DTLS role to the one sent to the device.
                device_sdp = device_sdp.replace("a=setup:actpass", "a=setup:passive")
                send_message(WebRTCAnswer(answer=device_sdp))
            else:
                # --- Offer mode: initiate on-demand call ---
                _LOGGER.info("Sending WebRTC offer to device %s (module=%s)", device_id, self._module_id)
                # A session left over from a previous view still holds its peer
                # slot on the device.  Hand it back before asking for a new one,
                # otherwise the device answers "Max number of peers reached".
                await self._release_stale_session(previous_stream)

                # Capture the session id from the offer ack right away. The device
                # may reject the offer ("Max number of peers reached") or the stream
                # may be torn down before an answer arrives — in both cases on_answer
                # never fires, so without this self._signaling_session_id would stay
                # None and close_webrtc_session would have no id to terminate, leaking
                # the peer on the device until it times out (issue #58 / #60).
                offer_session_id = await self._signaling.send_offer(
                    device_id=device_id,
                    sdp=offer_sdp,
                    module_id=self._module_id,
                )
                if self._ha_session_id != session_id:
                    # The stream was closed or replaced while the offer awaited
                    # its ack: nobody will use this session, give it back.
                    if offer_session_id:
                        await self._terminate(offer_session_id)
                    return
                if offer_session_id:
                    self._signaling_session_id = offer_session_id
                    self._arm_answer_watchdog(offer_session_id, send_message)

            # In answer mode, we're ready immediately (no on_answer callback expected).
            # In offer mode, on_answer handles this when the device responds.
            if answer_call:
                self._session_ready = True
                await self._flush_pending_candidates()
                if self._ha_session_id != session_id:
                    return
                self._unmute_task = self.hass.async_create_background_task(
                    self._async_unmute_answered_call(
                        self._signaling_session_id, session_id, incoming_status, browser_connected
                    ),
                    f"{DOMAIN} unmute {self._signaling_session_id}",
                )

        except Exception as err:
            if self._ha_session_id == session_id:
                _LOGGER.exception("Failed to handle WebRTC offer")
            else:
                _LOGGER.debug("WebRTC offer of a closed stream failed: %s", err)
            send_message(WebRTCError(code="offer_failed", message=str(err)))

    async def _release_previous_session(self, call_session: str | None) -> None:
        """Give back the slot of a live view that was open when the call came."""
        previous = self._signaling_session_id
        if previous and previous != call_session:
            self._signaling_session_id = None
            await self._terminate(previous)

    async def _release_stale_session(self, previous_stream: str | None) -> None:
        """Terminate a session this camera left behind on an earlier attempt.

        A view that ended without a clean terminate (device reboot, rejected
        offer, browser closed mid-handshake) still holds its peer slot on the
        device.  Clicking the same camera again then hits "Max number of peers
        reached" instead of reusing the slot we already own.

        Only this camera's own session is released — the shared SignalingClient
        also tracks other cameras' sessions, which may still be streaming.
        """
        stale_session = self._signaling_session_id
        if not stale_session:
            return

        if self.coordinator.active_call:
            # The device is on a call - that session is in use, not stale. It
            # ends when the stream it belongs to is closed.
            if previous_stream:
                self._signaling_session_id = None
                self._replaced_streams[previous_stream] = stale_session
            return

        _LOGGER.debug("Releasing stale signaling session %s before new offer", stale_session)
        self._signaling_session_id = None
        await self._terminate(stale_session)

    @callback
    def _arm_answer_watchdog(self, session_id: str, send_message: WebRTCSendMessage) -> None:
        """Start the no-answer watchdog for an offer that was just acked."""
        self._cancel_answer_watchdog()
        self._answer_watchdog = self.hass.async_create_task(self._async_answer_watchdog(session_id, send_message))

    @callback
    def _cancel_answer_watchdog(self) -> None:
        """Stop the no-answer watchdog."""
        if self._answer_watchdog is not None and not self._answer_watchdog.done():
            self._answer_watchdog.cancel()
        self._answer_watchdog = None

    @property
    def answer_timeout(self) -> float:
        """Seconds to wait for the device answer before releasing the peer slot."""
        return ANSWER_TIMEOUT_SECONDS if self._answer_timeout is None else self._answer_timeout

    async def _async_answer_watchdog(self, session_id: str, send_message: WebRTCSendMessage) -> None:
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
        try:
            await asyncio.sleep(timeout)
        except asyncio.CancelledError:
            return

        if self._session_ready or self._signaling_session_id != session_id:
            return

        _LOGGER.warning(
            "No SDP answer for session %s after %ss (module=%s); terminating to free the device peer slot",
            session_id,
            timeout,
            self._module_id,
        )
        with suppress(Exception):
            send_message(
                WebRTCError(
                    code="no_answer",
                    message=f"Device did not answer within {timeout}s",
                )
            )
        self._signaling_session_id = None
        await self._terminate(session_id)

    @callback
    def async_webrtc_connected(self, session_id: str) -> None:
        """Record media readiness reported by the current browser session."""
        if self._ha_session_id == session_id and not self._browser_connected.is_set():
            self._browser_connected.set()
            _LOGGER.info("Browser media connected for session %s", session_id)

    def _cancel_unmute_task(self) -> None:
        """Cancel the unmute waiting for a stream that is being replaced."""
        if self._unmute_task is not None:
            self._unmute_task.cancel()
            self._unmute_task = None

    async def _async_unmute_answered_call(
        self,
        session_id: str,
        browser_session_id: str,
        incoming_status: asyncio.Event,
        browser_connected: asyncio.Event,
    ) -> None:
        """Take the call Home Assistant just answered off hold.

        Until it gets ``unmute`` the device keeps ringing with its microphone
        and speaker closed. It drops an ``unmute`` sent before its own
        incoming_call push, and a second one would mute the call again.
        On some installations an early unmute may also be ignored while WebRTC
        media is still connecting. The card reports when its connection is up.
        """
        try:
            async with asyncio.timeout(INCOMING_CALL_WAIT_SECONDS):
                await incoming_status.wait()
                await browser_connected.wait()
        except TimeoutError:
            # Preserve support for bridges without incoming_call and clients
            # which do not report media connectivity.
            _LOGGER.info(
                "Unmute readiness wait timed out (incoming_call=%s, browser_connected=%s)",
                incoming_status.is_set(),
                browser_connected.is_set(),
            )
        if (
            self._ha_session_id != browser_session_id
            or self._signaling_session_id != session_id
            or session_id in self._ended_sessions
            or self.coordinator.has_call_status("accepted_call", session_id)
            or self.coordinator.has_call_status("missed_call", session_id)
        ):
            # The stream was replaced or the ring already ended/was accepted.
            return
        try:
            await self._signaling.send_player("unmute", session_id=session_id)
        except PyBticinoException as err:
            _LOGGER.warning("Could not take call %s off hold: %s", session_id, err)

    async def async_on_webrtc_candidate(self, session_id: str, candidate: RTCIceCandidateInit) -> None:
        """Forward an ICE candidate from the HA frontend to the device.

        If the signaling session isn't ready yet, buffer the candidate
        and send it once the session is established.
        """
        if session_id != self._ha_session_id:
            # A candidate of a stream this camera no longer serves.
            return
        if not self._session_ready or not self._signaling_session_id:
            self._pending_candidates.append(candidate)
            return

        await self._send_browser_candidate(candidate)

    @callback
    def _async_get_webrtc_client_configuration(self) -> WebRTCClientConfiguration:
        """Return WebRTC client configuration with TURN servers."""
        return WebRTCClientConfiguration(
            configuration=RTCConfiguration(ice_servers=list(self._turn_servers)),
        )

    async def async_added_to_hass(self) -> None:
        """Fetch TURN servers when entity is added."""
        await super().async_added_to_hass()

        try:
            ice_servers_raw = await self._account.async_get_turn_servers()
            self._turn_servers = [
                RTCIceServer(
                    urls=server.get("urls", server.get("url", [])),
                    username=server.get("username"),
                    credential=server.get("credential"),
                )
                for server in ice_servers_raw
            ]
            _LOGGER.info("Loaded %d TURN/STUN servers", len(self._turn_servers))
        except Exception:
            _LOGGER.warning("Failed to fetch TURN servers, WebRTC may not work behind NAT")

    @callback
    def close_webrtc_session(self, session_id: str) -> None:
        """Close the WebRTC session by sending terminate.

        An offer still waiting for its ack has no session id yet; the offer
        path terminates it as soon as the ack arrives (issue #58 / #60).
        """
        if session_id != self._ha_session_id:
            if replaced_session := self._replaced_streams.pop(session_id, None):
                _LOGGER.info("Closing replaced WebRTC session (signaling_session=%s)", replaced_session)
                self._start_terminate(replaced_session)
                return
            # A stream this camera no longer serves: its session was already
            # released when the newer one started.
            _LOGGER.debug("Ignoring close of superseded WebRTC session %s", session_id)
            return
        signaling_session_id = self._signaling_session_id
        _LOGGER.info(
            "Closing WebRTC session for %s (signaling_session=%s)",
            self._module_id,
            signaling_session_id,
        )
        self._ha_session_id = None
        self._cancel_answer_watchdog()
        self._cancel_unmute_task()
        self._session_ready = False
        self._incoming_candidate_mlines = None
        self._pending_candidates.clear()
        self._signaling_session_id = None
        if signaling_session_id:
            self._start_terminate(signaling_session_id)

    async def async_will_remove_from_hass(self) -> None:
        """Give the device its peer slots back when the integration is unloaded.

        The browser closes its stream later, when this camera is gone.
        """
        self._ha_session_id = None
        self._cancel_answer_watchdog()
        self._cancel_unmute_task()
        await self._await_pending_terminates()
        sessions = [*self._replaced_streams.values(), self._signaling_session_id]
        self._replaced_streams.clear()
        self._signaling_session_id = None
        for signaling_session_id in filter(None, sessions):
            await self._terminate(signaling_session_id)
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
        account: AsyncAccount,
        signaling_client: SignalingClient,
    ) -> None:
        """Initialize the Call Home camera."""
        super().__init__(
            coordinator,
            account,
            signaling_client,
            # Dial the bridge itself: its product type is not an external unit,
            # which is exactly what makes the call a "call home".
            module_id=coordinator.main_device_id,
            module_name="Call Home",
        )
        self._attr_unique_id = f"{coordinator.entry.entry_id}_call_home"
        self._poster: bytes | None = None

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        """Return a static 'VOICE ONLY' placeholder."""
        if self._poster is None:
            self._poster = await self.hass.async_add_executor_job(self._generate_poster)
        return self._poster

    @staticmethod
    def _generate_poster() -> bytes:
        import io

        from PIL import Image, ImageDraw, ImageFont

        width, height = 640, 480
        img = Image.new("RGB", (width, height), color=(0, 0, 0))
        draw = ImageDraw.Draw(img)
        font_title = ImageFont.load_default(size=42)
        font_sub = ImageFont.load_default(size=28)
        draw.text((width / 2, height / 2 - 40), "CALL HOME", fill=(255, 255, 255), font=font_title, anchor="mm")
        draw.text((width / 2, height / 2 + 20), "VOICE ONLY", fill=(180, 0, 0), font=font_sub, anchor="mm")
        draw.rectangle([15, 15, width - 15, height - 15], outline=(60, 60, 60), width=2)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
