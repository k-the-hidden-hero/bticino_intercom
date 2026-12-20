"""Data update coordinator for the BTicino Intercom integration."""

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from pybticino import AsyncAccount, SignalingClient, WebsocketClient
from pybticino.exceptions import ApiError, AuthError

from .auth import async_with_auth_retry, is_invalid_token_error
from .const import (
    CALL_RETRANSMIT_WINDOW,
    CALL_SESSION_MAX_DURATION,
    CLOSED_SESSION_DEDUP_WINDOW,
    DATA_LAST_EVENT,
    DEFAULT_NAME,
    DOMAIN,
    EVENT_CALL,
    EVENT_LOGBOOK_ACCEPTED_CALL,
    EVENT_LOGBOOK_ANSWERED_ELSEWHERE,
    EVENT_LOGBOOK_INCOMING_CALL,
    EVENT_LOGBOOK_MISSED_CALL,
    EVENT_LOGBOOK_TERMINATED,
    EVENT_TYPE_ACCEPTED_CALL,
    EVENT_TYPE_ANSWERED_ELSEWHERE,
    EVENT_TYPE_INCOMING_CALL,
    EVENT_TYPE_MISSED_CALL,
    EVENT_TYPE_TERMINATED,
    HISTORY_DEFAULT_RETENTION_DAYS,
    OPT_HISTORY_RETENTION_DAYS,
    SIGNAL_CALL_RECEIVED,
    STATUS_PUSH_DEDUP_WINDOW,
    SUBTYPE_DOORLOCK,
    SUBTYPE_EXTERNAL_UNIT,
    UPDATE_INTERVAL,
)
from .history import EventHistoryStore
from .utils import get_module_subtype

# After this many consecutive transient API failures, raise UpdateFailed
# instead of returning stale data, so entities are properly marked unavailable.
MAX_CONSECUTIVE_TRANSIENT_ERRORS = 3
# The topology (homes, modules, names) changes only when the installation does,
# and every poll is a call against Netatmo's per-user rate limit (#134). A
# reload of the entry always fetches it again.
TOPOLOGY_REFRESH_INTERVAL = timedelta(hours=1)

# The bridge's module id is its MAC address. A Netatmo camera or sensor in the
# same home (NACamera, NOC, NDB, NSD...) has a MAC id too, and the topology may
# list it first (#126), so a MAC id alone does not identify the bridge.
MAC_ADDRESS_PATTERN = re.compile(r"^([0-9A-Fa-f]{2}:){5}([0-9A-Fa-f]{2})$")
NETATMO_MODULE_TYPE_PREFIX = "N"


def is_netatmo_module(raw_data: dict[str, Any]) -> bool:
    """Tell a Netatmo product (camera, sensor) from a BTicino/Legrand one."""
    module_type = raw_data.get("type")
    return isinstance(module_type, str) and module_type.startswith(NETATMO_MODULE_TYPE_PREFIX)


def _find_intercom_bridge(modules: list[Any]) -> Any | None:
    """Return the intercom's bridge among a home's modules, or None.

    The bridge is the MAC module that the intercom's own modules (external
    units, locks, lights) name in their ``bridge`` field. A bridge that no
    module names, as in a home with nothing but the indoor unit, is the first
    MAC module that is not a Netatmo product.
    """
    mac_modules = [m for m in modules if MAC_ADDRESS_PATTERN.match(m.id)]
    named_bridges = {(m.raw_data or {}).get("bridge") for m in modules if not is_netatmo_module(m.raw_data or {})}
    for module_obj in mac_modules:
        if module_obj.id in named_bridges:
            return module_obj
    for module_obj in mac_modules:
        if not is_netatmo_module(module_obj.raw_data or {}):
            return module_obj
    return None


_LOGGER = logging.getLogger(__name__)


