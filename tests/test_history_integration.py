"""End-to-end wiring tests: coordinator → history store."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.bticino_intercom.const import DOMAIN
from custom_components.bticino_intercom.history import EventHistoryStore

from .conftest import BRIDGE_MAC, EXT_UNIT_MODULE_ID, HOME_ID, _setup_integration


async def test_incoming_call_push_calls_history_record(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """An ``incoming_call`` push should call async_record_call with the right args."""
    coordinator = hass.data[DOMAIN][mock_setup_entry.entry_id]["coordinator"]
    assert coordinator.history is not None

    mock_record = AsyncMock(return_value={"event_id": "sess-xyz"})
    coordinator.history.async_record_call = mock_record

    updated = await coordinator._process_websocket_event(
        {
            "push_type": "BNC1-incoming_call",
            "extra_params": {
                "event_type": "incoming_call",
                "device_id": EXT_UNIT_MODULE_ID,
                "session_id": "sess-xyz",
                "snapshot_url": "https://azure.example/snap.jpg",
                "vignette_url": "https://azure.example/vig.jpg",
            },
        }
    )
    await hass.async_block_till_done()

    assert updated is True
    mock_record.assert_awaited_once()
    call_kwargs = mock_record.call_args.kwargs
    assert call_kwargs["event_id"] == "sess-xyz"
    assert call_kwargs["module_id"] == EXT_UNIT_MODULE_ID
    assert call_kwargs["snapshot_url"] == "https://azure.example/snap.jpg"
    assert call_kwargs["vignette_url"] == "https://azure.example/vig.jpg"


async def test_terminate_event_closes_history_record(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """A terminate RTC event should mark the matching history record as closed."""
    coordinator = hass.data[DOMAIN][mock_setup_entry.entry_id]["coordinator"]
    assert coordinator.history is not None

    coordinator.history.async_record_call = AsyncMock(return_value={"event_id": "sess-close"})
    mock_close = AsyncMock()
    coordinator.history.async_close_call = mock_close

    # Start: incoming_call push records the event.
    await coordinator._process_websocket_event(
        {
            "push_type": "BNC1-incoming_call",
            "extra_params": {
                "event_type": "incoming_call",
                "device_id": EXT_UNIT_MODULE_ID,
                "session_id": "sess-close",
                "snapshot_url": "https://azure.example/snap.jpg",
                "vignette_url": None,
            },
        }
    )

    # Follow-up: RTC terminate with the same session_id.
    await coordinator._process_websocket_event(
        {
            "extra_params": {
                "device_id": EXT_UNIT_MODULE_ID,
                "session_id": "sess-close",
                "data": {
                    "type": "terminate",
                },
            }
        }
    )

    mock_close.assert_awaited_once_with(event_id="sess-close", event_type="terminated")


async def test_history_disabled_skips_recording(
    hass: HomeAssistant,
    mock_auth_handler: AsyncMock,
    mock_account: AsyncMock,
    mock_websocket_client,
    mock_signaling_client: AsyncMock,
    enable_custom_integrations: None,
) -> None:
    """With history disabled via options pushes are ignored, and the photos taken before still expire."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="No history",
        data={"username": "u@x", "password": "p", "home_id": HOME_ID},
        options={"light_as_lock": False, "history_enabled": False},
        unique_id="u@x",
        version=1,
    )
    entry.add_to_hass(hass)

    with (
        patch("custom_components.bticino_intercom.AuthHandler", return_value=mock_auth_handler),
        patch("custom_components.bticino_intercom.AsyncAccount", return_value=mock_account),
        patch("custom_components.bticino_intercom.WebsocketClient", return_value=mock_websocket_client),
        patch("custom_components.bticino_intercom.SignalingClient", return_value=mock_signaling_client),
        patch("custom_components.bticino_intercom.Store") as mock_store_cls,
        patch("custom_components.bticino_intercom.history.Store") as mock_history_store_cls,
        patch.object(EventHistoryStore, "async_apply_retention", AsyncMock(return_value=0)) as retention,
    ):
        for cls in (mock_store_cls, mock_history_store_cls):
            cls.return_value.async_load = AsyncMock(return_value=None)
            cls.return_value.async_save = AsyncMock()
            cls.return_value.async_remove = AsyncMock()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    retention.assert_awaited_once()
    assert hass.data[DOMAIN][entry.entry_id]["history"] is None
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    assert coordinator.history is None

    await coordinator._process_websocket_event(
        {
            "push_type": "BNC1-incoming_call",
            "extra_params": {
                "event_type": "incoming_call",
                "device_id": EXT_UNIT_MODULE_ID,
                "session_id": "ignored",
                "snapshot_url": "https://azure.example/snap.jpg",
                "vignette_url": None,
            },
        }
    )
    await hass.async_block_till_done()


