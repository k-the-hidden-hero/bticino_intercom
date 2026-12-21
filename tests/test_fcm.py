"""Tests for the native Android FCM push receiver."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from firebase_messaging.fcmpushclient import FcmPushClientRunState
from firebase_messaging.proto.android_checkin_pb2 import DEVICE_ANDROID_OS
from firebase_messaging.proto.mcs_pb2 import Close
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bticino_intercom.const import DOMAIN
from custom_components.bticino_intercom.fcm import (
    FIREBASE_CONFIG,
    BticinoFcmReceiver,
    _AndroidCheckinRegister,
    _register_android_fcm,
    _SafeAndroidFcmClient,
    async_drop_fcm_registration,
)

# conftest stubs run_forever for every test; keep the real one for the reconnect test.
_REAL_RUN_FOREVER = BticinoFcmReceiver.run_forever


def test_safe_fcm_client_extracts_app_data_and_skips_deleted_messages() -> None:
    """Native Android pushes arrive in app_data; deleted_messages must be ignored."""
    received: list[tuple[dict[str, str], str, object]] = []
    client = _SafeAndroidFcmClient.__new__(_SafeAndroidFcmClient)
    client.callback = lambda app_map, pid, ctx: received.append((app_map, pid, ctx))
    client.callback_context = "ctx"

    deleted_msg = SimpleNamespace(
        app_data=[SimpleNamespace(key="message_type", value="deleted_messages")],
        persistent_id="pid-0",
    )
    client._handle_data_message(deleted_msg)
    assert received == []

    offer_msg = SimpleNamespace(
        app_data=[
            SimpleNamespace(key="push_type", value="BNC1-rtc"),
            SimpleNamespace(key="extra_params", value='{"session_id": "s1"}'),
        ],
        persistent_id="pid-1",
    )
    client._handle_data_message(offer_msg)
    assert received == [({"push_type": "BNC1-rtc", "extra_params": '{"session_id": "s1"}'}, "pid-1", "ctx")]


async def test_safe_fcm_client_reset_terminates_immediately() -> None:
    """_reset must call _terminate instead of spinning on a failed StreamReader."""
    client = _SafeAndroidFcmClient.__new__(_SafeAndroidFcmClient)
    client._terminate = MagicMock()

    await client._reset()

    client._terminate.assert_called_once_with()


async def test_fcm_receiver_forwards_rtc_and_ignores_non_rtc(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Only *-rtc pushes are forwarded into the coordinator with source='fcm'."""
    forwarded: list[dict] = []

    async def _cb(msg: dict) -> None:
        forwarded.append(msg)

    receiver = BticinoFcmReceiver(
        hass=hass,
        entry=mock_config_entry,
        auth_handler=MagicMock(),
        message_callback=_cb,
    )

    # Non-RTC status push is handled by the Netatmo WebSocket and ignored here.
    receiver._on_fcm_message({"push_type": "BNC1-incoming_call", "extra_params": "{}"}, "pid-1", None)
    await hass.async_block_till_done()
    assert forwarded == []

    # Invalid JSON extra_params is safely skipped.
    receiver._on_fcm_message({"push_type": "BNC1-rtc", "extra_params": "{not-json"}, "pid-2", None)
    await hass.async_block_till_done()
    assert forwarded == []

    # Valid RTC offer push is normalized and forwarded.
    extra = {"session_id": "sess-1", "data": {"type": "offer"}}
    receiver._on_fcm_message(
        {
            "push_type": "BNC1-rtc",
            "extra_params": json.dumps(extra),
            "alert": "Incoming call",
            "category": "rtc",
        },
        "pid-3",
        None,
    )
    await hass.async_block_till_done()

    assert len(forwarded) == 1
    assert forwarded[0] == {
        "type": "FCM",
        "source": "fcm",
        "push_type": "BNC1-rtc",
        "extra_params": extra,
        "alert": "Incoming call",
        "category": "rtc",
    }


