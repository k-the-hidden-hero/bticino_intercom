"""Ask the user for the password again when Netatmo refuses it."""

from collections.abc import Awaitable, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from pybticino.exceptions import AuthError

from .const import DOMAIN, TOKEN_STORAGE_VERSION


async def async_clear_tokens(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove persisted credentials before reauth."""
    await Store(hass, TOKEN_STORAGE_VERSION, f"{DOMAIN}.tokens.{entry.entry_id}").async_remove()


async def async_with_reauth[T](hass: HomeAssistant, entry: ConfigEntry, operation: Callable[[], Awaitable[T]]) -> T:
    """Run a request, and start reauth when it fails for the credentials.

    pybticino renews a refused token by itself, with the password if need be.
    Its AuthError means that the password was refused too. Any other error is
    an outage: the password is good, and the caller tries again later.
    """
    try:
        return await operation()
    except AuthError as err:
        await async_clear_tokens(hass, entry)
        raise ConfigEntryAuthFailed from err
