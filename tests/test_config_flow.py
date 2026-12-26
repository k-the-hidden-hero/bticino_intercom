"""Tests for the BTicino config flow."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pybticino.exceptions import ApiError, AuthError

from custom_components.bticino_intercom.const import DOMAIN

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


async def test_user_step_shows_form(hass: HomeAssistant) -> None:
    """Test the initial user step shows the credentials form."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}


async def test_user_step_invalid_auth(hass: HomeAssistant) -> None:
    """Test we handle invalid credentials."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})

    with patch(
        "custom_components.bticino_intercom.config_flow.validate_input",
        side_effect=AuthError("Invalid credentials"),
    ):
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"username": "user@example.com", "password": "wrong"},
        )

    assert result2["type"] is FlowResultType.FORM
    assert result2["errors"] == {"base": "invalid_auth"}


async def test_user_step_cannot_connect(hass: HomeAssistant) -> None:
    """Test we handle API connection errors."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})

    with patch(
        "custom_components.bticino_intercom.config_flow.validate_input",
        side_effect=ApiError(503, "Connection timeout"),
    ):
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"username": "user@example.com", "password": "test"},
        )

    assert result2["type"] is FlowResultType.FORM
    assert result2["errors"] == {"base": "cannot_connect"}


async def test_user_step_unknown_error(hass: HomeAssistant) -> None:
    """Test we handle unexpected exceptions."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})

    with patch(
        "custom_components.bticino_intercom.config_flow.validate_input",
        side_effect=RuntimeError("Something unexpected"),
    ):
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"username": "user@example.com", "password": "test"},
        )

    assert result2["type"] is FlowResultType.FORM
    assert result2["errors"] == {"base": "unknown"}


async def test_user_step_no_homes(hass: HomeAssistant) -> None:
    """Test we abort when no homes are found."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})

    mock_auth = AsyncMock()
    mock_account = AsyncMock()
    mock_account.homes = {}

    with (
        patch(
            "custom_components.bticino_intercom.config_flow.validate_input",
            return_value=mock_auth,
        ),
        patch(
            "custom_components.bticino_intercom.config_flow.AsyncAccount",
            return_value=mock_account,
        ),
    ):
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"username": "user@example.com", "password": "test"},
        )

    assert result2["type"] is FlowResultType.ABORT
    assert result2["reason"] == "no_homes_found"


async def test_single_home_goes_to_options(hass: HomeAssistant) -> None:
    """Test that a single home skips home selection and goes to options."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})

    mock_auth = AsyncMock()
    mock_home = MagicMock()
    mock_home.id = "home_123"
    mock_home.name = "My Home"
    mock_home.modules = []

    mock_account = AsyncMock()
    mock_account.homes = {"home_123": mock_home}

    with (
        patch(
            "custom_components.bticino_intercom.config_flow.validate_input",
            return_value=mock_auth,
        ),
        patch(
            "custom_components.bticino_intercom.config_flow.AsyncAccount",
            return_value=mock_account,
        ),
    ):
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"username": "user@example.com", "password": "test"},
        )

    # Should go directly to init_options
    assert result2["type"] is FlowResultType.FORM
    assert result2["step_id"] == "init_options"


async def test_single_home_creates_entry(hass: HomeAssistant) -> None:
    """Test successful flow with single home creates an entry."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})

    mock_auth = AsyncMock()
    mock_home = MagicMock()
    mock_home.id = "home_123"
    mock_home.name = "My Home"
    mock_home.modules = []

    mock_account = AsyncMock()
    mock_account.homes = {"home_123": mock_home}

    with (
        patch(
            "custom_components.bticino_intercom.config_flow.validate_input",
            return_value=mock_auth,
        ),
        patch(
            "custom_components.bticino_intercom.config_flow.AsyncAccount",
            return_value=mock_account,
        ),
    ):
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"username": "user@example.com", "password": "test"},
        )

    # Complete options step - mock setup to prevent real setup during teardown
    with patch(
        "custom_components.bticino_intercom.async_setup_entry",
        return_value=True,
    ):
        result3 = await hass.config_entries.flow.async_configure(
            result2["flow_id"],
            {"light_as_lock": False},
        )
    assert result3["type"] is FlowResultType.CREATE_ENTRY
    assert result3["title"] == "My Home"
    assert result3["data"]["home_id"] == "home_123"
    assert result3["data"]["username"] == "user@example.com"
    assert result3["options"]["light_as_lock"] is False


