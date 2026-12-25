"""Tests for the BTicino Intercom coordinator WebSocket event processing."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from pybticino.exceptions import ApiError
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.bticino_intercom.const import (
    CALL_RETRANSMIT_WINDOW,
    CALL_SENSOR_TIMEOUT,
    CALL_SESSION_MAX_DURATION,
    DATA_LAST_EVENT,
    EVENT_CALL,
    EVENT_TYPE_ACCEPTED_CALL,
    EVENT_TYPE_ANSWERED_ELSEWHERE,
    EVENT_TYPE_INCOMING_CALL,
    EVENT_TYPE_MISSED_CALL,
    EVENT_TYPE_TERMINATED,
    SIGNAL_CALL_RECEIVED,
)
from custom_components.bticino_intercom.coordinator import (
    MAX_CONSECUTIVE_TRANSIENT_ERRORS,
    TOPOLOGY_REFRESH_INTERVAL,
    BticinoIntercomCoordinator,
)

from .conftest import (
    BRIDGE_MAC,
    DOORLOCK_ID,
    EXTERNAL_UNIT_2_ID,
    EXTERNAL_UNIT_ID,
    HOME_ID,
    SESSION_ID,
)

# =============================================================================
# Format A: RTC events
# =============================================================================


class TestRtcOffer:
    """Test RTC offer event processing."""

    async def test_offer_sets_active_call(self, coordinator: BticinoIntercomCoordinator, ws_rtc_offer: dict) -> None:
        """An RTC offer should store the active call state."""
        result = await coordinator._process_websocket_event(ws_rtc_offer)

        assert result is True
        assert coordinator.active_call is not None
        assert coordinator.active_call["session_id"] == SESSION_ID
        assert coordinator.active_call["module_id"] == EXTERNAL_UNIT_ID
        assert coordinator.active_call["device_id"] == BRIDGE_MAC
        assert coordinator.active_call["sdp"] is not None
        assert len(coordinator.active_call["modules"]) == 2

    async def test_offer_sets_signaling_session(
        self, coordinator: BticinoIntercomCoordinator, ws_rtc_offer: dict
    ) -> None:
        """An RTC offer should call set_session_from_push on the signaling client."""
        from unittest.mock import MagicMock

        mock_signaling = MagicMock()
        coordinator._signaling_client = mock_signaling

        await coordinator._process_websocket_event(ws_rtc_offer)

        mock_signaling.set_session_from_push.assert_called_once_with(
            session_id=SESSION_ID,
            tag_id="dgo4dB6RqEk=",
            correlation_id="1499514006757899539",
            device_id=BRIDGE_MAC,
        )

    @pytest.mark.parametrize(
        ("push_value", "expected"),
        [
            pytest.param(None, "", id="null"),
            pytest.param(..., "", id="missing"),
            pytest.param(1499514006757899539, "1499514006757899539", id="number"),
        ],
    )
    async def test_offer_passes_a_usable_correlation_id(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        push_value: object,
        expected: str,
    ) -> None:
        """A missing or null correlation id reaches pybticino as "", never as "None".

        pybticino matches the answer's ack on this id: "" tells it there is
        nothing to match, while "None" makes it wait the whole timeout for an
        ack that never comes (pybticino#32).
        """
        if push_value is ...:
            del ws_rtc_offer["extra_params"]["correlation_id"]
        else:
            ws_rtc_offer["extra_params"]["correlation_id"] = push_value
        mock_signaling = MagicMock()
        coordinator._signaling_client = mock_signaling

        await coordinator._process_websocket_event(ws_rtc_offer)

        assert mock_signaling.set_session_from_push.call_args.kwargs["correlation_id"] == expected

    async def test_offer_without_signaling_client_does_not_crash(
        self, coordinator: BticinoIntercomCoordinator, ws_rtc_offer: dict
    ) -> None:
        """An RTC offer should work fine when signaling client is None."""
        coordinator._signaling_client = None
        result = await coordinator._process_websocket_event(ws_rtc_offer)
        assert result is True
        assert coordinator.active_call is not None

    async def test_offer_updates_last_event(self, coordinator: BticinoIntercomCoordinator, ws_rtc_offer: dict) -> None:
        """An RTC offer should update last_event as incoming_call."""
        await coordinator._process_websocket_event(ws_rtc_offer)

        last = coordinator.data[DATA_LAST_EVENT]
        assert last["type"] == EVENT_TYPE_INCOMING_CALL
        assert last["module_id"] == EXTERNAL_UNIT_ID

    async def test_offer_dispatches_call_signal(
        self, coordinator: BticinoIntercomCoordinator, ws_rtc_offer: dict
    ) -> None:
        """An RTC offer should dispatch SIGNAL_CALL_RECEIVED(True) for the calling module."""
        signals = []

        def capture_signal(*args):
            signals.append(args)

        with patch(
            "custom_components.bticino_intercom.coordinator.async_dispatcher_send",
            side_effect=capture_signal,
        ):
            await coordinator._process_websocket_event(ws_rtc_offer)

        assert len(signals) == 1
        assert signals[0] == (coordinator.hass, SIGNAL_CALL_RECEIVED, True, EXTERNAL_UNIT_ID)

    async def test_offer_fires_logbook_event(
        self,
        hass: HomeAssistant,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
    ) -> None:
        """An RTC offer should fire a logbook event."""
        from custom_components.bticino_intercom.const import EVENT_LOGBOOK_INCOMING_CALL

        events = []
        hass.bus.async_listen(EVENT_LOGBOOK_INCOMING_CALL, lambda e: events.append(e))

        await coordinator._process_websocket_event(ws_rtc_offer)
        await hass.async_block_till_done()

        assert len(events) == 1
        assert events[0].data["module_id"] == EXTERNAL_UNIT_ID


class TestRtcTerminate:
    """Test RTC terminate event processing."""

    async def test_terminate_clears_active_call(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_rtc_terminate: dict,
    ) -> None:
        """A terminate after an offer should clear the active call."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        assert coordinator.active_call is not None

        result = await coordinator._process_websocket_event(ws_rtc_terminate)

        assert result is True
        assert coordinator.active_call is None

    async def test_terminate_dispatches_off_signal_from_active_call(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_rtc_terminate: dict,
    ) -> None:
        """Terminate should dispatch SIGNAL_CALL_RECEIVED(False) using module_id from active call."""
        # First process the offer to populate active_call
        await coordinator._process_websocket_event(ws_rtc_offer)

        signals = []

        def capture_signal(*args):
            signals.append(args)

        with patch(
            "custom_components.bticino_intercom.coordinator.async_dispatcher_send",
            side_effect=capture_signal,
        ):
            await coordinator._process_websocket_event(ws_rtc_terminate)

        # Should dispatch with the external unit module_id (from active_call),
        # NOT the bridge MAC (which is the device_id in the terminate event)
        assert len(signals) == 1
        assert signals[0] == (coordinator.hass, SIGNAL_CALL_RECEIVED, False, EXTERNAL_UNIT_ID)

    async def test_terminate_updates_last_event(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_rtc_terminate: dict,
    ) -> None:
        """Terminate should update last_event as terminated."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        await coordinator._process_websocket_event(ws_rtc_terminate)

        last = coordinator.data[DATA_LAST_EVENT]
        assert last["type"] == EVENT_TYPE_TERMINATED

    async def test_terminate_without_prior_offer(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_terminate: dict,
    ) -> None:
        """Terminate without a prior offer should still succeed (using device_id)."""
        result = await coordinator._process_websocket_event(ws_rtc_terminate)

        assert result is True
        assert coordinator.active_call is None
        # Last event should use the bridge MAC since no active_call was set
        last = coordinator.data[DATA_LAST_EVENT]
        assert last["type"] == EVENT_TYPE_TERMINATED
        assert last["module_id"] == BRIDGE_MAC


class TestRtcRescind:
    """Test RTC rescind event processing."""

    async def test_rescind_clears_active_call(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_rtc_rescind: dict,
    ) -> None:
        """Rescind should clear the active call."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        result = await coordinator._process_websocket_event(ws_rtc_rescind)

        assert result is True
        assert coordinator.active_call is None

    async def test_rescind_dispatches_off_signal_from_active_call(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_rtc_rescind: dict,
    ) -> None:
        """Rescind should dispatch using module_id from active_call."""
        await coordinator._process_websocket_event(ws_rtc_offer)

        signals = []

        def capture_signal(*args):
            signals.append(args)

        with patch(
            "custom_components.bticino_intercom.coordinator.async_dispatcher_send",
            side_effect=capture_signal,
        ):
            await coordinator._process_websocket_event(ws_rtc_rescind)

        assert len(signals) == 1
        assert signals[0] == (coordinator.hass, SIGNAL_CALL_RECEIVED, False, EXTERNAL_UNIT_ID)

    async def test_rescind_updates_last_event(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_rtc_rescind: dict,
    ) -> None:
        """Rescind should set last_event type to answered_elsewhere."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        await coordinator._process_websocket_event(ws_rtc_rescind)

        last = coordinator.data[DATA_LAST_EVENT]
        assert last["type"] == EVENT_TYPE_ANSWERED_ELSEWHERE


# =============================================================================
# Format B: Status events
# =============================================================================


class TestStatusIncomingCall:
    """Test BNC1-incoming_call status event processing."""

    async def test_incoming_call_stores_snapshot_urls(
        self, coordinator: BticinoIntercomCoordinator, ws_incoming_call: dict
    ) -> None:
        """incoming_call should store snapshot and vignette URLs."""
        result = await coordinator._process_websocket_event(ws_incoming_call)

        assert result is True
        last = coordinator.data[DATA_LAST_EVENT]
        assert last["type"] == EVENT_TYPE_INCOMING_CALL
        assert last["snapshot_url"] == "https://example.com/snapshot.jpg"
        assert last["vignette_url"] == "https://example.com/vignette.jpg"
        assert last["module_id"] == BRIDGE_MAC

    async def test_incoming_call_preserves_active_call(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_incoming_call: dict,
    ) -> None:
        """incoming_call should not clear the active_call set by offer."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        await coordinator._process_websocket_event(ws_incoming_call)

        # active_call should still be set from the offer
        assert coordinator.active_call is not None

    async def test_incoming_call_sets_the_session_event(
        self, coordinator: BticinoIntercomCoordinator, ws_incoming_call: dict
    ) -> None:
        """The answer path holds its unmute until this push has arrived."""
        event = coordinator.incoming_call_event(SESSION_ID)
        assert not event.is_set()

        await coordinator._process_websocket_event(ws_incoming_call)

        assert event.is_set()


class TestStatusMissedCall:
    """Test BNC1-missed_call status event processing."""

    async def test_missed_call_clears_active_call(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_missed_call: dict,
    ) -> None:
        """missed_call should clear the active call."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        result = await coordinator._process_websocket_event(ws_missed_call)

        assert result is True
        assert coordinator.active_call is None

    async def test_missed_call_dispatches_off_signal_for_calling_module(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_missed_call: dict,
    ) -> None:
        """missed_call should turn off binary sensor using module_id from active_call."""
        await coordinator._process_websocket_event(ws_rtc_offer)

        signals = []

        def capture_signal(*args):
            signals.append(args)

        with patch(
            "custom_components.bticino_intercom.coordinator.async_dispatcher_send",
            side_effect=capture_signal,
        ):
            await coordinator._process_websocket_event(ws_missed_call)

        # Should use the external unit module_id from active_call
        assert len(signals) == 1
        assert signals[0] == (coordinator.hass, SIGNAL_CALL_RECEIVED, False, EXTERNAL_UNIT_ID)

    async def test_missed_call_updates_last_event(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_missed_call: dict,
    ) -> None:
        """missed_call should set last_event type to missed_call."""
        await coordinator._process_websocket_event(ws_missed_call)

        last = coordinator.data[DATA_LAST_EVENT]
        assert last["type"] == EVENT_TYPE_MISSED_CALL
        assert last["module_id"] == BRIDGE_MAC

    async def test_missed_call_without_prior_offer_no_signal(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_missed_call: dict,
    ) -> None:
        """missed_call without a prior offer should not dispatch any signal."""
        signals = []

        def capture_signal(*args):
            signals.append(args)

        with patch(
            "custom_components.bticino_intercom.coordinator.async_dispatcher_send",
            side_effect=capture_signal,
        ):
            await coordinator._process_websocket_event(ws_missed_call)

        assert len(signals) == 0


class TestStatusAcceptedCall:
    """Test BNC1-accepted_call status event processing."""

    async def test_accepted_call_does_not_clear_active_call(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_accepted_call: dict,
    ) -> None:
        """accepted_call should NOT clear active_call (call may be active on another device)."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        await coordinator._process_websocket_event(ws_accepted_call)

        assert coordinator.active_call is not None

    async def test_accepted_call_updates_last_event(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_accepted_call: dict,
    ) -> None:
        """accepted_call should update last_event."""
        await coordinator._process_websocket_event(ws_accepted_call)

        last = coordinator.data[DATA_LAST_EVENT]
        assert last["type"] == EVENT_TYPE_ACCEPTED_CALL


# =============================================================================
# Full call sequence (integration-style)
# =============================================================================


class TestCallSequence:
    """Test realistic call sequences matching captured data."""

    async def test_offer_then_incoming_then_terminate_then_missed(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_incoming_call: dict,
        ws_rtc_terminate: dict,
        ws_missed_call: dict,
    ) -> None:
        """Simulate: offer -> incoming_call -> terminate -> missed_call."""
        # 1. Offer arrives
        await coordinator._process_websocket_event(ws_rtc_offer)
        assert coordinator.active_call is not None
        assert coordinator.data[DATA_LAST_EVENT]["type"] == EVENT_TYPE_INCOMING_CALL

        # 2. incoming_call with snapshot (overwrites last_event but keeps active_call)
        await coordinator._process_websocket_event(ws_incoming_call)
        assert coordinator.active_call is not None
        assert coordinator.data[DATA_LAST_EVENT]["snapshot_url"] == "https://example.com/snapshot.jpg"

        # 3. Terminate
        await coordinator._process_websocket_event(ws_rtc_terminate)
        assert coordinator.active_call is None
        assert coordinator.data[DATA_LAST_EVENT]["type"] == EVENT_TYPE_TERMINATED

        # 4. Missed call
        await coordinator._process_websocket_event(ws_missed_call)
        assert coordinator.data[DATA_LAST_EVENT]["type"] == EVENT_TYPE_MISSED_CALL

    async def test_offer_then_rescind_then_accepted(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_rtc_rescind: dict,
        ws_accepted_call: dict,
    ) -> None:
        """Simulate: offer -> rescind -> accepted_call (answered on another device)."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        assert coordinator.active_call is not None

        await coordinator._process_websocket_event(ws_rtc_rescind)
        assert coordinator.active_call is None
        assert coordinator.data[DATA_LAST_EVENT]["type"] == EVENT_TYPE_ANSWERED_ELSEWHERE

        await coordinator._process_websocket_event(ws_accepted_call)
        assert coordinator.data[DATA_LAST_EVENT]["type"] == EVENT_TYPE_ACCEPTED_CALL

    async def test_unknown_event_returns_false(self, coordinator: BticinoIntercomCoordinator) -> None:
        """Unknown event types should return False without changing state."""
        unknown = {
            "push_type": "BNC1-something_else",
            "extra_params": {"data": {"type": "unknown"}},
        }
        result = await coordinator._process_websocket_event(unknown)
        assert result is False


# =============================================================================
# Call session management
# =============================================================================


class TestEndCallSession:
    """Test _end_call_session behavior."""

    async def test_end_call_session_removes_entry(self, coordinator: BticinoIntercomCoordinator) -> None:
        """Session should be removed from _active_calls."""
        coordinator._active_calls["mod_x"] = {
            "started": datetime.now(UTC),
            "last_seen": datetime.now(UTC),
            "watchdog": None,
        }
        coordinator._end_call_session("mod_x", reason="terminate")
        assert "mod_x" not in coordinator._active_calls

    async def test_end_call_session_cancels_watchdog(self, coordinator: BticinoIntercomCoordinator) -> None:
        """An active watchdog task should be cancelled."""
        watchdog = AsyncMock(spec=asyncio.Task)
        watchdog.done.return_value = False
        coordinator._active_calls["mod_x"] = {
            "started": datetime.now(UTC),
            "last_seen": datetime.now(UTC),
            "watchdog": watchdog,
        }
        coordinator._end_call_session("mod_x", reason="rescind")
        watchdog.cancel.assert_called_once()

    async def test_end_call_session_noop_for_unknown_module(self, coordinator: BticinoIntercomCoordinator) -> None:
        """Ending a session for a module that has no session should not crash."""
        coordinator._end_call_session("nonexistent", reason="terminate")
        assert "nonexistent" not in coordinator._active_calls


class TestCallSessionWatchdog:
    """Test _call_session_watchdog timeout behavior."""

    async def test_watchdog_closes_on_inactivity(
        self,
        hass: HomeAssistant,
        coordinator: BticinoIntercomCoordinator,
    ) -> None:
        """Watchdog should close the session when no retransmission arrives."""
        now = datetime.now(UTC)
        coordinator._active_calls[EXTERNAL_UNIT_ID] = {
            "started": now - timedelta(seconds=5),
            "last_seen": now - timedelta(seconds=CALL_RETRANSMIT_WINDOW + 1),
            "watchdog": None,
        }
        with patch(
            "custom_components.bticino_intercom.coordinator.asyncio.sleep",
            side_effect=[None, asyncio.CancelledError],
        ):
            await coordinator._call_session_watchdog(EXTERNAL_UNIT_ID)

        assert EXTERNAL_UNIT_ID not in coordinator._active_calls

    async def test_watchdog_closes_on_hard_timeout(
        self,
        hass: HomeAssistant,
        coordinator: BticinoIntercomCoordinator,
    ) -> None:
        """Watchdog should close the session if it exceeds max duration."""
        now = datetime.now(UTC)
        coordinator._active_calls[EXTERNAL_UNIT_ID] = {
            "started": now - timedelta(seconds=CALL_SESSION_MAX_DURATION + 1),
            "last_seen": now,
            "watchdog": None,
        }
        with patch(
            "custom_components.bticino_intercom.coordinator.asyncio.sleep",
            side_effect=[None, asyncio.CancelledError],
        ):
            await coordinator._call_session_watchdog(EXTERNAL_UNIT_ID)

        assert EXTERNAL_UNIT_ID not in coordinator._active_calls

    async def test_watchdog_exits_if_session_removed_externally(
        self,
        coordinator: BticinoIntercomCoordinator,
    ) -> None:
        """Watchdog should exit cleanly if the session was already removed."""
        with patch(
            "custom_components.bticino_intercom.coordinator.asyncio.sleep",
            side_effect=[None],
        ):
            await coordinator._call_session_watchdog(EXTERNAL_UNIT_ID)


class TestCloseHistoryEvent:
    """Test _close_history_event behavior."""

    async def test_close_history_event_noop_without_history(self, coordinator: BticinoIntercomCoordinator) -> None:
        """Should not crash when history store is None."""
        coordinator.history = None
        await coordinator._close_history_event("sess-123", EVENT_TYPE_TERMINATED)

    async def test_close_history_event_noop_without_event_id(self, coordinator: BticinoIntercomCoordinator) -> None:
        """Should not crash when event_id is None."""
        coordinator.history = AsyncMock()
        await coordinator._close_history_event(None, EVENT_TYPE_TERMINATED)
        coordinator.history.async_close_call.assert_not_called()

    async def test_close_history_event_awaits_close(
        self,
        coordinator: BticinoIntercomCoordinator,
    ) -> None:
        """Should directly await async_close_call when both history and event_id are present."""
        mock_history = AsyncMock()
        coordinator.history = mock_history
        await coordinator._close_history_event("sess-123", EVENT_TYPE_TERMINATED)
        mock_history.async_close_call.assert_awaited_once_with(event_id="sess-123", event_type=EVENT_TYPE_TERMINATED)


def _polled_call(subtype: str, *, session_id: str = SESSION_ID, age: timedelta = timedelta(minutes=5)) -> dict:
    """Build a call event as returned by getevents, ``age`` before now."""
    ts = int((datetime.now(UTC) - age).timestamp())
    return {
        "type": "outdoor",
        "time": ts,
        "module_id": BRIDGE_MAC,
        "subevents": [
            {
                "type": subtype,
                "time": ts + 4,
                "session_id": session_id,
                "snapshot": {"url": "https://example.com/snap.jpg", "expires_at": ts + 86400},
                "vignette": {"url": "https://example.com/vig.jpg", "expires_at": ts + 86400},
            }
        ],
    }


class TestBackfillHistory:
    """Calls the push never delivered are recorded from polled events (#99)."""

    @pytest.fixture
    def history(self, coordinator: BticinoIntercomCoordinator) -> MagicMock:
        """Install a mock history store that holds no events."""
        mock_history = MagicMock()
        mock_history.get_event.return_value = None
        mock_history.async_record_call = AsyncMock()
        mock_history.async_close_call = AsyncMock()
        coordinator.history = mock_history
        return mock_history

    async def test_records_and_closes_missed_push(
        self, coordinator: BticinoIntercomCoordinator, history: MagicMock
    ) -> None:
        """A call the push never delivered is recorded with its images and closed as answered."""
        event = _polled_call(EVENT_TYPE_ACCEPTED_CALL)
        await coordinator._backfill_history([event], {BRIDGE_MAC: {"name": "Classe 100X16E"}})

        history.async_record_call.assert_awaited_once_with(
            event_id=SESSION_ID,
            module_id=BRIDGE_MAC,
            module_name="Classe 100X16E",
            snapshot_url="https://example.com/snap.jpg",
            vignette_url="https://example.com/vig.jpg",
            event_timestamp=event["time"],
        )
        history.async_close_call.assert_awaited_once_with(
            event_id=SESSION_ID,
            event_type=EVENT_TYPE_ANSWERED_ELSEWHERE,
            ended_at=event["time"] + 4,
        )

    async def test_missed_call_closes_as_terminated(
        self, coordinator: BticinoIntercomCoordinator, history: MagicMock
    ) -> None:
        """A missed call is closed as terminated, not answered."""
        await coordinator._backfill_history([_polled_call(EVENT_TYPE_MISSED_CALL)], {})

        assert history.async_close_call.await_args.kwargs["event_type"] == EVENT_TYPE_TERMINATED

    async def test_skips_call_already_recorded_by_push(
        self, coordinator: BticinoIntercomCoordinator, history: MagicMock
    ) -> None:
        """A call the push already recorded is not recorded twice."""
        history.get_event.return_value = {"event_id": SESSION_ID}
        await coordinator._backfill_history([_polled_call(EVENT_TYPE_ACCEPTED_CALL)], {})

        history.async_record_call.assert_not_awaited()
        history.async_close_call.assert_not_awaited()

    async def test_skips_in_progress_and_non_call_events(
        self, coordinator: BticinoIntercomCoordinator, history: MagicMock
    ) -> None:
        """Calls still ringing (the push may yet arrive) and non-call events are left alone."""
        events = [
            _polled_call(EVENT_TYPE_INCOMING_CALL),
            {"type": "connection", "time": int(datetime.now(UTC).timestamp()), "module_id": BRIDGE_MAC},
        ]
        await coordinator._backfill_history(events, {})

        history.async_record_call.assert_not_awaited()

    async def test_skips_calls_older_than_retention(
        self, coordinator: BticinoIntercomCoordinator, history: MagicMock
    ) -> None:
        """Calls outside the retention window are not downloaded only to be purged."""
        await coordinator._backfill_history([_polled_call(EVENT_TYPE_ACCEPTED_CALL, age=timedelta(days=31))], {})

        history.async_record_call.assert_not_awaited()

    async def test_noop_without_history(self, coordinator: BticinoIntercomCoordinator) -> None:
        """Should not crash when history is disabled."""
        coordinator.history = None
        await coordinator._backfill_history([_polled_call(EVENT_TYPE_ACCEPTED_CALL)], {})


class TestUpdateLastEvent:
    """Test _update_last_event does not reuse stale subevents."""

    async def test_does_not_reuse_stale_subevents(
        self, coordinator: BticinoIntercomCoordinator, ws_rtc_offer: dict
    ) -> None:
        """RTC events without subevents must not inherit expired URLs from prior events."""
        stale_subevents = [{"time": 123, "snapshot": {"url": "https://expired.example.com"}}]
        coordinator.data[DATA_LAST_EVENT] = {
            "type": EVENT_TYPE_INCOMING_CALL,
            "subevents": stale_subevents,
        }
        coordinator._update_last_event(
            EVENT_TYPE_TERMINATED,
            EXTERNAL_UNIT_ID,
            "Citofono",
            ws_rtc_offer,
            ws_rtc_offer["extra_params"],
        )
        assert coordinator.data[DATA_LAST_EVENT]["subevents"] is None
        assert coordinator.data[DATA_LAST_EVENT]["type"] == EVENT_TYPE_TERMINATED


# =============================================================================
# bticino_intercom_call event emission
# =============================================================================


class TestCallEventEmission:
    """Test bticino_intercom_call event emission."""

    async def test_rtc_offer_fires_ring_event(self, hass, coordinator, ws_rtc_offer):
        """RTC offer should fire a ring event with type=ring."""
        events = async_capture_events(hass, "bticino_intercom_call")

        await coordinator._process_websocket_event(ws_rtc_offer)
        await hass.async_block_till_done()

        ring_events = [e for e in events if e.data.get("type") == "ring"]
        assert len(ring_events) >= 1
        data = ring_events[0].data
        assert data["type"] == "ring"
        assert data["session_id"] is not None
        assert data["module_id"] is not None
        assert data["entry_id"] == coordinator.entry.entry_id
        assert "camera_entity_id" in data

    async def test_rtc_rescind_fires_end_event(self, hass, coordinator, ws_rtc_offer, ws_rtc_rescind):
        """RTC rescind should fire an end event with reason=rescind."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        await hass.async_block_till_done()

        events = async_capture_events(hass, "bticino_intercom_call")
        await coordinator._process_websocket_event(ws_rtc_rescind)
        await hass.async_block_till_done()

        end_events = [e for e in events if e.data.get("type") == "end"]
        assert len(end_events) == 1
        assert end_events[0].data["reason"] == "rescind"

    async def test_rtc_terminate_fires_end_event(self, hass, coordinator, ws_rtc_offer, ws_rtc_terminate):
        """RTC terminate should fire an end event with reason=terminate."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        await hass.async_block_till_done()

        events = async_capture_events(hass, "bticino_intercom_call")
        await coordinator._process_websocket_event(ws_rtc_terminate)
        await hass.async_block_till_done()

        end_events = [e for e in events if e.data.get("type") == "end"]
        assert len(end_events) == 1
        assert end_events[0].data["reason"] == "terminate"

    async def test_status_incoming_call_fires_ring_with_images(self, hass, coordinator, ws_rtc_offer, ws_incoming_call):
        """Status incoming_call should fire a ring event with image URLs."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        await hass.async_block_till_done()

        events = async_capture_events(hass, "bticino_intercom_call")
        await coordinator._process_websocket_event(ws_incoming_call)
        await hass.async_block_till_done()

        ring_events = [e for e in events if e.data.get("type") == "ring"]
        assert len(ring_events) >= 1
        last_ring = ring_events[-1]
        assert last_ring.data.get("snapshot_url") is not None
        assert last_ring.data.get("vignette_url") is not None

    async def test_timeout_fires_end_event(self, hass, coordinator, ws_rtc_offer):
        """Binary sensor timeout should fire an end event with reason=timeout."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        await hass.async_block_till_done()

        events = async_capture_events(hass, "bticino_intercom_call")
        coordinator.fire_call_timeout(EXTERNAL_UNIT_ID)
        await hass.async_block_till_done()

        end_events = [e for e in events if e.data.get("type") == "end"]
        assert len(end_events) == 1
        assert end_events[0].data["reason"] == "timeout"
        # active_call should be cleared after timeout
        assert coordinator.active_call is None


class TestRtcTerminateDedup:
    """Regression tests for issue #56 — duplicate RTC terminate/rescind
    pushes from Netatmo (broadcast to every push receiver with the same
    session_id) must not each trigger an API refresh, or we hit 429."""

    async def test_duplicate_terminates_trigger_single_refresh(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_rtc_terminate: dict,
    ) -> None:
        """6 duplicate terminates for the same session must call async_request_refresh once."""
        # Process the offer first (sets active_call); mock refresh during setup
        # so we don't count the offer's own refresh.
        with patch.object(coordinator, "async_request_refresh", new=AsyncMock()):
            await coordinator._handle_websocket_message(ws_rtc_offer)

        # Now: 6 identical terminate messages arrive (push retransmits)
        with patch.object(coordinator, "async_request_refresh", new=AsyncMock()) as mock_refresh:
            for _ in range(6):
                await coordinator._handle_websocket_message(ws_rtc_terminate)

        assert mock_refresh.call_count == 1, (
            f"Expected 1 refresh (first terminate only), got {mock_refresh.call_count}. "
            "This is the 429 cascade from issue #56."
        )

    async def test_duplicate_rescinds_trigger_single_refresh(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_rtc_rescind: dict,
    ) -> None:
        """6 duplicate rescinds for the same session must call async_request_refresh once."""
        with patch.object(coordinator, "async_request_refresh", new=AsyncMock()):
            await coordinator._handle_websocket_message(ws_rtc_offer)

        with patch.object(coordinator, "async_request_refresh", new=AsyncMock()) as mock_refresh:
            for _ in range(6):
                await coordinator._handle_websocket_message(ws_rtc_rescind)

        assert mock_refresh.call_count == 1


class TestOfferCopies:
    """An offer arrives as several pushes, each with its own ``tag_id``, and
    each of them once more for every Subscribe on the push socket: 45 copies
    of one ring on 2026-11-16. Only the first copy is the call."""

    @staticmethod
    def _copies(offer: dict, count: int) -> list[dict]:
        return [{**offer, "extra_params": {**offer["extra_params"], "tag_id": f"tag-{n}"}} for n in range(count)]

    async def test_copies_keep_the_first_offer(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Copies change neither the call nor the signaling session, nor log the call again."""
        signaling = MagicMock()
        coordinator._signaling_client = signaling

        with caplog.at_level(logging.INFO, logger="custom_components.bticino_intercom.coordinator"):
            results = [await coordinator._process_websocket_event(copy) for copy in self._copies(ws_rtc_offer, 9)]

        assert results == [True] + [False] * 8
        assert coordinator.active_call["tag_id"] == "tag-0"
        signaling.set_session_from_push.assert_called_once()
        assert signaling.set_session_from_push.call_args.kwargs["tag_id"] == "tag-0"
        assert caplog.text.count("Incoming call (RTC offer)") == 1

    async def test_a_copy_after_the_call_ended_does_not_ring_again(
        self,
        hass: HomeAssistant,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_rtc_rescind: dict,
    ) -> None:
        """A copy that comes in after the rescind belongs to the call that just ended."""
        events = async_capture_events(hass, EVENT_CALL)

        await coordinator._process_websocket_event(ws_rtc_offer)
        await coordinator._process_websocket_event(ws_rtc_rescind)
        late_copy = self._copies(ws_rtc_offer, 2)[1]
        assert await coordinator._process_websocket_event(late_copy) is False
        await hass.async_block_till_done()

        assert [event.data["type"] for event in events] == ["ring", "end"]
        assert coordinator.active_call is None


class TestStatusPushAfterTheCallEnded:
    """On 2026-11-16 a ring answered on the monitor sent the rescind first and
    the accepted_call 0.5 s later. By then the call was over, and with two
    external units the push logged a warning that it could not tell which one
    rang."""

    async def test_accepted_call_after_rescind_does_not_warn(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_rtc_rescind: dict,
        ws_accepted_call: dict,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The rescind has closed the call; the accepted_call is still recorded."""
        ws_accepted_call["extra_params"]["session_id"] = SESSION_ID
        await coordinator._process_websocket_event(ws_rtc_offer)
        await coordinator._process_websocket_event(ws_rtc_rescind)

        with caplog.at_level(logging.WARNING, logger="custom_components.bticino_intercom.coordinator"):
            assert await coordinator._process_websocket_event(ws_accepted_call) is True

        assert "cannot tell which one rang" not in caplog.text
        assert coordinator.data[DATA_LAST_EVENT]["type"] == EVENT_TYPE_ACCEPTED_CALL

    async def test_missed_call_after_terminate_does_not_warn(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_rtc_terminate: dict,
        ws_missed_call: dict,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The same holds for a missed_call after the terminate."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        await coordinator._process_websocket_event(ws_rtc_terminate)

        with caplog.at_level(logging.WARNING, logger="custom_components.bticino_intercom.coordinator"):
            assert await coordinator._process_websocket_event(ws_missed_call) is True

        assert "cannot tell which one rang" not in caplog.text
        assert coordinator.data[DATA_LAST_EVENT]["type"] == EVENT_TYPE_MISSED_CALL


class TestStatusPushDedup:
    """Regression tests for #106: a single ring can arrive as dozens of
    identical ``incoming_call`` pushes, one for every Subscribe sent on the
    push socket. Each copy used to fire its own ``ring`` event (one
    notification per copy) and its own API refresh (429)."""

    @pytest.fixture(autouse=True)
    def _single_external_unit(self, coordinator: BticinoIntercomCoordinator) -> None:
        """With one unit a status push is attributed to it, as on #106's C100X."""
        del coordinator.data["modules"][EXTERNAL_UNIT_2_ID]

    async def test_duplicate_incoming_calls_fire_one_ring(
        self,
        hass: HomeAssistant,
        coordinator: BticinoIntercomCoordinator,
        ws_incoming_call: dict,
    ) -> None:
        """Copies of the same incoming_call push announce the ring once."""
        events = async_capture_events(hass, "bticino_intercom_call")
        with patch.object(coordinator, "async_request_refresh", new=AsyncMock()) as mock_refresh:
            for _ in range(6):
                await coordinator._handle_websocket_message(ws_incoming_call)
        await hass.async_block_till_done()

        assert len([e for e in events if e.data.get("type") == "ring"]) == 1
        assert mock_refresh.call_count == 1

    async def test_duplicate_missed_calls_are_processed_once(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_missed_call: dict,
    ) -> None:
        """The same holds for the pushes that end a call."""
        with patch.object(coordinator, "async_request_refresh", new=AsyncMock()) as mock_refresh:
            for _ in range(6):
                await coordinator._handle_websocket_message(ws_missed_call)

        assert mock_refresh.call_count == 1

    async def test_a_new_call_is_not_taken_for_a_duplicate(
        self,
        hass: HomeAssistant,
        coordinator: BticinoIntercomCoordinator,
        ws_incoming_call: dict,
    ) -> None:
        """Dedup is per call: a second ring with its own session still fires."""
        second_call = {
            **ws_incoming_call,
            "extra_params": {**ws_incoming_call["extra_params"], "session_id": "another-session"},
        }
        events = async_capture_events(hass, "bticino_intercom_call")
        with patch.object(coordinator, "async_request_refresh", new=AsyncMock()):
            await coordinator._handle_websocket_message(ws_incoming_call)
            await coordinator._handle_websocket_message(second_call)
        await hass.async_block_till_done()

        assert len([e for e in events if e.data.get("type") == "ring"]) == 2

    async def test_a_burst_of_pushes_polls_the_api_once(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_incoming_call: dict,
    ) -> None:
        """Distinct pushes in a burst share HA's refresh debounce.

        Applying the push with ``async_set_updated_data`` cancelled the
        debouncer, so every push started its own immediate refresh.
        """
        update = AsyncMock(return_value=coordinator.data)
        with patch.object(coordinator, "_async_update_data", new=update):
            for n in range(5):
                push = {
                    **ws_incoming_call,
                    "extra_params": {**ws_incoming_call["extra_params"], "session_id": f"burst-{n}"},
                }
                await coordinator._handle_websocket_message(push)
            coordinator._debounced_refresh.async_cancel()

        assert update.await_count == 1


def _from_home(push: dict, home_id: str | None) -> dict:
    """Return a copy of push addressed to home_id (or with no home_id at all)."""
    extra = {k: v for k, v in push["extra_params"].items() if k != "home_id"}
    if home_id is not None:
        extra["home_id"] = home_id
    return {**push, "extra_params": extra}


class TestPushesFromAnotherHome:
    """Regression tests for #95: the push WebSocket is per account, so with two
    homes on one account each config entry also receives the other home's
    pushes. They were processed as this home's own: the other intercom's
    snapshot became this one's last picture, and its ring rang this unit."""

    @pytest.fixture(autouse=True)
    def _single_external_unit(self, coordinator: BticinoIntercomCoordinator) -> None:
        """One unit, so a status push would otherwise be attributed to it."""
        del coordinator.data["modules"][EXTERNAL_UNIT_2_ID]

    async def test_status_push_for_another_home_is_ignored(
        self,
        hass: HomeAssistant,
        coordinator: BticinoIntercomCoordinator,
        ws_incoming_call: dict,
    ) -> None:
        """Another home's ring updates nothing and fires nothing here."""
        events = async_capture_events(hass, "bticino_intercom_call")

        result = await coordinator._process_websocket_event(_from_home(ws_incoming_call, "other-home"))
        await hass.async_block_till_done()

        assert result is False
        assert coordinator.data["last_event"] == {}
        assert events == []

    async def test_rtc_offer_for_another_home_is_ignored(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
    ) -> None:
        """Another home's offer must not become this entry's active call."""
        result = await coordinator._process_websocket_event(_from_home(ws_rtc_offer, "other-home"))

        assert result is False
        assert coordinator.active_call is None

    async def test_push_without_home_id_is_still_processed(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_incoming_call: dict,
    ) -> None:
        """A push that does not say which home it is for is not dropped."""
        result = await coordinator._process_websocket_event(_from_home(ws_incoming_call, None))

        assert result is True
        assert coordinator.data["last_event"]["snapshot_url"] == "https://example.com/snapshot.jpg"


# =============================================================================
# Transient error tracking (consecutive API failures)
# =============================================================================


class TestTransientErrorTracking:
    """Isolated transient errors return stale data; sustained failures must
    raise UpdateFailed so entities are properly marked unavailable."""

    async def test_isolated_transient_error_returns_stale_data(self, coordinator: BticinoIntercomCoordinator) -> None:
        """A single transient error keeps last known data (no UpdateFailed)."""
        coordinator.account.async_update_topology.side_effect = ApiError(500, "Server down")

        result = await coordinator._async_update_data()

        assert result is coordinator.data
        assert coordinator._consecutive_transient_errors == 1

    async def test_consecutive_transient_errors_raise_update_failed(
        self, coordinator: BticinoIntercomCoordinator
    ) -> None:
        """After MAX_CONSECUTIVE_TRANSIENT_ERRORS failures, UpdateFailed is raised."""
        coordinator.account.async_update_topology.side_effect = ApiError(500, "Server down")

        # The first N-1 failures degrade gracefully to stale data
        for _ in range(MAX_CONSECUTIVE_TRANSIENT_ERRORS - 1):
            result = await coordinator._async_update_data()
            assert result is coordinator.data

        # The Nth consecutive failure must surface as UpdateFailed
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    async def test_success_resets_transient_error_counter(
        self, coordinator: BticinoIntercomCoordinator, mock_account: AsyncMock
    ) -> None:
        """A successful update resets the counter, re-arming graceful degradation."""
        coordinator.account = mock_account

        # Two failures bring the counter to the brink
        mock_account.async_update_topology.side_effect = ApiError(500, "Server down")
        for _ in range(MAX_CONSECUTIVE_TRANSIENT_ERRORS - 1):
            await coordinator._async_update_data()
        assert coordinator._consecutive_transient_errors == MAX_CONSECUTIVE_TRANSIENT_ERRORS - 1

        # A successful update resets the counter
        mock_account.async_update_topology.side_effect = None
        await coordinator._async_update_data()
        assert coordinator._consecutive_transient_errors == 0

        # The next failure degrades gracefully again instead of raising. The
        # topology is fresh after the success, so make this poll fetch it.
        coordinator._topology_fetched_at = None
        mock_account.async_update_topology.side_effect = ApiError(500, "Server down")
        result = await coordinator._async_update_data()
        assert result is coordinator.data
        assert coordinator._consecutive_transient_errors == 1

    async def test_transient_error_without_previous_data_raises(self, coordinator: BticinoIntercomCoordinator) -> None:
        """With no previous data to fall back on, even one failure raises."""
        coordinator.data = {}
        coordinator.account.async_update_topology.side_effect = ApiError(500, "Server down")

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()


# =============================================================================
# Empty topology handling (issue #68)
# =============================================================================


class TestEmptyTopology:
    """An empty topology from the cloud must never be reported as success:
    returning empty data lets platform setup run with zero modules and
    cleanup_orphaned_entities then permanently deletes registered entities."""

    async def test_empty_homes_without_previous_data_raises(self, coordinator: BticinoIntercomCoordinator) -> None:
        """At first refresh (no previous data), empty homes must raise UpdateFailed."""
        coordinator.data = {"homes": {}, "modules": {}, "last_event": {}, "events_history": {}}
        coordinator.account.homes = {}

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    async def test_empty_homes_with_previous_data_returns_stale(self, coordinator: BticinoIntercomCoordinator) -> None:
        """A single empty-topology response keeps last known data."""
        coordinator.account.homes = {}

        result = await coordinator._async_update_data()

        assert result is coordinator.data
        assert coordinator._consecutive_transient_errors == 1

    async def test_sustained_empty_homes_raise_update_failed(self, coordinator: BticinoIntercomCoordinator) -> None:
        """Repeated empty-topology responses eventually surface as UpdateFailed."""
        coordinator.account.homes = {}

        for _ in range(MAX_CONSECUTIVE_TRANSIENT_ERRORS - 1):
            result = await coordinator._async_update_data()
            assert result is coordinator.data

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()


# =============================================================================
# Partial topology carry-forward
# =============================================================================


def _make_home(modules_by_id: dict) -> object:
    """Build a mock home object with the given modules.

    modules_by_id maps module_id -> raw_data dict. Returns an object exposing
    ``raw_data`` and ``modules`` (a list of objects with ``id``/``raw_data``),
    matching what pybticino's AsyncAccount.homes[home_id] provides.
    """
    from unittest.mock import MagicMock

    modules = [MagicMock(id=mid, raw_data=data) for mid, data in modules_by_id.items()]
    return MagicMock(id=HOME_ID, name="Test Home", raw_data={"name": "Test Home", "id": HOME_ID}, modules=modules)


def _arm_topology(coordinator: BticinoIntercomCoordinator, modules_by_id: dict) -> None:
    """Point the coordinator's account at a topology containing exactly these modules."""
    acct = coordinator.account
    acct.homes = {HOME_ID: _make_home(modules_by_id)}
    acct.async_update_topology = AsyncMock()
    acct.async_get_home_status = AsyncMock(return_value={"body": {"home": {"modules": []}}})
    acct.async_get_events = AsyncMock(return_value={"body": {"home": {"events": []}}})


class TestPartialTopologyCarryForward:
    """A partial topology response must not strand a known module as unavailable."""

    async def test_missing_leaf_module_is_carried_forward(
        self, coordinator: BticinoIntercomCoordinator, mock_modules_data: dict
    ) -> None:
        """If the lock module is absent from a topology poll, keep its last-known data."""
        # Seed previous data with the full module set (as a prior good poll would).
        coordinator.data = {"homes": {}, "modules": dict(mock_modules_data), "last_event": {}, "events_history": {}}

        # This topology response is missing the doorlock module (bridge still present).
        partial = {mid: data for mid, data in mock_modules_data.items() if mid != DOORLOCK_ID}
        _arm_topology(coordinator, partial)

        result = await coordinator._async_update_data()

        # The lock must survive so its entity stays available with last state.
        assert DOORLOCK_ID in result["modules"]
        assert result["modules"][DOORLOCK_ID]["reachable"] is True

    async def test_missing_bridge_is_carried_forward_without_failing(
        self, coordinator: BticinoIntercomCoordinator, mock_modules_data: dict
    ) -> None:
        """A partial topology missing even the bridge must not raise UpdateFailed."""
        coordinator.data = {"homes": {}, "modules": dict(mock_modules_data), "last_event": {}, "events_history": {}}
        coordinator._main_device_id = BRIDGE_MAC

        # Only a leaf module comes back; the bridge is absent this round.
        partial = {EXTERNAL_UNIT_ID: mock_modules_data[EXTERNAL_UNIT_ID]}
        _arm_topology(coordinator, partial)

        result = await coordinator._async_update_data()

        assert BRIDGE_MAC in result["modules"]
        assert coordinator.main_device_id == BRIDGE_MAC

    async def test_full_topology_has_no_regression(
        self, coordinator: BticinoIntercomCoordinator, mock_modules_data: dict
    ) -> None:
        """A complete topology returns every module exactly as before."""
        coordinator.data = {"homes": {}, "modules": {}, "last_event": {}, "events_history": {}}
        _arm_topology(coordinator, mock_modules_data)

        result = await coordinator._async_update_data()

        assert set(result["modules"]) == set(mock_modules_data)

    async def test_first_update_without_bridge_still_fails(
        self, coordinator: BticinoIntercomCoordinator, mock_modules_data: dict
    ) -> None:
        """With no previous data, a topology lacking a bridge must still raise."""
        coordinator.data = {"homes": {}, "modules": {}, "last_event": {}, "events_history": {}}
        coordinator._main_device_id = None

        # Only a non-bridge leaf module, nothing to carry forward.
        _arm_topology(coordinator, {EXTERNAL_UNIT_ID: mock_modules_data[EXTERNAL_UNIT_ID]})

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()


NETATMO_CAMERA_MAC = "70:ee:50:12:34:56"


def _netatmo_camera(module_type: str = "NOC") -> dict:
    """A Netatmo camera in the same home: its id is a MAC address too."""
    return {"id": NETATMO_CAMERA_MAC, "type": module_type, "name": "Garden", "wifi_strength": 40}


_SMOKE_DETECTORS = {
    mac: {"id": mac, "type": "NSD", "name": f"Smoke detector {mac[-1]}", "firmware_revision": 205}
    for mac in ("70:ee:50:aa:00:01", "70:ee:50:aa:00:02", "70:ee:50:aa:00:03")
}


class TestBridgeSelection:
    """The bridge is the intercom's, even when a Netatmo camera comes first (#126, #135)."""

    async def test_camera_listed_first_is_not_the_bridge(
        self, coordinator: BticinoIntercomCoordinator, mock_modules_data: dict
    ) -> None:
        """A NOC before the intercom in the topology must not become the bridge."""
        coordinator.data = {"homes": {}, "modules": {}, "last_event": {}, "events_history": {}}
        coordinator._main_device_id = None
        _arm_topology(coordinator, {NETATMO_CAMERA_MAC: _netatmo_camera(), **mock_modules_data})

        await coordinator._async_update_data()

        assert coordinator.main_device_id == BRIDGE_MAC

    async def test_voice_only_intercom_after_an_indoor_camera(
        self, coordinator: BticinoIntercomCoordinator, mock_modules_data: dict
    ) -> None:
        """With no external unit, the lock still names the bridge."""
        coordinator.data = {"homes": {}, "modules": {}, "last_event": {}, "events_history": {}}
        coordinator._main_device_id = None
        voice_only = {mid: data for mid, data in mock_modules_data.items() if data["type"] != "BNEU"}
        _arm_topology(coordinator, {NETATMO_CAMERA_MAC: _netatmo_camera("NACamera"), **voice_only})

        await coordinator._async_update_data()

        assert coordinator.main_device_id == BRIDGE_MAC

    async def test_intercom_bridge_without_listed_modules(
        self, coordinator: BticinoIntercomCoordinator, mock_modules_data: dict
    ) -> None:
        """A BTicino bridge that no module names still wins over a Netatmo camera."""
        coordinator.data = {"homes": {}, "modules": {}, "last_event": {}, "events_history": {}}
        coordinator._main_device_id = None
        _arm_topology(coordinator, {NETATMO_CAMERA_MAC: _netatmo_camera(), BRIDGE_MAC: mock_modules_data[BRIDGE_MAC]})

        await coordinator._async_update_data()

        assert coordinator.main_device_id == BRIDGE_MAC

    async def test_missing_bridge_is_carried_forward_past_a_camera(
        self, coordinator: BticinoIntercomCoordinator, mock_modules_data: dict
    ) -> None:
        """A partial topology without the bridge keeps it, even with a camera in the home."""
        coordinator.data = {
            "homes": {},
            "modules": {NETATMO_CAMERA_MAC: _netatmo_camera(), **mock_modules_data},
            "last_event": {},
            "events_history": {},
        }
        coordinator._main_device_id = BRIDGE_MAC
        _arm_topology(
            coordinator,
            {NETATMO_CAMERA_MAC: _netatmo_camera(), EXTERNAL_UNIT_ID: mock_modules_data[EXTERNAL_UNIT_ID]},
        )

        await coordinator._async_update_data()

        assert coordinator.main_device_id == BRIDGE_MAC

    async def test_smoke_detectors_listed_first_are_not_the_bridge(
        self, coordinator: BticinoIntercomCoordinator, mock_modules_data: dict
    ) -> None:
        """Netatmo smoke detectors have MAC ids too, and are not the bridge (#149)."""
        coordinator.data = {"homes": {}, "modules": {}, "last_event": {}, "events_history": {}}
        coordinator._main_device_id = None
        _arm_topology(coordinator, {**_SMOKE_DETECTORS, NETATMO_CAMERA_MAC: _netatmo_camera(), **mock_modules_data})

        await coordinator._async_update_data()

        assert coordinator.main_device_id == BRIDGE_MAC

    async def test_bridge_and_netatmo_modules_missing_together_keep_the_bridge(
        self, coordinator: BticinoIntercomCoordinator, mock_modules_data: dict
    ) -> None:
        """A partial topology without any MAC module must not promote a smoke detector (#149)."""
        coordinator.data = {
            "homes": {},
            "modules": {**mock_modules_data, **_SMOKE_DETECTORS},
            "last_event": {},
            "events_history": {},
        }
        coordinator._main_device_id = BRIDGE_MAC
        _arm_topology(coordinator, {EXTERNAL_UNIT_ID: mock_modules_data[EXTERNAL_UNIT_ID]})

        await coordinator._async_update_data()

        assert coordinator.main_device_id == BRIDGE_MAC

    async def test_home_with_only_a_mac_module_keeps_working(self, coordinator: BticinoIntercomCoordinator) -> None:
        """Without any intercom module, the first MAC module is still used, as before."""
        coordinator.data = {"homes": {}, "modules": {}, "last_event": {}, "events_history": {}}
        coordinator._main_device_id = None
        _arm_topology(coordinator, {NETATMO_CAMERA_MAC: _netatmo_camera()})

        await coordinator._async_update_data()

        assert coordinator.main_device_id == NETATMO_CAMERA_MAC


# =============================================================================
# Status pushes without a preceding RTC offer (issues #67, #58)
# =============================================================================


class TestAnsweredCallRingTimeout:
    """The ring timer must not end a call that has been answered (#72).

    The call binary_sensor's 30 s timer fires ``end`` with ``reason=timeout``,
    and the card hangs up on it. That is right for a ring nobody picks up, but
    an answered call lasts longer than the ring: its end comes from the device
    (``terminate``) or from whoever hangs up.
    """

    @staticmethod
    def _end_events(events: list) -> list:
        return [e for e in events if e.data.get("type") == "end"]

    async def test_timeout_after_accepted_call_fires_no_end_event(
        self, hass, coordinator, ws_rtc_offer, ws_accepted_call
    ) -> None:
        await coordinator._process_websocket_event(ws_rtc_offer)
        await coordinator._process_websocket_event(ws_accepted_call)
        await hass.async_block_till_done()

        events = async_capture_events(hass, EVENT_CALL)
        coordinator.fire_call_timeout(EXTERNAL_UNIT_ID)
        await hass.async_block_till_done()

        assert self._end_events(events) == []
        # the device's terminate still needs the session id to end the call
        assert coordinator.active_call is not None

    async def test_timeout_after_home_assistant_answered_fires_no_end_event(
        self, hass, coordinator, ws_rtc_offer
    ) -> None:
        await coordinator._process_websocket_event(ws_rtc_offer)
        coordinator.mark_call_answered(EXTERNAL_UNIT_ID)
        await hass.async_block_till_done()

        events = async_capture_events(hass, EVENT_CALL)
        coordinator.fire_call_timeout(EXTERNAL_UNIT_ID)
        await hass.async_block_till_done()

        assert self._end_events(events) == []

    async def test_accepted_call_stops_the_ringing_sensor(self, coordinator, ws_rtc_offer, ws_accepted_call) -> None:
        """The sensor means "ringing": once the call is picked up it turns off."""
        await coordinator._process_websocket_event(ws_rtc_offer)

        signals = []
        with patch(
            "custom_components.bticino_intercom.coordinator.async_dispatcher_send",
            side_effect=lambda *args: signals.append(args),
        ):
            await coordinator._process_websocket_event(ws_accepted_call)

        assert (False, EXTERNAL_UNIT_ID) in [(args[2], args[3]) for args in signals]

    async def test_status_only_ring_accepted_fires_no_end_on_timeout(
        self, hass, coordinator, ws_incoming_call, ws_accepted_call
    ) -> None:
        """BDIY rings arrive as incoming_call alone, with no RTC offer."""
        del coordinator.data["modules"][EXTERNAL_UNIT_2_ID]
        await coordinator._process_websocket_event(ws_incoming_call)
        await coordinator._process_websocket_event(ws_accepted_call)
        await hass.async_block_till_done()

        events = async_capture_events(hass, EVENT_CALL)
        coordinator.fire_call_timeout(EXTERNAL_UNIT_ID)
        await hass.async_block_till_done()

        assert self._end_events(events) == []

    async def test_next_ring_after_an_answered_call_times_out_again(
        self, hass, coordinator, ws_rtc_offer, ws_rtc_terminate
    ) -> None:
        """Answering one call must not keep the next, unanswered one ringing."""
        next_ring = {**ws_rtc_offer, "extra_params": {**ws_rtc_offer["extra_params"], "session_id": "next-ring"}}
        await coordinator._process_websocket_event(ws_rtc_offer)
        coordinator.mark_call_answered(EXTERNAL_UNIT_ID)
        await coordinator._process_websocket_event(ws_rtc_terminate)
        await coordinator._process_websocket_event(next_ring)
        await hass.async_block_till_done()

        events = async_capture_events(hass, EVENT_CALL)
        coordinator.fire_call_timeout(EXTERNAL_UNIT_ID)
        await hass.async_block_till_done()

        end_events = self._end_events(events)
        assert len(end_events) == 1
        assert end_events[0].data["reason"] == "timeout"


def _with_session(push: dict, session_id: str, module_id: str | None = None) -> dict:
    """Return a copy of a push for another session, and another unit when given."""
    copy = deepcopy(push)
    copy["extra_params"]["session_id"] = session_id
    if module_id:
        copy["extra_params"]["data"]["session_description"]["module_id"] = module_id
    return copy


class TestOverlappingCalls:
    """The end of one call must not end another one that is still ringing."""

    @pytest.mark.parametrize("ending", ["ws_rtc_terminate", "ws_rtc_rescind", "ws_missed_call"])
    async def test_late_end_of_a_replaced_ring_keeps_the_new_one(
        self, hass, coordinator, ws_rtc_offer, request, ending
    ) -> None:
        """Somebody rings twice: the end of the first ring comes during the second."""
        await coordinator._process_websocket_event(_with_session(ws_rtc_offer, "first"))
        await coordinator._process_websocket_event(_with_session(ws_rtc_offer, "second"))
        events = async_capture_events(hass, EVENT_CALL)
        signals = []
        with patch(
            "custom_components.bticino_intercom.coordinator.async_dispatcher_send",
            side_effect=lambda *args: signals.append(args),
        ):
            await coordinator._process_websocket_event(_with_session(request.getfixturevalue(ending), "first"))
        await hass.async_block_till_done()

        assert coordinator.active_call["session_id"] == "second"
        assert signals == []
        assert events == []

    async def test_a_replaced_ring_ends_once(self, hass, coordinator, ws_rtc_offer) -> None:
        """An automation waiting for the first ring to end is told that it did."""
        events = async_capture_events(hass, EVENT_CALL)
        await coordinator._process_websocket_event(_with_session(ws_rtc_offer, "first"))
        await coordinator._process_websocket_event(_with_session(ws_rtc_offer, "second"))
        await hass.async_block_till_done()

        assert [(e.data["type"], e.data["session_id"], e.data.get("reason")) for e in events] == [
            ("ring", "first", None),
            ("end", "first", "new_call"),
            ("ring", "second", None),
        ]

    async def test_ringing_again_during_a_conversation_does_not_end_it(self, hass, coordinator, ws_rtc_offer) -> None:
        """The card hangs up on the end event of the call it answered."""
        await coordinator._process_websocket_event(_with_session(ws_rtc_offer, "first"))
        coordinator.mark_call_answered(EXTERNAL_UNIT_ID)
        events = async_capture_events(hass, EVENT_CALL)
        await coordinator._process_websocket_event(_with_session(ws_rtc_offer, "second"))
        await hass.async_block_till_done()

        assert [(e.data["type"], e.data["session_id"]) for e in events] == [("ring", "second")]

    @pytest.mark.parametrize("ending", ["ws_rtc_terminate", "ws_rtc_rescind", "ws_missed_call"])
    async def test_two_entrances_end_separately(self, hass, coordinator, ws_rtc_offer, request, ending) -> None:
        """Each end turns off the entrance its session belongs to."""
        await coordinator._process_websocket_event(_with_session(ws_rtc_offer, "front"))
        await coordinator._process_websocket_event(_with_session(ws_rtc_offer, "back", EXTERNAL_UNIT_2_ID))
        events = async_capture_events(hass, EVENT_CALL)

        await coordinator._process_websocket_event(_with_session(request.getfixturevalue(ending), "front"))
        await hass.async_block_till_done()
        assert coordinator.active_call["session_id"] == "back"

        await coordinator._process_websocket_event(_with_session(request.getfixturevalue(ending), "back"))
        await hass.async_block_till_done()
        assert coordinator.active_call is None

        assert [(e.data["type"], e.data["module_id"], e.data["session_id"]) for e in events] == [
            ("end", EXTERNAL_UNIT_ID, "front"),
            ("end", EXTERNAL_UNIT_2_ID, "back"),
        ]


class TestCallsThatNobodyEnds:
    """A call whose end never arrives must not stay active."""

    @staticmethod
    async def _expire(coordinator: BticinoIntercomCoordinator, freezer, seconds: float) -> None:
        """Let the watchdog wake up once after the given time."""
        coordinator._active_calls[EXTERNAL_UNIT_ID]["watchdog"].cancel()
        freezer.tick(timedelta(seconds=seconds))
        with (
            patch(
                "custom_components.bticino_intercom.coordinator.asyncio.sleep",
                side_effect=asyncio.CancelledError,
            ),
            contextlib.suppress(asyncio.CancelledError),
        ):
            await coordinator._call_session_watchdog(EXTERNAL_UNIT_ID)
        await coordinator.hass.async_block_till_done()

    async def test_the_ring_is_over_after_the_watchdog(self, hass, coordinator, ws_rtc_offer, freezer) -> None:
        """Otherwise the next live view would answer a call that is long gone."""
        coordinator.history = MagicMock(async_record_call=AsyncMock(), async_close_call=AsyncMock())
        await coordinator._process_websocket_event(ws_rtc_offer)
        events = async_capture_events(hass, EVENT_CALL)

        await self._expire(coordinator, freezer, CALL_RETRANSMIT_WINDOW + 1)

        assert coordinator.active_call is None
        assert [(e.data["type"], e.data["reason"]) for e in events] == [("end", "timeout")]
        coordinator.history.async_close_call.assert_awaited_once_with(
            event_id=SESSION_ID, event_type=EVENT_TYPE_TERMINATED
        )

    async def test_the_watchdog_waits_for_the_ring_to_finish(self, coordinator, ws_rtc_offer, freezer) -> None:
        """A ring lasts about 30 s, and its offer may come only once."""
        await coordinator._process_websocket_event(ws_rtc_offer)

        await self._expire(coordinator, freezer, CALL_SENSOR_TIMEOUT)

        assert coordinator.active_call is not None

    async def test_an_answered_call_has_a_limit_too(self, hass, coordinator, ws_rtc_offer, freezer) -> None:
        """Its terminate can get lost as well, but a conversation may be long."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        coordinator.mark_call_answered(EXTERNAL_UNIT_ID)

        await self._expire(coordinator, freezer, CALL_RETRANSMIT_WINDOW + 1)
        assert coordinator.active_call is not None

        await self._expire(coordinator, freezer, CALL_SESSION_MAX_DURATION)
        assert coordinator.active_call is None

    async def test_the_watchdog_of_a_real_offer_keeps_running(self, coordinator, ws_rtc_offer) -> None:
        """The task starts at once: it must already find the session it watches."""
        await coordinator._process_websocket_event(ws_rtc_offer)

        assert not coordinator._active_calls[EXTERNAL_UNIT_ID]["watchdog"].done()


class TestMissedCallEnd:
    """A missed call fires ``end`` once, whatever comes first."""

    @staticmethod
    def _ends(events: list) -> list[tuple]:
        return [(e.data["session_id"], e.data["reason"]) for e in events if e.data["type"] == "end"]

    async def test_status_only_ring(self, hass, coordinator, ws_incoming_call, ws_missed_call) -> None:
        """EasyKit and Classe 300 EOS send no terminate for these."""
        del coordinator.data["modules"][EXTERNAL_UNIT_2_ID]
        events = async_capture_events(hass, EVENT_CALL)
        await coordinator._process_websocket_event(ws_incoming_call)
        await coordinator._process_websocket_event(ws_missed_call)
        await hass.async_block_till_done()

        assert self._ends(events) == [(SESSION_ID, "missed_call")]

    @pytest.mark.parametrize(
        ("order", "reason"),
        [
            (("ws_missed_call", "ws_rtc_terminate"), "missed_call"),
            (("ws_rtc_terminate", "ws_missed_call"), "terminate"),
        ],
    )
    async def test_with_a_terminate(self, hass, coordinator, ws_rtc_offer, request, order, reason) -> None:
        events = async_capture_events(hass, EVENT_CALL)
        await coordinator._process_websocket_event(ws_rtc_offer)
        for push in order:
            await coordinator._process_websocket_event(request.getfixturevalue(push))
        await hass.async_block_till_done()

        assert self._ends(events) == [(SESSION_ID, reason)]
        assert not coordinator._active_calls


class TestStatusPushWithoutRtcOffer:
    """Bridges that never send an RTC offer must still drive the call entities.

    BDIY and BNCX report ``incoming_call`` and nothing else, so ``_active_call``
    stays empty. The dispatch used to be guarded on it, which left
    binary_sensor and event silent while only the sensor updated — exactly the
    recorder evidence in #67.
    """

    @staticmethod
    def _single_external_unit(coordinator: BticinoIntercomCoordinator) -> None:
        """Drop the fixture's second unit so the calling module is unambiguous."""
        del coordinator.data["modules"][EXTERNAL_UNIT_2_ID]

    async def test_incoming_call_dispatches_on_signal_for_the_only_external_unit(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_incoming_call: dict,
    ) -> None:
        """With one external unit and no active call, the signal still fires."""
        self._single_external_unit(coordinator)
        assert coordinator._active_call is None

        signals = []
        with patch(
            "custom_components.bticino_intercom.coordinator.async_dispatcher_send",
            side_effect=lambda *args: signals.append(args),
        ):
            await coordinator._process_websocket_event(ws_incoming_call)

        assert (True, EXTERNAL_UNIT_ID) in [(args[2], args[3]) for args in signals]

    async def test_missed_call_dispatches_off_signal_for_the_only_external_unit(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_missed_call: dict,
    ) -> None:
        """The turn-off path resolves the unit the same way."""
        self._single_external_unit(coordinator)

        signals = []
        with patch(
            "custom_components.bticino_intercom.coordinator.async_dispatcher_send",
            side_effect=lambda *args: signals.append(args),
        ):
            await coordinator._process_websocket_event(ws_missed_call)

        assert (False, EXTERNAL_UNIT_ID) in [(args[2], args[3]) for args in signals]

    async def test_easykit_module_without_a_variant_still_resolves(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_incoming_call: dict,
    ) -> None:
        """EasyKit reports a module `type` and no `variant` at all.

        Resolving on the raw variant string made this fallback a silent no-op on
        exactly the BDIY hardware it was written for (#72), so it goes through
        get_module_subtype, which falls back to the type.
        """
        modules = coordinator.data["modules"]
        del modules[EXTERNAL_UNIT_2_ID]
        modules[EXTERNAL_UNIT_ID] = {
            "id": EXTERNAL_UNIT_ID,
            "type": "BNEU",
            "name": "EasyKit panel",
            "reachable": True,
        }
        assert "variant" not in modules[EXTERNAL_UNIT_ID]

        signals = []
        with patch(
            "custom_components.bticino_intercom.coordinator.async_dispatcher_send",
            side_effect=lambda *args: signals.append(args),
        ):
            await coordinator._process_websocket_event(ws_incoming_call)

        assert (True, EXTERNAL_UNIT_ID) in [(args[2], args[3]) for args in signals]

    async def test_several_external_units_dispatch_nothing(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_incoming_call: dict,
    ) -> None:
        """Nothing in the push says which unit rang, so guess nothing."""
        assert coordinator._active_call is None

        signals = []
        with patch(
            "custom_components.bticino_intercom.coordinator.async_dispatcher_send",
            side_effect=lambda *args: signals.append(args),
        ):
            await coordinator._process_websocket_event(ws_incoming_call)

        assert signals == []

    async def test_active_call_wins_and_is_not_re_announced(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_incoming_call: dict,
    ) -> None:
        """When an offer did arrive it stays authoritative for attribution.

        It has already dispatched the signal, so the push must not send it
        again — that would only restart the binary_sensor's auto-off timer.
        """
        self._single_external_unit(coordinator)
        coordinator._active_call = {"module_id": DOORLOCK_ID, "session_id": SESSION_ID}

        signals = []
        events = []
        coordinator.hass.bus.async_listen(EVENT_CALL, lambda event: events.append(event.data))
        with patch(
            "custom_components.bticino_intercom.coordinator.async_dispatcher_send",
            side_effect=lambda *args: signals.append(args),
        ):
            await coordinator._process_websocket_event(ws_incoming_call)
        await coordinator.hass.async_block_till_done()

        assert signals == []
        assert [event["module_id"] for event in events] == [DOORLOCK_ID]


class TestTopologyRefresh:
    """The topology barely changes, so it is fetched once an hour, not on every poll (#134)."""

    async def test_polls_within_the_hour_reuse_the_topology(
        self, coordinator: BticinoIntercomCoordinator, mock_modules_data: dict
    ) -> None:
        """Two polls in a row fetch the topology once, and the status and events each time."""
        coordinator.data = {"homes": {}, "modules": {}, "last_event": {}, "events_history": {}}
        _arm_topology(coordinator, mock_modules_data)

        await coordinator._async_update_data()
        await coordinator._async_update_data()

        assert coordinator.account.async_update_topology.await_count == 1
        assert coordinator.account.async_get_home_status.await_count == 2
        assert coordinator.account.async_get_events.await_count == 2

    async def test_the_topology_is_fetched_again_after_an_hour(
        self, coordinator: BticinoIntercomCoordinator, mock_modules_data: dict
    ) -> None:
        coordinator.data = {"homes": {}, "modules": {}, "last_event": {}, "events_history": {}}
        _arm_topology(coordinator, mock_modules_data)
        await coordinator._async_update_data()

        coordinator._topology_fetched_at -= TOPOLOGY_REFRESH_INTERVAL
        await coordinator._async_update_data()

        assert coordinator.account.async_update_topology.await_count == 2

    async def test_a_failed_topology_is_fetched_again_on_the_next_poll(
        self, coordinator: BticinoIntercomCoordinator, mock_modules_data: dict
    ) -> None:
        coordinator.data = {"homes": {}, "modules": dict(mock_modules_data), "last_event": {}, "events_history": {}}
        _arm_topology(coordinator, mock_modules_data)
        coordinator.account.async_update_topology.side_effect = [ApiError(500, "Server down"), None]

        await coordinator._async_update_data()
        await coordinator._async_update_data()

        assert coordinator.account.async_update_topology.await_count == 2
