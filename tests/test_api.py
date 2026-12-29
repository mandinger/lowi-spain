"""Tests for the Lowi API client."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import patch

import aiohttp
import pytest
from yarl import URL

from custom_components.lowi_spain.api import (
    _KEYCLOAK_REALM_URL,
    API_BASE_URL,
    KEYCLOAK_BASE_URL,
    MILOWI_API_BASE_URL,
    PORTAL_BASE_URL,
    LowiAccountData,
    LowiAccountSummary,
    LowiApiAuthenticationError,
    LowiApiClient,
    LowiApiCommunicationError,
    LowiApiError,
    LowiApiWafChallengeError,
    PhoneOption,
    _extract_phone_options,
    _is_keycloak_login_form,
)

from .const import (
    ACCOUNT_ID_PRIMARY,
    INTERNET_ACCOUNT_ID,
    LOGIN_ERROR_HTML,
    MOCK_BILLINGS_RESPONSE,
    MOCK_CONSUMPTIONS_RESPONSE,
    MOCK_SUBSCRIPTIONS_RESPONSE,
    MSISDN_PRIMARY,
    MSISDN_SECONDARY,
    WAF_CHALLENGE_BODY,
    login_page_html,
    multi_phone_select_html,
    otp_form_html,
    phone_select_html,
)

if TYPE_CHECKING:
    from pytest_homeassistant_custom_component.test_util.aiohttp import (
        AiohttpClientMocker,
    )

_ENTRY_URL = f"{PORTAL_BASE_URL}/login/"
_LOGIN_ACTION_URL = f"{PORTAL_BASE_URL}/login-step"
_PHONE_ACTION_URL = f"{PORTAL_BASE_URL}/phone-step"
_OTP_ACTION_URL = f"{PORTAL_BASE_URL}/otp-step"


def _client_from_mocker(
    aioclient_mock: AiohttpClientMocker,
) -> tuple[LowiApiClient, aiohttp.ClientSession]:
    session = aioclient_mock.create_session(asyncio.get_running_loop())
    client = LowiApiClient("12345678A", "test-password", session)
    return client, session


def test_extract_phone_options_from_select() -> None:
    """Phone options (value + visible label) are found in a <select> dropdown."""
    html = (
        '<form><select name="selectedPhone">'
        '<option value="">Choose...</option>'
        '<option value="7192706">***379</option>'
        '<option value="7192704">***579</option>'
        "</select></form>"
    )
    assert _extract_phone_options(html) == [
        PhoneOption(value="7192706", label="***379"),
        PhoneOption(value="7192704", label="***579"),
    ]


def test_extract_phone_options_from_labelled_radio_inputs() -> None:
    """Phone options are found when rendered as radio <input>s with <label>s."""
    html = (
        "<form>"
        '<input type="radio" id="phone-7192706" name="selectedPhone" value="7192706"/>'
        '<label for="phone-7192706">***379</label>'
        '<input type="radio" id="phone-7192704" name="selectedPhone" value="7192704"/>'
        '<label for="phone-7192704">***579</label>'
        "</form>"
    )
    assert _extract_phone_options(html) == [
        PhoneOption(value="7192706", label="***379"),
        PhoneOption(value="7192704", label="***579"),
    ]


def test_extract_phone_options_from_unlabelled_radio_input() -> None:
    """An unlabelled radio <input> still yields a usable option (value as label)."""
    html = '<form><input type="radio" name="selectedPhone" value="7192706"/></form>'
    assert _extract_phone_options(html) == [
        PhoneOption(value="7192706", label="7192706"),
    ]


def test_extract_phone_options_absent() -> None:
    """No phone field present yields an empty list (surfaced as an error upstream)."""
    assert _extract_phone_options("<form><input name='code'/></form>") == []


def test_is_keycloak_login_form_detects_password_field() -> None:
    """A page carrying a password input is classified as the login form."""
    html = (
        '<form id="kc-form-login"><input name="username"/>'
        '<input name="password" type="password"/></form>'
    )
    assert _is_keycloak_login_form(html) is True


def test_is_keycloak_login_form_false_for_authenticated_page() -> None:
    """An authenticated portal page (no password field) is not a login form."""
    assert _is_keycloak_login_form("<html><body>Mi Lowi</body></html>") is False
    # The OTP and phone-select steps aren't the credentials form either.
    assert _is_keycloak_login_form('<form><input name="code"/></form>') is False


def _register_happy_path_login(
    aioclient_mock: AiohttpClientMocker,
    *,
    phone_id: str = ACCOUNT_ID_PRIMARY,
) -> None:
    aioclient_mock.get(_ENTRY_URL, text=login_page_html(_LOGIN_ACTION_URL))
    aioclient_mock.post(
        _LOGIN_ACTION_URL,
        text=phone_select_html(_PHONE_ACTION_URL, phone_id),
    )
    aioclient_mock.post(_PHONE_ACTION_URL, text=otp_form_html(_OTP_ACTION_URL))


async def test_start_login_returns_single_phone_option(
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A single offered phone number is returned for the caller to select."""
    _register_happy_path_login(aioclient_mock)
    client, session = _client_from_mocker(aioclient_mock)
    try:
        options = await client.async_start_login()
    finally:
        await session.close()

    assert options == [PhoneOption(value=ACCOUNT_ID_PRIMARY, label=ACCOUNT_ID_PRIMARY)]
    assert client._phone_action_url == _PHONE_ACTION_URL


