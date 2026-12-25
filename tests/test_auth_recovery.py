"""Regression coverage for token recovery and authentication failures."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from pybticino import AsyncAccount, AuthHandler, WebsocketClient
from pybticino.exceptions import ApiError, AuthError, PyBticinoException
from websockets.protocol import State

from custom_components.bticino_intercom.auth import async_with_auth_retry
from custom_components.bticino_intercom.const import DOMAIN

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


TOKENS = {"access_token": "new", "refresh_token": "new-refresh", "expires_in": 10800}
REFUSED = {"error": "invalid_grant"}


def _answer(status: int, payload: dict) -> MagicMock:
    """One HTTP answer, as ``session.post`` returns it."""
    response = MagicMock(status=status)
    response.text = AsyncMock(return_value=str(payload))
    response.json = AsyncMock(return_value=payload)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    return context


def _no_answer(error: Exception) -> MagicMock:
    """A request that dies on the way."""
    context = MagicMock()
    context.__aenter__ = AsyncMock(side_effect=error)
    return context


def _real_auth(*answers: MagicMock) -> AuthHandler:
    """The library's own handler, with an expired token and these answers from the cloud."""
    session = MagicMock(closed=False)
    session.post.side_effect = answers
    auth = AuthHandler(username="test@example.com", password="secret", session=session)
    auth.set_tokens("expired", "refresh", expires_at=0)
    return auth


@pytest.mark.parametrize("password_valid", [True, False])
async def test_real_library_refresh_fallback_is_not_duplicated(hass, mock_config_entry, password_valid):
    """The library already falls back from refresh to password: one login, not two."""
    auth = _real_auth(_answer(400, REFUSED), _answer(200, TOKENS) if password_valid else _answer(400, REFUSED))
    with patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear:
        if password_valid:
            assert await async_with_auth_retry(hass, mock_config_entry, auth, auth.get_access_token) == "new"
            clear.assert_not_awaited()
        else:
            with pytest.raises(ConfigEntryAuthFailed):
                await async_with_auth_retry(hass, mock_config_entry, auth, auth.get_access_token)
            clear.assert_awaited_once()
    assert auth._session.post.call_count == 2


async def test_real_account_http_401_recovers(hass, mock_config_entry):
    """The account's own 401 leads to one login and one more try."""
    auth = _real_auth(
        _answer(401, {"error": {"message": "Unauthorized"}}),
        _answer(200, TOKENS),
        _answer(200, {"body": {"homes": []}}),
    )
    auth.set_tokens("refused", "refresh", expires_at=9999999999)
    with patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear:
        await async_with_auth_retry(hass, mock_config_entry, auth, AsyncAccount(auth).async_update_topology)
    clear.assert_awaited_once()
    assert auth._session.post.call_count == 3


async def test_real_websocket_connect_preserves_auth_cause(hass, mock_config_entry):
    """Exercise pybticino's real exception wrapping, not a mocked connect error."""
    auth = MagicMock(spec=AuthHandler)
    auth.get_access_token = AsyncMock(side_effect=AuthError("Bad credentials"))
    auth.authenticate = AsyncMock()
    client = WebsocketClient(auth_handler=auth, message_callback=AsyncMock())
    connection = MagicMock(state=State.OPEN)
    connection.close = AsyncMock()
    with (
        patch("pybticino.websocket.websockets.connect", AsyncMock(return_value=connection)),
        patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear,
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await async_with_auth_retry(hass, mock_config_entry, auth, client.connect)
    clear.assert_awaited_once()
    connection.close.assert_awaited_once()
    auth.authenticate.assert_not_awaited()


async def test_other_library_errors_preserve_tokens(hass, mock_config_entry):
    """A dropped socket says nothing about the token or the password."""
    auth = AsyncMock()
    with (
        patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear,
        pytest.raises(PyBticinoException),
    ):
        await async_with_auth_retry(
            hass, mock_config_entry, auth, AsyncMock(side_effect=PyBticinoException("Connection closed"))
        )
    clear.assert_not_awaited()
    auth.authenticate.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [
        ApiError(401, "Unauthorized"),
        ApiError(403, "Invalid access token"),
        ApiError(403, "Access token expired (code 3)"),
    ],
)
async def test_rejected_token_retries_once(hass, mock_config_entry, error):
    """A locally unexpired but rejected token needs a fresh password login."""
    auth = AsyncMock()
    operation = AsyncMock(side_effect=[error, "recovered"])
    with patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear:
        assert await async_with_auth_retry(hass, mock_config_entry, auth, operation) == "recovered"
    clear.assert_awaited_once_with(hass, mock_config_entry)
    auth.authenticate.assert_awaited_once()
    assert operation.await_count == 2