class BticinoIntercomCoordinator(DataUpdateCoordinator):
    """Coordinator to handle BTicino intercom data and WebSocket."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        account: AsyncAccount,
        websocket_client: WebsocketClient,
        signaling_client: SignalingClient | None = None,
    ) -> None:
        """Initialize the coordinator."""
        self.account = account
        self.websocket_client = websocket_client
        self._signaling_client = signaling_client

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} Coordinator - {entry.entry_id}",
            update_interval=timedelta(minutes=UPDATE_INTERVAL),
        )

        self.entry = entry
        self.data: dict[str, Any] = {
            "homes": {},
            "modules": {},
            DATA_LAST_EVENT: {},
            "events_history": {},
        }
        self.home_id: str = entry.data["home_id"]
        self._home_name = None
        self._normalized_home_name = None
        self._main_device_id = None
        self._last_ws_message_time: datetime | None = None
        self._consecutive_transient_errors = 0
        self._topology_fetched_at: datetime | None = None
        # Per-module active call sessions for retransmission dedup.
        # {"started": datetime, "last_seen": datetime,
        #  "watchdog": asyncio.Task | None,
        #  "session_id": str | None}
        self._active_calls: dict[str, dict[str, Any]] = {}
        # Recently closed session_ids → datetime when they were closed.
        # Used to dedup duplicate terminate/rescind RTC pushes that Netatmo
        # broadcasts to every device registered for push notifications.
        # See issue #56.
        self._closed_sessions: dict[str, datetime] = {}
        # Status pushes already processed, "<event_type>:<session_id>" → when.
        # The same broadcast delivers each status push once per registration
        # on the account, dozens of copies in #106.
        self._seen_status_pushes: dict[str, datetime] = {}
        # Current active call for WebRTC signaling (offer/answer SDP exchange)
        self._active_call: dict[str, Any] | None = None
        # Units whose current ring has been picked up, here or elsewhere. The
        # ring timer leaves these calls alone: they end with the device's
        # terminate or with whoever hangs up (#72).
        self._answered_modules: set[str] = set()
        # Track incoming_call status pushes by session_id so player/unmute
        # never goes out before the device has published the ring (#72).
        self._incoming_call_events: dict[str, asyncio.Event] = {}
        # Populated by __init__.py after entry setup.
        self.history: EventHistoryStore | None = None

    def mark_incoming_call_seen(self, session_id: str | None) -> None:
        """Record that the device published incoming_call for session_id."""
        if not session_id:
            return
        event = self._incoming_call_events.get(session_id)
        if event is None:
            event = asyncio.Event()
            self._incoming_call_events[session_id] = event
            if len(self._incoming_call_events) > 32:
                oldest = next(iter(self._incoming_call_events))
                self._incoming_call_events.pop(oldest, None)
        event.set()

    async def async_wait_for_incoming_call(self, session_id: str | None, timeout: float = 3.0) -> bool:
        """Wait until incoming_call has been seen for session_id (or timeout)."""
        if not session_id:
            return True
        event = self._incoming_call_events.get(session_id)
        if event is None:
            event = asyncio.Event()
            self._incoming_call_events[session_id] = event
        if event.is_set():
            return True
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
            return True
        except TimeoutError:
            _LOGGER.debug("Timed out waiting %.1fs for incoming_call status push (session=%s)", timeout, session_id)
            return False

    @property
    def main_device_id(self) -> str | None:
        """Return the main bridge device ID."""
        return self._main_device_id

    @property
    def home_name(self) -> str:
        """Return the home name."""
        return self._home_name or "unknown"

    @property
    def normalized_home_name(self) -> str:
        """Return the normalized home name."""
        if not self._normalized_home_name and self._home_name:
            self._normalized_home_name = self._home_name.lower().replace(" ", "_")
        return self._normalized_home_name or "unknown"

    @property
    def active_call(self) -> dict[str, Any] | None:
        """Return the active call state, or None if no call is in progress."""
        return self._active_call

    def clear_active_call(self, session_id: str | None = None, *, end_reason: str | None = None) -> None:
        """Clear active_call state when a local WebRTC call ends or times out.

        The session is marked closed, so the device's own terminate that follows
        is dropped as a copy. A caller that ends the call itself passes
        ``end_reason`` so the ``end`` event still fires once.
        """
        if not self._active_call:
            return
        active_sid = self._active_call.get("session_id")
        if session_id and active_sid and active_sid != session_id:
            return
        active_mid = self._active_call.get("module_id")
        if active_sid:
            self._mark_session_closed(active_sid)
        if active_mid:
            self._end_call_session(active_mid, reason="closed")
        self._active_call = None
        if end_reason:
            self._fire_call_event("end", active_mid, reason=end_reason)

    def get_secondary_call_gateway(self) -> tuple[str, str] | None:
        """Return (gateway_id, source_module_id) if an unlisted secondary entrance is active.

        Secondary/audio-only SCS bus units (e.g. an inner condo door) are not
        listed in Netatmo's homesdata, so cloud setstate rejects their BNDL
        lock IDs with code 21. During an active ring/call from such a unit, the
        official Home + Security app (OpenSessionDoorLockAction) sends setstate
        ``{"lock": false}`` directly to the BNC1 gateway MAC instead, which
        unlocks whichever entrance is currently active on the SCS bus.
        """
        active = self._active_call
        if not active:
            return None
        source_mid = active.get("source_module_id")
        entity_mid = active.get("module_id")
        if not source_mid or not entity_mid or source_mid == entity_mid:
            return None
        # The gateway opens the calling entrance only while a media session is
        # up (#57), and with several locks we cannot tell which one the user
        # meant for the unlisted door: only redirect an answered call in a home
        # with a single door lock.
        if entity_mid not in self._answered_modules:
            return None
        door_locks = [
            mid for mid, raw in self.data.get("modules", {}).items() if get_module_subtype(raw) == SUBTYPE_DOORLOCK
        ]
        if len(door_locks) != 1:
            return None
        created_at = active.get("created_at")
        if isinstance(created_at, datetime):
            age = (datetime.now(UTC) - created_at).total_seconds()
            if age > CALL_SESSION_MAX_DURATION:
                _LOGGER.debug(
                    "Ignoring stale secondary active_call (session=%s, age=%.1fs)",
                    active.get("session_id"),
                    age,
                )
                return None
        gateway_id = active.get("device_id") or self._main_device_id
        if not gateway_id:
            return None
        return gateway_id, source_mid

    async def _async_update_data(self) -> dict[str, Any]:
        """Recover API-rejected tokens once, preserving upstream polling behavior."""
        try:
            return await async_with_auth_retry(
                self.hass, self.entry, self.account.auth_handler, self._async_update_data_once
            )
        except (ApiError, AuthError) as err:
            raise UpdateFailed(f"Authentication service unavailable: {err}") from err

    async def _async_update_data_once(self) -> dict[str, Any]:
        """Fetch data from the API, register devices, and return the combined data."""
        _LOGGER.debug("Coordinator: Starting data update")
        homes_data = {}
        modules_data = {}

        try:
            now = datetime.now(UTC)
            topology_is_fresh = (
                self._topology_fetched_at is not None and now - self._topology_fetched_at < TOPOLOGY_REFRESH_INTERVAL
            )
            if not topology_is_fresh:
                self._topology_fetched_at = None
                await self.account.async_update_topology()
            if not self.account.homes:
                # An empty topology is a degraded cloud response, not a real
                # "no homes" state (the config entry was created by selecting
                # one of this account's homes). Reporting success with empty
                # data would let platform setup run with zero modules and
                # destructively clean up registered entities (issue #68).
                self._consecutive_transient_errors += 1
                if (
                    self.data
                    and self.data.get("modules")
                    and self._consecutive_transient_errors < MAX_CONSECUTIVE_TRANSIENT_ERRORS
                ):
                    _LOGGER.warning(
                        "Topology returned no homes, keeping last known data (%d/%d).",
                        self._consecutive_transient_errors,
                        MAX_CONSECUTIVE_TRANSIENT_ERRORS,
                    )
                    return self.data
                raise UpdateFailed("No homes found for this account (empty topology)")
            if self.home_id not in self.account.homes:
                raise UpdateFailed(f"Selected home_id {self.home_id} not found in account topology.")
            if not topology_is_fresh:
                self._topology_fetched_at = now

            selected_home_obj = self.account.homes[self.home_id]
            homes_data[self.home_id] = selected_home_obj.raw_data

            for module_obj in selected_home_obj.modules:
                modules_data[module_obj.id] = module_obj.raw_data
            bridge_module = _find_intercom_bridge(selected_home_obj.modules)
            if bridge_module is not None:
                _LOGGER.debug("Found bridge module with MAC ID: %s", bridge_module.id)

            # Carry forward modules that were known previously but are absent
            # from THIS topology response. A partial topology (e.g. after a
            # network blip the cloud can answer with only a subset of the
            # modules) must not silently drop a module and strand its entity as
            # "unavailable" until a full topology happens to come back — keep
            # the last-known data so the entity stays available with its last
            # state, matching how the mobile app behaves.
            previous_modules = self.data.get("modules", {})
            for module_id, previous_data in previous_modules.items():
                if module_id not in modules_data:
                    _LOGGER.warning(
                        "Module %s absent from topology response, keeping last-known data.",
                        module_id,
                    )
                    modules_data[module_id] = previous_data
                    # If the missing module is the bridge, recover it too so the
                    # update doesn't fail on a transient partial topology.
                    if bridge_module is None and MAC_ADDRESS_PATTERN.match(module_id):
                        self._main_device_id = module_id

            if bridge_module is None and self._main_device_id not in modules_data:
                # No intercom module in this home: keep the old rule, the first
                # module with a MAC id, so such a setup works as it did before.
                bridge_module = next(
                    (m for m in selected_home_obj.modules if MAC_ADDRESS_PATTERN.match(m.id)),
                    None,
                )

            if not bridge_module and self._main_device_id not in modules_data:
                # Log the available module types and IDs for debugging
                available_modules_info = [
                    f"ID: {m.id}, Type: {m.raw_data.get('type', 'N/A')}, Variant: {m.raw_data.get('variant', 'N/A')}"
                    for m in selected_home_obj.modules
                ]
                _LOGGER.error(
                    "No bridge module found (expected ID formatted as MAC address). Available modules: %s",
                    available_modules_info,
                )
                raise UpdateFailed("No bridge module found in the system (MAC address ID check failed)")

            # Store the bridge module ID as our main device ID. When the bridge
            # was carried forward from previous data (absent in this partial
            # topology) bridge_module is None but _main_device_id already holds
            # the recovered id, and bridge_raw comes from the kept module data.
            if bridge_module is not None:
                self._main_device_id = bridge_module.id
            bridge_raw = (
                bridge_module.raw_data if bridge_module is not None else modules_data.get(self._main_device_id, {})
            )

            # Fetch Status Data
            try:
                status_data = await self.account.async_get_home_status(self.home_id)
                modules_status = status_data.get("body", {}).get("home", {}).get("modules", [])
            except AuthError:
                raise
            except ApiError as err:
                if is_invalid_token_error(err):
                    raise
                _LOGGER.warning("Failed to fetch status for home %s: %s", self.home_id, err)
                modules_status = []

            # Update modules with status data
            for module_status_update in modules_status:
                module_id = module_status_update.get("id")
                if module_id and module_id in modules_data:
                    for key, value in module_status_update.items():
                        if key != "id":
                            modules_data[module_id][key] = value

            # Register/Update the main device in the registry
            device_registry = dr.async_get(self.hass)
            device_registry.async_get_or_create(
                config_entry_id=self.entry.entry_id,
                identifiers={(DOMAIN, self._main_device_id)},
                manufacturer="BTicino",
                model=bridge_raw.get("type", DEFAULT_NAME),
                name=f"BTicino Intercom - {self.home_name}",
                sw_version=str(bridge_raw.get("firmware_name") or bridge_raw.get("firmware_revision", "Unknown")),
            )

            # Fetch Events
            events_history_data = {}
            try:
                events_data = await self.account.async_get_events(self.home_id, size=20)
                events_history_data[self.home_id] = events_data.get("body", {}).get("home", {}).get("events", [])
            except AuthError:
                raise
            except ApiError as err:
                if is_invalid_token_error(err):
                    raise
                _LOGGER.warning("Failed to fetch events for home %s: %s", self.home_id, err)
                events_history_data[self.home_id] = []

            try:
                await self._backfill_history(events_history_data[self.home_id], modules_data)
            except Exception:
                # History is a convenience; never let it fail the poll.
                _LOGGER.exception("Failed to backfill call history from polled events")

            final_data = {
                "homes": homes_data,
                "modules": modules_data,
                "events_history": events_history_data,
                DATA_LAST_EVENT: self.data.get(DATA_LAST_EVENT, {}),
            }

            if "name" in final_data["homes"][self.home_id]:
                self._home_name = final_data["homes"][self.home_id]["name"]
                _LOGGER.debug("Home name set to: %s", self._home_name)

            # Successful update: reset transient error counter
            self._consecutive_transient_errors = 0
            return final_data

        except UpdateFailed:
            # Already a coordinator failure (empty topology, missing home or
            # bridge) — don't let the generic handler re-wrap it as
            # "Unexpected error" with a full traceback.
            raise
        except AuthError:
            # The outer wrapper distinguishes credential rejection from outages.
            raise
        except (ApiError, TimeoutError, OSError, ConnectionError) as err:
            if isinstance(err, ApiError) and is_invalid_token_error(err):
                raise
            self._consecutive_transient_errors += 1
            # Transient errors: return last known data for the first few
            # failures to avoid flapping.  After MAX_CONSECUTIVE_TRANSIENT_ERRORS
            # in a row, raise UpdateFailed so entities are properly marked
            # unavailable — the connection is likely dead at that point.
            if self.data and self.data.get("modules"):
                if self._consecutive_transient_errors >= MAX_CONSECUTIVE_TRANSIENT_ERRORS:
                    _LOGGER.error(
                        "API has failed %d times consecutively (%s: %s), marking entities unavailable.",
                        self._consecutive_transient_errors,
                        type(err).__name__,
                        err,
                    )
                    raise UpdateFailed(
                        f"API error after {self._consecutive_transient_errors} consecutive failures: {err}"
                    ) from err
                _LOGGER.warning(
                    "Transient error during update (%s: %s), keeping last known data (%d/%d).",
                    type(err).__name__,
                    err,
                    self._consecutive_transient_errors,
                    MAX_CONSECUTIVE_TRANSIENT_ERRORS,
                )
                return self.data
            raise UpdateFailed(f"API error (no previous data): {err}") from err
        except Exception as err:
            _LOGGER.exception("Unexpected error during data fetch")
            raise UpdateFailed(f"Unexpected error: {err}") from err

    def _fire_call_event(
        self,
        event_type: str,
        module_id: str | None = None,
        *,
        reason: str | None = None,
        snapshot_url: str | None = None,
        vignette_url: str | None = None,
        session_id: str | None = None,
    ) -> None:
        """Fire a bticino_intercom_call event for frontend/automations."""
        session_id = session_id or (self._active_call.get("session_id") if self._active_call else None)
        module_name = None
        camera_entity_id = None

        if module_id:
            modules = self.data.get("modules", {}) if self.data else {}
            module_name = modules.get(module_id, {}).get("name", module_id)
            ent_reg = er.async_get(self.hass)
            for entry in er.async_entries_for_config_entry(ent_reg, self.entry.entry_id):
                if entry.domain == "camera" and entry.unique_id and module_id in entry.unique_id:
                    camera_entity_id = entry.entity_id
                    break

        data: dict[str, Any] = {
            "type": event_type,
            "entry_id": self.entry.entry_id,
            "module_id": module_id,
            "module_name": module_name,
            "session_id": session_id,
        }
        if self._active_call and (source_mid := self._active_call.get("source_module_id")):
            data["source_module_id"] = source_mid
        if event_type == "ring":
            data["snapshot_url"] = snapshot_url
            data["vignette_url"] = vignette_url
            data["camera_entity_id"] = camera_entity_id
        if reason:
            data["reason"] = reason

        self.hass.bus.async_fire(EVENT_CALL, data)

    async def _process_websocket_event(self, message: dict[str, Any]) -> bool:
        """Process event data from websocket and update self.data.

        Handles two event formats:
        - Format A (RTC): push_type=BNC1-rtc, action type in extra_params.data.type
          (offer/rescind/terminate), SDP in extra_params.data.session_description
        - Format B (Status): push_type=BNC1-incoming_call/missed_call/accepted_call,
          event info in extra_params directly (snapshot_url, vignette_url, etc.)
        """
        extra_params = message.get("extra_params", {})
        push_type = message.get("push_type", "")

        # The push WebSocket is per account: with several homes on it, every
        # entry also receives the other homes' pushes (#95).
        push_home_id = extra_params.get("home_id")
        if push_home_id and push_home_id != self.home_id:
            _LOGGER.debug("Ignoring push for another home %s (push_type=%s)", push_home_id, push_type)
            return False

        # --- Format A: RTC events (BNC1-rtc) ---
        rtc_data = extra_params.get("data", {})
        rtc_action = rtc_data.get("type")  # "offer", "rescind", "terminate"

        if rtc_action in ("offer", "rescind", "terminate"):
            return await self._process_rtc_event(message, extra_params, rtc_data, rtc_action)

        # --- Format B: Status events (BNC1-incoming_call, etc.) ---
        event_type = extra_params.get("event_type")
        if event_type in ("incoming_call", "missed_call", "accepted_call"):
            return await self._process_status_event(message, extra_params, event_type)

        # --- Unknown event ---
        _LOGGER.debug("Unhandled websocket event (push_type=%s): %s", push_type, message)
        return False

    async def _process_rtc_event(
        self,
        message: dict[str, Any],
        extra_params: dict[str, Any],
        rtc_data: dict[str, Any],
        rtc_action: str,
    ) -> bool:
        """Process an RTC event (offer/rescind/terminate).

        Note: only "offer" events contain session_description with module_id.
        For "terminate" and "rescind", session_description is absent — we recover
        the calling module from the active_call state set during the offer.
        """
        session_desc = rtc_data.get("session_description", {})
        device_id = extra_params.get("device_id")
        session_id = extra_params.get("session_id")

        # For offer: module_id comes from session_description.
        # Secondary/audio-only bus entrances (e.g. a condo inner door) may not
        # be listed in Netatmo homesdata, so route unlisted modules to the home's
        # sole configured external unit while preserving source_module_id.
        # For terminate/rescind: recover from active_call state.
        raw_module_id = session_desc.get("module_id")
        calling_module_id = self._resolve_entity_module_id(raw_module_id)
        if not calling_module_id and self._active_call:
            calling_module_id = self._active_call.get("module_id")

        # Use calling_module_id for display, fall back to device_id (bridge MAC)
        display_id = calling_module_id or device_id
        if not display_id:
            _LOGGER.debug("RTC event without module/device ID: %s", message)
            return False

        display_name = self.data.get("modules", {}).get(display_id, {}).get("name", display_id)

        if rtc_action == "offer":
            # Netatmo sends each offer as several pushes, each with its own
            # tag_id, and repeats every push once per Subscribe on the socket.
            # The first one is the call: the others must not overwrite it.
            now = datetime.now(UTC)
            dedup_id = calling_module_id or display_id
            if self._is_repeated_offer(dedup_id, session_id, now):
                return False

            _LOGGER.info(
                "Incoming call (RTC offer) from %s (%s, source=%s)",
                display_name,
                display_id,
                raw_module_id or display_id,
            )

            # Store active call state for WebRTC signaling
            self._active_call = {
                "session_id": session_id,
                "tag_id": extra_params.get("tag_id"),
                "correlation_id": extra_params.get("correlation_id"),
                "device_id": device_id,
                "module_id": calling_module_id,
                "source_module_id": raw_module_id or calling_module_id,
                "sdp": session_desc.get("sdp"),
                "modules": session_desc.get("modules", []),
                "created_at": now,
            }
            _LOGGER.debug("Active call state stored: session_id=%s, module=%s", session_id, calling_module_id)

            # Prepare the signaling client for answer-mode WebRTC
            if self._signaling_client:
                # pybticino matches the answer's ack on this id. "" says there
                # is none; str(None) would make it wait for an ack under "None".
                correlation_id = extra_params.get("correlation_id")
                self._signaling_client.set_session_from_push(
                    session_id=session_id,
                    tag_id=extra_params.get("tag_id", ""),
                    correlation_id="" if correlation_id is None else str(correlation_id),
                    device_id=device_id,
                )
                _LOGGER.debug("Signaling session set from push offer: session_id=%s", session_id)

            # A new session from a module that is still ringing replaces it
            if dedup_id in self._active_calls:
                _LOGGER.info("New call from module %s replacing existing session", dedup_id)
                self._end_call_session(dedup_id, reason="new_call")

            # New call: open session with watchdog
            watchdog = self.hass.async_create_background_task(
                self._call_session_watchdog(dedup_id),
                name=f"{DOMAIN} call watchdog - {dedup_id}",
            )
            self._active_calls[dedup_id] = {
                "started": now,
                "last_seen": now,
                "watchdog": watchdog,
                "session_id": session_id,
                "from_fcm": message.get("source") == "fcm",
            }

            # Record the call in history (without images for now).
            # If an incoming_call push arrives later with snapshots,
            # async_record_call will update the same record in-place.
            if self.history is not None and (calling_module_id or device_id):
                record_module = calling_module_id or device_id
                now_ts = int(now.timestamp())
                event_id = session_id or f"{now_ts}-{record_module}"
                await self.history.async_record_call(
                    event_id=event_id,
                    module_id=record_module,
                    module_name=display_name,
                    snapshot_url=None,
                    vignette_url=None,
                    event_timestamp=now_ts,
                )

            # Dispatch signal for binary sensor
            if calling_module_id:
                self._answered_modules.discard(calling_module_id)
                async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, True, calling_module_id)

            self._fire_call_event("ring", calling_module_id)

            self.hass.bus.async_fire(
                EVENT_LOGBOOK_INCOMING_CALL,
                {"name": f"Incoming Call ({display_name})", "module_id": display_id},
            )
            self._update_last_event(EVENT_TYPE_INCOMING_CALL, display_id, display_name, message, extra_params)
            return True

        if rtc_action == "rescind":
            if session_id and self._is_session_recently_closed(session_id):
                _LOGGER.debug(
                    "Ignoring retransmitted rescind for session %s (already closed)",
                    session_id,
                )
                return False

            _LOGGER.info("Call answered elsewhere (RTC rescind) for %s", display_name)

            closing_session_id = (
                session_id
                or session_desc.get("session_id")
                or self._active_calls.get(calling_module_id or display_id, {}).get("session_id")
            )
            dedup_id = calling_module_id or display_id
            self._end_call_session(dedup_id, reason="rescind")
            if closing_session_id:
                self._mark_session_closed(closing_session_id)
            if calling_module_id:
                async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, False, calling_module_id)
            self._fire_call_event("end", calling_module_id, reason="rescind")
            self._active_call = None

            self.hass.bus.async_fire(
                EVENT_LOGBOOK_ANSWERED_ELSEWHERE,
                {"name": f"Call Answered Elsewhere ({display_name})", "module_id": display_id},
            )
            self._update_last_event(EVENT_TYPE_ANSWERED_ELSEWHERE, display_id, display_name, message, extra_params)
            await self._close_history_event(closing_session_id, EVENT_TYPE_ANSWERED_ELSEWHERE)
            return True

        if rtc_action == "terminate":
            if session_id and self._is_session_recently_closed(session_id):
                _LOGGER.debug(
                    "Ignoring retransmitted terminate for session %s (already closed)",
                    session_id,
                )
                return False

            _LOGGER.info("Call terminated (RTC terminate) for %s", display_name)

            closing_session_id = (
                session_id
                or session_desc.get("session_id")
                or self._active_calls.get(calling_module_id or display_id, {}).get("session_id")
            )
            dedup_id = calling_module_id or display_id
            self._end_call_session(dedup_id, reason="terminate")
            if closing_session_id:
                self._mark_session_closed(closing_session_id)
            if calling_module_id:
                async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, False, calling_module_id)
            self._fire_call_event("end", calling_module_id, reason="terminate")
            self._active_call = None

            self.hass.bus.async_fire(
                EVENT_LOGBOOK_TERMINATED,
                {"name": f"Call Terminated ({display_name})", "module_id": display_id},
            )
            self._update_last_event(EVENT_TYPE_TERMINATED, display_id, display_name, message, extra_params)
            await self._close_history_event(closing_session_id, EVENT_TYPE_TERMINATED)
            return True

        return False

    def _is_repeated_offer(self, module_id: str, session_id: str | None, now: datetime) -> bool:
        """Return True for another copy of an offer already handled.

        A copy for the call that is ringing counts as a retransmission and
        keeps its session alive for the watchdog. A copy for a call that has
        just ended must not ring again.
        """
        session = self._active_calls.get(module_id)
        if session is not None and session.get("session_id") == session_id:
            session["last_seen"] = now
            _LOGGER.debug("Ignoring retransmitted offer for module %s (session active)", module_id)
            return True
        if session_id and self._is_session_recently_closed(session_id):
            _LOGGER.debug("Ignoring offer for session %s (call already over)", session_id)
            return True
        return False

    def _resolve_entity_module_id(self, raw_module_id: str | None) -> str | None:
        """Map an RTC offer's module_id to a configured HA external unit.

        If raw_module_id exists in homesdata, return it unchanged. Otherwise
        (e.g. a secondary audio-only condo door that Netatmo omits from
        homesdata), route to the home's sole configured external unit so HA
        can still notify and answer the call.
        """
        if not raw_module_id:
            return None
        modules = self.data.get("modules", {})
        if raw_module_id in modules:
            return raw_module_id

        external_units = [
            module_id
            for module_id, module_data in modules.items()
            if get_module_subtype(module_data) == SUBTYPE_EXTERNAL_UNIT
        ]
        if len(external_units) == 1:
            _LOGGER.info(
                "RTC offer from unlisted module %s; routing to external unit %s",
                raw_module_id,
                external_units[0],
            )
            return external_units[0]
        return raw_module_id

    def _resolve_calling_module(self) -> str | None:
        """Return the external unit a status push refers to, if it can be known.

        Status pushes carry the bridge MAC in ``device_id``, never the module id
        of the unit that actually rang, so the calling module is normally taken
        from the active call recorded by a preceding RTC offer.

        Some bridges never send that offer — BDIY and BNCX report the
        incoming_call push and nothing else — leaving ``_active_call`` empty. In
        that case fall back to the home's external unit, but only when there is
        exactly one: with several units the push carries nothing that says which
        one rang, and turning on the wrong doorbell is worse than leaving the
        entities alone.

        The unit is identified through ``get_module_subtype``, not the raw
        ``variant`` field: EasyKit modules report a ``type`` and no variant at
        all, and those are exactly the installations this fallback exists for.
        """
        if self._active_call and (active_module_id := self._active_call.get("module_id")):
            return active_module_id

        external_units = [
            module_id
            for module_id, module_data in self.data.get("modules", {}).items()
            if get_module_subtype(module_data) == SUBTYPE_EXTERNAL_UNIT
        ]
        if len(external_units) == 1:
            _LOGGER.debug(
                "No active call recorded; attributing the status push to the only external unit %s",
                external_units[0],
            )
            return external_units[0]

        if external_units:
            _LOGGER.warning(
                "No active call recorded and %d external units present (%s); "
                "cannot tell which one rang, leaving call entities untouched",
                len(external_units),
                ", ".join(external_units),
            )
        return None

    async def _process_status_event(
        self,
        message: dict[str, Any],
        extra_params: dict[str, Any],
        event_type: str,
        *,
        calling_module_id: str | None = None,
        record_history: bool = True,
    ) -> bool:
        """Process a status event (incoming_call, missed_call, accepted_call).

        ``calling_module_id`` and ``record_history`` are for test rings
        (``async_inject_incoming_call``): a real push names no unit and is
        always recorded.
        """
        if self._is_duplicate_status_push(event_type, extra_params):
            _LOGGER.debug(
                "Ignoring duplicate %s push for session %s",
                event_type,
                extra_params.get("session_id"),
            )
            return False

        device_id = extra_params.get("device_id")
        device_name = self.data.get("modules", {}).get(device_id, {}).get("name", device_id)

        if event_type == "incoming_call":
            _LOGGER.info("Incoming call status event (with snapshot) for %s", device_name)
            self.mark_incoming_call_seen(extra_params.get("session_id"))

            snapshot_url = extra_params.get("snapshot_url")
            vignette_url = extra_params.get("vignette_url")
            timestamp = extra_params.get("timestamp")
            now_ts = int(datetime.now(UTC).timestamp())
            # Use the same event_id logic as the RTC offer handler so the
            # incoming_call push updates the record created by the offer.
            calling_module = self._active_call.get("module_id") if self._active_call else None
            record_module = calling_module or device_id
            event_id = extra_params.get("session_id") or f"{now_ts}-{record_module}"

            # Download images to local storage BEFORE firing events,
            # so automations/notifications have images available immediately.
            if record_history and self.history is not None and device_id:
                await self.history.async_record_call(
                    event_id=event_id,
                    module_id=device_id,
                    module_name=device_name,
                    snapshot_url=snapshot_url,
                    vignette_url=vignette_url,
                    event_timestamp=now_ts,
                )

            last_event = self.data.get(DATA_LAST_EVENT, {})
            if last_event and last_event.get("type") == EVENT_TYPE_INCOMING_CALL:
                last_event["snapshot_url"] = snapshot_url
                last_event["vignette_url"] = vignette_url
                _LOGGER.info("Enriched existing call event with snapshot/vignette from incoming_call push")
            else:
                self.data[DATA_LAST_EVENT] = {
                    "type": EVENT_TYPE_INCOMING_CALL,
                    "timestamp": datetime.now(UTC),
                    "time": timestamp,
                    "module_id": device_id,
                    "module_name": device_name,
                    "session_id": extra_params.get("session_id"),
                    "event_id": event_id,
                    "snapshot_url": snapshot_url,
                    "vignette_url": vignette_url,
                }

            # Whether an RTC offer preceded this push decides who has already
            # announced the ring: the offer path dispatches the signal itself,
            # so re-sending it there would only restart the auto-off timer.
            announced_by_rtc_offer = bool(self._active_call)
            calling_module_id = calling_module_id or self._resolve_calling_module()
            if calling_module_id:
                if not announced_by_rtc_offer and not self._is_session_recently_closed(extra_params.get("session_id")):
                    # No offer arrived, so this push is the only notice of the
                    # ring we will get — without this the binary_sensor and the
                    # event entity never fire at all (#67, #58).
                    self._answered_modules.discard(calling_module_id)
                    async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, True, calling_module_id)
                self._fire_call_event(
                    "ring",
                    calling_module_id,
                    snapshot_url=snapshot_url,
                    vignette_url=vignette_url,
                    session_id=extra_params.get("session_id"),
                )

            self.hass.bus.async_fire(
                EVENT_LOGBOOK_INCOMING_CALL,
                {"name": f"Incoming Call ({device_name})", "module_id": device_id},
            )

            return True

        if event_type == "missed_call":
            _LOGGER.info("Missed call for %s", device_name)
            session_id = extra_params.get("session_id") or (
                self._active_call.get("session_id") if self._active_call else None
            )
            # A terminate may have ended the call already and turned its
            # entities off.
            call_was_over = self._is_session_recently_closed(session_id)
            self._mark_session_closed(session_id)

            # Turn off binary sensor — device_id here is the bridge MAC, not the
            # external unit module_id, so resolve the unit that rang.
            calling_module = None if call_was_over else self._resolve_calling_module()
            if calling_module:
                self._end_call_session(calling_module, reason="missed_call")
                async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, False, calling_module)
            self._active_call = None

            self.data[DATA_LAST_EVENT] = {
                "type": EVENT_TYPE_MISSED_CALL,
                "timestamp": datetime.now(UTC),
                "time": extra_params.get("timestamp"),
                "module_id": device_id,
                "module_name": device_name,
                "session_id": extra_params.get("session_id"),
                "event_id": extra_params.get("event_id"),
            }

            self.hass.bus.async_fire(
                EVENT_LOGBOOK_MISSED_CALL,
                {"name": f"Missed Call ({device_name})", "module_id": device_id},
            )
            await self._close_history_event(extra_params.get("session_id"), EVENT_TYPE_MISSED_CALL)
            return True

        if event_type == "accepted_call":
            _LOGGER.info("Call accepted for %s", device_name)

            # Don't clear active_call here — accepted means someone answered,
            # the WebRTC session may still be active on another device. When
            # the rescind came first, the call is already over and its
            # entities are off.
            if not self._is_session_recently_closed(extra_params.get("session_id")):
                calling_module = self._resolve_calling_module()
                if calling_module:
                    self.mark_call_answered(calling_module)

            self.data[DATA_LAST_EVENT] = {
                "type": EVENT_TYPE_ACCEPTED_CALL,
                "timestamp": datetime.now(UTC),
                "time": extra_params.get("timestamp"),
                "module_id": device_id,
                "module_name": device_name,
                "session_id": extra_params.get("session_id"),
                "event_id": extra_params.get("event_id"),
            }

            self.hass.bus.async_fire(
                EVENT_LOGBOOK_ACCEPTED_CALL,
                {"name": f"Call Accepted ({device_name})", "module_id": device_id},
            )
            # Without this the record keeps the "incoming_call" it was created
            # with, and every answered call still reads as missed in the history.
            await self._close_history_event(extra_params.get("session_id"), EVENT_TYPE_ANSWERED_ELSEWHERE)
            return True

        return False

    def _update_last_event(
        self,
        event_type: str,
        module_id: str,
        module_name: str,
        message: dict[str, Any],
        extra_params: dict[str, Any],
    ) -> None:
        """Update the last event data from an RTC event."""
        session_data = extra_params.get("data", {}).get("session_description", {})

        # Only use subevents from this event — never reuse stale subevents
        # from a previous poll, as their Azure SAS URLs will have expired.
        subevents_data = session_data.get("subevents")

        self.data[DATA_LAST_EVENT] = {
            "type": event_type,
            "timestamp": datetime.now(UTC),
            "time": session_data.get("time"),
            "module_id": module_id,
            "module_name": module_name,
            "session_id": extra_params.get("session_id"),
            "subevents": subevents_data,
        }

    async def _close_history_event(self, event_id: str | None, event_type: str) -> None:
        """Close the history record for the given session id."""
        if self.history is None or not event_id:
            return
        await self.history.async_close_call(event_id=event_id, event_type=event_type)

    async def _backfill_history(self, events: list[dict[str, Any]], modules: dict[str, Any]) -> None:
        """Record calls the WebSocket push never delivered (#99).

        The history store is otherwise filled only by the ``incoming_call``
        push, so a ring during a WebSocket outage shows up in the last-event
        sensor (from polling) while the cameras keep serving the previous
        call's image. Polled call events carry the same ``session_id`` the
        push path keys records on, so calls that did arrive by push are
        skipped rather than duplicated.
        """
        if self.history is None:
            return
        retention_days = self.entry.options.get(OPT_HISTORY_RETENTION_DAYS, HISTORY_DEFAULT_RETENTION_DAYS)
        cutoff = datetime.now(UTC).timestamp() - float(retention_days) * 86400
        for event in events:
            module_id = event.get("module_id")
            for sub in event.get("subevents") or []:
                if sub.get("type") not in (EVENT_TYPE_ACCEPTED_CALL, EVENT_TYPE_MISSED_CALL):
                    continue
                session_id = sub.get("session_id")
                timestamp = event.get("time") or sub.get("time")
                if not session_id or not module_id or not timestamp or timestamp < cutoff:
                    continue
                if self.history.get_event(session_id) is not None:
                    continue
                await self.history.async_record_call(
                    event_id=session_id,
                    module_id=module_id,
                    module_name=modules.get(module_id, {}).get("name", module_id),
                    snapshot_url=(sub.get("snapshot") or {}).get("url"),
                    vignette_url=(sub.get("vignette") or {}).get("url"),
                    event_timestamp=int(timestamp),
                )
                await self.history.async_close_call(
                    event_id=session_id,
                    event_type=(
                        EVENT_TYPE_ANSWERED_ELSEWHERE
                        if sub["type"] == EVENT_TYPE_ACCEPTED_CALL
                        else EVENT_TYPE_TERMINATED
                    ),
                    ended_at=int(sub.get("time") or timestamp),
                )
                _LOGGER.info("Backfilled call %s from polled events (push not received)", session_id)

    def _end_call_session(self, module_id: str, reason: str) -> None:
        """Close an active call session and cancel its watchdog."""
        session = self._active_calls.pop(module_id, None)
        if session is None:
            return
        watchdog: asyncio.Task | None = session.get("watchdog")
        if watchdog is not None and not watchdog.done():
            watchdog.cancel()
        _LOGGER.debug("Call session for module %s closed (reason=%s)", module_id, reason)

    def _mark_session_closed(self, session_id: str) -> None:
        """Record session_id as recently closed (for terminate/rescind dedup).

        Also opportunistically purges entries older than the dedup window so
        the dict can't grow without bound.
        """
        if not session_id:
            return
        now = datetime.now(UTC)
        window = timedelta(seconds=CLOSED_SESSION_DEDUP_WINDOW)
        cutoff = now - window
        self._closed_sessions = {sid: ts for sid, ts in self._closed_sessions.items() if ts > cutoff}
        self._closed_sessions[session_id] = now

    def _is_duplicate_status_push(self, event_type: str, extra_params: dict[str, Any]) -> bool:
        """Return True if this status push was already processed, else record it.

        A push without a session or subevent id cannot be matched and is never
        treated as a duplicate.
        """
        push_id = extra_params.get("session_id") or extra_params.get("subevent_id")
        if not push_id:
            return False
        key = f"{event_type}:{push_id}"
        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=STATUS_PUSH_DEDUP_WINDOW)
        self._seen_status_pushes = {k: ts for k, ts in self._seen_status_pushes.items() if ts > cutoff}
        if key in self._seen_status_pushes:
            return True
        self._seen_status_pushes[key] = now
        return False

    def _is_session_recently_closed(self, session_id: str) -> bool:
        """Return True if this session_id was closed within the dedup window."""
        if not session_id:
            return False
        closed_at = self._closed_sessions.get(session_id)
        if closed_at is None:
            return False
        return (datetime.now(UTC) - closed_at).total_seconds() < CLOSED_SESSION_DEDUP_WINDOW

    def mark_call_answered(self, module_id: str) -> None:
        """Record that the unit's current ring was picked up, and stop the ringing."""
        self._answered_modules.add(module_id)
        # Keep the active_calls entry so late copies of the same offer still hit
        # _is_repeated_offer dedup, but cancel its inactivity watchdog so an
        # answered call is not closed while media is in progress.
        session = self._active_calls.get(module_id)
        if session is not None:
            watchdog: asyncio.Task | None = session.get("watchdog")
            if watchdog is not None and not watchdog.done():
                watchdog.cancel()
            session["watchdog"] = None
        async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, False, module_id)

    def fire_call_timeout(self, module_id: str) -> None:
        """Fire an end event when a ring nobody answered times out."""
        if module_id in self._answered_modules:
            _LOGGER.debug("Ring timer expired on an answered call for %s; leaving it open", module_id)
            return
        if self._active_call and self._active_call.get("module_id") == module_id:
            self._mark_session_closed(self._active_call.get("session_id"))
        self._fire_call_event("end", module_id, reason="timeout")
        self._active_call = None

    async def _call_session_watchdog(self, module_id: str) -> None:
        """Fallback watchdog: closes the session if rescind/terminate
        never arrives, or if 'call' retransmissions stop."""
        try:
            while True:
                await asyncio.sleep(CALL_RETRANSMIT_WINDOW)
                session = self._active_calls.get(module_id)
                if session is None:
                    return
                now = datetime.now(UTC)
                idle = (now - session["last_seen"]).total_seconds()
                total = (now - session["started"]).total_seconds()

                # FCM delivers the RTC offer once (no retransmissions), whereas
                # the doorbell rings for ~26-30s before missed_call arrives.
                if not session.get("from_fcm") and idle >= CALL_RETRANSMIT_WINDOW:
                    _LOGGER.info(
                        "Call session for module %s closed by inactivity (%.1fs)",
                        module_id,
                        idle,
                    )
                    async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, False, module_id)
                    # active_call stays: the ring lasts ~26-30 s, longer than this
                    # window, and opening the camera must still answer it.
                    self._end_call_session(module_id, reason="inactivity")
                    return
                if total >= CALL_SESSION_MAX_DURATION:
                    _LOGGER.warning(
                        "Call session for module %s closed by hard timeout (%.1fs)",
                        module_id,
                        total,
                    )
                    async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, False, module_id)
                    self.clear_active_call(session.get("session_id"))
                    self._end_call_session(module_id, reason="hard_timeout")
                    return
        except asyncio.CancelledError:
            raise

    @property
    def last_ws_message_time(self) -> datetime | None:
        """Return when the last application-level WebSocket message arrived."""
        return self._last_ws_message_time

    async def async_inject_incoming_call(
        self,
        extra_params: dict[str, Any],
        *,
        calling_module_id: str | None = None,
        record_history: bool = False,
    ) -> None:
        """Ring as an ``incoming_call`` push with no RTC offer would (debug service).

        A real push names the bridge, not the unit that rang, so a home with
        several units can't tell which one it was; ``calling_module_id`` says
        it. The call history is left alone unless ``record_history`` is set,
        and no API poll follows.
        """
        message = {"push_type": "BNC1-incoming_call", "extra_params": extra_params}
        _LOGGER.debug("Injecting test event: %s", message)
        if await self._process_status_event(
            message,
            extra_params,
            "incoming_call",
            calling_module_id=calling_module_id,
            record_history=record_history,
        ):
            self.async_update_listeners()

    async def _handle_websocket_message(self, message: dict[str, Any]) -> None:
        """Handle incoming WebSocket messages."""
        self._last_ws_message_time = datetime.now(UTC)
        _LOGGER.debug("Coordinator: _handle_websocket_message called with: %s", message)
        data_updated = await self._process_websocket_event(message)

        # No longer need the complex logic checking event_list or push_type here,
        # as _process_websocket_event now handles the specific RTC call structure.
        # We might need to re-add checks if other push types need special handling.

        # Removed the logic that fetches events again on PUSH_TYPE_WEBSOCKET_CONNECTION

        if data_updated:
            # Notify listeners immediately with the data updated by the event.
            # Not async_set_updated_data: it cancels the refresh debouncer, so
            # the request below would poll the API once per push (#106).
            _LOGGER.debug("WebSocket message processed, notifying listeners immediately.")
            self.async_update_listeners()

            # Also request a full refresh to ensure full consistency later
            _LOGGER.debug("Requesting coordinator refresh after WebSocket update.")
            await self.async_request_refresh()
