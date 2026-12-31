"""Tests for the BTicino Intercom coordinator WebSocket event processing."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from pybticino.exceptions import ApiError
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.bticino_intercom.const import (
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
    set_call,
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

    async def test_rescind_followed_by_copy_of_offer_does_not_ring(
        self,
        coordinator: BticinoIntercomCoordinator,
        ws_rtc_offer: dict,
        ws_rtc_rescind: dict,
    ) -> None:
        """After FCM cancels a queued offer and delivers its rescind, a later copy of the offer must not ring."""
        assert await coordinator._process_websocket_event(ws_rtc_rescind) is True
        assert coordinator.data[DATA_LAST_EVENT]["type"] == EVENT_TYPE_ANSWERED_ELSEWHERE

        call_events = async_capture_events(coordinator.hass, EVENT_CALL)
        with patch("custom_components.bticino_intercom.coordinator.async_dispatcher_send") as send_signal:
            assert await coordinator._process_websocket_event(ws_rtc_offer) is False
        await coordinator.hass.async_block_till_done()

        assert coordinator.active_call is None
        assert call_events == []
        send_signal.assert_not_called()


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
        await coordinator.hass.async_block_till_done()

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
        await coordinator.hass.async_block_till_done()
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

    async def test_missed_call_closes_as_missed(
        self, coordinator: BticinoIntercomCoordinator, history: MagicMock
    ) -> None:
        """A missed call is recorded as the push would have recorded it."""
        await coordinator._backfill_history([_polled_call(EVENT_TYPE_MISSED_CALL)], {})

        assert history.async_close_call.await_args.kwargs["event_type"] == EVENT_TYPE_MISSED_CALL

    async def test_skips_call_already_recorded_by_push(
        self, coordinator: BticinoIntercomCoordinator, history: MagicMock
    ) -> None:
        """A call the push already recorded is not recorded twice."""
        history.get_event.return_value = {"event_id": SESSION_ID, "ended_at": 1}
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

    async def test_a_recorded_call_gets_the_photo_it_lacks(
        self, coordinator: BticinoIntercomCoordinator, history: MagicMock
    ) -> None:
        """Its download failed when the push came. How the call went is known already."""
        history.get_event.return_value = {"event_id": SESSION_ID, "ended_at": 1}
        history.has_photo.return_value = False
        await coordinator._backfill_history([_polled_call(EVENT_TYPE_MISSED_CALL)], {})

        assert history.async_record_call.await_args.kwargs["snapshot_url"] == "https://example.com/snap.jpg"
        history.async_close_call.assert_not_awaited()

    async def test_a_call_cut_off_by_a_restart_gets_its_outcome(
        self, coordinator: BticinoIntercomCoordinator, history: MagicMock
    ) -> None:
        """Nobody was there to see how it ended, and the cloud knows."""
        history.get_event.return_value = {"event_id": SESSION_ID, "ended_at": None}
        event = _polled_call(EVENT_TYPE_ACCEPTED_CALL)
        await coordinator._backfill_history([event], {})

        history.async_close_call.assert_awaited_once_with(
            event_id=SESSION_ID, event_type=EVENT_TYPE_ANSWERED_ELSEWHERE, ended_at=event["time"] + 4
        )

    async def test_a_call_still_going_on_is_not_closed_by_a_poll(
        self, coordinator: BticinoIntercomCoordinator, history: MagicMock, ws_rtc_offer: dict
    ) -> None:
        await coordinator._process_websocket_event(ws_rtc_offer)
        history.async_close_call.reset_mock()
        history.get_event.return_value = {"event_id": SESSION_ID, "ended_at": None}
        await coordinator._backfill_history([_polled_call(EVENT_TYPE_ACCEPTED_CALL)], {})

        history.async_close_call.assert_not_awaited()

    async def test_an_expired_photo_is_not_asked_for(
        self, coordinator: BticinoIntercomCoordinator, history: MagicMock
    ) -> None:
        history.get_event.return_value = {"event_id": SESSION_ID, "ended_at": 1}
        history.has_photo.return_value = False
        await coordinator._backfill_history([_polled_call(EVENT_TYPE_MISSED_CALL, age=timedelta(days=2))], {})

        history.async_record_call.assert_not_awaited()

    async def test_the_photo_can_be_on_the_ring(
        self, coordinator: BticinoIntercomCoordinator, history: MagicMock
    ) -> None:
        """The last step of a call may come without the pictures taken when it rang."""
        call = _polled_call(EVENT_TYPE_INCOMING_CALL)
        [ring] = call["subevents"]
        call["subevents"].append({"type": EVENT_TYPE_MISSED_CALL, "time": ring["time"] + 30, "session_id": SESSION_ID})
        await coordinator._backfill_history([call], {})

        recorded = history.async_record_call.await_args.kwargs
        assert recorded["snapshot_url"] == "https://example.com/snap.jpg"
        assert recorded["vignette_url"] == "https://example.com/vig.jpg"

    async def test_calls_beyond_the_limit_are_not_brought_back(
        self, hass: HomeAssistant, coordinator: BticinoIntercomCoordinator, history: MagicMock
    ) -> None:
        """The retention deletes them once a day, and each poll would record them again."""
        hass.config_entries.async_update_entry(coordinator.entry, options={"history_max_events": 1})
        calls = [
            _polled_call(EVENT_TYPE_MISSED_CALL, session_id=f"{hours} hours ago", age=timedelta(hours=hours))
            for hours in (3, 1, 2)
        ]
        await coordinator._backfill_history(calls, {})

        assert [call.kwargs["event_id"] for call in history.async_record_call.await_args_list] == ["1 hours ago"]

    async def test_noop_without_history(self, coordinator: BticinoIntercomCoordinator) -> None:
        """Should not crash when history is disabled."""
        coordinator.history = None
        await coordinator._backfill_history([_polled_call(EVENT_TYPE_ACCEPTED_CALL)], {})


class TestUpdateLastEvent:
    """Test _update_last_event does not reuse stale subevents."""

    async def test_does_not_reuse_stale_subevents(self, coordinator: BticinoIntercomCoordinator) -> None:
        """RTC events without subevents must not inherit expired URLs from prior events."""
        stale_subevents = [{"time": 123, "snapshot": {"url": "https://expired.example.com"}}]
        coordinator.data[DATA_LAST_EVENT] = {
            "type": EVENT_TYPE_INCOMING_CALL,
            "subevents": stale_subevents,
        }
        coordinator._update_last_event(EVENT_TYPE_TERMINATED, EXTERNAL_UNIT_ID, SESSION_ID)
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

    async def test_status_incoming_call_fires_snapshot_with_images(
        self, hass, coordinator, ws_rtc_offer, ws_incoming_call
    ):
        """Status incoming_call should tell where the visitor's photo is."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        await hass.async_block_till_done()

        events = async_capture_events(hass, "bticino_intercom_call")
        await coordinator._process_websocket_event(ws_incoming_call)
        await hass.async_block_till_done()

        assert [e.data["type"] for e in events] == ["snapshot"]
        assert events[0].data["snapshot_url"] is not None
        assert events[0].data["vignette_url"] is not None

    async def test_timeout_fires_end_event(self, hass, coordinator, ws_rtc_offer):
        """Binary sensor timeout should fire an end event with reason=timeout."""
        await coordinator._process_websocket_event(ws_rtc_offer)
        await hass.async_block_till_done()

        events = async_capture_events(hass, "bticino_intercom_call")
        coordinator.end_ring(coordinator.active_call)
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
        hass: HomeAssistant,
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
            await hass.async_block_till_done()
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
    returning empty data lets platform setup run with zero modules, and the
    user is left with no entities until the next reload."""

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

    The 30 s ring timer fires ``end`` with ``reason=timeout``,
    and the card hangs up on it. That is right for a ring nobody picks up, but
    an answered call lasts longer than the ring: its end comes from the device
    (``terminate``) or from whoever hangs up.
    """

    @staticmethod
    def _end_events(events: list) -> list:
        return [e for e in events if e.data.get("type") == "end"]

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

    async def test_next_ring_after_an_answered_call_times_out_again(
        self, hass, coordinator, ws_rtc_offer, ws_rtc_terminate
    ) -> None:
        """Answering one call must not keep the next, unanswered one ringing."""
        next_ring = {**ws_rtc_offer, "extra_params": {**ws_rtc_offer["extra_params"], "session_id": "next-ring"}}
        await coordinator._process_websocket_event(ws_rtc_offer)
        coordinator.mark_call_answered(SESSION_ID)
        await coordinator._process_websocket_event(ws_rtc_terminate)
        await coordinator._process_websocket_event(next_ring)
        await hass.async_block_till_done()

        events = async_capture_events(hass, EVENT_CALL)
        coordinator.end_ring(coordinator.active_call)
        await hass.async_block_till_done()

        end_events = self._end_events(events)
        assert len(end_events) == 1
        assert end_events[0].data["reason"] == "timeout"


class TestStatusPushWithoutRtcOffer:
    """Bridges that never send an RTC offer must still drive the call entities.

    BDIY and BNCX report ``incoming_call`` and nothing else, so no
    offer opens the call. The dispatch used to be guarded on it, which left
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
        assert coordinator.active_call is None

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
        ws_incoming_call: dict,
        ws_missed_call: dict,
    ) -> None:
        """The missed_call names no unit: the one that rang stops ringing."""
        self._single_external_unit(coordinator)
        await coordinator._process_websocket_event(ws_incoming_call)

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
        assert coordinator.active_call is None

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
        set_call(coordinator, {"module_id": DOORLOCK_ID, "session_id": SESSION_ID})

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