async def test_auth_error_does_not_repeat_library_password_fallback(hass, mock_config_entry):
    """pybticino already tried the stored password before raising AuthError."""
    auth = AsyncMock()
    operation = AsyncMock(side_effect=AuthError("Bad credentials"))
    with (
        patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear,
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await async_with_auth_retry(hass, mock_config_entry, auth, operation)
    clear.assert_awaited_once()
    auth.authenticate.assert_not_awaited()
    operation.assert_awaited_once()


@pytest.mark.parametrize("error", [ApiError(403, "Permission denied"), ApiError(503, "Service unavailable")])
async def test_other_api_errors_preserve_tokens(hass, mock_config_entry, error):
    """Permissions and outages must not cause another password login or reauth."""
    auth = AsyncMock()
    with (
        patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear,
        pytest.raises(ApiError),
    ):
        await async_with_auth_retry(hass, mock_config_entry, auth, AsyncMock(side_effect=error))
    clear.assert_not_awaited()
    auth.authenticate.assert_not_awaited()


async def test_repeated_rejection_is_bounded_and_clears_new_tokens(hass, mock_config_entry):
    """If a fresh token is also rejected, stop after one login and request reauth."""
    auth = AsyncMock()
    operation = AsyncMock(side_effect=ApiError(403, "Invalid access token"))
    with (
        patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear,
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await async_with_auth_retry(hass, mock_config_entry, auth, operation)
    assert clear.await_count == 2
    auth.authenticate.assert_awaited_once()
    assert operation.await_count == 2


@pytest.mark.parametrize("error", [AuthError("Bad credentials"), ApiError(401, "Unauthorized")])
async def test_failed_password_login_requests_reauth(hass, mock_config_entry, error):
    """A forced password login failure must reach HA's reauth handling."""
    auth = AsyncMock()
    auth.authenticate.side_effect = error
    operation = AsyncMock(side_effect=ApiError(403, "Invalid access token"))
    with (
        patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await async_with_auth_retry(hass, mock_config_entry, auth, operation)
    operation.assert_awaited_once()


@pytest.mark.parametrize("method", ["async_update_topology", "async_get_home_status", "async_get_events"])
async def test_coordinator_recovers_rejected_token(coordinator, mock_account, method):
    """All three polling stages must propagate rejection and retry the update."""
    coordinator.account = mock_account
    operation = getattr(mock_account, method)
    operation.side_effect = [ApiError(403, "Invalid access token"), operation.return_value]
    with patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear:
        data = await coordinator._async_update_data()
    assert data["modules"]
    assert coordinator._consecutive_transient_errors == 0
    clear.assert_awaited_once()
    mock_account.auth_handler.authenticate.assert_awaited_once()
    assert operation.await_count == 2


@pytest.mark.parametrize("method", ["async_update_topology", "async_get_home_status", "async_get_events"])
async def test_coordinator_auth_error_requests_reauth(coordinator, mock_account, method):
    """Auth failures must never be hidden by stale status/events data."""
    coordinator.account = mock_account
    getattr(mock_account, method).side_effect = AuthError("Bad credentials")
    with (
        patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear,
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await coordinator._async_update_data()
    clear.assert_awaited_once()
    mock_account.auth_handler.authenticate.assert_not_awaited()


async def test_coordinator_password_service_outage_is_retryable(coordinator, mock_account):
    """A 503 during forced login is an update failure, not a reauth prompt."""
    coordinator.account = mock_account
    mock_account.async_update_topology.side_effect = ApiError(403, "Invalid access token")
    mock_account.auth_handler.authenticate.side_effect = ApiError(503, "Service unavailable")
    with (
        patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()


@pytest.mark.parametrize("valid_password", [True, False])
async def test_reauth_clears_tokens_only_after_validation(hass, mock_config_entry, valid_password):
    """Successful reauth removes stale persisted tokens before reload."""
    mock_config_entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": mock_config_entry.entry_id},
        data=mock_config_entry.data,
    )
    order = []
    with (
        patch("custom_components.bticino_intercom.config_flow.validate_input", new_callable=AsyncMock) as validate,
        patch("custom_components.bticino_intercom.auth.Store") as store,
        patch.object(hass.config_entries, "async_reload", new_callable=AsyncMock) as reload,
        patch.object(hass.config_entries, "async_update_entry", wraps=hass.config_entries.async_update_entry) as update,
    ):
        update.side_effect = lambda *args, **kwargs: order.append("update") or update._mock_wraps(*args, **kwargs)
        store.return_value.async_remove = AsyncMock(side_effect=lambda: order.append("remove"))
        reload.side_effect = lambda entry_id: order.append("reload")
        if not valid_password:
            validate.side_effect = AuthError("Bad credentials")
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"password": "new-secret"})
        if valid_password:
            assert result["type"] is FlowResultType.ABORT
            assert result["reason"] == "reauth_successful"
            assert mock_config_entry.data["password"] == "new-secret"
            assert order == ["remove", "update", "reload"]
        else:
            assert result["errors"] == {"base": "invalid_auth"}
            assert mock_config_entry.data["password"] == "testpass"
            assert order == []


async def test_setup_continues_after_api_token_recovery(
    hass, mock_config_entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
):
    """Regression for 4873351: recovered API errors must not fall through to failure."""
    from .conftest import _setup_integration

    mock_auth_handler.get_access_token.side_effect = [ApiError(403, "Invalid access token"), "new-token"]
    with patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock):
        entry = await _setup_integration(
            hass, mock_config_entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )
    assert entry.state is config_entries.ConfigEntryState.LOADED
    mock_auth_handler.authenticate.assert_awaited_once()


@pytest.mark.parametrize("stage", ["connect", "refresh"])
async def test_websocket_auth_failure_requests_reauth_and_disconnects(
    hass: HomeAssistant,
    mock_config_entry,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
    stage,
):
    """Manager exits through cleanup on auth failure, without reconnect storms."""
    from .conftest import _setup_integration

    listener = None
    if stage == "refresh":
        listener = asyncio.create_task(asyncio.Event().wait())
        mock_websocket_client.get_listener_task.return_value = listener

    async def connect():
        # The hourly refresh opens a new connection: the second connect.
        if stage == "connect" or mock_websocket_client.connect.await_count > 1:
            raise AuthError("Bad credentials")

    mock_websocket_client.connect.side_effect = connect
    with (
        patch("custom_components.bticino_intercom.WebsocketClient", return_value=mock_websocket_client),
        patch("custom_components.bticino_intercom.PUSH_CONNECTION_REFRESH_INTERVAL", 0),
        patch("custom_components.bticino_intercom._wait_for_websocket_listener", AsyncMock(return_value=False)),
        patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear,
        patch.object(mock_config_entry, "async_start_reauth", MagicMock()) as reauth,
    ):
        entry = await _setup_integration(
            hass, mock_config_entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )
        manager = hass.data[DOMAIN][entry.entry_id]["websocket_connection_task"]
        await asyncio.wait_for(manager, timeout=5)
    clear.assert_awaited_once()
    reauth.assert_called_once_with(hass)
    mock_websocket_client.disconnect.assert_awaited_once()
    assert mock_websocket_client.connect.await_count == (1 if stage == "connect" else 2)
    if listener is not None:
        assert listener.cancelled()


@pytest.mark.parametrize(
    ("answer", "status_code"),
    [
        (_no_answer(TimeoutError()), 408),
        (_no_answer(aiohttp.ClientConnectionError()), 0),
        (_answer(503, {"error": "unavailable"}), 503),
        (_answer(429, {"error": "unavailable"}), 429),
        (_answer(200, {}), 0),
    ],
    ids=["timeout", "network", "503", "429", "missing_tokens"],
)
async def test_an_outage_during_the_login_keeps_the_tokens(hass, mock_config_entry, answer, status_code):
    """The refresh times out, then the login fails too: try again later, do not ask for the password (#93)."""
    auth = _real_auth(_no_answer(TimeoutError()), answer)
    with (
        patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear,
        pytest.raises(ApiError) as error,
    ):
        await async_with_auth_retry(hass, mock_config_entry, auth, auth.get_access_token)
    assert error.value.status_code == status_code
    clear.assert_not_awaited()
    assert auth._refresh_token == "refresh"


async def test_a_refused_password_after_a_refresh_timeout_requests_reauth(hass, mock_config_entry):
    """Only the answer to the password login decides."""
    auth = _real_auth(_no_answer(TimeoutError()), _answer(400, REFUSED))
    with (
        patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear,
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await async_with_auth_retry(hass, mock_config_entry, auth, auth.get_access_token)
    clear.assert_awaited_once()


@pytest.mark.parametrize(
    "method",
    ["async_update_topology", "async_get_home_status", "async_get_events"],
)
@pytest.mark.parametrize("status_code", [0, 408, 503])
async def test_coordinator_outage_does_not_request_reauth(coordinator, mock_account, method, status_code):
    """An outage at any polling stage keeps the last data and the tokens."""
    coordinator.account = mock_account
    operation = getattr(mock_account, method)
    operation.side_effect = ApiError(status_code, "Unavailable")
    with patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear:
        assert (await coordinator._async_update_data())["modules"]
    clear.assert_not_awaited()
    mock_account.auth_handler.authenticate.assert_not_awaited()


async def test_setup_token_endpoint_outage_retries(
    hass, mock_config_entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
):
    """Setup must schedule a retry rather than discard credentials on an outage."""
    from .conftest import _setup_integration

    mock_auth_handler.get_access_token.side_effect = ApiError(408, "Token request timed out")
    with patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear:
        entry = await _setup_integration(
            hass, mock_config_entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY
    clear.assert_not_awaited()


async def test_websocket_transient_auth_failure_reconnects(
    hass, mock_config_entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
):
    """An auth-service outage must clean up and reconnect without user input.

    The same outage during the hourly refresh keeps the current connection
    instead (``TestPushConnectionRefresh`` in test_init.py).
    """
    from .conftest import _setup_integration

    recovered = asyncio.Event()

    async def connect():
        if mock_websocket_client.connect.await_count == 1:
            raise ApiError(503, "Unavailable")
        recovered.set()
        await asyncio.Event().wait()

    mock_websocket_client.connect.side_effect = connect
    with (
        patch("custom_components.bticino_intercom.BOOT_RETRY_DELAYS", [0]),
        patch("custom_components.bticino_intercom.RUNTIME_RETRY_DELAYS", [0]),
        patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock) as clear,
        patch.object(mock_config_entry, "async_start_reauth", MagicMock()) as reauth,
    ):
        entry = await _setup_integration(
            hass, mock_config_entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
        )
        manager = hass.data[DOMAIN][entry.entry_id]["websocket_connection_task"]
        try:
            await asyncio.wait_for(recovered.wait(), timeout=5)
        finally:
            manager.cancel()
            await manager
    clear.assert_not_awaited()
    reauth.assert_not_called()
    assert mock_websocket_client.connect.await_count == 2
    assert mock_websocket_client.disconnect.await_count == 2
