"""Data update coordinator for the BTicino Intercom integration."""

import asyncio
import logging
import re
from collections import deque
from collections.abc import Awaitable, Iterable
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

from .auth import async_with_reauth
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
    EVENT_TYPE_REJECTED,
    EVENT_TYPE_TERMINATED,
    SIGNAL_CALL_RECEIVED,
    STATUS_PUSH_DEDUP_WINDOW,
    SUBTYPE_EXTERNAL_UNIT,
    UPDATE_INTERVAL,
)
from .history import IMAGE_KINDS, EventHistoryStore, get_history_options, is_photo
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
# Some bridges never say that a call answered on a phone is over. None of the
# calls in our logs lasted this long.
ANSWERED_ELSEWHERE_SECONDS = 300
# Below this, leave timestamps untouched; once ahead, move the correction only
# when a new reading proves it is off by more than this.
CLOCK_LEAD_TOLERANCE = 30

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


def _find_picture(steps: list[dict[str, Any]], session_id: str, kind: str) -> str | None:
    """Return the address of a polled call's picture, unless it has expired."""
    now = datetime.now(UTC).timestamp()
    for step in steps:
        picture = step.get(kind) or {}
        if step.get("session_id") not in (None, session_id) or (picture.get("expires_at") or now) < now:
            continue
        if url := picture.get("url"):
            return url
    return None


def _is_number(value: Any) -> bool:
    """Return True for int or float timestamps, excluding bool."""
    return isinstance(value, int | float) and not isinstance(value, bool)


