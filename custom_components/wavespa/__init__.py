"""The wavespa integration."""

from __future__ import annotations

from logging import getLogger
from time import time

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_API_ROOT,
    CONF_API_ROOT_EU,
    CONF_UID,
    CONF_USER_TOKEN,
    CONF_USER_TOKEN_EXPIRY,
    CONFIG_VERSION,
    DOMAIN,
)
from .coordinator import WavespaConfigEntry, WavespaUpdateCoordinator
from .wavespa.api import WavespaApi, WavespaAuthException
from .wavespa.websocket import GizwitsWebSocket

_LOGGER = getLogger(__name__)

# Refresh the stored token at setup if it expires within this window.
_TOKEN_REFRESH_AT_SETUP_SECONDS = 30 * 24 * 60 * 60

# Unique ID suffixes of entities this integration used to create and no longer
# does. Home Assistant keeps registry entries for entities that stop being
# provided, so without this they linger as "unavailable" forever and the user
# has to delete each one by hand.
#
# Only ever add to this list, with one exception: an entry must be removed if
# the entity is ever reinstated, or setup would delete it moments before the
# platform recreates it - on every restart, discarding the user's history and
# customisations each time. That is why _spa_has_error is absent: the alerts
# sensor reuses its unique ID.
_OBSOLETE_UNIQUE_ID_SUFFIXES = (
    # Removed in cddb92a: WaveSpa hardware has no power button, so a switch
    # writing the Heater field duplicated the thermostat.
    "_Heater",
    # Removed for #47: superseded by sw_version/hw_version on the device.
    "_mcu_soft_version",
    "_mcu_hard_version",
    "_wifi_soft_version",
    "_wifi_hard_version",
)


def _async_remove_obsolete_entities(
    hass: HomeAssistant, entry: WavespaConfigEntry
) -> None:
    """Delete registry entries for entities this integration no longer creates."""
    registry = er.async_get(hass)

    for registry_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if not registry_entry.unique_id.endswith(_OBSOLETE_UNIQUE_ID_SUFFIXES):
            continue

        _LOGGER.debug(
            "Removing obsolete entity %s from the registry", registry_entry.entity_id
        )
        registry.async_remove(registry_entry.entity_id)


_PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.SWITCH,
]