async def test_multiple_homes_shows_selection(hass: HomeAssistant) -> None:
    """Test that multiple homes shows the home selection step."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})

    mock_auth = AsyncMock()

    mock_home1 = MagicMock()
    mock_home1.id = "home_1"
    mock_home1.name = "Home One"
    mock_home1.modules = [MagicMock(), MagicMock()]

    mock_home2 = MagicMock()
    mock_home2.id = "home_2"
    mock_home2.name = "Home Two"
    mock_home2.modules = [MagicMock()]

    mock_account = AsyncMock()
    mock_account.homes = {"home_1": mock_home1, "home_2": mock_home2}

    with (
        patch(
            "custom_components.bticino_intercom.config_flow.validate_input",
            return_value=mock_auth,
        ),
        patch(
            "custom_components.bticino_intercom.config_flow.AsyncAccount",
            return_value=mock_account,
        ),
    ):
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"username": "user@example.com", "password": "test"},
        )

    assert result2["type"] is FlowResultType.FORM
    assert result2["step_id"] == "select_home"


async def test_multiple_homes_select_and_create(hass: HomeAssistant) -> None:
    """Test selecting a home from multiple homes creates an entry."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})

    mock_auth = AsyncMock()

    mock_home1 = MagicMock()
    mock_home1.id = "home_1"
    mock_home1.name = "Home One"
    mock_home1.modules = [MagicMock()]

    mock_home2 = MagicMock()
    mock_home2.id = "home_2"
    mock_home2.name = "Home Two"
    mock_home2.modules = []

    mock_account = AsyncMock()
    mock_account.homes = {"home_1": mock_home1, "home_2": mock_home2}

    with (
        patch(
            "custom_components.bticino_intercom.config_flow.validate_input",
            return_value=mock_auth,
        ),
        patch(
            "custom_components.bticino_intercom.config_flow.AsyncAccount",
            return_value=mock_account,
        ),
    ):
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"username": "user@example.com", "password": "test"},
        )

    # Select home_2
    result3 = await hass.config_entries.flow.async_configure(
        result2["flow_id"],
        {"home_id": "home_2"},
    )

    assert result3["type"] is FlowResultType.FORM
    assert result3["step_id"] == "init_options"

    # Complete options - mock setup to prevent real setup during teardown
    with patch(
        "custom_components.bticino_intercom.async_setup_entry",
        return_value=True,
    ):
        result4 = await hass.config_entries.flow.async_configure(
            result3["flow_id"],
            {"light_as_lock": True},
        )
    assert result4["type"] is FlowResultType.CREATE_ENTRY
    assert result4["title"] == "Home Two"
    assert result4["data"]["home_id"] == "home_2"
    assert result4["options"]["light_as_lock"] is True


async def test_duplicate_entry_aborts(hass: HomeAssistant) -> None:
    """Test that setting up a duplicate user aborts."""
    # First, create an existing entry
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    existing = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"username": "user@example.com", "password": "old", "home_id": "h1"},
    )
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})

    mock_auth = AsyncMock()
    mock_home = MagicMock()
    mock_home.id = "home_1"
    mock_home.name = "Home"
    mock_home.modules = []

    mock_account = AsyncMock()
    mock_account.homes = {"home_1": mock_home}

    with (
        patch(
            "custom_components.bticino_intercom.config_flow.validate_input",
            return_value=mock_auth,
        ),
        patch(
            "custom_components.bticino_intercom.config_flow.AsyncAccount",
            return_value=mock_account,
        ),
    ):
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"username": "user@example.com", "password": "test"},
        )

    assert result2["type"] is FlowResultType.ABORT
    assert result2["reason"] == "already_configured"


async def test_options_flow(
    hass: HomeAssistant,
    mock_setup_entry,
) -> None:
    """Test the options flow."""
    result = await hass.config_entries.options.async_init(mock_setup_entry.entry_id)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    result2 = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"light_as_lock": True},
    )
    assert result2["type"] is FlowResultType.CREATE_ENTRY
    assert result2["data"]["light_as_lock"] is True


def _token_answer(status: int, payload: dict) -> MagicMock:
    """A session whose token endpoint always gives this answer."""
    response = MagicMock(status=status)
    response.text = AsyncMock(return_value=json.dumps(payload))
    response.json = AsyncMock(return_value=payload)
    session = MagicMock(closed=False)
    session.post.return_value.__aenter__ = AsyncMock(return_value=response)
    return session


@pytest.mark.parametrize("source", [config_entries.SOURCE_USER, config_entries.SOURCE_REAUTH])
@pytest.mark.parametrize(
    ("status", "payload", "expected"),
    [
        (400, {"error": "invalid_grant"}, "invalid_auth"),
        (503, {"error": "unavailable"}, "cannot_connect"),
        (429, {"error": "too many requests"}, "cannot_connect"),
        (200, {}, "cannot_connect"),
    ],
)
async def test_only_a_refused_password_is_called_wrong(
    hass: HomeAssistant, mock_config_entry, source: str, status: int, payload: dict, expected: str
) -> None:
    """During an outage the form must not tell people that their password is wrong."""
    mock_config_entry.add_to_hass(hass)
    context = {"source": source}
    credentials = {"password": "secret"}
    if source == config_entries.SOURCE_REAUTH:
        context["entry_id"] = mock_config_entry.entry_id
    else:
        credentials["username"] = "someone@example.com"
    data = mock_config_entry.data if source == config_entries.SOURCE_REAUTH else None
    flow = await hass.config_entries.flow.async_init(DOMAIN, context=context, data=data)

    with patch(
        "custom_components.bticino_intercom.config_flow.async_get_clientsession",
        return_value=_token_answer(status, payload),
    ):
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], credentials)

    assert result["errors"] == {"base": expected}


async def test_reauth_checks_the_new_password(hass: HomeAssistant, mock_config_entry) -> None:
    """The password just typed is the one tried, not the stored one."""
    mock_config_entry.add_to_hass(hass)
    flow = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": mock_config_entry.entry_id},
        data=mock_config_entry.data,
    )
    with patch("custom_components.bticino_intercom.config_flow.AuthHandler") as handler:
        handler.return_value.get_access_token = AsyncMock(side_effect=AuthError("Invalid credentials"))
        await hass.config_entries.flow.async_configure(flow["flow_id"], {"password": "new"})

    assert handler.call_args.kwargs["username"] == mock_config_entry.data["username"]
    assert handler.call_args.kwargs["password"] == "new"


async def test_history_options_keep_their_defaults(hass: HomeAssistant, mock_setup_entry) -> None:
    """Changing one option stores the shown value of the others."""
    flow = await hass.config_entries.options.async_init(mock_setup_entry.entry_id)
    result = await hass.config_entries.options.async_configure(flow["flow_id"], {"history_retention_days": 7})

    assert result["data"] == {
        "light_as_lock": False,
        "history_enabled": True,
        "history_retention_days": 7,
        "history_max_events": 500,
        "placeholder_color": "automatic",
        "video_relay": False,
    }