async def test_start_login_sends_remember_me(
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """The credentials POST asks Keycloak for a long-lived SSO session."""
    _register_happy_path_login(aioclient_mock)
    client, session = _client_from_mocker(aioclient_mock)
    try:
        await client.async_start_login()
    finally:
        await session.close()

    credentials_call = next(
        call for call in aioclient_mock.mock_calls if call[1] == URL(_LOGIN_ACTION_URL)
    )
    assert credentials_call[2]["rememberMe"] == "on"


async def test_start_login_returns_multiple_phone_options(
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A multi-line account's offered phone numbers are all returned."""
    aioclient_mock.get(_ENTRY_URL, text=login_page_html(_LOGIN_ACTION_URL))
    aioclient_mock.post(
        _LOGIN_ACTION_URL,
        text=multi_phone_select_html(
            _PHONE_ACTION_URL,
            [(MSISDN_PRIMARY, "***222"), (MSISDN_SECONDARY, "***444")],
        ),
    )
    client, session = _client_from_mocker(aioclient_mock)
    try:
        options = await client.async_start_login()
    finally:
        await session.close()

    assert options == [
        PhoneOption(value=MSISDN_PRIMARY, label="***222"),
        PhoneOption(value=MSISDN_SECONDARY, label="***444"),
    ]


async def test_start_login_invalid_credentials(
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Wrong credentials on the first Keycloak step raise an auth error."""
    aioclient_mock.get(_ENTRY_URL, text=login_page_html(_LOGIN_ACTION_URL))
    aioclient_mock.post(_LOGIN_ACTION_URL, text=LOGIN_ERROR_HTML)
    client, session = _client_from_mocker(aioclient_mock)
    try:
        with pytest.raises(LowiApiAuthenticationError):
            await client.async_start_login()
    finally:
        await session.close()


async def test_select_phone_before_start_login_raises() -> None:
    """Calling async_select_phone() before async_start_login() is a bug."""
    session = aiohttp.ClientSession()
    try:
        client = LowiApiClient("12345678A", "test-password", session)
        with pytest.raises(LowiApiError):
            await client.async_select_phone(ACCOUNT_ID_PRIMARY)
    finally:
        await session.close()


async def test_submit_otp_success_returns_account_data(
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A correct OTP completes login and returns the merged account data."""
    _register_happy_path_login(aioclient_mock)
    aioclient_mock.post(_OTP_ACTION_URL, text="<html>ok</html>")
    aioclient_mock.get(
        f"{API_BASE_URL}me/subscriptions",
        json=MOCK_SUBSCRIPTIONS_RESPONSE,
    )
    aioclient_mock.get(
        f"{MILOWI_API_BASE_URL}me/consumptions",
        json=MOCK_CONSUMPTIONS_RESPONSE,
    )
    aioclient_mock.get(
        f"{MILOWI_API_BASE_URL}me/billings",
        json=MOCK_BILLINGS_RESPONSE,
    )

    client, session = _client_from_mocker(aioclient_mock)
    try:
        await client.async_start_login()
        await client.async_select_phone(ACCOUNT_ID_PRIMARY)
        data = await client.async_submit_otp("654321")
    finally:
        await session.close()

    assert set(data.lines) == {MSISDN_PRIMARY, MSISDN_SECONDARY}
    assert data.account.current_month_cost == 27.79


async def test_submit_otp_invalid_code(aioclient_mock: AiohttpClientMocker) -> None:
    """An incorrect SMS code raises an auth error."""
    _register_happy_path_login(aioclient_mock)
    aioclient_mock.post(
        _OTP_ACTION_URL,
        text='<html><body><span class="kc-feedback-text">Bad code</span></body></html>',
    )

    client, session = _client_from_mocker(aioclient_mock)
    try:
        await client.async_start_login()
        await client.async_select_phone(ACCOUNT_ID_PRIMARY)
        with pytest.raises(LowiApiAuthenticationError):
            await client.async_submit_otp("000000")
    finally:
        await session.close()


async def test_submit_otp_can_be_corrected_after_unmarked_rejection(
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Getting the code form back is a rejection; the retry uses its new URL."""
    new_action_url = f"{PORTAL_BASE_URL}/otp-step-2"
    _register_happy_path_login(aioclient_mock)
    aioclient_mock.post(_OTP_ACTION_URL, text=otp_form_html(new_action_url))
    aioclient_mock.post(new_action_url, text="<html>ok</html>")
    account_data = LowiAccountData(account=LowiAccountSummary(), lines={})

    client, session = _client_from_mocker(aioclient_mock)
    try:
        await client.async_start_login()
        await client.async_select_phone(ACCOUNT_ID_PRIMARY)
        with pytest.raises(LowiApiAuthenticationError):
            await client.async_submit_otp("000000")
        with patch.object(client, "async_get_account_data", return_value=account_data):
            assert await client.async_submit_otp("654321") is account_data
    finally:
        await session.close()


async def test_submit_otp_retry_after_accepted_code_only_refetches(
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Once accepted, a single-use code isn't posted again when data fails."""
    _register_happy_path_login(aioclient_mock)
    aioclient_mock.post(_OTP_ACTION_URL, text="<html>ok</html>")
    account_data = LowiAccountData(account=LowiAccountSummary(), lines={})

    client, session = _client_from_mocker(aioclient_mock)
    try:
        await client.async_start_login()
        await client.async_select_phone(ACCOUNT_ID_PRIMARY)
        with patch.object(
            client,
            "async_get_account_data",
            side_effect=[LowiApiAuthenticationError("rejected"), account_data],
        ):
            with pytest.raises(LowiApiCommunicationError):
                await client.async_submit_otp("654321")
            calls = aioclient_mock.call_count
            assert await client.async_submit_otp("654321") is account_data
            assert aioclient_mock.call_count == calls
    finally:
        await session.close()


async def test_get_account_data_merges_usage_and_billing(
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Live usage overrides contracted figures and is merged in by subscription_id."""
    aioclient_mock.get(
        f"{API_BASE_URL}me/subscriptions",
        json=MOCK_SUBSCRIPTIONS_RESPONSE,
    )
    aioclient_mock.get(
        f"{MILOWI_API_BASE_URL}me/consumptions",
        json=MOCK_CONSUMPTIONS_RESPONSE,
    )
    aioclient_mock.get(
        f"{MILOWI_API_BASE_URL}me/billings",
        json=MOCK_BILLINGS_RESPONSE,
    )
    client, session = _client_from_mocker(aioclient_mock)
    try:
        data = await client.async_get_account_data()
    finally:
        await session.close()

    primary = data.lines[MSISDN_PRIMARY]
    assert primary.subscription_id == ACCOUNT_ID_PRIMARY
    assert primary.data_total_mb == pytest.approx(400 * 1024)
    assert primary.data_remaining_mb == pytest.approx(398.9 * 1024)
    assert primary.data_used_mb == pytest.approx(1.1 * 1024)
    assert primary.data_included_mb == pytest.approx(150 * 1024)
    # consumptions' `extra` (250GB) overrides the subscriptions' BOND_DATA addon (50GB).
    assert primary.bonus_data_mb == pytest.approx(250 * 1024)
    assert primary.data_unlimited is False
    assert primary.voice_unlimited is True
    assert primary.roaming_zones == ["1"]
    assert primary.extra_sections == [
        {
            "name": "Acumulados del mes anterior",
            "quantity": {"value": "198.9", "unit": "GB"},
        },
    ]

    secondary = data.lines[MSISDN_SECONDARY]
    assert secondary.bonus_data_mb is None  # no addon, and consumptions' extra is None

    assert INTERNET_ACCOUNT_ID not in {
        line.subscription_id for line in data.lines.values()
    }

    assert data.account.current_month_cost == 27.79
    assert data.account.billing_period_end == 1785535199
    assert data.account.last_invoice_amount == 28.36
    assert data.account.last_invoice_status == "PAID"
    assert data.account.last_invoice_date == 1780264800


async def test_waf_challenge_detected_on_api_call(
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """An Incapsula challenge page on the API is surfaced as a distinct error."""
    aioclient_mock.get(
        f"{API_BASE_URL}me/subscriptions",
        text=WAF_CHALLENGE_BODY,
        headers={"X-Iinfo": "1-2-3", "Content-Type": "text/html"},
    )
    client, session = _client_from_mocker(aioclient_mock)
    try:
        with pytest.raises(LowiApiWafChallengeError):
            await client.async_get_account_data()
    finally:
        await session.close()


async def test_expired_session_surfaces_as_auth_error(
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A non-JSON response (redirected to the login page) means auth failed."""
    aioclient_mock.get(
        f"{API_BASE_URL}me/subscriptions",
        text="<html>please log in</html>",
        headers={"Content-Type": "text/html"},
    )
    client, session = _client_from_mocker(aioclient_mock)
    try:
        with pytest.raises(LowiApiAuthenticationError):
            await client.async_get_account_data()
    finally:
        await session.close()


async def test_async_silent_reauth_replays_login_entry_point(
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """
    The silent-refresh dance replays the same GET /milowi/login/ as a fresh login.

    Confirmed by a captured "already logged in" browser reload: there's no
    hand-built prompt=none Keycloak call - Django's own /login/ redirect is
    what lets a returning session skip the login form.
    """
    aioclient_mock.get(_ENTRY_URL, text="<html>redirected into the portal</html>")
    client, session = _client_from_mocker(aioclient_mock)
    try:
        await client._async_silent_reauth()
    finally:
        await session.close()

    assert any(
        call[1].path == URL(_ENTRY_URL).path for call in aioclient_mock.mock_calls
    )


async def test_get_account_data_recovers_via_silent_reauth() -> None:
    """
    An expired session triggers one silent refresh, then a retry that succeeds.

    This is the core "seamless reauth" behavior: a session-expired failure on
    the first attempt must not surface to the caller if a silent Keycloak SSO
    refresh (rememberMe'd at login) lets the retry succeed.
    """
    session = aiohttp.ClientSession()
    try:
        client = LowiApiClient("12345678A", "test-password", session)
        account_data = LowiAccountData(account=LowiAccountSummary(), lines={})
        with (
            patch.object(
                client,
                "_async_fetch_account_data",
                side_effect=[LowiApiAuthenticationError("expired"), account_data],
            ) as fetch_mock,
            patch.object(
                client,
                "_async_silent_reauth",
                return_value=None,
            ) as reauth_mock,
        ):
            result = await client.async_get_account_data()
    finally:
        await session.close()

    assert result is account_data
    assert fetch_mock.call_count == 2
    reauth_mock.assert_called_once()


async def test_get_account_data_raises_when_silent_reauth_does_not_help() -> None:
    """
    A still-failing retry after silent reauth surfaces the real auth error.

    This means the Keycloak SSO session itself has expired (not just the
    short-lived portal session), so the caller must fall back to Home
    Assistant's interactive reauth rather than retrying forever.
    """
    session = aiohttp.ClientSession()
    try:
        client = LowiApiClient("12345678A", "test-password", session)
        with (
            patch.object(
                client,
                "_async_fetch_account_data",
                side_effect=LowiApiAuthenticationError("expired"),
            ),
            patch.object(client, "_async_silent_reauth", return_value=None),
            pytest.raises(LowiApiAuthenticationError),
        ):
            await client.async_get_account_data()
    finally:
        await session.close()


async def test_get_account_data_waf_during_silent_reauth_propagates() -> None:
    """
    A WAF challenge during the silent-refresh attempt isn't masked as an auth error.

    Mirrors the coordinator-level invariant (test_waf_challenge_does_not_trigger_reauth)
    one layer down: a WAF block must never be conflated with "needs reauth".
    """
    session = aiohttp.ClientSession()
    try:
        client = LowiApiClient("12345678A", "test-password", session)
        with (
            patch.object(
                client,
                "_async_fetch_account_data",
                side_effect=LowiApiAuthenticationError("expired"),
            ),
            patch.object(
                client,
                "_async_silent_reauth",
                side_effect=LowiApiWafChallengeError("blocked"),
            ),
            pytest.raises(LowiApiWafChallengeError),
        ):
            await client.async_get_account_data()
    finally:
        await session.close()


async def test_get_account_data_falls_back_to_reauth_on_silent_reauth_loop() -> None:
    """
    A redirect loop during the silent refresh becomes an auth failure, not a comms error.

    A Keycloak redirect loop surfaces from _async_silent_reauth() as a
    LowiApiCommunicationError. If that propagated as-is, the coordinator would
    treat a permanently-broken refresh as a transient network blip and keep
    retrying forever without ever prompting the user. It must instead fall
    back to interactive reauth, i.e. surface the original auth failure.
    """
    session = aiohttp.ClientSession()
    try:
        client = LowiApiClient("12345678A", "test-password", session)
        with (
            patch.object(
                client,
                "_async_fetch_account_data",
                side_effect=LowiApiAuthenticationError("expired"),
            ),
            patch.object(
                client,
                "_async_silent_reauth",
                side_effect=LowiApiCommunicationError("Redirect loop"),
            ),
            pytest.raises(LowiApiAuthenticationError),
        ):
            await client.async_get_account_data()
    finally:
        await session.close()


async def test_async_silent_reauth_clears_transient_flow_cookies(
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """
    Stale per-flow cookies are dropped before the silent refresh; SSO identity is kept.

    Replaying a dead portal `sessionid` or Keycloak's KC_RESTART/
    AUTH_SESSION_ID was observed to send the silent refresh into an infinite
    redirect loop. Those transient tokens must be cleared first, while the
    durable SSO identity (KEYCLOAK_IDENTITY/KEYCLOAK_SESSION) must survive so
    the refresh still has an SSO session to ride.
    """
    aioclient_mock.get(_ENTRY_URL, text="<html>portal</html>")
    client, session = _client_from_mocker(aioclient_mock)
    try:
        client.import_cookies({"sessionid": "stale-portal-session"})
        client.import_sso_cookies(
            {
                "KC_RESTART": "stale-restart-token",
                "AUTH_SESSION_ID": "stale-auth-session",
                "KEYCLOAK_IDENTITY": "durable-sso-identity",
                "KEYCLOAK_SESSION": "durable-sso-session",
            },
        )

        await client._async_silent_reauth()

        assert "sessionid" not in client.export_cookies()
        sso_after = client.export_sso_cookies()
        assert "KC_RESTART" not in sso_after
        assert "AUTH_SESSION_ID" not in sso_after
        assert sso_after.get("KEYCLOAK_IDENTITY") == "durable-sso-identity"
        assert sso_after.get("KEYCLOAK_SESSION") == "durable-sso-session"
    finally:
        await session.close()


@pytest.mark.parametrize(
    ("html", "url", "expected_error"),
    [
        ("<html></html>", f"{PORTAL_BASE_URL}/", None),
        (
            login_page_html("/authenticate"),
            f"{_KEYCLOAK_REALM_URL}auth",
            LowiApiAuthenticationError,
        ),
        (
            "<html>Server error</html>",
            f"{_KEYCLOAK_REALM_URL}auth",
            LowiApiCommunicationError,
        ),
    ],
)
async def test_keep_alive_classifies_landing_page(
    html: str,
    url: str,
    expected_error: type[LowiApiError] | None,
) -> None:
    """Only a Keycloak login form counts as an expired session."""
    async with aiohttp.ClientSession() as session:
        client = LowiApiClient("12345678A", "password", session)
        with patch.object(client, "_async_silent_reauth", return_value=(html, url)):
            if expected_error is None:
                await client.async_keep_alive()
            else:
                with pytest.raises(expected_error):
                    await client.async_keep_alive()


async def test_communication_error_on_transport_failure() -> None:
    """A transport-level failure is surfaced as a communication error."""
    session = aiohttp.ClientSession()
    client = LowiApiClient("12345678A", "test-password", session)
    try:
        with (
            patch.object(
                session,
                "request",
                side_effect=aiohttp.ClientConnectionError("boom"),
            ),
            pytest.raises(LowiApiCommunicationError),
        ):
            await client.async_get_account_data()
    finally:
        await session.close()


async def test_export_import_cookies_roundtrip() -> None:
    """Cookies exported from one client can restore a session on another."""
    session = aiohttp.ClientSession()
    try:
        client = LowiApiClient("12345678A", "test-password", session)
        session.cookie_jar.update_cookies(
            {"sessionid": "abc123"},
            response_url=URL(PORTAL_BASE_URL),
        )

        cookies = client.export_cookies()
        assert cookies.get("sessionid") == "abc123"

        fresh_session = aiohttp.ClientSession()
        try:
            fresh_client = LowiApiClient("12345678A", "test-password", fresh_session)
            fresh_client.import_cookies(cookies)
            assert fresh_client.export_cookies().get("sessionid") == "abc123"
        finally:
            await fresh_session.close()
    finally:
        await session.close()


async def test_export_import_sso_cookies_roundtrip() -> None:
    """
    SSO cookies exported from one client can restore a session on another.

    Seeded at _KEYCLOAK_REALM_URL (.../realms/milowi/), matching how Keycloak
    actually scopes these cookies via a Path attribute - a regression test
    for a bug where filtering against the bare host (KEYCLOAK_BASE_URL, no
    path) silently excluded them from export_sso_cookies(), so persisted SSO
    cookies never actually survived a restart even though the live in-memory
    session kept working.
    """
    session = aiohttp.ClientSession()
    try:
        client = LowiApiClient("12345678A", "test-password", session)
        session.cookie_jar.update_cookies(
            {"KEYCLOAK_IDENTITY": "sso-token"},
            response_url=URL(_KEYCLOAK_REALM_URL),
        )

        cookies = client.export_sso_cookies()
        assert cookies.get("KEYCLOAK_IDENTITY") == "sso-token"
        # The portal (www.lowi.es) export must not pick up SSO-host cookies.
        assert "KEYCLOAK_IDENTITY" not in client.export_cookies()
        # Regression check: filtering from the bare host (the old, buggy
        # behavior) can't see a realm-path-scoped cookie - proving the
        # realm-scoped path is what actually makes export_sso_cookies() work.
        bare_host_cookies = {
            name: morsel.value
            for name, morsel in session.cookie_jar.filter_cookies(
                URL(KEYCLOAK_BASE_URL),
            ).items()
        }
        assert "KEYCLOAK_IDENTITY" not in bare_host_cookies

        fresh_session = aiohttp.ClientSession()
        try:
            fresh_client = LowiApiClient("12345678A", "test-password", fresh_session)
            fresh_client.import_sso_cookies(cookies)
            assert fresh_client.export_sso_cookies().get("KEYCLOAK_IDENTITY") == (
                "sso-token"
            )
        finally:
            await fresh_session.close()
    finally:
        await session.close()
