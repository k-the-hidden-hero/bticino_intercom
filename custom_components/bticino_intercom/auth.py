"""Recover rejected tokens without repeating pybticino's password fallback."""

from collections.abc import Awaitable, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from pybticino import AuthHandler
from pybticino.exceptions import ApiError, AuthError

from .const import DOMAIN, TOKEN_STORAGE_VERSION


async def async_clear_tokens(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove persisted credentials before reauth or a forced password login."""
    await Store(hass, TOKEN_STORAGE_VERSION, f"{DOMAIN}.tokens.{entry.entry_id}").async_remove()


async def async_with_auth_retry[T](
    hass: HomeAssistant,
    entry: ConfigEntry,
    auth_handler: AuthHandler,
    operation: Callable[[], Awaitable[T]],
) -> T:
    """Retry an API-rejected token once; let HA handle rejected credentials.

    An API can reject a token that has not expired yet, so that one is dropped
    and the password login runs once. An AuthError means Netatmo refused the
    credentials, after the library's own fallback from refresh to password:
    another login would not help, the user has to enter them again. Any other
    error is an outage, and the caller tries again later.
    """
    try:
        return await operation()
    except AuthError as err:
        await async_clear_tokens(hass, entry)
        raise ConfigEntryAuthFailed from err
    except ApiError as err:
        if not err.token_rejected:
            raise

    await async_clear_tokens(hass, entry)
    try:
        await auth_handler.authenticate()
        return await operation()
    except (ApiError, AuthError) as err:
        if isinstance(err, ApiError) and not err.token_rejected:
            raise
        await async_clear_tokens(hass, entry)
        raise ConfigEntryAuthFailed from err