async def test_async_drop_fcm_registration_drops_context_and_removes_store(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Removing a config entry drops the Netatmo push context and wipes stored credentials."""
    auth_handler = MagicMock()
    with (
        patch("custom_components.bticino_intercom.fcm.Store") as mock_store_cls,
        patch("custom_components.bticino_intercom.fcm._post_netatmo_push", new_callable=AsyncMock) as mock_post,
    ):
        mock_store_cls.return_value.async_load = AsyncMock(return_value={"fcm_token": "tok-123"})
        mock_store_cls.return_value.async_remove = AsyncMock()

        await async_drop_fcm_registration(hass, mock_config_entry, auth_handler)

    mock_post.assert_awaited_once()
    payload = mock_post.call_args.args[3]
    assert json.loads(payload["credentials"]) == {"device_token": "tok-123"}
    assert payload["type"] == "Android"
    mock_store_cls.return_value.async_remove.assert_awaited_once()
    assert mock_store_cls.call_args.args[2] == f"{DOMAIN}.fcm.{mock_config_entry.entry_id}"


def test_checkin_is_android_type() -> None:
    """c2dm/register3 gives a token without a Firebase key only to an Android-type check-in."""
    register = _AndroidCheckinRegister(FIREBASE_CONFIG, http_client_session=MagicMock())

    fresh = register._get_checkin_payload()
    assert fresh.checkin.type == DEVICE_ANDROID_OS
    assert not fresh.HasField("id")

    again = register._get_checkin_payload(1234, 5678)
    assert again.checkin.type == DEVICE_ANDROID_OS
    assert (again.id, again.security_token) == (1234, 5678)


class _FakeResponse:
    def __init__(self, text: str) -> None:
        self._text = text

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


async def test_register_needs_no_firebase_key_and_retries_a_registration_error() -> None:
    """No Firebase Installations token is sent, and one PHONE_REGISTRATION_ERROR is retried."""
    session = MagicMock()
    session.post = MagicMock(
        side_effect=[_FakeResponse("Error=PHONE_REGISTRATION_ERROR"), _FakeResponse("token=fcm-token-1")]
    )
    checkin = {"androidId": 111, "securityToken": 222}
    with (
        patch.object(_AndroidCheckinRegister, "gcm_check_in", new=AsyncMock(return_value=checkin)),
        patch("custom_components.bticino_intercom.fcm.asyncio.sleep", new=AsyncMock()),
    ):
        token, credentials = await _register_android_fcm(session)

    assert token == "fcm-token-1"
    assert credentials["gcm"] == {"android_id": "111", "security_token": "222", "app_id": "com.netatmo.camera"}
    assert credentials["fcm"] == {"registration": {"token": "fcm-token-1"}}
    assert session.post.call_count == 2
    sent = session.post.call_args.kwargs
    assert "X-Goog-Firebase-Installations-Auth" not in sent["headers"]
    assert not {"X-appid", "X-Goog-Firebase-Installations-Auth"} & set(sent["data"])
    assert sent["headers"]["Authorization"] == "AidLogin 111:222"


def test_queued_offer_from_before_a_restart_is_dropped() -> None:
    """FCM delivers pushes queued while HA was down; an old offer is a call that is over."""
    received: list = []
    client = _SafeAndroidFcmClient.__new__(_SafeAndroidFcmClient)
    client.callback = lambda app_map, pid, ctx: received.append(app_map)
    client.callback_context = None

    def _msg(age_s: float) -> SimpleNamespace:
        return SimpleNamespace(
            app_data=[SimpleNamespace(key="push_type", value="BNC1-rtc")],
            persistent_id="pid",
            sent=int((time.time() - age_s) * 1000),
        )

    client._handle_data_message(_msg(120))
    assert received == []
    client._handle_data_message(_msg(1))
    assert received == [{"push_type": "BNC1-rtc"}]


async def test_a_refused_stored_device_registers_again(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Google answers a refused check-in with a new device; the old token is then useless."""
    receiver = BticinoFcmReceiver(hass, mock_config_entry, MagicMock(), AsyncMock())
    receiver._credentials = {"gcm": {"android_id": "111", "security_token": "222"}, "fcm": {}}
    receiver._fcm_token = "old-token"
    new_creds = {"gcm": {"android_id": "333", "security_token": "444"}, "fcm": {}}
    with (
        patch.object(
            _AndroidCheckinRegister,
            "gcm_check_in",
            new=AsyncMock(return_value={"androidId": 333, "securityToken": 444}),
        ),
        patch(
            "custom_components.bticino_intercom.fcm._register_android_fcm",
            new=AsyncMock(return_value=("new-token", new_creds)),
        ) as register,
        patch("custom_components.bticino_intercom.fcm._post_netatmo_push", new=AsyncMock()) as post,
        patch.object(receiver._store, "async_save", new=AsyncMock()) as save,
    ):
        token, _ = await receiver._ensure_registered()

    register.assert_awaited_once()
    assert token == "new-token"
    save.assert_awaited_once_with({"fcm_token": "new-token", "credentials": new_creds})
    assert json.loads(post.call_args.args[3]["credentials"]) == {"device_token": "new-token"}


async def test_the_receiver_reconnects_when_google_closes_the_connection(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Google closes MCS connections now and then; the receiver must open a new one without logging an error."""
    clients: list[_SafeAndroidFcmClient] = []
    second_client_started = asyncio.Event()

    class _ClosedByGoogle(_SafeAndroidFcmClient):
        async def start(self) -> None:
            self.do_listen = True
            self.run_state = FcmPushClientRunState.STARTED
            clients.append(self)
            if len(clients) == 2:
                second_client_started.set()
                self.tasks = [asyncio.create_task(asyncio.sleep(3600))]
                return
            self.tasks = [
                asyncio.create_task(self._handle_message(Close())),
                asyncio.create_task(asyncio.sleep(3600)),
            ]

        async def stop(self) -> None:
            self._terminate()

    receiver = BticinoFcmReceiver(hass, mock_config_entry, MagicMock(), AsyncMock())
    with (
        patch("custom_components.bticino_intercom.fcm._SafeAndroidFcmClient", _ClosedByGoogle),
        patch("custom_components.bticino_intercom.fcm.FCM_BACKOFF_INITIAL", 0),
        patch.object(receiver, "_ensure_registered", new=AsyncMock(return_value=("token", {}))),
    ):
        task = asyncio.create_task(_REAL_RUN_FOREVER(receiver))
        await asyncio.wait_for(second_client_started.wait(), 5)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    assert len(clients) == 2
    assert "Shutting down push receiver" not in caplog.text
    assert "FCM connection reset" in caplog.text
