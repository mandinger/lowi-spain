"""
Custom integration to integrate Lowi with Home Assistant.

For more details about this integration, please refer to
https://github.com/mandinger/lowi-spain
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.loader import async_get_loaded_integration

from .api import LowiApiClient
from .const import (
    CONF_COOKIES,
    CONF_SSO_COOKIES,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LOGGER,
)
from .coordinator import LowiDataUpdateCoordinator
from .data import LowiData

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .data import LowiConfigEntry

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: LowiConfigEntry) -> bool:
    """Set up this integration using UI."""
    coordinator = LowiDataUpdateCoordinator(
        hass=hass,
        logger=LOGGER,
        name=DOMAIN,
        update_interval=DEFAULT_SCAN_INTERVAL,
    )
    client = LowiApiClient(
        username=entry.data[CONF_USERNAME],
        password=entry.data[CONF_PASSWORD],
        # Not Home Assistant's shared session: a silent refresh clears cookies
        # by name (e.g. `sessionid`), which would hit other integrations' too.
        session=async_create_clientsession(hass),
    )
    # Restores the session established during the config flow's NIF+password+
    # SMS-code login, so a restart doesn't force the user through that dance
    # again unless the session has actually expired (see api.py).
    restored_cookies = entry.data.get(CONF_COOKIES, {})
    # Restores the longer-lived Keycloak SSO cookies too, so a restart can
    # still silently refresh an expired portal session (api.py's
    # _async_silent_reauth()) instead of forcing interactive reauth.
    restored_sso_cookies = entry.data.get(CONF_SSO_COOKIES, {})
    client.import_cookies(restored_cookies)
    client.import_sso_cookies(restored_sso_cookies)
    # Names/counts only (never values): if no SSO cookies were restored, a
    # later silent refresh can't work and interactive reauth is unavoidable -
    # this line makes that visible up front. An entry created before SSO-cookie
    # persistence worked will show 0 SSO cookies until the user re-logs in.
    LOGGER.debug(
        "Restored %d portal cookie(s) %s and %d Keycloak SSO cookie(s) %s "
        "from the config entry",
        len(restored_cookies),
        sorted(restored_cookies),
        len(restored_sso_cookies),
        sorted(restored_sso_cookies),
    )

    entry.runtime_data = LowiData(
        client=client,
        integration=async_get_loaded_integration(hass, entry.domain),
        coordinator=coordinator,
    )

    # https://developers.home-assistant.io/docs/integration_fetching_data#coordinated-single-api-poll-for-data-for-all-entities
    await coordinator.async_config_entry_first_refresh()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # No update listener here: the coordinator saves rotated cookies to the
    # entry, and reloading on each save would restart the whole integration.
    # Reauth reloads the entry by itself.
    coordinator.async_start_keepalive()
    entry.async_on_unload(coordinator.async_stop_keepalive)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: LowiConfigEntry) -> bool:
    """Handle removal of an entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