async def async_setup_entry(hass: HomeAssistant, entry: WavespaConfigEntry) -> bool:
    """Set up wavespa from a config entry."""
    username: str = entry.data[CONF_USERNAME]
    password: str = entry.data[CONF_PASSWORD]
    api_root: str = entry.data[CONF_API_ROOT]
    # The token, its expiry and the UID are optional: older entries may lack
    # them, and a missing one simply means logging in again. They are read
    # without str() so that a missing token stays None rather than becoming
    # the string "None", which would pass for a real token.
    user_token: str | None = entry.data.get(CONF_USER_TOKEN)
    user_token_expiry = entry.data.get(CONF_USER_TOKEN_EXPIRY)
    uid: str | None = entry.data.get(CONF_UID)

    if not isinstance(user_token_expiry, int):
        user_token_expiry = 0

    session = async_get_clientsession(hass)

    # Reuse the stored token unless it expires within 30 days, or the UID
    # needed for the WebSocket is missing. The coordinator also logs in again
    # if the token expires while Home Assistant keeps running.
    expiry_cutoff = time() + _TOKEN_REFRESH_AT_SETUP_SECONDS

    if user_token and expiry_cutoff < user_token_expiry and uid:
        _LOGGER.debug("Reusing existing access token")
    else:
        if not uid:
            _LOGGER.debug("UID missing, fetching new token to enable WebSocket")
        else:
            _LOGGER.debug("Requesting a new auth token")

        try:
            token = await WavespaApi.get_user_token(
                session, username, password, api_root
            )
        except WavespaAuthException as ex:
            # Credentials are no longer valid (e.g. password changed) -
            # retrying won't help, so prompt the user to re-authenticate.
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from ex
        except Exception as ex:  # pylint: disable=broad-except
            # Transient problem (network, server) - let HA retry setup later.
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="login_failed",
                translation_placeholders={"error": str(ex) or type(ex).__name__},
            ) from ex
        user_token = token.user_token
        user_token_expiry = token.expiry
        uid = token.user_id

        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_USER_TOKEN: user_token,
                CONF_USER_TOKEN_EXPIRY: user_token_expiry,
                CONF_UID: uid,
            },
        )

    # Entries created before the config flow set unique IDs have none, which
    # made every reauthentication fail as "a different account". Adopt the
    # account UID, unless another entry already claims it.
    if entry.unique_id is None and uid:
        claimed = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, uid)
        if claimed is None:
            hass.config_entries.async_update_entry(entry, unique_id=uid)

    api = WavespaApi(session, user_token, api_root)
    coordinator = WavespaUpdateCoordinator(hass, entry, api)
    await coordinator.async_config_entry_first_refresh()

    # Initialize WebSocket for real-time updates
    # uid variable is set above (either from config or from token refresh)
    ws_client = None

    if uid:
        try:
            # Get WebSocket endpoint from first device
            if api.devices:
                first_device = next(iter(api.devices.values()))

                ws_client = GizwitsWebSocket(
                    session=session,
                    uid=uid,
                    token=user_token,
                    ws_host=first_device.ws_host,
                    ws_port=first_device.ws_port,
                    update_callback=coordinator.handle_websocket_update,
                    disconnect_callback=coordinator.handle_websocket_disconnect,
                    connect_callback=coordinator.set_websocket_active,
                    online_status_callback=coordinator.handle_websocket_online_status,
                    login_failed_callback=coordinator.handle_websocket_login_failed,
                )

                # Run the supervisor for as long as the entry is loaded. Using
                # a tracked background task means HA cancels it on unload -
                # an untracked task would keep reconnecting after a reload,
                # leaving a zombie client behind for every reload.
                entry.async_create_background_task(
                    hass,
                    ws_client.async_run(),
                    f"{DOMAIN}-{entry.entry_id}-websocket",
                )

                # Polling deliberately stays at its default rate here. The
                # client's connect callback slows it down once the feed is
                # actually live; reducing it eagerly would leave a spa that
                # never manages to connect on 5-minute polling with no push
                # updates to make up the difference.
                _LOGGER.debug("WebSocket client initialized")
            else:
                _LOGGER.warning("No devices found, WebSocket not initialized")
        except Exception as ex:  # pylint: disable=broad-except
            _LOGGER.warning(
                "Failed to setup WebSocket, falling back to polling: %s", ex
            )
    else:
        _LOGGER.debug("No UID in config, WebSocket disabled (polling only)")

    coordinator.websocket = ws_client

    _async_remove_obsolete_entities(hass, entry)

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)

    # No update listener: the options flow reloads the entry itself
    # (OptionsFlowWithReload), and reauth/reconfigure reload through
    # async_update_reload_and_abort. A listener would reload a second time
    # for those, and would also reload every time the coordinator stores a
    # refreshed token.
    return True


async def async_unload_entry(hass: HomeAssistant, entry: WavespaConfigEntry) -> bool:
    """Unload a config entry."""
    coordinator = entry.runtime_data

    # Cleanup WebSocket connection before tearing down platforms
    if coordinator.websocket is not None:
        await coordinator.websocket.disconnect()
        _LOGGER.debug("WebSocket client disconnected")

    unload_ok: bool = await hass.config_entries.async_unload_platforms(
        entry, _PLATFORMS
    )

    return unload_ok


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: WavespaConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow a spa to be deleted from the UI once it has left the account.

    A spa still bound to the account is refused, because the next update would
    only recreate it.
    """
    devices = entry.runtime_data.api.devices
    return not any(
        domain == DOMAIN and device_id in devices
        for domain, device_id in device_entry.identifiers
    )


async def async_migrate_entry(hass: HomeAssistant, entry: WavespaConfigEntry) -> bool:
    """Migrate old config versions to the latest.

    Steps are cumulative and each upgrades to the next version, so an entry
    several versions behind is carried all the way forward. Written this way
    deliberately: the previous version handled `entry.version == 1` and failed
    everything else, which was unreachable while the current version was 2 but
    would have rejected every existing v2 entry the moment a v3 was added.
    """

    _LOGGER.debug("Migrating from version %s", entry.version)

    if entry.version > CONFIG_VERSION:
        # Downgrades can't be handled - the entry was written by a newer
        # version of the integration than this one.
        _LOGGER.error(
            "Config entry version %s is newer than the supported version %s",
            entry.version,
            CONFIG_VERSION,
        )
        return False

    data = {**entry.data}

    if entry.version < 2:
        # API root needs to be set
        # In version 1, this was hard coded to the EU endpoint
        data[CONF_API_ROOT] = CONF_API_ROOT_EU

    if entry.version < CONFIG_VERSION:
        hass.config_entries.async_update_entry(entry, data=data, version=CONFIG_VERSION)
        _LOGGER.debug("Migration to version %s successful", CONFIG_VERSION)

    return True
