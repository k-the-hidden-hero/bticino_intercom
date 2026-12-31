"""The BTicino integration."""

import asyncio
import logging
import random
from contextlib import suppress
from datetime import datetime, timedelta

import voluptuous as vol
import websockets  # Import websockets for exception handling
from homeassistant import (
    config_entries,
)  # Needed for config_entries.ConfigEntryNotReady
from homeassistant.config_entries import ConfigEntry  # Needed for type hints
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    EVENT_HOMEASSISTANT_START,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import (
    Event as HAEvent,  # Re-add HAEvent type hint
)
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    callback,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store
from pybticino import AsyncAccount, AuthHandler, FcmClient, SignalingClient, WebsocketClient
from pybticino.exceptions import PyBticinoException

from .auth import async_with_reauth
from .const import (
    DOMAIN,
    INCOMING_CALL_WAIT_SECONDS,
    OPT_PLACEHOLDER_COLOR,
    OPT_VIDEO_RELAY,
    PLACEHOLDER_AUTOMATIC,
    PLATFORMS,
    SUBTYPE_EXTERNAL_UNIT,
    TOKEN_STORAGE_VERSION,
)
from .coordinator import BticinoIntercomCoordinator, is_netatmo_module
from .history import EventHistoryStore, get_history_options
from .media_source import BticinoHistoryImageView
from .utils import get_module_subtype
from .websocket_api import async_register_websocket_api

_LOGGER = logging.getLogger(__name__)

BOOT_RETRY_DELAYS = [5, 10, 30, 30, 30, 60]  # Backoff al boot
RUNTIME_RETRY_DELAYS = [5, 15, 30, 60, 120]  # Backoff durante vita normale
WS_STABLE_CONNECTION_SECONDS = 300  # A shorter connection still counts as a failed retry
RECONNECT_JITTER_RATIO = 0.2  # Avoid reconnecting every client at the same instant
PUSH_CONNECTION_REFRESH_INTERVAL = 3600  # Move pushes to a new connection with a fresh token every hour
WEBSOCKET_TASK_KEY = "websocket_connection_task"
WEBSOCKET_CLIENT_KEY = "websocket_client"
SIGNALING_CLIENT_KEY = "signaling_client"
ACCOUNT_KEY = "account"
COORDINATOR_KEY = "coordinator"
START_LISTENER_REMOVE_KEY = "start_listener_remove"
HISTORY_KEY = "history"
RELAY_HUB_KEY = "relay_hub"
HISTORY_VIEW_FLAG = f"{DOMAIN}_history_view_registered"


async def _async_setup_relay_hub(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: BticinoIntercomCoordinator,
    signaling_client: SignalingClient,
):
    """Install aiortc on demand and start the live-view relay when opted in.

    When the experimental option is off, nothing is installed or imported.
    Any installation, hook-version, or socket error falls back cleanly to the
    direct WebRTC path without taking the integration down.
    """
    if not entry.options.get(OPT_VIDEO_RELAY, False):
        return None
    try:
        from homeassistant.requirements import async_process_requirements

        from .device_stream import AIORTC_REQUIREMENT, assert_aiortc_version

        await async_process_requirements(hass, DOMAIN, [AIORTC_REQUIREMENT], is_built_in=False)
        await hass.async_add_executor_job(assert_aiortc_version)
        from .relay import RelayHub

        hub = RelayHub(hass, coordinator, signaling_client)
        await hub.async_start()
        return hub
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.warning("Experimental video relay unavailable (%s); using direct WebRTC", err)
        return None


def _next_websocket_retry(
    *,
    attempt: int,
    is_boot: bool,
    session_duration: float | None,
    received_message: bool,
) -> tuple[int, int, bool]:
    """Return the next failure count, base delay, and session stability.

    Completing a WebSocket handshake isn't enough to prove recovery: a cloud
    endpoint can briefly accept a connection and close it again moments later.
    Only a sufficiently long session or real application traffic resets the
    consecutive-failure counter.
    """
    stable = received_message or (session_duration is not None and session_duration >= WS_STABLE_CONNECTION_SECONDS)
    if stable:
        attempt = 0

    delays = BOOT_RETRY_DELAYS if is_boot else RUNTIME_RETRY_DELAYS
    base_delay = delays[min(attempt, len(delays) - 1)]
    return attempt + 1, base_delay, stable


