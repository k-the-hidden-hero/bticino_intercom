"""Data update coordinator for the BTicino Intercom integration."""

import asyncio
import logging
import re
from collections import deque
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from pybticino import AsyncAccount, SignalingClient, WebsocketClient
from pybticino.exceptions import ApiError, AuthError

from .auth import async_with_auth_retry
from .const import (
    CALL_SENSOR_TIMEOUT,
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
    SUBTYPE_EXTERNAL_UNIT,
    UPDATE_INTERVAL,
)
from .history import EventHistoryStore
from .utils import get_bnc3_ids, get_module_subtype

# After this many consecutive transient API failures, raise UpdateFailed
# instead of returning stale data, so entities are properly marked unavailable.
MAX_CONSECUTIVE_TRANSIENT_ERRORS = 3
# The topology (homes, modules, names) changes only when the installation does,
# and every poll is a call against Netatmo's per-user rate limit (#134). A
# reload of the entry always fetches it again.
TOPOLOGY_REFRESH_INTERVAL = timedelta(hours=1)
# How many calls answered here are remembered. A handful covers every call whose
# last push can still arrive.
TAKEN_SESSIONS_REMEMBERED = 16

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
        # Calls not over yet, by the unit that rings; the latest is the last.
        self._active_calls: dict[str, dict[str, Any]] = {}
        # Sessions of the calls a camera of ours took. Kept after the call: the
        # cloud may report it as missed seconds after it was hung up here.
        self._taken_sessions: deque[str] = deque(maxlen=TAKEN_SESSIONS_REMEMBERED)
        # Recently closed session_ids → datetime when they were closed.
        # Used to dedup duplicate terminate/rescind RTC pushes that Netatmo
        # broadcasts to every device registered for push notifications.
        # See issue #56.
        self._closed_sessions: dict[str, datetime] = {}
        # Status pushes already processed, "<event_type>:<session_id>" → when.
        # The same broadcast delivers each status push once per registration
        # on the account, dozens of copies in #106.
        self._seen_status_pushes: dict[str, datetime] = {}
        # Set when a session's incoming_call push arrives: the device drops an
        # unmute sent before it (pybticino send_player).
        self._incoming_call_events: dict[str, asyncio.Event] = {}
        # Populated by __init__.py after entry setup.
        self.history: EventHistoryStore | None = None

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
        """Return the latest call that is not over, or None."""
        return next(reversed(self._active_calls.values()), None)

    @property
    def ringing_call(self) -> dict[str, Any] | None:
        """Return the latest call nobody talks on yet, or None."""
        return next((call for call in reversed(self._active_calls.values()) if not call.get("answered")), None)

    async def async_shutdown(self) -> None:
        """Stop the ring timers with the coordinator."""
        for call in self._active_calls.values():
            if cancel_timeout := call.get("cancel_timeout"):
                cancel_timeout()
        await super().async_shutdown()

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
                # data would let platform setup run with zero modules (#68).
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
            self._home_name = selected_home_obj.raw_data.get("name") or self._home_name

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

            status = await self._async_read("status", self.account.async_get_home_status(self.home_id))
            events = await self._async_read("events", self.account.async_get_events(self.home_id, size=20))
            if status is None and events is None:
                # The topology is read once an hour, so between two reads this
                # is the only sign of an outage: count the poll as failed.
                raise ConnectionError("neither the status nor the events could be read")

            # Update modules with status data
            for module_status_update in (status or {}).get("body", {}).get("home", {}).get("modules", []):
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

            events_history_data = self.data.get("events_history", {})
            if events is not None:
                polled_events = events.get("body", {}).get("home", {}).get("events", [])
                events_history_data = {self.home_id: polled_events}
                try:
                    await self._backfill_history(polled_events, modules_data)
                except Exception:
                    # History is a convenience; never let it fail the poll.
                    _LOGGER.exception("Failed to backfill call history from polled events")

            final_data = {
                "homes": homes_data,
                "modules": modules_data,
                "events_history": events_history_data,
                "configs": await self._async_read_configs(modules_data),
                DATA_LAST_EVENT: self.data.get(DATA_LAST_EVENT, {}),
            }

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
            if isinstance(err, ApiError) and err.token_rejected:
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

    async def _async_read(self, what: str, request: Awaitable[dict[str, Any]]) -> dict[str, Any] | None:
        """Return the cloud's answer, or None when it failed to give one.

        A rejected token or login still raises, for ``async_with_auth_retry``.
        """
        try:
            return await request
        except ApiError as err:
            if err.token_rejected:
                raise
            _LOGGER.warning("Failed to read the %s of home %s: %s", what, self.home_id, err)
            return None

    async def _async_read_configs(self, modules: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Read the settings of the home's BNC3 units, one request for all of them (#71)."""
        module_ids = get_bnc3_ids(modules)
        if not module_ids:
            return {}
        answer = await self._async_read(
            "configs", self.account.async_get_module_configs(home_id=self.home_id, module_ids=module_ids)
        )
        if answer is None:
            return self.data.get("configs", {})
        return {module.get("id"): module for module in answer.get("body", {}).get("home", {}).get("modules", [])}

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
        """Fire a bticino_intercom_call event for frontend/automations.

        ``ring`` when somebody rings, ``snapshot`` when the visitor's photo has
        been stored, ``end`` when the call is over.
        """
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
        if event_type != "end":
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

        Pushes are handled one at a time, so nothing here waits for the cloud
        or the disk: downloads and history writes run in tasks of their own.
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
        rtc_action = extra_params.get("data", {}).get("type")
        if rtc_action == "offer":
            return self._process_offer(message, extra_params)
        if rtc_action in ("rescind", "terminate"):
            return self._process_call_end(extra_params, rtc_action)

        # --- Format B: Status events (BNC1-incoming_call, etc.) ---
        event_type = extra_params.get("event_type")
        if event_type in ("incoming_call", "missed_call", "accepted_call"):
            return self._process_status_event(extra_params, event_type)

        if event_type in ("connection", "disconnection"):
            _LOGGER.info("The cloud reports a %s of the bridge", event_type)
            return True  # The refresh that follows reads what is reachable.

        # --- Unknown event ---
        _LOGGER.debug("Unhandled websocket event (push_type=%s): %s", push_type, message)
        return False

    # --- Calls in progress ---
    #
    # _active_calls holds every call that is not over yet, keyed by the unit
    # that rings (or the bridge, when the push names no unit). Every push about
    # a call names its session, and only that call is touched: two entrances
    # can ring together.

    def _module_name(self, module_id: str | None) -> str | None:
        return self.data.get("modules", {}).get(module_id, {}).get("name", module_id)

    def _find_call(self, session_id: str | None) -> dict[str, Any] | None:
        """Return the open call with this session id; without an id, the latest one."""
        for call in reversed(self._active_calls.values()):
            if not session_id or call.get("session_id") in (None, session_id):
                return call
        return None

    @callback
    def _open_call(
        self, call: dict[str, Any], *, snapshot_url: str | None = None, vignette_url: str | None = None
    ) -> None:
        """Ring: record the call as open and tell the entities and the frontend."""
        module_id = call["module_id"]
        key = module_id or call["device_id"]
        if previous := self._active_calls.get(key):
            self._end_call(previous, "new_call", EVENT_TYPE_MISSED_CALL)

        @callback
        def ring_is_over(_now: datetime) -> None:
            self.fire_call_timeout(key)

        self._active_calls[key] = {
            **call,
            "cancel_timeout": async_call_later(self.hass, CALL_SENSOR_TIMEOUT, ring_is_over),
        }
        if module_id:
            async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, True, module_id)
        self._fire_call_event(
            "ring", module_id, session_id=call["session_id"], snapshot_url=snapshot_url, vignette_url=vignette_url
        )

    @callback
    def _end_call(self, call: dict[str, Any], reason: str, event_type: str) -> None:
        """Close a call that is over; ``event_type`` is how the history remembers it."""
        if event_type == EVENT_TYPE_MISSED_CALL and call.get("session_id") in self._taken_sessions:
            event_type = EVENT_TYPE_TERMINATED  # Somebody looked at the visitor: not missed.
        self._active_calls = {key: other for key, other in self._active_calls.items() if other is not call}
        if cancel_timeout := call.get("cancel_timeout"):
            cancel_timeout()
        session_id = call.get("session_id")
        self._mark_session_closed(session_id)
        if module_id := call.get("module_id"):
            async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, False, module_id)
        self._fire_call_event("end", module_id, reason=reason, session_id=session_id)
        self._close_history_event(session_id, event_type)
        _LOGGER.debug("Call %s closed (reason=%s)", session_id, reason)

    def _process_offer(self, message: dict[str, Any], extra_params: dict[str, Any]) -> bool:
        """Handle the offer an incoming call starts with."""
        session_desc = extra_params.get("data", {}).get("session_description") or {}
        device_id = extra_params.get("device_id")
        session_id = extra_params.get("session_id")
        module_id = session_desc.get("module_id")
        # Fall back to the bridge's MAC when the offer names no unit.
        display_id = module_id or device_id
        if not display_id:
            _LOGGER.debug("RTC event without module/device ID: %s", message)
            return False

        # Netatmo sends each offer as several pushes, each with its own tag_id,
        # and repeats every push once per Subscribe on the socket. The first
        # one is the call: the others must not overwrite it, nor ring again
        # when it has just ended.
        ringing = self._active_calls.get(display_id)
        if ringing and ringing.get("session_id") != session_id:
            ringing = None
        if (ringing and ringing.get("sdp")) or self._is_session_recently_closed(session_id):
            _LOGGER.debug("Ignoring repeated offer for session %s", session_id)
            return False

        display_name = self._module_name(display_id)
        _LOGGER.info("Incoming call (RTC offer) from %s (%s)", display_name, display_id)
        call = {
            "session_id": session_id,
            "tag_id": extra_params.get("tag_id"),
            "correlation_id": extra_params.get("correlation_id"),
            "device_id": device_id,
            "module_id": module_id,
            "sdp": session_desc.get("sdp"),
            "modules": session_desc.get("modules", []),
        }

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

        if ringing:
            # Its incoming_call push came first and rang already: this adds the video.
            self._active_calls[display_id] = {**ringing, **call}
            return True

        self._open_call(call)
        self.hass.bus.async_fire(
            EVENT_LOGBOOK_INCOMING_CALL,
            {"name": f"Incoming Call ({display_name})", "module_id": display_id},
        )
        self._update_last_event(EVENT_TYPE_INCOMING_CALL, display_id, session_id, session_desc)

        # Record the call without images for now. The incoming_call push brings
        # them later and updates the same record.
        if self.history is not None:
            now_ts = int(datetime.now(UTC).timestamp())
            self.hass.async_create_task(
                self.history.async_record_call(
                    event_id=session_id or f"{now_ts}-{display_id}",
                    module_id=display_id,
                    module_name=display_name,
                    snapshot_url=None,
                    vignette_url=None,
                    event_timestamp=now_ts,
                )
            )
        return True

    def _process_call_end(self, extra_params: dict[str, Any], action: str) -> bool:
        """Handle a rescind (somebody took the call) or a terminate (it is over)."""
        session_id = extra_params.get("session_id")
        if self._is_session_recently_closed(session_id):
            _LOGGER.debug("Ignoring retransmitted %s for session %s (already closed)", action, session_id)
            return False

        call = self._find_call(session_id)
        if action == "rescind" and call and call.get("session_id") in self._taken_sessions:
            # The cloud tells every device that the call was taken: by us. The
            # others stop ringing, and the call goes on here.
            if module_id := call.get("module_id"):
                async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, False, module_id)
            return False

        event_type = EVENT_TYPE_ANSWERED_ELSEWHERE if action == "rescind" else EVENT_TYPE_TERMINATED
        if call:
            self._end_call(call, action, event_type)
        else:
            self._mark_session_closed(session_id)
            self._close_history_event(session_id, event_type)
        self._announce_end(event_type, call, extra_params.get("device_id"), session_id)
        return True

    @callback
    def _announce_end(
        self, event_type: str, call: dict[str, Any] | None, device_id: str | None, session_id: str | None
    ) -> None:
        """Write the end of a call to the logbook and make it the last event."""
        display_id = (call or {}).get("module_id") or device_id
        display_name = self._module_name(display_id)
        if event_type == EVENT_TYPE_ANSWERED_ELSEWHERE:
            logbook_event, text = EVENT_LOGBOOK_ANSWERED_ELSEWHERE, "Call Answered Elsewhere"
        else:
            logbook_event, text = EVENT_LOGBOOK_TERMINATED, "Call Terminated"
        _LOGGER.info("%s for %s", text, display_name)
        self.hass.bus.async_fire(logbook_event, {"name": f"{text} ({display_name})", "module_id": display_id})
        self._update_last_event(event_type, display_id, session_id)

    # --- The camera's side of a call ---

    def answerable_call(self, module_id: str | None) -> dict[str, Any] | None:
        """Return the call that rings at a unit and that nobody took yet.

        None also when the device's offer has not arrived: it is what gets
        answered, and it can be answered once.
        """
        call = self._active_calls.get(module_id)
        if (
            call
            and call.get("sdp")
            and call.get("session_id")
            and call.get("module_id") == module_id
            and not call.get("answered")
            and call.get("session_id") not in self._taken_sessions
        ):
            return call
        return None

    @callback
    def take_call(self, session_id: str) -> None:
        """Keep a call for the screen that is answering it."""
        self._taken_sessions.append(session_id)

    @callback
    def release_call(self, session_id: str) -> None:
        """Let another screen take a call that could not be answered."""
        if session_id in self._taken_sessions:
            self._taken_sessions.remove(session_id)

    def is_open(self, session_id: str) -> bool:
        """Whether the call is not over yet."""
        return self._find_call(session_id) is not None

    def is_waiting(self, session_id: str) -> bool:
        """Whether the call is still open and nobody talks to the visitor yet."""
        call = self._find_call(session_id)
        return call is not None and not call.get("answered")

    @callback
    def mark_call_answered(self, session_id: str | None, event_type: str = EVENT_TYPE_ACCEPTED_CALL) -> None:
        """Record that somebody talks to the visitor, and stop the ringing."""
        if call := self._find_call(session_id):
            call["answered"] = True
            if module_id := call.get("module_id"):
                async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, False, module_id)
        self._close_history_event(session_id, event_type)

    @callback
    def hang_up_call(self, session_id: str) -> None:
        """End a call whose video was closed here.

        Whoever looked at the visitor without talking has hung up, not missed
        the call. A call somebody talked on stays answered in the history.
        """
        if call := self._find_call(session_id):
            self._end_call(call, "terminate", EVENT_TYPE_TERMINATED)
            self._announce_end(EVENT_TYPE_TERMINATED, call, call.get("device_id"), session_id)
            self.async_update_listeners()

    @callback
    def reject_call(self, call: dict[str, Any]) -> None:
        """End a ring that was rejected from Home Assistant."""
        self._end_call(call, "rejected", EVENT_TYPE_TERMINATED)

    @callback
    def fire_call_timeout(self, key: str) -> None:
        """Stop the ringing when the ring is over, and end the call if nobody took it."""
        call = self._active_calls.get(key)
        if call is None:
            return
        if call.get("answered") or call.get("session_id") in self._taken_sessions:
            _LOGGER.debug("Ring timer expired on a call in progress for %s; leaving it open", key)
            if module_id := call.get("module_id"):
                async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, False, module_id)
            return
        self._end_call(call, "timeout", EVENT_TYPE_MISSED_CALL)

    def _resolve_calling_module(self) -> str | None:
        """Return the external unit a status push refers to, if it can be known.

        Status pushes carry the bridge MAC in ``device_id``, never the module id
        of the unit that actually rang, so the calling module is normally taken
        from the call opened by a preceding RTC offer.

        Some bridges never send that offer: BDIY and BNCX report the
        incoming_call push and nothing else. In that case fall back to the
        home's external unit, but only when there is exactly one: with several
        units the push carries nothing that says which one rang, and turning on
        the wrong doorbell is worse than leaving the entities alone.

        The unit is identified through ``get_module_subtype``, not the raw
        ``variant`` field: EasyKit modules report a ``type`` and no variant at
        all, and those are exactly the installations this fallback exists for.
        """
        external_units = [
            module_id
            for module_id, module_data in self.data.get("modules", {}).items()
            if get_module_subtype(module_data) == SUBTYPE_EXTERNAL_UNIT
        ]
        if len(external_units) == 1:
            return external_units[0]

        if external_units:
            _LOGGER.warning(
                "No open call matches the push and %d external units are present (%s); "
                "cannot tell which one rang, leaving call entities untouched",
                len(external_units),
                ", ".join(external_units),
            )
        return None

    def _process_status_event(
        self,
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
        session_id = extra_params.get("session_id")
        if self._is_duplicate_status_push(event_type, extra_params):
            _LOGGER.debug("Ignoring duplicate %s push for session %s", event_type, session_id)
            return False

        call = self._find_call(session_id)
        if event_type == "incoming_call":
            self._process_incoming_call(extra_params, call, calling_module_id, record_history)
            return True

        device_id = extra_params.get("device_id")
        device_name = self._module_name(device_id)
        taken_here = (session_id or (call or {}).get("session_id")) in self._taken_sessions

        if event_type == "missed_call":
            if taken_here or (call and call.get("answered")):
                # Somebody looked at the visitor or talked to them: the call is
                # over, not missed. Without an open call it was hung up here
                # before the cloud gave up on it.
                if call:
                    self._end_call(call, "terminate", EVENT_TYPE_TERMINATED)
                    self._announce_end(EVENT_TYPE_TERMINATED, call, device_id, session_id)
                return call is not None
            _LOGGER.info("Missed call for %s", device_name)
            if call:
                self._end_call(call, "missed", EVENT_TYPE_MISSED_CALL)
            else:
                self._mark_session_closed(session_id)
                self._close_history_event(session_id, EVENT_TYPE_MISSED_CALL)
            logbook_event, text = EVENT_LOGBOOK_MISSED_CALL, "Missed Call"
        else:
            _LOGGER.info("Call accepted for %s", device_name)
            # Somebody talks to the visitor: the call stays open until it ends.
            self.mark_call_answered(
                session_id, EVENT_TYPE_ACCEPTED_CALL if taken_here else EVENT_TYPE_ANSWERED_ELSEWHERE
            )
            logbook_event, text = EVENT_LOGBOOK_ACCEPTED_CALL, "Call Accepted"

        self.data[DATA_LAST_EVENT] = {
            "type": event_type,
            "timestamp": datetime.now(UTC),
            "time": extra_params.get("timestamp"),
            "module_id": device_id,
            "module_name": device_name,
            "session_id": session_id,
            "event_id": extra_params.get("event_id"),
        }
        self.hass.bus.async_fire(logbook_event, {"name": f"{text} ({device_name})", "module_id": device_id})
        return True

    def _process_incoming_call(
        self,
        extra_params: dict[str, Any],
        call: dict[str, Any] | None,
        calling_module_id: str | None,
        record_history: bool,
    ) -> None:
        """Handle the push that carries the visitor's photo.

        It is the only notice of the ring from a bridge that sends no offer
        (#67, #58). Otherwise the offer has rung already.
        """
        device_id = extra_params.get("device_id")
        device_name = self._module_name(device_id)
        session_id = extra_params.get("session_id")
        photo = {key: extra_params.get(key) for key in ("snapshot_url", "vignette_url")}
        now_ts = int(datetime.now(UTC).timestamp())
        module_id = (call or {}).get("module_id") or calling_module_id or self._resolve_calling_module()
        event_id = session_id or f"{now_ts}-{module_id or device_id}"
        _LOGGER.info("Incoming call status event (with snapshot) for %s", device_name)
        if session_id:
            self.incoming_call_event(session_id).set()

        if call is None and not self._is_session_recently_closed(session_id):
            if module_id:
                self._open_call(
                    {"session_id": session_id, "device_id": device_id, "module_id": module_id, "sdp": None}, **photo
                )
            self.hass.bus.async_fire(
                EVENT_LOGBOOK_INCOMING_CALL,
                {"name": f"Incoming Call ({device_name})", "module_id": device_id},
            )
            self.data[DATA_LAST_EVENT] = {
                "type": EVENT_TYPE_INCOMING_CALL,
                "timestamp": datetime.now(UTC),
                "time": extra_params.get("timestamp"),
                "module_id": device_id,
                "module_name": device_name,
                "session_id": session_id,
                "event_id": event_id,
            }

        record = None
        if record_history and self.history is not None and device_id:
            record = self.history.async_record_call(
                event_id=event_id,
                module_id=device_id,
                module_name=device_name,
                event_timestamp=now_ts,
                **photo,
            )
        self.hass.async_create_task(self._async_publish_photo(record, session_id, module_id, photo))

    async def _async_publish_photo(
        self,
        record: Awaitable[Any] | None,
        session_id: str | None,
        module_id: str | None,
        photo: dict[str, str | None],
    ) -> None:
        """Store the visitor's photo, then tell the frontend that it is there."""
        if record is not None:
            await record
        if not any(photo.values()):
            return
        last_event = self.data.get(DATA_LAST_EVENT) or {}
        if last_event.get("type") == EVENT_TYPE_INCOMING_CALL and last_event.get("session_id") == session_id:
            self.data[DATA_LAST_EVENT] = {**last_event, **photo}
            self.async_update_listeners()
        if module_id:
            self._fire_call_event("snapshot", module_id, session_id=session_id, **photo)

    def _update_last_event(
        self,
        event_type: str,
        module_id: str | None,
        session_id: str | None,
        session_desc: dict[str, Any] | None = None,
    ) -> None:
        """Update the last event data from an RTC event."""
        session_desc = session_desc or {}
        self.data[DATA_LAST_EVENT] = {
            "type": event_type,
            "timestamp": datetime.now(UTC),
            "time": session_desc.get("time"),
            "module_id": module_id,
            "module_name": self._module_name(module_id),
            "session_id": session_id,
            # Only the subevents of this event: the image addresses of an
            # earlier one have expired.
            "subevents": session_desc.get("subevents"),
        }

    @callback
    def _close_history_event(self, event_id: str | None, event_type: str) -> None:
        """Close the history record for the given session id."""
        if self.history is None or not event_id:
            return
        self.hass.async_create_task(self.history.async_close_call(event_id=event_id, event_type=event_type))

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
                        else EVENT_TYPE_MISSED_CALL
                    ),
                    ended_at=int(sub.get("time") or timestamp),
                )
                _LOGGER.info("Backfilled call %s from polled events (push not received)", session_id)

    def _mark_session_closed(self, session_id: str | None) -> None:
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
        self._incoming_call_events.pop(session_id, None)
        if self._signaling_client:
            self._signaling_client.mark_session_ended(session_id)

    def incoming_call_event(self, session_id: str) -> asyncio.Event:
        """Return the event that is set once the session's incoming_call push arrives."""
        return self._incoming_call_events.setdefault(session_id, asyncio.Event())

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

    def _is_session_recently_closed(self, session_id: str | None) -> bool:
        """Return True if this session_id was closed within the dedup window."""
        if not session_id:
            return False
        closed_at = self._closed_sessions.get(session_id)
        if closed_at is None:
            return False
        return (datetime.now(UTC) - closed_at).total_seconds() < CLOSED_SESSION_DEDUP_WINDOW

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
        _LOGGER.debug("Injecting test event: %s", extra_params)
        if self._process_status_event(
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
        if await self._process_websocket_event(message):
            # Notify listeners immediately with the data updated by the event.
            # Not async_set_updated_data: it cancels the refresh debouncer, so
            # the request below would poll the API once per push (#106).
            self.async_update_listeners()
            # The next push must not wait for the cloud to answer this.
            self.hass.async_create_task(self.async_request_refresh())