async def test_accepted_call_push_marks_the_record_answered(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """A call answered on the intercom must stop reading as missed.

    The record is created as ``incoming_call`` when the call arrives. Only the
    rtc rescind/terminate paths used to close it, so answering on the monitor
    left the record untouched and the whole history showed "Missed".
    """
    coordinator = hass.data[DOMAIN][mock_setup_entry.entry_id]["coordinator"]
    assert coordinator.history is not None

    mock_close = AsyncMock()
    coordinator.history.async_close_call = mock_close

    updated = await coordinator._process_websocket_event(
        {
            "push_type": "BNC1-accepted_call",
            "extra_params": {
                "event_type": "accepted_call",
                "device_id": BRIDGE_MAC,
                "home_id": HOME_ID,
                "session_id": "sess-answered",
            },
        }
    )
    await hass.async_block_till_done()

    assert updated is True
    mock_close.assert_awaited_once()
    assert mock_close.call_args.kwargs == {
        "event_id": "sess-answered",
        "event_type": "answered_elsewhere",
    }


async def test_missed_call_push_closes_the_record_as_missed(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """A genuinely missed call is closed explicitly, instead of being left as an
    open ``incoming_call`` record that only looks missed by default."""
    coordinator = hass.data[DOMAIN][mock_setup_entry.entry_id]["coordinator"]
    assert coordinator.history is not None

    mock_close = AsyncMock()
    coordinator.history.async_close_call = mock_close

    await coordinator._process_websocket_event(
        {
            "push_type": "BNC1-missed_call",
            "extra_params": {
                "event_type": "missed_call",
                "device_id": BRIDGE_MAC,
                "home_id": HOME_ID,
                "session_id": "sess-missed",
            },
        }
    )
    await hass.async_block_till_done()

    mock_close.assert_awaited_once()
    assert mock_close.call_args.kwargs["event_type"] == "missed_call"


async def test_retention_runs_at_setup_and_once_a_day(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_auth_handler: AsyncMock,
    mock_account: AsyncMock,
    mock_websocket_client: AsyncMock,
    mock_signaling_client: AsyncMock,
    enable_custom_integrations: None,
) -> None:
    """Home Assistant can run for months: old pictures must go without a restart."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, options={"history_retention_days": 7.0, "history_max_events": 20.0}
    )
    with patch.object(EventHistoryStore, "async_apply_retention", AsyncMock(return_value=0)) as retention:
        await _setup_integration(
            hass, mock_config_entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )
        assert retention.await_count == 1

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(days=1, minutes=1))
        await hass.async_block_till_done()
        assert retention.await_count == 2
        retention.assert_awaited_with(retention_days=7, max_events=20)

        await hass.config_entries.async_unload(mock_config_entry.entry_id)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(days=2, minutes=2))
        await hass.async_block_till_done()
        assert retention.await_count == 2


async def test_a_poll_repairs_an_answered_call_stored_as_missed(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Up to 2.0.5-rc11, hanging up stored an answered call as terminated, which reads as missed."""
    coordinator = hass.data[DOMAIN][mock_setup_entry.entry_id]["coordinator"]
    history = coordinator.history
    now = int(dt_util.utcnow().timestamp())
    for session_id in ("answered", "not-answered"):
        await history.async_record_call(
            event_id=session_id,
            module_id=EXT_UNIT_MODULE_ID,
            module_name="Strada",
            snapshot_url=None,
            vignette_url=None,
            event_timestamp=now - 600,
        )
        await history.async_close_call(event_id=session_id, event_type="terminated", ended_at=now - 500)
    polled = [
        {
            "module_id": EXT_UNIT_MODULE_ID,
            "time": now - 600,
            "subevents": [{"type": outcome, "session_id": session_id, "time": now - 590}],
        }
        for session_id, outcome in (("answered", "accepted_call"), ("not-answered", "missed_call"))
    ]

    await coordinator._backfill_history(polled, {})

    repaired = history.get_event("answered")
    assert repaired["answered"] is True
    assert repaired["event_type"] == "answered_elsewhere"
    assert repaired["ended_at"] == now - 500
    assert history.get_event("not-answered")["answered"] is False

    with patch.object(history, "async_close_call", AsyncMock()) as close:
        await coordinator._backfill_history(polled, {})
    close.assert_not_awaited()
