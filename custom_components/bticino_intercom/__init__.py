"""The BTicino integration."""

import asyncio
import logging
import random
from contextlib import suppress

import voluptuous as vol
import websockets  # Import websockets for exception handling
from homeassistant import (
    config_entries,
)  # Needed for config_entries.ConfigEntryNotReady
from homeassistant.config_entries import ConfigEntry  # Needed for type hints
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    # CONF_CLIENT_ID, # Keep commented out
    # CONF_CLIENT_SECRET, # Keep commented out
    EVENT_HOMEASSISTANT_START,
    EVENT_HOMEASSISTANT_STOP,
    STATE_ON,
)
from homeassistant.core import (
    CoreState,  # Re-add CoreState for check
    HomeAssistant,
    ServiceCall,
    callback,
)
from homeassistant.core import (
    Event as HAEvent,  # Re-add HAEvent type hint
)
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from pybticino import AsyncAccount, AuthHandler, WebsocketClient
from pybticino.exceptions import ApiError, AuthError, PyBticinoException

from .auth import async_with_auth_retry
from .const import (
    DOMAIN,
    ENV_FCM_API_KEY,
    OPT_FCM_API_KEY,
    PLATFORMS,
    SUBTYPE_EXTERNAL_UNIT,
    TOKEN_STORAGE_VERSION,
)
from .coordinator import BticinoIntercomCoordinator, is_netatmo_module
from .fcm import BticinoFcmReceiver, async_drop_fcm_registration
from .history import EventHistoryStore, get_history_options
from .media_source import BticinoHistoryImageView
from .signaling_compat import BticinoSignalingClient as SignalingClient
from .utils import get_module_subtype
from .websocket_api import async_register_websocket_api

_LOGGER = logging.getLogger(__name__)

