"""Tests for the coordinator's data update behaviour."""

from time import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wavespa.const import (
    CONF_API_ROOT,
    CONF_API_ROOT_EU,
    CONF_UID,
    CONF_USER_TOKEN,
    CONF_USER_TOKEN_EXPIRY,
    DOMAIN,
)
from custom_components.wavespa.coordinator import WavespaUpdateCoordinator
from custom_components.wavespa.wavespa.api import (
    WavespaApi,
    WavespaApiResults,
    WavespaIncorrectPasswordException,
    WavespaOfflineException,
    WavespaTokenInvalidException,
)
from custom_components.wavespa.wavespa.model import WavespaDevice, WavespaUserToken

_GET_USER_TOKEN = "custom_components.wavespa.wavespa.api.WavespaApi.get_user_token"
_FAR_FUTURE = int(time()) + 365 * 24 * 60 * 60
_NEW_TOKEN = WavespaUserToken(user_id="uid", user_token="new_token", expiry=_FAR_FUTURE)


def _make_coordinator(
    hass: HomeAssistant, expiry: int = _FAR_FUTURE
) -> tuple[WavespaUpdateCoordinator, MagicMock]:
    """Build a coordinator over a mocked API."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "test@example.org",
            CONF_PASSWORD: "P@asw0rd",
            CONF_API_ROOT: CONF_API_ROOT_EU,
            CONF_USER_TOKEN: "old_token",
            CONF_USER_TOKEN_EXPIRY: expiry,
            CONF_UID: "uid",
        },
        entry_id="test",
    )
    config_entry.add_to_hass(hass)
    api = MagicMock(spec=WavespaApi)
    api.devices = {}
    return WavespaUpdateCoordinator(hass, config_entry, api), api


async def test_invalid_token_logs_in_again_without_reauth(hass: HomeAssistant):
    """An expired token is replaced silently while the password still works.

    Asking the user to re-enter a password that is still valid just because
    the token aged out was the bug this replaces.
    """
    coordinator, api = _make_coordinator(hass)
    expected = WavespaApiResults({})
    api.fetch_data.side_effect = [WavespaTokenInvalidException(), expected]
    coordinator.websocket = MagicMock()

    with patch(_GET_USER_TOKEN, AsyncMock(return_value=_NEW_TOKEN)) as login:
        assert await coordinator._async_update_data() is expected

    login.assert_awaited_once()
    api.set_user_token.assert_called_once_with("new_token")
    coordinator.websocket.update_token.assert_called_once_with("new_token")
    assert coordinator.config_entry.data[CONF_USER_TOKEN] == "new_token"
    assert coordinator.config_entry.data[CONF_USER_TOKEN_EXPIRY] == _FAR_FUTURE


async def test_invalid_token_and_refused_password_triggers_reauth(
    hass: HomeAssistant,
):
    """Reauth is requested only once logging in again also fails.

    Escaping as a generic exception would become UpdateFailed, which leaves
    the entities permanently unavailable with no way for the user to fix it.
    """
    coordinator, api = _make_coordinator(hass)
    api.fetch_data.side_effect = WavespaTokenInvalidException()

    with (
        patch(
            _GET_USER_TOKEN,
            AsyncMock(side_effect=WavespaIncorrectPasswordException()),
        ),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await coordinator._async_update_data()


async def test_invalid_token_during_bindings_refresh_is_not_swallowed(
    hass: HomeAssistant,
):
    """Test the bindings refresh doesn't swallow an auth failure.

    Its broad except is there to let a failed device-list refresh fall
    through to the status fetch, which an auth failure must not do.
    """
    coordinator, api = _make_coordinator(hass)
    api.refresh_bindings.side_effect = WavespaTokenInvalidException()

    with (
        patch(
            _GET_USER_TOKEN,
            AsyncMock(side_effect=WavespaIncorrectPasswordException()),
        ),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await coordinator._async_update_data()

    # The auth failure short-circuits the update
    api.fetch_data.assert_not_called()


async def test_token_close_to_expiry_is_refreshed_before_fetching(
    hass: HomeAssistant,
):
    """A long-running instance renews the token before it can be rejected."""
    coordinator, api = _make_coordinator(hass, expiry=int(time()) + 60)
    api.fetch_data.return_value = WavespaApiResults({})

    with patch(_GET_USER_TOKEN, AsyncMock(return_value=_NEW_TOKEN)) as login:
        await coordinator._async_update_data()

    login.assert_awaited_once()
    api.set_user_token.assert_called_once_with("new_token")


async def test_token_far_from_expiry_is_reused(hass: HomeAssistant):
    """No login happens while the stored token has plenty of life left."""
    coordinator, api = _make_coordinator(hass)
    api.fetch_data.return_value = WavespaApiResults({})

    with patch(_GET_USER_TOKEN, AsyncMock()) as login:
        await coordinator._async_update_data()

    login.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [WavespaOfflineException(), TimeoutError(), KeyError("attr")],
)
async def test_expected_failures_raise_update_failed(hass: HomeAssistant, error):
    """Ordinary failures become UpdateFailed rather than a logged traceback."""
    coordinator, api = _make_coordinator(hass)
    api.fetch_data.side_effect = error

    with pytest.raises(UpdateFailed) as excinfo:
        await coordinator._async_update_data()

    assert excinfo.value.translation_key == "update_failed"


async def test_bindings_refresh_failure_still_serves_devices(hass: HomeAssistant):
    """Test a non-auth bindings failure falls through to the status fetch."""
    coordinator, api = _make_coordinator(hass)
    api.refresh_bindings.side_effect = TimeoutError("upstream is slow")
    expected = WavespaApiResults({})
    api.fetch_data.return_value = expected

    assert await coordinator._async_update_data() is expected


async def test_bindings_refresh_updates_the_device_registry(hass: HomeAssistant):
    """A firmware change reaches the device page without a reload."""
    coordinator, api = _make_coordinator(hass)
    registry = dr.async_get(hass)
    registry_entry = registry.async_get_or_create(
        config_entry_id=coordinator.config_entry.entry_id,
        identifiers={(DOMAIN, "did")},
        name="Spa",
        sw_version="MCU old / Wi-Fi old",
    )
    api.devices = {
        "did": WavespaDevice(
            protocol_version=2,
            device_id="did",
            product_name="Wave_SPA_EU",
            alias="Garden spa",
            mcu_soft_version="2.0",
            mcu_hard_version="HW1",
            wifi_soft_version="3.0",
            wifi_hard_version="HW2",
            is_online=True,
        )
    }
    api.fetch_data.return_value = WavespaApiResults({})

    await coordinator._async_update_data()

    updated = registry.async_get(registry_entry.id)
    assert updated is not None
    assert updated.name == "Garden spa"
    assert updated.model == "Wave_SPA_EU"
    assert updated.sw_version == "MCU 2.0 / Wi-Fi 3.0"
    assert updated.hw_version == "MCU HW1 / Wi-Fi HW2"


async def test_websocket_login_failures_refresh_the_token(hass: HomeAssistant):
    """Repeated WebSocket login refusals obtain a fresh token, throttled."""
    coordinator, api = _make_coordinator(hass)

    with patch(_GET_USER_TOKEN, AsyncMock(return_value=_NEW_TOKEN)) as login:
        coordinator.handle_websocket_login_failed()
        await hass.async_block_till_done()
        # A second report inside the throttle window does nothing.
        coordinator.handle_websocket_login_failed()
        await hass.async_block_till_done()

    login.assert_awaited_once()
    api.set_user_token.assert_called_once_with("new_token")


async def test_websocket_login_failure_with_refused_password_starts_reauth(
    hass: HomeAssistant,
):
    """If the password itself is refused, the user is asked to fix it."""
    coordinator, _api = _make_coordinator(hass)

    with (
        patch(
            _GET_USER_TOKEN,
            AsyncMock(side_effect=WavespaIncorrectPasswordException()),
        ),
        patch.object(coordinator.config_entry, "async_start_reauth") as reauth,
    ):
        coordinator.handle_websocket_login_failed()
        await hass.async_block_till_done()

    reauth.assert_called_once_with(hass)


async def test_websocket_token_refresh_failure_is_contained(hass: HomeAssistant):
    """A network failure during the refresh is logged, not raised."""
    coordinator, api = _make_coordinator(hass)

    with patch(_GET_USER_TOKEN, AsyncMock(side_effect=TimeoutError())):
        coordinator.handle_websocket_login_failed()
        await hass.async_block_till_done()

    api.set_user_token.assert_not_called()