def _shift_event(event: dict[str, Any], offset: int) -> dict[str, Any]:
    """Return a copy of a polled event with its device timestamps shifted back."""
    shifted = dict(event)
    if _is_number(shifted.get("time")):
        shifted["time"] = shifted["time"] - offset
    if isinstance(subevents := shifted.get("subevents"), list):
        shifted["subevents"] = [
            {**step, "time": step["time"] - offset} if isinstance(step, dict) and _is_number(step.get("time")) else step
            for step in subevents
        ]
    return shifted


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
        self._main_device_id = None
        self._last_ws_message_time: datetime | None = None
        self._consecutive_transient_errors = 0
        self._topology_fetched_at: datetime | None = None
        # The modules that got their entities when the entry was set up.
        self._known_modules: set[str] | None = None
        # The relays for the video, as the cloud lists them. None until read.
        self.turn_servers: list[dict[str, Any]] | None = None
        self._turn_servers_due = True
        self._backfill_task: asyncio.Task | None = None
        # Calls not over yet, by the unit that rings; the latest is the last.
        self._active_calls: dict[str, dict[str, Any]] = {}
        # Units whose live view is open here.
        self._live_views: frozenset[str] = frozenset()
        # Sessions of the calls a camera of ours took. Kept after the call: the
        # cloud may report it as missed seconds after it was hung up here.
        self._taken_sessions: deque[str] = deque(maxlen=TAKEN_SESSIONS_REMEMBERED)
        # Calls rejected here. Rejecting takes the call, so the cloud calls it accepted.
        self._rejected_sessions: deque[str] = deque(maxlen=TAKEN_SESSIONS_REMEMBERED)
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
        # Set when a rejected session's accepted_call or end push arrives so a
        # reject waiting on the device can hang up promptly.
        self._accepted_call_events: dict[str, asyncio.Event] = {}
        self._call_ended_events: dict[str, asyncio.Event] = {}
        # How many seconds the bridge's clock runs ahead of the server (0 when on time).
        self._clock_lead = 0
        self._bridge_clock: tuple[int | float | None, int | float | None] = (None, None)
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
    def active_call(self) -> dict[str, Any] | None:
        """Return the latest call that is not over, or None."""
        return next(reversed(self._active_calls.values()), None)

    def ringing_call(self, session_id: str | None = None) -> dict[str, Any] | None:
        """Return the call nobody talks on yet: the named one, or else the latest."""
        for call in reversed(self._active_calls.values()):
            if not call.get("answered") and session_id in (None, call.get("session_id")):
                return call
        return None

    @property
    def units_in_session(self) -> set[str]:
        """Return the units that ring, are in a call or show their video here.

        The unit may not be among the modules, and a call that does not say
        where it comes from counts under the bridge.
        """
        return self._live_views | {call["module_id"] or call["device_id"] for call in self._active_calls.values()}

    @property
    def calling_session_id(self) -> str | None:
        """Return the one call that is open, or None when there are more.

        The unit does not tell calls apart: with a single external unit, an
        entrance that the cloud does not list calls as that unit too.
        """
        sessions = [call.get("session_id") for call in self._active_calls.values()]
        return sessions[0] if len(sessions) == 1 and len(self.units_in_session) == 1 else None

    @callback
    def async_set_live_view(self, module_id: str, is_open: bool) -> None:
        """Record that a unit's live view opened or closed."""
        views = self._live_views | {module_id} if is_open else self._live_views - {module_id}
        if views != self._live_views:
            self._live_views = views
            self.async_update_listeners()

    async def async_shutdown(self) -> None:
        """Stop the ring timers with the coordinator."""
        for call in self._active_calls.values():
            if cancel_timeout := call.get("cancel_timeout"):
                cancel_timeout()
        await super().async_shutdown()

    async def _async_update_data(self) -> dict[str, Any]:
        """Poll the cloud, and start reauth when it refuses the password."""
        return await async_with_reauth(self.hass, self.entry, self._async_poll)

    async def _async_poll(self) -> dict[str, Any]:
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

            # A topology carries no states. They come from the last poll, until
            # the status below brings the new ones: it can fail on its own.
            previous_modules = self.data.get("modules", {})
            for module_obj in selected_home_obj.modules:
                modules_data[module_obj.id] = {**previous_modules.get(module_obj.id, {}), **module_obj.raw_data}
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
            # the recovered id.
            if bridge_module is not None:
                self._main_device_id = bridge_module.id

            status = await self._async_read("status", self.account.async_get_home_status(self.home_id))
            events = await self._async_read("events", self.account.async_get_events(self.home_id, size=20))
            if status is None and events is None:
                # The topology is read once an hour, so between two reads this
                # is the only sign of an outage: count the poll as failed.
                raise ConnectionError("neither the status nor the events could be read")

            if not topology_is_fresh:
                self._turn_servers_due = True
            if self._turn_servers_due:
                # Their passwords expire, so they are renewed with the topology.
                turn_servers = await self._async_read("relay servers", self.account.async_get_turn_servers())
                if turn_servers is not None:
                    self.turn_servers = turn_servers
                    self._turn_servers_due = False

            self._update_clock_lead(status)

            # Update modules with status data
            for module_status_update in (status or {}).get("body", {}).get("home", {}).get("modules", []):
                module_id = module_status_update.get("id")
                if module_id in modules_data:
                    # Not every module says that it is reachable (again).
                    known = {key: value for key, value in modules_data[module_id].items() if key != "reachable"}
                    modules_data[module_id] = {**known, **module_status_update}

            # Register/Update the main device in the registry
            bridge_raw = modules_data[self._main_device_id]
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
                polled_events = self._adjust_event_times(events.get("body", {}).get("home", {}).get("events", []))
                events_history_data = {self.home_id: polled_events}
                if self.history is not None and (self._backfill_task is None or self._backfill_task.done()):
                    # Not awaited: it may have many pictures to download.
                    self._backfill_task = self.entry.async_create_background_task(
                        self.hass, self._backfill_history(polled_events, modules_data), f"{DOMAIN} history backfill"
                    )

            final_data = {
                "homes": homes_data,
                "modules": modules_data,
                "events_history": events_history_data,
                "configs": await self._async_read_configs(modules_data),
                DATA_LAST_EVENT: self.data.get(DATA_LAST_EVENT, {}),
            }

            # Successful update: reset transient error counter
            self._consecutive_transient_errors = 0
            self._reload_for_new_modules(modules_data)
            return final_data

        except (UpdateFailed, AuthError):
            # Already a coordinator failure (empty topology, missing home or
            # bridge), or a refused password — don't let the generic handler
            # re-wrap it as "Unexpected error" with a full traceback.
            raise
        except (ApiError, TimeoutError, OSError, ConnectionError) as err:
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

    @callback
    def _reload_for_new_modules(self, module_ids: Iterable[str]) -> None:
        """Set the entry up again when a module has no entities yet.

        They are created at setup only, and the cloud can leave a module out of
        its answer at that very moment. A call in progress is left alone.
        """
        if self._known_modules is None:
            self._known_modules = set(module_ids)
        elif (new_modules := set(module_ids) - self._known_modules) and not self._active_calls:
            _LOGGER.info("Reloading to add the entities of %s", ", ".join(sorted(new_modules)))
            self._known_modules |= new_modules
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)

    def _update_clock_lead(self, status: dict[str, Any] | None) -> None:
        """Track how far ahead of the server the bridge's clock is.

        Only a bridge timestamp ahead of ``time_server`` proves a fast clock;
        one in the past may only mean it has not reported recently.
        """
        if not status:
            return
        time_server = status.get("time_server")
        modules = status.get("body", {}).get("home", {}).get("modules", [])
        bridge = next((m for m in modules if isinstance(m, dict) and m.get("id") == self._main_device_id), None)
        bridge_ts = bridge.get("timestamp") if bridge else None
        if not (_is_number(time_server) and _is_number(bridge_ts)):
            return

        lead = round(bridge_ts - time_server)
        last_ts, last_server = self._bridge_clock
        self._bridge_clock = (bridge_ts, time_server)
        if bridge_ts == last_ts:
            return  # The same reading as before, only older.
        set_back = (
            last_ts is not None
            and last_server is not None
            and (bridge_ts < last_ts or bridge_ts - last_server < self._clock_lead - CLOCK_LEAD_TOLERANCE)
        )
        if set_back or lead > self._clock_lead + CLOCK_LEAD_TOLERANCE:
            self._clock_lead = lead if lead > CLOCK_LEAD_TOLERANCE else 0

    def _adjust_event_times(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Subtract the bridge's clock lead from polled event times."""
        if not self._clock_lead:
            return events
        return [_shift_event(event, self._clock_lead) for event in events]

    async def _async_read[T](self, what: str, request: Awaitable[T]) -> T | None:
        """Return the cloud's answer, or None when it failed to give one."""
        try:
            return await request
        except ApiError as err:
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
        stored: bool | None = None,
    ) -> None:
        """Fire a bticino_intercom_call event for frontend/automations.

        ``ring`` when somebody rings, ``snapshot`` when the visitor's photo is
        there or will not come, ``end`` when the call is over. ``stored`` tells
        whether the cameras show the photo: the call may have none, its
        download can fail, and the history can be off.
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
        if stored is not None:
            data["stored"] = stored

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
        push_type = message.get("push_type") or ""

        # The push WebSocket is per account: with several homes on it, every
        # entry also receives the other homes' pushes (#95).
        push_home_id = extra_params.get("home_id")
        if push_home_id and push_home_id != self.home_id:
            _LOGGER.debug("Ignoring push for another home %s (push_type=%s)", push_home_id, push_type)
            return False
        if push_type.startswith(NETATMO_MODULE_TYPE_PREFIX):
            # A Netatmo doorbell in this home rings with the same event types.
            _LOGGER.debug("Ignoring push of a Netatmo device (push_type=%s)", push_type)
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
        _LOGGER.debug("Unhandled push (push_type=%s)", push_type)
        return False

    # --- Calls in progress ---
    #
    # _active_calls holds every call that is not over yet, keyed by the unit
    # that rings (or the bridge, when the push names no unit). Every push about
    # a call names its session, and only that call is touched: two entrances
    # can ring together, and a unit can ring again while somebody talks.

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
        previous = self._active_calls.pop(key, None)
        if previous and previous["session_id"] in self._taken_sessions:
            # Somebody talks on it here. It goes on, out of the new ring's way.
            self._active_calls[previous["session_id"]] = previous
        elif previous:
            self._end_call(previous, "new_call", EVENT_TYPE_MISSED_CALL)

        @callback
        def ring_is_over(_now: datetime) -> None:
            self.end_ring(call)

        call["cancel_timeout"] = async_call_later(self.hass, CALL_SENSOR_TIMEOUT, ring_is_over)
        self._active_calls[key] = call
        if module_id:
            async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, True, module_id)
        self._fire_call_event(
            "ring", module_id, session_id=call["session_id"], snapshot_url=snapshot_url, vignette_url=vignette_url
        )

    @callback
    def _end_call(
        self,
        call: dict[str, Any],
        reason: str,
        event_type: str | None,
        *,
        keep_signaling_session: bool = False,
    ) -> None:
        """Close a call that is over; ``event_type`` is how the history remembers it.

        A call that nobody ended is missed only when nobody took it either.
        """
        if event_type == EVENT_TYPE_MISSED_CALL and call.get("answered"):
            event_type = None  # The history knows it was answered, and not when it ended.
        elif event_type == EVENT_TYPE_MISSED_CALL and call.get("session_id") in self._taken_sessions:
            event_type = EVENT_TYPE_TERMINATED  # Somebody looked at the visitor: not missed.
        self._active_calls = {key: other for key, other in self._active_calls.items() if other is not call}
        if cancel_timeout := call.get("cancel_timeout"):
            cancel_timeout()
        session_id = call.get("session_id")
        self._mark_session_closed(session_id, keep_signaling_session=keep_signaling_session)
        self._stop_ringing(call)
        self._fire_call_event("end", call.get("module_id"), reason=reason, session_id=session_id)
        self._close_history_event(session_id, event_type)
        _LOGGER.debug("Call %s closed (reason=%s)", session_id, reason)

    @callback
    def _stop_ringing(self, call: dict[str, Any]) -> None:
        """Turn a call's bell off, unless its unit rings again by now."""
        module_id = call.get("module_id")
        if module_id and self._active_calls.get(module_id) in (None, call):
            async_dispatcher_send(self.hass, SIGNAL_CALL_RECEIVED, False, module_id)

    def _process_offer(self, message: dict[str, Any], extra_params: dict[str, Any]) -> bool:
        """Handle the offer an incoming call starts with."""
        session_desc = extra_params.get("data", {}).get("session_description") or {}
        device_id = extra_params.get("device_id")
        session_id = extra_params.get("session_id")
        module_id = session_desc.get("module_id")
        if module_id not in self.data.get("modules", {}):
            # Also an entrance that the cloud does not list (#128): its ring
            # belongs to the home's only external unit, or to no entity.
            module_id = self._resolve_calling_module() or module_id
        # Fall back to the bridge's MAC when it cannot be told which unit rings.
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
            "device_id": device_id,
            "module_id": module_id,
            "sdp": session_desc.get("sdp"),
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
            ringing.update(call)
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
        if action == "terminate" and session_id and (ended := self._call_ended_events.get(session_id)):
            ended.set()
        if self._is_session_recently_closed(session_id):
            _LOGGER.debug("Ignoring retransmitted %s for session %s (already closed)", action, session_id)
            return False

        call = self._find_call(session_id)
        if action == "rescind" and call and call.get("session_id") in self._taken_sessions:
            # The cloud tells every device that the call was taken: by us. The
            # others stop ringing, and the call goes on here. When our answer
            # fails after all, it was somebody else.
            call["when_released"] = (action, EVENT_TYPE_ANSWERED_ELSEWHERE)
            self._stop_ringing(call)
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

    def latest_call_id(self, module_ids: set[str] | None = None) -> str | None:
        """Return the latest call of these units, or of all: an open one, or the history's."""
        for call in reversed(self._active_calls.values()):
            if call.get("session_id") and (
                module_ids is None or (call.get("module_id") or call.get("device_id")) in module_ids
            ):
                return call["session_id"]
        events = self.history.list_events() if self.history else []
        return next((e["event_id"] for e in events if module_ids is None or e.get("module_id") in module_ids), None)

    def calling_unit_name(self, call_id: str) -> str:
        """Return the name of the unit where a call came from."""
        event = (self.history and self.history.get_event(call_id)) or {}
        call = self._find_call(call_id) or event
        return str(self._module_name(call.get("module_id") or call.get("device_id") or self._main_device_id))

    def untaken_call(self, module_id: str | None) -> dict[str, Any] | None:
        """Return the call of a unit that nobody took yet."""
        call = self._active_calls.get(module_id)
        if call and not call.get("answered") and call.get("session_id") not in self._taken_sessions:
            return call
        return None

    def answerable_call(self, module_id: str | None) -> dict[str, Any] | None:
        """Return the call that rings at a unit and that can be answered here.

        That takes the device's offer: it is what gets answered, and it can be
        answered once. Some bridges never send it here (#72).
        """
        call = self.untaken_call(module_id)
        if call and call.get("sdp") and call.get("session_id") and call.get("module_id") == module_id:
            return call
        return None

    @callback
    def take_call(self, session_id: str) -> None:
        """Keep a call for the screen that is answering it."""
        self._taken_sessions.append(session_id)

    def is_taken(self, session_id: str) -> bool:
        """Whether a screen here is answering the call."""
        return session_id in self._taken_sessions

    def has_taken_call(self, module_id: str | None) -> bool:
        """Whether a call answered in Home Assistant is open on this unit."""
        call = self._active_calls.get(module_id)
        return bool(call and call.get("session_id") in self._taken_sessions)

    def was_rejected(self, session_id: str | None) -> bool:
        """Whether the call was rejected from Home Assistant."""
        return session_id in self._rejected_sessions

    @callback
    def release_call(self, session_id: str) -> None:
        """Let another screen take a call that could not be answered.

        Unless its ring ended while we tried: then the call is over.
        """
        if session_id not in self._taken_sessions:
            return
        self._taken_sessions.remove(session_id)
        call = self._find_call(session_id)
        if call and (end := call.get("when_released")):
            self._end_call(call, *end)
            self.async_update_listeners()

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
            self._stop_ringing(call)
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
    def reject_call(self, call: dict[str, Any], *, keep_signaling_session: bool = False) -> None:
        """End a ring that was rejected from Home Assistant."""
        if session_id := call.get("session_id"):
            self._taken_sessions.append(session_id)  # The cloud may still call it missed.
            self._rejected_sessions.append(session_id)
        self._end_call(call, "rejected", EVENT_TYPE_REJECTED, keep_signaling_session=keep_signaling_session)
        self._announce_end(EVENT_TYPE_TERMINATED, call, call.get("device_id"), session_id)
        self.async_update_listeners()

    @callback
    def end_ring(self, call: dict[str, Any]) -> None:
        """Stop the bell when the ring is over, and end the call if nobody took it."""
        if call.get("session_id") in self._taken_sessions:
            # The screen that shows it ends it.
            call["when_released"] = ("timeout", EVENT_TYPE_MISSED_CALL)
            self._stop_ringing(call)
        elif call.get("answered"):

            @callback
            def nobody_ended_it(_now: datetime) -> None:
                self._give_up_call(call)

            call["cancel_timeout"] = async_call_later(self.hass, ANSWERED_ELSEWHERE_SECONDS, nobody_ended_it)
        else:
            self._give_up_call(call)

    @callback
    def _give_up_call(self, call: dict[str, Any]) -> None:
        """End a call whose end nobody reported."""
        self._end_call(call, "timeout", EVENT_TYPE_MISSED_CALL)
        self.async_update_listeners()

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
            if session_id and (ended := self._call_ended_events.get(session_id)):
                ended.set()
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
        elif event_type == "accepted_call" and self.was_rejected(session_id):
            if session_id and (accepted := self._accepted_call_events.get(session_id)):
                accepted.set()
            return False
        elif self.was_rejected(session_id):
            return False
        else:
            _LOGGER.info("Call accepted for %s", device_name)
            # Somebody talks to the visitor: the call stays open until it ends.
            self.mark_call_answered(
                session_id, EVENT_TYPE_ACCEPTED_CALL if taken_here else EVENT_TYPE_ANSWERED_ELSEWHERE
            )
            if call is None and not taken_here:
                # Its offer can still come, late, as a phone push: it must not ring.
                self._mark_session_closed(session_id)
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
        self.hass.bus.async_fire(
            logbook_event,
            {
                "name": f"{text} ({device_name})",
                "module_id": device_id,
                "session_id": session_id or (call or {}).get("session_id"),
            },
        )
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

        recording = None
        if record_history and self.history is not None and device_id:
            recording = self.history.async_record_call(
                event_id=event_id,
                module_id=device_id,
                module_name=device_name,
                event_timestamp=now_ts,
                **photo,
            )
        self.hass.async_create_task(self._async_publish_photo(recording, session_id, module_id, photo))

    async def _async_publish_photo(
        self,
        recording: Awaitable[dict[str, Any]] | None,
        session_id: str | None,
        module_id: str | None,
        photo: dict[str, str | None],
    ) -> None:
        """Store the visitor's photo, then tell the frontend that it is there.

        A ring without one is told too: whoever waits for the photo can stop.
        """
        record = {} if recording is None else await recording
        last_event = self.data.get(DATA_LAST_EVENT) or {}
        if last_event.get("type") == EVENT_TYPE_INCOMING_CALL and last_event.get("session_id") == session_id:
            self.data[DATA_LAST_EVENT] = {**last_event, **photo}
        self.async_update_listeners()
        if module_id:
            stored = is_photo(record.get("snapshot_file"))
            self._fire_call_event("snapshot", module_id, session_id=session_id, stored=stored, **photo)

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
    def _close_history_event(self, event_id: str | None, event_type: str | None) -> None:
        """Close the history record for the given session id."""
        if self.history is None or not event_id or not event_type:
            return
        self.hass.async_create_task(self.history.async_close_call(event_id=event_id, event_type=event_type))

    async def _backfill_history(self, events: list[dict[str, Any]], modules: dict[str, Any]) -> None:
        """Record calls the WebSocket push never delivered (#99).

        The history store is otherwise filled only by the ``incoming_call``
        push, so a ring during a WebSocket outage shows up in the last-event
        sensor (from polling) while the cameras keep serving the previous
        call's image. Polled call events carry the same ``session_id`` the
        push path keys records on, so a call that did arrive by push is not
        recorded twice: it only gets what it lacks, the photo that could not be
        downloaded then or how it ended. Calls beyond the history's limits are
        left out, or each poll would bring back what the retention deleted.
        """
        if self.history is None:
            return
        _enabled, retention_days, max_events = get_history_options(self.entry.options)
        now = datetime.now(UTC).timestamp()
        calls = [
            (event.get("time") or step.get("time") or 0, event, step)
            for event in events
            for step in event.get("subevents") or []
            if step.get("type") in (EVENT_TYPE_ACCEPTED_CALL, EVENT_TYPE_MISSED_CALL)
            and step.get("session_id")
            and event.get("module_id")
        ]
        calls.sort(key=lambda call: call[0], reverse=True)
        try:
            for timestamp, event, step in calls[:max_events]:
                if timestamp >= now - retention_days * 86400:
                    await self._backfill_call(event, step, int(timestamp), modules)
        except Exception:
            _LOGGER.exception("Failed to backfill call history from polled events")

    async def _backfill_call(
        self, event: dict[str, Any], last_step: dict[str, Any], timestamp: int, modules: dict[str, Any]
    ) -> None:
        """Record one polled call, or give a recorded one what it lacks."""
        session_id = last_step["session_id"]
        # The pictures may be on the ring, and not on the step that ended it.
        photo = {f"{kind}_url": _find_picture(event["subevents"], session_id, kind) for kind in IMAGE_KINDS}
        record = self.history.get_event(session_id)
        # A restart during a call loses its end. One that is open, or that ended
        # a moment ago, is closed by the pushes.
        ended = record is not None and (
            record.get("ended_at") is not None
            or self.is_open(session_id)
            or self._is_session_recently_closed(session_id)
        )
        answered = last_step["type"] == EVENT_TYPE_ACCEPTED_CALL
        if answered and record is not None and record.get("event_type") == EVENT_TYPE_TERMINATED:
            # Up to 2.0.5-rc11, hanging up stored an answered call as missed.
            ended = False
        if ended and (self.history.has_photo(session_id) or not photo["snapshot_url"]):
            return
        module_id = event["module_id"]
        await self.history.async_record_call(
            event_id=session_id,
            module_id=module_id,
            module_name=modules.get(module_id, {}).get("name", module_id),
            event_timestamp=timestamp,
            **photo,
        )
        if ended:
            return
        await self.history.async_close_call(
            event_id=session_id,
            event_type=EVENT_TYPE_ANSWERED_ELSEWHERE if answered else EVENT_TYPE_MISSED_CALL,
            ended_at=(record or {}).get("ended_at") or int(last_step.get("time") or timestamp),
        )
        _LOGGER.info("Backfilled call %s from polled events", session_id)

    def _mark_session_closed(self, session_id: str | None, *, keep_signaling_session: bool = False) -> None:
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
        if self._signaling_client and not keep_signaling_session:
            self._signaling_client.mark_session_ended(session_id)

    def incoming_call_event(self, session_id: str) -> asyncio.Event:
        """Return the event that is set once the session's incoming_call push arrives."""
        return self._incoming_call_events.setdefault(session_id, asyncio.Event())

    def accepted_call_event(self, session_id: str) -> asyncio.Event:
        """Return the event that is set once an accepted_call push arrives for a rejected session."""
        return self._accepted_call_events.setdefault(session_id, asyncio.Event())

    def call_ended_event(self, session_id: str) -> asyncio.Event:
        """Return the event that is set if the device ends a session while a reject is running."""
        return self._call_ended_events.setdefault(session_id, asyncio.Event())

    def clear_reject_events(self, session_id: str) -> None:
        """Remove temporary events created while rejecting a session."""
        self._accepted_call_events.pop(session_id, None)
        self._call_ended_events.pop(session_id, None)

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
        if await self._process_websocket_event(message):
            # Notify listeners immediately with the data updated by the event.
            # Not async_set_updated_data: it cancels the refresh debouncer, so
            # the request below would poll the API once per push (#106).
            self.async_update_listeners()
            # A ring brings many pushes. When the cloud is failing, the polls
            # they ask for would use up the tolerated failures in seconds, and
            # the lock would be unavailable with the visitor at the door.
            if not 0 < self._consecutive_transient_errors < MAX_CONSECUTIVE_TRANSIENT_ERRORS:
                # The next push must not wait for the cloud to answer this.
                self.hass.async_create_task(self.async_request_refresh())
