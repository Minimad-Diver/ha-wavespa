"""Test wavespa setup process."""

import asyncio
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wavespa import WavespaUpdateCoordinator
from custom_components.wavespa.wavespa.api import WavespaApi, WavespaApiResults
from custom_components.wavespa.wavespa.model import WavespaDevice, WavespaUserToken
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from custom_components.wavespa.const import (
    CONF_API_ROOT,
    CONF_API_ROOT_EU,
    CONF_UID,
    CONF_USER_TOKEN,
    CONF_USER_TOKEN_EXPIRY,
    DOMAIN,
)

_DEVICE = WavespaDevice(
    protocol_version=1,
    device_id="did",
    product_name="Wave Spa",
    alias="Spa",
    mcu_soft_version="1",
    mcu_hard_version="1",
    wifi_soft_version="1",
    wifi_hard_version="1",
    is_online=True,
)


async def test_setup_unload_and_reload_entry(hass: HomeAssistant, bypass_get_data):
    """Test entry setup and unload."""

    # This config entry has an auth token that expires far enough in
    # the future that no auth attempt should be made
    future = (datetime.now() + timedelta(days=31)).timestamp()
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "test@example.org",
            CONF_PASSWORD: "P@asw0rd",
            CONF_API_ROOT: CONF_API_ROOT_EU,
            CONF_USER_TOKEN: "t0k3n",
            CONF_USER_TOKEN_EXPIRY: int(future),
            CONF_UID: "uid",
        },
        version=2,
        entry_id="test",
    )
    config_entry.add_to_hass(hass)

    # Set up the entry and assert that the values set during setup are where we expect
    # them to be. Because we have patched the WavespaUpdateCoordinator.async_get_data
    # call, no code from custom_components/wavespa/api.py actually runs.
    with patch(
        "custom_components.wavespa.wavespa.api.WavespaApi.get_user_token"
    ) as get_user_token_fn:
        await hass.config_entries.async_setup(config_entry.entry_id)

    assert isinstance(config_entry.runtime_data, WavespaUpdateCoordinator)

    # The token expires far enough in the future that a call to refresh
    # the token should not be made.
    get_user_token_fn.assert_not_called()

    # Reload the entry and assert that the data from above is still there
    await hass.config_entries.async_reload(config_entry.entry_id)
    assert isinstance(config_entry.runtime_data, WavespaUpdateCoordinator)

    # Unload the entry and verify Home Assistant tore it down
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.NOT_LOADED


class _FakeWebSocket:
    """Stand-in for GizwitsWebSocket that records its own lifecycle."""

    def __init__(self, **kwargs: Any) -> None:
        self.started = False
        self.cancelled = False
        self.disconnected = False

    async def async_run(self) -> None:
        """Keep running until cancelled, like the real supervisor."""
        self.started = True
        try:
            while True:
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            self.cancelled = True
            raise

    async def disconnect(self) -> None:
        """Record the graceful shutdown."""
        self.disconnected = True


async def test_websocket_task_is_cancelled_on_unload(hass: HomeAssistant):
    """Test the WebSocket supervisor doesn't outlive the config entry.

    The task used to be untracked, so a reload left the old client
    reconnecting forever alongside the new one.
    """
    future = (datetime.now() + timedelta(days=31)).timestamp()
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "test@example.org",
            CONF_PASSWORD: "P@asw0rd",
            CONF_API_ROOT: CONF_API_ROOT_EU,
            CONF_USER_TOKEN: "t0k3n",
            CONF_USER_TOKEN_EXPIRY: int(future),
            CONF_UID: "uid",
        },
        version=2,
        entry_id="test",
    )
    config_entry.add_to_hass(hass)

    fake_ws = _FakeWebSocket()

    async def populate_devices(self: WavespaApi) -> None:
        """Give the entry a device, so the WebSocket client gets built."""
        self.devices = {"did": _DEVICE}

    async def fetch_cached(self: WavespaApi) -> WavespaApiResults:
        """Serve the empty state cache instead of calling the API."""
        return self.cached_results()

    with (
        patch.object(WavespaApi, "refresh_bindings", populate_devices),
        patch.object(WavespaApi, "fetch_data", fetch_cached),
        patch("custom_components.wavespa.GizwitsWebSocket", return_value=fake_ws),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)

        # Deliberately not async_block_till_done() - a background task is
        # exactly the thing that doesn't block it, and an untracked one would
        # hang here rather than failing an assertion.
        await asyncio.sleep(0.05)
        assert fake_ws.started

        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await asyncio.sleep(0.05)

    assert fake_ws.disconnected
    assert fake_ws.cancelled