async def _wait_for_websocket_listener(listener_task: asyncio.Task[None], timeout: float) -> bool:
    """Wait for the listener without creating an orphaned shield future.

    Return ``False`` when the timeout expires. If the listener finishes, await
    it so its result or exception is consumed exactly once by the manager.
    """
    done, _ = await asyncio.wait({listener_task}, timeout=timeout)
    if listener_task not in done:
        return False

    await listener_task
    return True


def _sessions_store(hass: HomeAssistant, entry: ConfigEntry) -> Store[list[dict]]:
    """Return where the sessions open on the device are kept, for the next start to close."""
    return Store(hass, 1, f"{DOMAIN}.sessions.{entry.entry_id}")


def _fcm_store(hass: HomeAssistant, entry: ConfigEntry) -> Store[dict]:
    """Return where the phone that Home Assistant is for the account is kept."""
    return Store(hass, 1, f"{DOMAIN}.fcm.{entry.entry_id}")


def _create_push_client(auth_handler: AuthHandler, coordinator: BticinoIntercomCoordinator) -> WebsocketClient:
    """Return a push WebSocket client that hands every push to the coordinator."""
    return WebsocketClient(auth_handler=auth_handler, message_callback=coordinator._handle_websocket_message)


async def _refresh_push_connection(
    hass: HomeAssistant,
    entry: ConfigEntry,
    auth_handler: AuthHandler,
    coordinator: BticinoIntercomCoordinator,
    current: WebsocketClient,
) -> WebsocketClient:
    """Move the push subscription to a new connection with a fresh token.

    Netatmo keeps every Subscribe sent on a connection: a second one on the
    same socket makes every push arrive once more, until the socket closes.
    So the fresh token goes on a new connection, and the current one closes
    only once the new one is subscribed, so that no push falls in between.
    The coordinator drops the copies the two connections deliver meanwhile.

    Return the connection to keep: the new one, or ``current`` when the new
    one could not be opened, since ``current`` still works.
    """
    fresh = _create_push_client(auth_handler, coordinator)
    try:
        await async_with_reauth(hass, entry, fresh.connect)
    except asyncio.CancelledError:
        # Left open, it would keep feeding pushes to an unloaded coordinator
        await fresh.disconnect()
        raise
    except ConfigEntryAuthFailed:
        raise
    except Exception:
        _LOGGER.warning("Could not open a new push connection; keeping the current one", exc_info=True)
        return current

    coordinator.websocket_client = fresh
    if entry_data := hass.data.get(DOMAIN, {}).get(entry.entry_id):
        entry_data[WEBSOCKET_CLIENT_KEY] = fresh
    await current.disconnect()
    _LOGGER.info("Push subscription moved to a new connection with a fresh token")
    return fresh