BOOT_RETRY_DELAYS = [5, 10, 30, 30, 30, 60]  # Backoff al boot
RUNTIME_RETRY_DELAYS = [5, 15, 30, 60, 120]  # Backoff durante vita normale
MAX_CONSECUTIVE_WS_FAILURES = 5  # Force config entry reload after this many consecutive failures
WS_STABLE_CONNECTION_SECONDS = 300  # A shorter connection still counts as a failed retry
RECONNECT_JITTER_RATIO = 0.2  # Avoid reconnecting every client at the same instant
PUSH_CONNECTION_REFRESH_INTERVAL = 3600  # Move pushes to a new connection with a fresh token every hour
WEBSOCKET_TASK_KEY = "websocket_connection_task"
WEBSOCKET_CLIENT_KEY = "websocket_client"
FCM_TASK_KEY = "fcm_connection_task"
FCM_RECEIVER_KEY = "fcm_receiver"
CAMERAS_KEY = "cameras"
SIGNALING_CLIENT_KEY = "signaling_client"
ACCOUNT_KEY = "account"
COORDINATOR_KEY = "coordinator"
START_LISTENER_REMOVE_KEY = "start_listener_remove"
HISTORY_KEY = "history"
HISTORY_VIEW_FLAG = f"{DOMAIN}_history_view_registered"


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
        await async_with_auth_retry(hass, entry, auth_handler, fresh.connect)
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
        await async_with_auth_retry(hass, entry, auth_handler, auth_handler.get_access_token)
    except (ApiError, AuthError) as err:
        _LOGGER.error("Client error during authentication: %s", err)
        raise ConfigEntryNotReady from err

    account = AsyncAccount(auth_handler)

    # Create the signaling client for WebRTC (lazy-connected on first use)
    signaling_client = SignalingClient(auth_handler=auth_handler)

    # Create the coordinator, passing signaling_client so it can wire
    # push-offer sessions for answer-mode WebRTC
    coordinator = BticinoIntercomCoordinator(
        hass, entry, account, None, signaling_client=signaling_client
    )  # Pass None for websocket initially

    # Now create the websocket client, passing the coordinator's handler
    websocket_client = _create_push_client(auth_handler, coordinator)
    coordinator.websocket_client = websocket_client

    # Native Android FCM receiver for bridges that deliver *-rtc offers only over FCM
    # (EasyKit BDIY, Classe 300 EOS BNCX, and Classe 100X16E BNC1 hw 200 / fw 2.03.11).
    fcm_receiver = BticinoFcmReceiver(
        hass=hass,
        entry=entry,
        auth_handler=auth_handler,
        message_callback=coordinator._handle_websocket_message,
    )

    # Prepare event history store (images + metadata on disk).
    history_enabled, retention_days, max_events = get_history_options(entry.options)
    history_store: EventHistoryStore | None = None
    if history_enabled:
        history_store = EventHistoryStore(hass, entry.entry_id)
        await history_store.async_load()
        await history_store.async_apply_retention(
            retention_days=retention_days,
            max_events=max_events,
        )
        coordinator.history = history_store

    # Store everything in hass.data
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        COORDINATOR_KEY: coordinator,
        WEBSOCKET_CLIENT_KEY: websocket_client,
        FCM_RECEIVER_KEY: fcm_receiver,
        CAMERAS_KEY: {},
        SIGNALING_CLIENT_KEY: signaling_client,
        ACCOUNT_KEY: account,
        HISTORY_KEY: history_store,
    }

    # Register the HTTP view once per HA instance.
    if not hass.data.get(HISTORY_VIEW_FLAG):
        hass.http.register_view(BticinoHistoryImageView())
        hass.data[HISTORY_VIEW_FLAG] = True

    # Serve the call log as data, for cards that want to show it.
    async_register_websocket_api(hass)

    # Fetch initial data using the coordinator's standard method
    try:
        await coordinator.async_config_entry_first_refresh()
    except config_entries.ConfigEntryNotReady:
        # Let the coordinator raise ConfigEntryNotReady if fetch fails
        raise
    except (ApiError, PyBticinoException, AuthError) as err:
        # Catch specific library errors during first refresh if needed,
        # but UpdateFailed raised by _async_update_data should trigger ConfigEntryNotReady
        _LOGGER.error("Error during first coordinator refresh: %s", err)
        # AuthError is already handled above and raises ConfigEntryAuthFailed
        raise ConfigEntryNotReady(f"Failed to fetch initial data: {err}") from err

    # Forward the setup to platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Add the update listener
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    # Register debug service when integration logger is at DEBUG level.
    # Protected by HA authentication — requires a valid access token.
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

        hass.services.async_register(
            DOMAIN,
            "inject_test_event",
            _inject_test_event,
            schema=vol.Schema(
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
        """Reject the active incoming call."""
        entry_id = call.data.get("entry_id")
        if not entry_id:
            entry_id = next(iter(hass.data.get(DOMAIN, {})), None)
        if not entry_id or entry_id not in hass.data.get(DOMAIN, {}):
            _LOGGER.warning("reject_call: no valid entry_id found")
            return
        entry_data = hass.data[DOMAIN][entry_id]
        coord = entry_data[COORDINATOR_KEY]
        sig = entry_data[SIGNALING_CLIENT_KEY]

        active_call = coord.active_call or {}
        if active_call:
            module_id = active_call.get("module_id") or coord._resolve_calling_module()
            if module_id is None:
                return
            ring_session_id = active_call.get("session_id")
        else:
            # A ring with no RTC offer: the call sensor that is on names the
            # unit, which the push itself does not when there are several.
            registry = er.async_get(hass)
            for module_id in coord.data.get("modules", {}):
                sensor_id = registry.async_get_entity_id("binary_sensor", DOMAIN, f"{entry_id}_call_{module_id}")
                sensor = hass.states.get(sensor_id) if sensor_id else None
                if sensor is not None and sensor.state == STATE_ON:
                    break
            else:
                _LOGGER.debug("reject_call: no active call to reject")
                return
            ring_session_id = (sensor.attributes.get("ringing") or {}).get("session_id")
        session_id = active_call.get("session_id")
        if session_id:
            # Name the call's own session: without an id the signaling client
            # falls back to its most recent one, which may be a live view.
            try:
                await sig.ensure_ready()
                sig.set_session_from_push(
                    session_id=session_id,
                    tag_id=active_call.get("tag_id", ""),
                    correlation_id=""
                    if active_call.get("correlation_id") is None
                    else str(active_call.get("correlation_id")),
                    device_id=active_call.get("device_id"),
                )
                await sig.send_terminate(session_id=session_id)
            except Exception:
                _LOGGER.exception("reject_call: failed to send terminate")
                return
        else:
            _LOGGER.debug("reject_call: the call has no signaling session, nothing to terminate")
        coord._mark_session_closed(ring_session_id)
        coord._fire_call_event("end", module_id, reason="rejected", session_id=ring_session_id)
        coord._active_call = None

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
                    await async_with_auth_retry(hass, entry, auth_handler, push_client.connect)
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

                    # After too many consecutive failures, force a full
                    # config entry reload to reset all state cleanly.
                    if not is_boot and attempt >= MAX_CONSECUTIVE_WS_FAILURES:
                        _LOGGER.error(
                            "WebSocket failed %d consecutive times, forcing config entry reload.",
                            attempt,
                        )
                        hass.config_entries.async_schedule_reload(entry.entry_id)
                        break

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

        if not entry_data.get(FCM_TASK_KEY):
            if fcm_receiver.enabled:
                fcm_task = hass.async_create_background_task(
                    fcm_receiver.run_forever(),
                    name=f"{DOMAIN} FCM Receiver - {entry.entry_id}",
                )
                entry_data[FCM_TASK_KEY] = fcm_task
            else:
                _LOGGER.info(
                    "Native Android FCM receiver disabled: configure '%s' in integration options "
                    "or set %s to enable FCM *-rtc push reception.",
                    OPT_FCM_API_KEY,
                    ENV_FCM_API_KEY,
                )

    # Schedule the WebSocket start — always deferred to avoid running during setup
    if hass.state == CoreState.running:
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

    # Cancel WebSocket and FCM tasks on HA shutdown to prevent blocking
    async def _async_cancel_websocket_on_stop(event: HAEvent) -> None:
        """Cancel the WebSocket and FCM manager tasks when HA is stopping."""
        entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        for task_key in (WEBSOCKET_TASK_KEY, FCM_TASK_KEY):
            task = entry_data.get(task_key)
            if task and not task.done():
                _LOGGER.debug("Cancelling %s on HA stop.", task_key)
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_cancel_websocket_on_stop))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.info("Unloading BTicino integration entry: %s", entry.entry_id)

    # Stop the WebSocket and FCM connection manager tasks
    if entry_data := hass.data.get(DOMAIN, {}).get(entry.entry_id):
        for task_key in (WEBSOCKET_TASK_KEY, FCM_TASK_KEY):
            task = entry_data.pop(task_key, None)
            if task:
                _LOGGER.debug("Cancelling %s during unload.", task_key)
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                _LOGGER.debug("%s cancelled.", task_key)

        # Clean up websocket/fcm clients (disconnect is handled by task cancellation finally)
        entry_data.pop(WEBSOCKET_CLIENT_KEY, None)
        entry_data.pop(FCM_RECEIVER_KEY, None)
        entry_data.pop(CAMERAS_KEY, None)

        # Clean up signaling client
        signaling = entry_data.pop(SIGNALING_CLIENT_KEY, None)
        if signaling and signaling.is_connected:
            await signaling.disconnect()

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

    # Clean up hass.data[DOMAIN][entry.entry_id] only if unload succeeded
    if unload_ok and DOMAIN in hass.data and entry.entry_id in hass.data[DOMAIN]:
        removed = hass.data[DOMAIN].pop(entry.entry_id)
        history_store: EventHistoryStore | None = removed.get(HISTORY_KEY)
        if history_store is not None:
            await history_store.async_unload()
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
    """Clean up stored tokens, FCM registration, and history when permanently removed."""
    token_store = Store(hass, TOKEN_STORAGE_VERSION, f"{DOMAIN}.tokens.{entry.entry_id}")
    saved_tokens = await token_store.async_load()
    auth_handler: AuthHandler | None = None
    if entry.data.get(CONF_USERNAME) and entry.data.get(CONF_PASSWORD):
        auth_handler = AuthHandler(
            username=entry.data[CONF_USERNAME],
            password=entry.data[CONF_PASSWORD],
            session=async_get_clientsession(hass),
        )
        if isinstance(saved_tokens, dict) and saved_tokens.get("access_token") and saved_tokens.get("refresh_token"):
            auth_handler.set_tokens(
                access_token=saved_tokens["access_token"],
                refresh_token=saved_tokens["refresh_token"],
                expires_at=saved_tokens.get("expires_at"),
            )
    await async_drop_fcm_registration(hass, entry, auth_handler)
    await token_store.async_remove()
    history_store = EventHistoryStore(hass, entry.entry_id)
    await history_store.async_load()
    await history_store.async_clear()
    _LOGGER.debug("Removed stored tokens, FCM context, and history for entry %s", entry.entry_id)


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