async def test_polling_slows_only_once_websocket_connects(hass: HomeAssistant):
    """Test the slow polling interval is tied to the WebSocket actually connecting.

    Setup used to drop straight to 5-minute polling on the assumption the
    WebSocket would connect. A spa that never managed to connect was then left
    with neither pushes nor timely polling.
    """
    future = (datetime.now() + timedelta(days=31)).timestamp()
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "test@example.org",
            CONF_PASSWORD: "P@asw0rd",
            CONF_API_ROOT: CONF_API_ROOT_EU,
            CONF_USER_TOKEN: "t0k3n",
            CONF_USER_TOKEN_EXPIRY: int(future),
            CONF_UID: "uid",
        },
        version=2,
        entry_id="test",
    )
    config_entry.add_to_hass(hass)

    fake_ws = _FakeWebSocket()

    async def populate_devices(self: WavespaApi) -> None:
        self.devices = {"did": _DEVICE}

    async def fetch_cached(self: WavespaApi) -> WavespaApiResults:
        return self.cached_results()

    with (
        patch.object(WavespaApi, "refresh_bindings", populate_devices),
        patch.object(WavespaApi, "fetch_data", fetch_cached),
        patch(
            "custom_components.wavespa.GizwitsWebSocket", return_value=fake_ws
        ) as ws_cls,
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)

        coordinator = config_entry.runtime_data

        # Nothing has connected yet, so polling is still the only live source
        assert coordinator.update_interval == timedelta(seconds=30)

        # The client is wired to tell the coordinator when that changes
        callbacks = ws_cls.call_args.kwargs
        connect_callback = callbacks["connect_callback"]
        assert connect_callback == coordinator.set_websocket_active

        connect_callback()
        assert coordinator.update_interval == timedelta(seconds=300)

        # A drop and recovery round trip, driven through the same wiring
        callbacks["disconnect_callback"]()
        assert coordinator.update_interval == timedelta(seconds=30)

        connect_callback()
        assert coordinator.update_interval == timedelta(seconds=300)

        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await asyncio.sleep(0.05)


async def test_setup_entry_expired_token(hass: HomeAssistant, bypass_get_data):
    """Test what happens when the auth token needs to be refreshed."""

    # This config entry has an auth token that needs renewal (<30 days)
    future = (datetime.now() + timedelta(days=15)).timestamp()
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "test@example.org",
            CONF_PASSWORD: "P@asw0rd",
            CONF_API_ROOT: CONF_API_ROOT_EU,
            CONF_USER_TOKEN: "t0k3n",
            CONF_USER_TOKEN_EXPIRY: int(future),
        },
        version=2,
        entry_id="test",
    )
    config_entry.add_to_hass(hass)

    # A realistic expiry: one already in the past would make the coordinator
    # log in a second time during the first refresh.
    expected_token = WavespaUserToken(
        user_id="uid",
        user_token="new_token",
        expiry=int((datetime.now() + timedelta(days=90)).timestamp()),
    )

    with patch("custom_components.wavespa.wavespa.api.WavespaApi.get_user_token") as p:
        p.return_value = expected_token
        await hass.config_entries.async_setup(config_entry.entry_id)
        p.assert_called_once()

    updated_entry = hass.config_entries.async_get_entry(config_entry.entry_id)
    assert updated_entry is not None
    assert updated_entry.data[CONF_USER_TOKEN] == expected_token.user_token
    assert updated_entry.data[CONF_USER_TOKEN_EXPIRY] == expected_token.expiry
    # The entry had no unique ID; setup adopts the account UID so a later
    # reauthentication is not refused as "a different account".
    assert updated_entry.unique_id == expected_token.user_id


async def test_setup_entry_exception(hass: HomeAssistant, error_on_get_data):
    """Test ConfigEntryNotReady when API raises an exception during entry setup."""

    # This config entry has an auth token that expires in the future
    future = (datetime.now() + timedelta(days=31)).timestamp()
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "test@example.org",
            CONF_PASSWORD: "P@asw0rd",
            CONF_API_ROOT: CONF_API_ROOT_EU,
            CONF_USER_TOKEN: "t0k3n",
            CONF_USER_TOKEN_EXPIRY: int(future),
        },
        version=2,
        entry_id="test",
    )

    config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(config_entry.entry_id)

    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_obsolete_entities_are_removed_from_the_registry(hass: HomeAssistant):
    """Entities the integration no longer creates are cleaned up on setup.

    Home Assistant keeps registry entries for entities that stop being
    provided, so without this they sit as "unavailable" forever and the user
    has to delete each one by hand.
    """
    from homeassistant.helpers import entity_registry as er

    future = (datetime.now() + timedelta(days=31)).timestamp()
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "test@example.org",
            CONF_PASSWORD: "P@asw0rd",
            CONF_API_ROOT: CONF_API_ROOT_EU,
            CONF_USER_TOKEN: "t0k3n",
            CONF_USER_TOKEN_EXPIRY: int(future),
            CONF_UID: "uid",
        },
        version=2,
        entry_id="cleanup",
    )
    config_entry.add_to_hass(hass)

    registry = er.async_get(hass)

    obsolete = {
        "switch": "did_Heater",
        "binary_sensor": "did_spa_has_error",
        "sensor": "did_mcu_soft_version",
    }
    kept = {
        "binary_sensor": "did_spa_connected",
        "sensor": "did_protocol_version",
        "climate": "did_thermostat",
    }
    for domain, unique_id in {**obsolete, **kept}.items():
        registry.async_get_or_create(
            domain, DOMAIN, unique_id, config_entry=config_entry
        )

    async def populate_devices(self: WavespaApi) -> None:
        self.devices = {"did": _DEVICE}

    async def fetch_cached(self: WavespaApi) -> WavespaApiResults:
        return self.cached_results()

    with (
        patch.object(WavespaApi, "refresh_bindings", populate_devices),
        patch.object(WavespaApi, "fetch_data", fetch_cached),
        patch("custom_components.wavespa.GizwitsWebSocket", return_value=None),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    remaining = {
        e.unique_id for e in er.async_entries_for_config_entry(registry, "cleanup")
    }

    for unique_id in obsolete.values():
        assert unique_id not in remaining, f"{unique_id} should have been removed"
    for unique_id in kept.values():
        assert unique_id in remaining, f"{unique_id} should have been kept"


def _bound_entry(hass: HomeAssistant, entry_id: str) -> MockConfigEntry:
    """Add a config entry whose stored token needs no refresh."""
    future = (datetime.now() + timedelta(days=31)).timestamp()
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "test@example.org",
            CONF_PASSWORD: "P@asw0rd",
            CONF_API_ROOT: CONF_API_ROOT_EU,
            CONF_USER_TOKEN: "t0k3n",
            CONF_USER_TOKEN_EXPIRY: int(future),
            CONF_UID: "uid",
        },
        version=2,
        entry_id=entry_id,
    )
    config_entry.add_to_hass(hass)
    return config_entry


