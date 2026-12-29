"""Tests for the Lowi data update coordinator."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.lowi_spain.api import (
    LowiAccountData,
    LowiAccountSummary,
    LowiApiAuthenticationError,
    LowiApiCommunicationError,
    LowiApiWafChallengeError,
    LowiSubscriptionSummary,
)
from custom_components.lowi_spain.const import (
    CONF_COOKIES,
    CONF_SSO_COOKIES,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    KEEPALIVE_INTERVAL,
    LOGGER,
)
from custom_components.lowi_spain.coordinator import LowiDataUpdateCoordinator
from custom_components.lowi_spain.data import LowiData

from .const import ACCOUNT_ID_PRIMARY, MOCK_CONFIG, MSISDN_PRIMARY

if TYPE_CHECKING:
    import pytest
    from homeassistant.core import HomeAssistant


async def _make_coordinator(
    hass: HomeAssistant,
    client: AsyncMock,
    *,
    extra_data: dict | None = None,
) -> LowiDataUpdateCoordinator:
    """Build a coordinator wired to a mocked API client, without a full setup."""
    entry = MockConfigEntry(domain=DOMAIN, data={**MOCK_CONFIG, **(extra_data or {})})
    entry.add_to_hass(hass)
    coordinator = LowiDataUpdateCoordinator(
        hass=hass,
        logger=LOGGER,
        name=DOMAIN,
        update_interval=DEFAULT_SCAN_INTERVAL,
        config_entry=entry,
    )
    entry.runtime_data = LowiData(
        client=client, coordinator=coordinator, integration=None
    )
    return coordinator


def _reauth_flows_for_entry(hass: HomeAssistant) -> list[dict]:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"].get("source") == "reauth"
    ]


async def test_successful_update(hass: HomeAssistant) -> None:
    """A successful fetch stores the account data returned by the client."""
    client = AsyncMock()
    account_data = LowiAccountData(
        account=LowiAccountSummary(current_month_cost=12.34),
        lines={
            MSISDN_PRIMARY: LowiSubscriptionSummary(
                msisdn=MSISDN_PRIMARY,
                subscription_id=ACCOUNT_ID_PRIMARY,
            ),
        },
    )
    client.async_get_account_data.return_value = account_data
    coordinator = await _make_coordinator(hass, client)

    await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert coordinator.data is account_data
    assert MSISDN_PRIMARY in coordinator.data.lines
    assert coordinator.data.account.current_month_cost == 12.34


async def test_successful_update_persists_changed_cookies(hass: HomeAssistant) -> None:
    """
    A successful update writes rotated cookies back to the config entry.

    async_get_account_data() may have silently refreshed the session (see
    api.py's _async_silent_reauth()) entirely inside the live aiohttp
    session; without writing the rotated cookies back here, that refresh
    wouldn't survive a Home Assistant restart.
    """
    client = AsyncMock()
    account_data = LowiAccountData(account=LowiAccountSummary(), lines={})
    client.async_get_account_data.return_value = account_data
    client.export_cookies = Mock(return_value={"sessionid": "new-session"})
    client.export_sso_cookies = Mock(return_value={"KEYCLOAK_IDENTITY": "new-sso"})
    coordinator = await _make_coordinator(hass, client)

    await coordinator.async_refresh()

    entry = coordinator.config_entry
    assert entry.data[CONF_COOKIES] == {"sessionid": "new-session"}
    assert entry.data[CONF_SSO_COOKIES] == {"KEYCLOAK_IDENTITY": "new-sso"}


async def test_successful_update_does_not_rewrite_unchanged_cookies(
    hass: HomeAssistant,
) -> None:
    """An update whose exported cookies match what's stored leaves the entry alone."""
    stored_cookies = {"sessionid": "same-session"}
    stored_sso_cookies = {"KEYCLOAK_IDENTITY": "same-sso"}
    client = AsyncMock()
    account_data = LowiAccountData(account=LowiAccountSummary(), lines={})
    client.async_get_account_data.return_value = account_data
    client.export_cookies = Mock(return_value=dict(stored_cookies))
    client.export_sso_cookies = Mock(return_value=dict(stored_sso_cookies))
    coordinator = await _make_coordinator(
        hass,
        client,
        extra_data={CONF_COOKIES: stored_cookies, CONF_SSO_COOKIES: stored_sso_cookies},
    )

    with patch.object(hass.config_entries, "async_update_entry") as update_mock:
        await coordinator.async_refresh()

    update_mock.assert_not_called()


async def test_auth_failure_triggers_reauth(hass: HomeAssistant) -> None:
    """An authentication error triggers Home Assistant's reauth flow."""
    client = AsyncMock()
    client.async_get_account_data.side_effect = LowiApiAuthenticationError("bad creds")
    coordinator = await _make_coordinator(hass, client)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is False
    assert _reauth_flows_for_entry(hass)


async def test_waf_challenge_does_not_trigger_reauth(hass: HomeAssistant) -> None:
    """
    A WAF challenge fails the update but must NOT force a reauth loop.

    This is the most important Lowi-specific regression test: conflating a
    WAF challenge with a credentials failure would make users needlessly
    re-enter correct passwords and increase request volume, worsening WAF
    suspicion (see api.py's LowiApiWafChallengeError docstring).
    """
    client = AsyncMock()
    client.async_get_account_data.side_effect = LowiApiWafChallengeError("blocked")
    coordinator = await _make_coordinator(hass, client)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is False
    assert not _reauth_flows_for_entry(hass)


async def test_communication_error_does_not_trigger_reauth(hass: HomeAssistant) -> None:
    """A transport failure fails the update but must NOT force a reauth loop."""
    client = AsyncMock()
    client.async_get_account_data.side_effect = LowiApiCommunicationError("down")
    coordinator = await _make_coordinator(hass, client)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is False
    assert not _reauth_flows_for_entry(hass)


async def _fire_keepalive(hass: HomeAssistant, times: int = 1) -> None:
    async_fire_time_changed(
        hass, dt_util.utcnow() + times * KEEPALIVE_INTERVAL, fire_all=True
    )
    await hass.async_block_till_done()


async def test_keepalive_renews_and_persists_session(hass: HomeAssistant) -> None:
    """The keepalive renews the session between polls and saves its cookies."""
    client = AsyncMock()
    client.export_cookies = Mock(return_value={"sessionid": "renewed"})
    client.export_sso_cookies = Mock(return_value={"KEYCLOAK_IDENTITY": "renewed"})
    coordinator = await _make_coordinator(hass, client)
    coordinator.async_start_keepalive()

    await _fire_keepalive(hass)

    client.async_keep_alive.assert_awaited_once()
    assert coordinator.config_entry.data[CONF_COOKIES] == {"sessionid": "renewed"}
    coordinator.async_stop_keepalive()


async def test_keepalive_expired_session_starts_reauth_and_stops(
    hass: HomeAssistant,
) -> None:
    """An ended SSO session prompts for reauth and stops further renewals."""
    client = AsyncMock()
    client.async_keep_alive.side_effect = LowiApiAuthenticationError("expired")
    coordinator = await _make_coordinator(hass, client)
    coordinator.async_start_keepalive()

    await _fire_keepalive(hass)
    await _fire_keepalive(hass, times=2)

    client.async_keep_alive.assert_awaited_once()
    assert _reauth_flows_for_entry(hass)


async def test_keepalive_transient_error_does_not_trigger_reauth(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A network failure warns once and keeps going, without reauth."""
    client = AsyncMock()
    client.async_keep_alive.side_effect = LowiApiCommunicationError("down")
    coordinator = await _make_coordinator(hass, client)
    coordinator.async_start_keepalive()

    await _fire_keepalive(hass)
    await _fire_keepalive(hass, times=2)

    assert client.async_keep_alive.await_count == 2
    warnings = [
        record
        for record in caplog.records
        if record.levelname == "WARNING" and "keepalive failed" in record.message
    ]
    assert len(warnings) == 1
    assert not _reauth_flows_for_entry(hass)
    coordinator.async_stop_keepalive()
