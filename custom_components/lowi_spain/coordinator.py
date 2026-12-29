"""DataUpdateCoordinator for lowi."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import LowiApiAuthenticationError, LowiApiError, LowiApiWafChallengeError
from .const import CONF_COOKIES, CONF_SSO_COOKIES, KEEPALIVE_INTERVAL

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.core import CALLBACK_TYPE

    from .api import LowiAccountData
    from .data import LowiConfigEntry


class LowiDataUpdateCoordinator(DataUpdateCoordinator["LowiAccountData"]):
    """Coordinator that polls Lowi for usage data across all phone lines."""

    config_entry: LowiConfigEntry
    _keepalive_unsub: CALLBACK_TYPE | None = None
    _keepalive_started: datetime | None = None
    _keepalive_failing = False

    @callback
    def async_start_keepalive(self) -> None:
        """Start renewing the Lowi session between polls, until unload."""
        self._keepalive_started = dt_util.utcnow()
        self._keepalive_unsub = async_track_time_interval(
            self.hass,
            self._async_keep_alive,
            KEEPALIVE_INTERVAL,
            name="Lowi session keepalive",
            cancel_on_shutdown=True,
        )

    @callback
    def async_stop_keepalive(self) -> None:
        """Stop renewing the session. Safe to call more than once."""
        if self._keepalive_unsub is not None:
            self._keepalive_unsub()
            self._keepalive_unsub = None

    async def _async_keep_alive(self, _now: datetime) -> None:
        """Renew the session once; ask for reauth if Lowi has ended it."""
        try:
            await self.config_entry.runtime_data.client.async_keep_alive()
        except LowiApiAuthenticationError:
            # Nothing left to keep alive: a new login reloads the entry, which
            # starts a new keepalive. The elapsed time is logged because it
            # reveals Lowi's (otherwise unknown) maximum session length.
            self.async_stop_keepalive()
            self.logger.warning(
                "Lowi ended the login session %s after this entry was loaded, "
                "despite renewing it every %s; a new SMS code is needed",
                dt_util.utcnow() - self._keepalive_started,
                KEEPALIVE_INTERVAL,
            )
            self.config_entry.async_start_reauth(self.hass)
        except LowiApiError as exception:
            # Network/WAF trouble says nothing about the session: try again
            # at the next interval. Warn once per outage, not every interval.
            self.logger.log(
                logging.DEBUG if self._keepalive_failing else logging.WARNING,
                "Lowi session keepalive failed, retrying in %s: %s",
                KEEPALIVE_INTERVAL,
                exception,
            )
            self._keepalive_failing = True
        else:
            self.logger.log(
                logging.INFO if self._keepalive_failing else logging.DEBUG,
                "Lowi session keepalive succeeded",
            )
            self._keepalive_failing = False
            self._async_persist_cookies_if_changed()

    async def _async_update_data(self) -> LowiAccountData:
        """Fetch the latest account summary and per-line usage."""
        try:
            data = await self.config_entry.runtime_data.client.async_get_account_data()
        except LowiApiAuthenticationError as exception:
            raise ConfigEntryAuthFailed(exception) from exception
        except LowiApiWafChallengeError as exception:
            # Not an auth failure: don't force reauth, just retry next
            # interval. See api.py's LowiApiWafChallengeError docstring.
            raise UpdateFailed(exception) from exception
        except LowiApiError as exception:
            raise UpdateFailed(exception) from exception

        self._async_persist_cookies_if_changed()
        return data

    def _async_persist_cookies_if_changed(self) -> None:
        """
        Save rotated cookies to the config entry, if a silent refresh rotated them.

        async_get_account_data() may have silently minted a fresh `sessionid`
        (and possibly rotated Keycloak SSO cookies) via _async_silent_reauth()
        when the previous session had expired. That happens entirely inside
        the live aiohttp session, so without this it would only last until
        the next Home Assistant restart, at which point the stale persisted
        cookies would need a silent refresh all over again anyway - fine, but
        pointless churn. Comparing before writing avoids updating the config
        entry on every single poll when nothing actually rotated.
        """
        entry = self.config_entry
        client = entry.runtime_data.client
        cookies = client.export_cookies()
        sso_cookies = client.export_sso_cookies()
        if cookies == entry.data.get(CONF_COOKIES) and sso_cookies == entry.data.get(
            CONF_SSO_COOKIES,
        ):
            return

        self.hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_COOKIES: cookies, CONF_SSO_COOKIES: sso_cookies},
        )
        # Names/counts only (never values). Seeing this line means a silent
        # refresh actually minted a fresh session and it was persisted, so the
        # next restart shouldn't need interactive reauth.
        self.logger.debug(
            "Persisted rotated Lowi cookies: %d portal %s, %d SSO %s",
            len(cookies),
            sorted(cookies),
            len(sso_cookies),
            sorted(sso_cookies),
        )