def _spa(device_id: str) -> WavespaDevice:
    return WavespaDevice(
        protocol_version=2,
        device_id=device_id,
        product_name="Wave_SPA_EU",
        alias=f"Spa {device_id}",
        mcu_soft_version="1",
        mcu_hard_version="1",
        wifi_soft_version="1",
        wifi_hard_version="1",
        is_online=True,
    )


async def test_spa_added_after_setup_gets_entities(hass: HomeAssistant):
    """A spa bound to the account later appears without a reload."""
    from homeassistant.helpers import entity_registry as er

    config_entry = _bound_entry(hass, "dynamic")
    bound = {"did": _spa("did")}

    async def populate_devices(self: WavespaApi) -> None:
        self.devices = dict(bound)

    async def fetch_cached(self: WavespaApi) -> WavespaApiResults:
        return self.cached_results()

    with (
        patch.object(WavespaApi, "refresh_bindings", populate_devices),
        patch.object(WavespaApi, "fetch_data", fetch_cached),
        patch("custom_components.wavespa.GizwitsWebSocket", return_value=None),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

        registry = er.async_get(hass)
        assert registry.async_get_entity_id("climate", DOMAIN, "did_thermostat")
        assert not registry.async_get_entity_id("climate", DOMAIN, "did2_thermostat")

        bound["did2"] = _spa("did2")
        await config_entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

    assert registry.async_get_entity_id("climate", DOMAIN, "did2_thermostat")
    # The first spa's entities are not added a second time.
    assert (
        len(
            [
                e
                for e in er.async_entries_for_config_entry(registry, "dynamic")
                if e.unique_id == "did_thermostat"
            ]
        )
        == 1
    )


async def test_only_unbound_spas_can_be_removed(hass: HomeAssistant):
    """A spa still on the account is refused; one that has left is allowed."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.wavespa import async_remove_config_entry_device
    from custom_components.wavespa.coordinator import _async_get_spa_device

    config_entry = _bound_entry(hass, "removal")

    async def populate_devices(self: WavespaApi) -> None:
        self.devices = {"did": _spa("did")}

    async def fetch_cached(self: WavespaApi) -> WavespaApiResults:
        return self.cached_results()

    with (
        patch.object(WavespaApi, "refresh_bindings", populate_devices),
        patch.object(WavespaApi, "fetch_data", fetch_cached),
        patch("custom_components.wavespa.GizwitsWebSocket", return_value=None),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    registry = dr.async_get(hass)
    # Through the integration's own lookup, which picks whichever registry
    # call this Home Assistant has: the scoped one is missing from older
    # releases, so calling it directly failed on the 2025.11 minimum.
    bound = _async_get_spa_device(registry, "did", config_entry.entry_id)
    stale = registry.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={(DOMAIN, "gone")}
    )
    assert bound is not None

    assert not await async_remove_config_entry_device(hass, config_entry, bound)
    assert await async_remove_config_entry_device(hass, config_entry, stale)


async def test_setup_login_failure_is_translated(hass: HomeAssistant):
    """A transient login failure retries setup with a translated reason."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "test@example.org",
            CONF_PASSWORD: "P@asw0rd",
            CONF_API_ROOT: CONF_API_ROOT_EU,
        },
        version=2,
        entry_id="login",
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.wavespa.wavespa.api.WavespaApi.get_user_token",
        side_effect=TimeoutError(),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert config_entry.reason is not None
    assert "Could not log in" in config_entry.reason