async def _deferred_start_websocket(hass, entry, start_fn):
    """Wait for the config entry to finish loading, then start the WebSocket manager."""
    for _ in range(30):
        if entry.state == config_entries.ConfigEntryState.LOADED:
            await start_fn()
            return
        await asyncio.sleep(1)
    _LOGGER.error("Entry never reached LOADED state, WebSocket manager not started")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up BTicino from a config entry."""
    username = entry.data[CONF_USERNAME]
    password = entry.data[CONF_PASSWORD]

    session = async_get_clientsession(hass)

    # Set up token persistence via HA Store
    token_store = Store(hass, TOKEN_STORAGE_VERSION, f"{DOMAIN}.tokens.{entry.entry_id}")

    async def _save_tokens(token_data: dict) -> None:
        """Persist tokens to HA storage when they change."""
        await token_store.async_save(token_data)
        _LOGGER.debug("Tokens persisted to storage")

    auth_handler = AuthHandler(
        username=username,
        password=password,
        session=session,
        token_callback=_save_tokens,
    )

    # Restore previously saved tokens to avoid a full login
    saved_tokens = await token_store.async_load()
    if saved_tokens:
        _LOGGER.debug("Restoring saved tokens from storage")
        auth_handler.set_tokens(
            access_token=saved_tokens["access_token"],
            refresh_token=saved_tokens["refresh_token"],
            expires_at=saved_tokens.get("expires_at"),
        )

    try:
        # Validate credentials by attempting to get a token
        # With restored tokens this will use refresh instead of full auth
        await async_with_reauth(hass, entry, auth_handler.get_access_token)
    except PyBticinoException as err:
        _LOGGER.error("Client error during authentication: %s", err)
        raise ConfigEntryNotReady from err

    account = AsyncAccount(auth_handler)

    # Create the signaling client for WebRTC (lazy-connected on first use)
    sessions_store = _sessions_store(hass, entry)
    left_open = await sessions_store.async_load() or []
    signaling_client = SignalingClient(
        auth_handler=auth_handler,
        open_sessions=left_open,
        on_sessions_changed=lambda sessions: sessions_store.async_delay_save(lambda: sessions),
    )

    # Create the coordinator, passing signaling_client so it can wire
    # push-offer sessions for answer-mode WebRTC
    coordinator = BticinoIntercomCoordinator(
        hass, entry, account, None, signaling_client=signaling_client
    )  # Pass None for websocket initially

    # Now create the websocket client, passing the coordinator's handler
    websocket_client = _create_push_client(auth_handler, coordinator)
    coordinator.websocket_client = websocket_client

    # Prepare event history store (images + metadata on disk).
    history_enabled, retention_days, max_events = get_history_options(entry.options)
    placeholder_color = entry.options.get(OPT_PLACEHOLDER_COLOR, PLACEHOLDER_AUTOMATIC)
    history_store = EventHistoryStore(hass, entry.entry_id, placeholder_color)
    await history_store.async_load()

    async def _apply_retention(_now: datetime | None = None) -> None:
        await history_store.async_apply_retention(retention_days=retention_days, max_events=max_events)

    # Also when the history is off: the photos taken before still have to expire.
    await _apply_retention()
    entry.async_on_unload(async_track_time_interval(hass, _apply_retention, timedelta(days=1)))
    if history_enabled:
        coordinator.history = history_store

    # Store everything in hass.data
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        COORDINATOR_KEY: coordinator,
        WEBSOCKET_CLIENT_KEY: websocket_client,
        SIGNALING_CLIENT_KEY: signaling_client,
        ACCOUNT_KEY: account,
        HISTORY_KEY: coordinator.history,
        RELAY_HUB_KEY: None,
    }

    # Register the HTTP view once per HA instance.
    if not hass.data.get(HISTORY_VIEW_FLAG):
        hass.http.register_view(BticinoHistoryImageView())
        hass.data[HISTORY_VIEW_FLAG] = True

    # Serve the call log as data, for cards that want to show it.
    async_register_websocket_api(hass)

    # Fetch initial data before binding any local RTSP socket so ConfigEntryNotReady
    # retries never leak sockets.
    await coordinator.async_config_entry_first_refresh()

    relay_hub = await _async_setup_relay_hub(hass, entry, coordinator, signaling_client)
    hass.data[DOMAIN][entry.entry_id][RELAY_HUB_KEY] = relay_hub

    # Forward the setup to platforms; close the relay hub if platform setup fails.
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        if relay_hub is not None:
            hass.data[DOMAIN][entry.entry_id][RELAY_HUB_KEY] = None
            await relay_hub.async_shutdown("setup_failed")
        raise

    # Add the update listener
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    async def _close_sessions_left_open() -> None:
        """Connect once: the client then closes what the last run left open."""
        try:
            await signaling_client.ensure_connected()
        except (PyBticinoException, OSError, TimeoutError) as err:
            _LOGGER.warning("Could not close the video sessions left open; trying again at the next one: %s", err)

    if left_open:
        entry.async_create_background_task(hass, _close_sessions_left_open(), f"{DOMAIN} sessions left open")

    # Some bridges send the offer of a call only to phones (#72), so Home
    # Assistant is one more phone of the account.
    fcm_store = _fcm_store(hass, entry)
    fcm_client = FcmClient(
        account,
        "HomeAssistant",
        coordinator._handle_websocket_message,
        registration=await fcm_store.async_load(),
        on_registered=lambda registration: fcm_store.async_delay_save(lambda: registration),
    )

    async def _receive_calls_as_a_phone() -> None:
        try:
            await async_with_reauth(hass, entry, fcm_client.run)
        except ConfigEntryAuthFailed:
            entry.async_start_reauth(hass)

    entry.async_create_background_task(hass, _receive_calls_as_a_phone(), f"{DOMAIN} phone pushes")

    # Register debug service when integration logger is at DEBUG level.
    # For administrators only: a test ring starts the same automations as a
    # real one, the one that opens the door included, and it downloads the
    # pictures from any address it is given.
    if _LOGGER.isEnabledFor(logging.DEBUG):
        import time as _time

        async def _inject_test_event(call: ServiceCall) -> None:
            device_id = call.data.get("device_id") or next(iter(coordinator.data.get("modules", {})), None)
            if not device_id:
                _LOGGER.warning("inject_test_event: no modules available")
                return
            calling_module_id = None
            if camera := call.data.get("camera"):
                # Any entity of a unit carries its module_id; with several
                # units the push alone can't say which one rang.
                state = hass.states.get(camera)
                calling_module_id = state.attributes.get("module_id") if state else None
                module = coordinator.data.get("modules", {}).get(calling_module_id, {})
                if get_module_subtype(module) != SUBTYPE_EXTERNAL_UNIT:
                    raise ServiceValidationError(f"inject_test_event: {camera} is not an entrance's camera")
            await coordinator.async_inject_incoming_call(
                {
                    "event_type": "incoming_call",
                    "device_id": device_id,
                    "session_id": call.data.get("session_id", f"test-{int(_time.time())}"),
                    "snapshot_url": call.data.get("snapshot_url", "https://picsum.photos/640/480"),
                    "vignette_url": call.data.get("vignette_url", "https://picsum.photos/160/120"),
                },
                calling_module_id=calling_module_id,
                record_history=call.data["record_history"],
            )

        async_register_admin_service(
            hass,
            DOMAIN,
            "inject_test_event",
            _inject_test_event,
            vol.Schema(
                {
                    vol.Optional("camera"): cv.entity_id,
                    vol.Optional("device_id"): cv.string,
                    vol.Optional("session_id"): cv.string,
                    vol.Optional("snapshot_url"): cv.string,
                    vol.Optional("vignette_url"): cv.string,
                    vol.Optional("record_history", default=False): cv.boolean,
                }
            ),
        )
        _LOGGER.debug("Debug service 'inject_test_event' registered (logger at DEBUG)")

    # --- Register reject_call service ---
    async def _async_reject_call(call: ServiceCall) -> None:
        """Reject the ring the caller names, or else the latest one."""
        entries = hass.data.get(DOMAIN, {})
        if entry_id := call.data.get("entry_id"):
            if entry_id not in entries:
                raise ServiceValidationError(f"No BTicino intercom is set up as {entry_id}")
            entries = {entry_id: entries[entry_id]}
        relay_hub = None
        for data in entries.values():
            coord, sig = data[COORDINATOR_KEY], data[SIGNALING_CLIENT_KEY]
            if ringing := coord.ringing_call(call.data.get("session_id")):
                relay_hub = data.get(RELAY_HUB_KEY)
                break
        else:
            _LOGGER.debug("reject_call: nobody is ringing")
            return
        session_id, offer = ringing.get("session_id"), ringing.get("sdp")
        if not (session_id and offer):
            _LOGGER.debug("reject_call: the bridge sent no offer to refuse, only Home Assistant stops ringing")
            coord.reject_call(ringing)
            return
        try:
            # The device drops what refuses a call before this push of its own.
            with suppress(TimeoutError):
                async with asyncio.timeout(INCOMING_CALL_WAIT_SECONDS):
                    await coord.incoming_call_event(session_id).wait()
            # Last, or a connection lost meanwhile would fail after the bell has stopped.
            await sig.ensure_ready()
            if coord.is_taken(session_id) or not coord.is_waiting(session_id):
                return  # Answered or over meanwhile: this would hang up on somebody.
            if relay_hub is None:
                coord.reject_call(ringing)  # The bell stops here first: the rest takes seconds.
                await sig.refuse_call(session_id, offer)
                return
            accepted_event = coord.accepted_call_event(session_id)
            ended_event = coord.call_ended_event(session_id)
            coord.reject_call(ringing, keep_signaling_session=True)
            try:
                await relay_hub.async_reject_call(
                    session_id,
                    offer,
                    module_id=ringing.get("module_id"),
                    accepted_event=accepted_event,
                    ended_event=ended_event,
                )
            finally:
                coord.clear_reject_events(session_id)
        except (PyBticinoException, OSError, TimeoutError) as err:
            raise HomeAssistantError(f"The call could not be rejected: {err}") from err

    hass.services.async_register(DOMAIN, "reject_call", _async_reject_call)

    # Register static files for blueprint sound
    from pathlib import Path

    from homeassistant.components.http import StaticPathConfig

    www_path = Path(__file__).parent / "www"
    if www_path.is_dir():
        await hass.http.async_register_static_paths([StaticPathConfig(f"/{DOMAIN}", str(www_path), True)])

    # --- Define WebSocket Connection Manager Task and Start Logic ---
    async def _websocket_connection_manager() -> None:
        """Manage the WebSocket connection and reconnection."""
        # This function now runs *after* HA has started
        _LOGGER.info("Starting WebSocket connection manager task function (triggered by HA start)")
        push_client = websocket_client  # Replaced by every hourly refresh
        is_boot = True  # First connection attempt after startup
        attempt = 0  # Retry counter, resets on successful connection
        # Outer try block to catch unexpected errors in the loop structure itself
        try:
            while hass.is_running:
                _LOGGER.debug(
                    "WebSocket manager loop iteration start. hass.is_running=%s, entry.state=%s",
                    hass.is_running,
                    entry.state,
                )
                listener_task = None
                connection_started_at = None
                message_time_at_connect = None
                try:
                    # Attempt to connect (includes subscription and starting listener)
                    _LOGGER.info("Attempting WebSocket connect... (calling websocket_client.connect)")
                    message_time_at_connect = coordinator.last_ws_message_time
                    await async_with_reauth(hass, entry, push_client.connect)
                    _LOGGER.info("WebSocket connect call completed without raising immediate exception.")
                    connection_started_at = asyncio.get_running_loop().time()
                    is_boot = False

                    # Get the listener task from the client
                    listener_task = push_client.get_listener_task()
                    if listener_task:
                        # Monitor loop: wait on the listener, and move to a
                        # new connection with a fresh token every hour
                        _LOGGER.debug("Waiting for WebSocket listener task to complete...")
                        last_refresh = asyncio.get_running_loop().time()
                        while listener_task:
                            if await _wait_for_websocket_listener(listener_task, timeout=60):
                                _LOGGER.info("WebSocket listener task finished cleanly.")
                                break
                            if asyncio.get_running_loop().time() - last_refresh >= PUSH_CONNECTION_REFRESH_INTERVAL:
                                push_client = await _refresh_push_connection(
                                    hass, entry, auth_handler, coordinator, push_client
                                )
                                listener_task = push_client.get_listener_task()
                                last_refresh = asyncio.get_running_loop().time()
                    else:
                        _LOGGER.warning("Could not get listener task after connect. Treating as disconnection.")

                except asyncio.CancelledError:
                    _LOGGER.info("WebSocket connection manager task cancelled during connect/listen.")
                    # Important: Re-raise CancelledError so the outer try block doesn't treat it as an unexpected error
                    raise
                except ConfigEntryAuthFailed:
                    entry.async_start_reauth(hass)
                    return
                except (
                    PyBticinoException,
                    websockets.exceptions.WebSocketException,
                ) as err:
                    _LOGGER.warning(
                        "WebSocket connection error (%s): %s. Scheduling reconnect.",
                        type(err).__name__,
                        err,
                    )
                except Exception:
                    # Catch-all for other unexpected errors during connect/listen
                    _LOGGER.exception(
                        "Unexpected error in WebSocket connection manager during connect/listen. Scheduling reconnect."
                    )
                finally:  # Finally for the inner try (connect/listen attempt)
                    # Ensure disconnect is called before retrying or exiting this attempt
                    _LOGGER.debug("WebSocket manager: Entering finally block for cleanup after attempt.")
                    # Cancel listener task explicitly if it's still somehow running
                    if listener_task and not listener_task.done():
                        _LOGGER.debug("Cancelling listener task in finally block.")
                        listener_task.cancel()
                        # Wait briefly for cancellation to propagate if needed
                        with suppress(asyncio.CancelledError):
                            await listener_task
                    await push_client.disconnect()  # disconnect handles its own listener task cancellation too
                    _LOGGER.debug("WebSocket client disconnected in finally block.")

                # --- Smart Reconnect Delay Logic ---
                _LOGGER.debug("WebSocket manager: Reached reconnect delay logic.")
                if hass.is_running and entry.state == config_entries.ConfigEntryState.LOADED:
                    session_duration = (
                        asyncio.get_running_loop().time() - connection_started_at
                        if connection_started_at is not None
                        else None
                    )
                    received_message = (
                        connection_started_at is not None
                        and coordinator.last_ws_message_time != message_time_at_connect
                    )
                    attempt, base_delay, stable = _next_websocket_retry(
                        attempt=attempt,
                        is_boot=is_boot,
                        session_duration=session_duration,
                        received_message=received_message,
                    )

                    if stable:
                        _LOGGER.info(
                            "WebSocket session was healthy (duration=%.0fs, message_received=%s); "
                            "resetting reconnect backoff.",
                            session_duration or 0,
                            received_message,
                        )

                    # Reconnect jitter spreads clients over time; it guards
                    # nothing and needs no cryptographic strength.
                    jitter = random.uniform(0, base_delay * RECONNECT_JITTER_RATIO)  # nosec B311
                    delay = base_delay + jitter

                    _LOGGER.info(
                        "WebSocket reconnect attempt %d (%s), waiting %.1fs (base=%ds)...",
                        attempt,
                        "boot" if is_boot else "runtime",
                        delay,
                        base_delay,
                    )
                    try:
                        await asyncio.sleep(delay)
                    except asyncio.CancelledError:
                        _LOGGER.info("Reconnect delay interrupted by cancellation. Exiting manager loop.")
                        break  # Exit while loop if cancelled during sleep
                else:
                    # If HA is stopping or entry unloaded, exit the loop
                    _LOGGER.info("Exiting WebSocket manager loop because hass is not running or entry is not loaded.")
                    break  # Exit while loop

        # Catch any unexpected error in the main loop logic itself (outside the inner try)
        # Also catch CancelledError here to log the final exit reason properly
        except asyncio.CancelledError:
            _LOGGER.info("WebSocket connection manager task explicitly cancelled.")
        except Exception as loop_err:
            _LOGGER.exception(
                "Unexpected error caught in WebSocket connection manager outer try block: %s",
                loop_err,
            )
        finally:
            # This finally block corresponds to the outer try
            _LOGGER.info(
                "WebSocket connection manager task function finished. hass.is_running=%s, entry.state=%s",
                hass.is_running,
                entry.state,
            )

    async def _async_start_websocket_manager(event: HAEvent | None = None) -> None:
        """Start the WebSocket manager task."""
        # Ensure the task isn't already running (e.g., if HA restarts quickly)
        # Check if entry still exists in hass.data
        entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if not entry_data or entry_data.get(WEBSOCKET_TASK_KEY):
            _LOGGER.debug("WebSocket manager task already exists or entry data missing.")
            return

        _LOGGER.debug("Creating and storing WebSocket connection manager task.")
        connection_task = hass.async_create_background_task(
            _websocket_connection_manager(),
            name=f"{DOMAIN} WebSocket Manager - {entry.entry_id}",
        )
        # Store task in the existing entry_data dictionary
        entry_data[WEBSOCKET_TASK_KEY] = connection_task

    # Schedule the WebSocket start — always deferred to avoid running during setup
    # is_running is true from the start event on, which is why it is the one to
    # ask: whoever waits for that event after it was fired waits for ever.
    if hass.is_running:
        _LOGGER.debug("Home Assistant already running, scheduling WebSocket manager via call_later.")
        deferred_ws_task = hass.async_create_task(
            _deferred_start_websocket(hass, entry, _async_start_websocket_manager),
            f"{DOMAIN} deferred WS start - {entry.entry_id}",
        )

        @callback
        def _cancel_deferred_ws_task() -> None:
            """Cancel the deferred WS start task on unload.

            Registering ``task.cancel`` directly is unsafe: it returns a bool,
            and HA awaits any non-None return from an on_unload callback,
            raising "a coroutine was expected, got True" — which fails the
            unload and leaves the entry stuck in ``failed_unload`` (every
            entity unavailable until a full HA restart). This wrapper returns
            None so unload — and therefore reload — succeeds.
            """
            deferred_ws_task.cancel()

        entry.async_on_unload(_cancel_deferred_ws_task)
        start_listener_remove = None
    else:
        _LOGGER.debug("Home Assistant starting, scheduling WebSocket manager via listener.")

        async def _start_after_ha_start(event: HAEvent) -> None:
            # The listener is spent the moment it fires. Forget its remover, or
            # unloading the entry later - any reload after a restart - asks HA
            # to remove a listener it no longer has, which HA logs at ERROR as
            # "Unable to remove unknown job listener".
            entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
            if entry_data is not None:
                entry_data[START_LISTENER_REMOVE_KEY] = None
            # Route through _deferred_start_websocket so we wait for the entry to
            # reach LOADED before starting, exactly like the already-running path.
            # Otherwise the manager could start while the entry is still
            # SETUP_IN_PROGRESS; a first failed connect then hits the
            # entry.state == LOADED guard and breaks the loop permanently,
            # leaving the integration with no WebSocket (issue #58 symptom).
            await _deferred_start_websocket(hass, entry, _async_start_websocket_manager)

        start_listener_remove = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_START, _start_after_ha_start)

    # Store the removal function for the start listener
    hass.data[DOMAIN][entry.entry_id][START_LISTENER_REMOVE_KEY] = start_listener_remove

    # Cancel WebSocket task and close relay sessions on HA shutdown
    async def _async_cancel_websocket_on_stop(event: HAEvent) -> None:
        """Cancel the WebSocket manager task and terminate relay sessions on HA stop."""
        entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        if hub := entry_data.pop(RELAY_HUB_KEY, None):
            await hub.async_shutdown("ha_stop")
        ws_task = entry_data.get(WEBSOCKET_TASK_KEY)
        if ws_task and not ws_task.done():
            _LOGGER.debug("Cancelling WebSocket manager task on HA stop.")
            ws_task.cancel()
            with suppress(asyncio.CancelledError):
                await ws_task

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_cancel_websocket_on_stop))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.info("Unloading BTicino integration entry: %s", entry.entry_id)

    # Stop the WebSocket connection manager task
    if entry_data := hass.data.get(DOMAIN, {}).get(entry.entry_id):
        websocket_task = entry_data.pop(WEBSOCKET_TASK_KEY, None)
        if websocket_task:
            _LOGGER.debug("Cancelling WebSocket manager task during unload.")
            websocket_task.cancel()
            with suppress(asyncio.CancelledError):
                await websocket_task
            _LOGGER.debug("WebSocket manager task cancelled.")

        # The manager closed the connection it was using. If it was stopped in
        # the middle of its hourly change, the new one is still open.
        if push_client := entry_data.pop(WEBSOCKET_CLIENT_KEY, None):
            await push_client.disconnect()

        entry_data.pop(ACCOUNT_KEY, None)

        # Remove the start listener if HA has not started yet. Once it has, the
        # listener has fired and _start_after_ha_start has cleared this key.
        start_listener_remove = entry_data.pop(START_LISTENER_REMOVE_KEY, None)
        if start_listener_remove:
            _LOGGER.debug("Removing HA start listener during unload.")
            try:
                start_listener_remove()
            except ValueError:
                _LOGGER.debug("Listener was already removed.")
            except Exception as exc:  # Catch other potential errors during removal
                _LOGGER.warning("Error removing start listener: %s", exc)

    # Unload platforms
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if entry_data and (hub := entry_data.pop(RELAY_HUB_KEY, None)):
        await hub.async_shutdown("unload")

    # The signaling connection goes last: the cameras just used it to hand
    # their open sessions back to the device.
    if entry_data and (signaling := entry_data.pop(SIGNALING_CLIENT_KEY, None)):
        await signaling.disconnect()

    # Clean up hass.data[DOMAIN][entry.entry_id] only if unload succeeded
    if unload_ok and DOMAIN in hass.data and entry.entry_id in hass.data[DOMAIN]:
        hass.data[DOMAIN].pop(entry.entry_id)
        _LOGGER.debug("Removed entry data for %s from hass.data", entry.entry_id)
        # If this was the last entry, remove the domain key
        if not hass.data[DOMAIN]:
            hass.data.pop(DOMAIN)
            _LOGGER.debug("Removed domain %s from hass.data", DOMAIN)

    _LOGGER.info("BTicino integration entry %s unloaded: %s", entry.entry_id, unload_ok)
    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload config entry when options change."""
    _LOGGER.info("Reloading BTicino integration entry due to options update: %s", entry.entry_id)
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up what is stored, here and in the cloud, when an entry is permanently removed."""
    fcm_store = _fcm_store(hass, entry)
    if registration := await fcm_store.async_load():
        auth_handler = AuthHandler(
            entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD], session=async_get_clientsession(hass)
        )
        try:
            await AsyncAccount(auth_handler).async_drop_push_context(registration["fcm_token"])
        except PyBticinoException as err:
            _LOGGER.warning("Home Assistant is still a phone of the Netatmo account: %s", err)
    await fcm_store.async_remove()
    await _sessions_store(hass, entry).async_remove()
    token_store = Store(hass, TOKEN_STORAGE_VERSION, f"{DOMAIN}.tokens.{entry.entry_id}")
    await token_store.async_remove()
    history_store = EventHistoryStore(hass, entry.entry_id)
    await history_store.async_load()
    await history_store.async_clear()
    _LOGGER.debug("Removed stored tokens and history for entry %s", entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Let the user delete a device the integration no longer serves.

    In a home with a Netatmo camera the camera could be taken for the bridge
    (#126). Once the real bridge is picked, the camera's device stays behind
    with the old bridge sensors. The bridge, the intercom's modules and the
    entry's own device are refused: they would only come back on the next poll.
    """
    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id) or {}
    coordinator = entry_data.get(COORDINATOR_KEY)
    if coordinator is None:
        return False
    modules = (coordinator.data or {}).get("modules", {})
    served = {coordinator.main_device_id, config_entry.entry_id} | {
        module_id for module_id, raw in modules.items() if not is_netatmo_module(raw or {})
    }
    device_ids = {identifier for domain, identifier in device_entry.identifiers if domain == DOMAIN}
    return not device_ids & served
