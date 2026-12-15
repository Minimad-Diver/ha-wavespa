"""Config flow for Wavespa integration."""

from __future__ import annotations

from collections.abc import Mapping
from logging import getLogger

from typing import Any

from aiohttp import ClientError
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.components import network
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import voluptuous as vol

from .lan.discovery import async_discover
from .wavespa.api import (
    WavespaApi,
    WavespaIncorrectPasswordException,
    WavespaUserDoesNotExistException,
)
from .const import (
    CONFIG_VERSION,
    CONF_BUBBLES_WATTS,
    CONF_FILTER_WATTS,
    CONF_HEATER_WATTS,
    DEFAULT_BUBBLES_WATTS,
    DEFAULT_FILTER_WATTS,
    DEFAULT_HEATER_WATTS,
    CONF_API_ROOT,
    CONF_API_ROOT_EU,
    CONF_API_ROOT_US,
    CONF_LAN_HOST,
    CONF_SEARCH_FOR_SPA,
    CONF_UID,
    CONF_USER_TOKEN,
    CONF_USER_TOKEN_EXPIRY,
    DOMAIN,
)

_LOGGER = getLogger(__name__)
_STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Required(CONF_API_ROOT): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[
                    selector.SelectOptionDict(value=CONF_API_ROOT_EU, label="EU"),
                    selector.SelectOptionDict(value=CONF_API_ROOT_US, label="US"),
                ]
            )
        ),
    }
)

# Watts, as a plain number box. Bounded because a negative or absurd value
# would silently corrupt the Energy dashboard rather than fail visibly.
_WATTS_SELECTOR = selector.NumberSelector(
    selector.NumberSelectorConfig(
        min=0,
        max=10000,
        step=1,
        mode=selector.NumberSelectorMode.BOX,
        unit_of_measurement=UnitOfPower.WATT,
    )
)

_STEP_REAUTH_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PASSWORD): str,
    }
)


async def validate_input(
    hass: HomeAssistant, user_input: dict[str, Any]
) -> dict[str, Any]:
    """Validate the user input allows us to connect.

    Returns data to be stored in the config entry.
    """
    username = user_input[CONF_USERNAME]
    api_root = user_input[CONF_API_ROOT]
    session = async_get_clientsession(hass)
    # get_user_token applies its own timeout; wrapping it in a second one here
    # just duplicated the constant across two modules, where changing one would
    # silently leave the other disagreeing.
    token = await WavespaApi.get_user_token(
        session, username, user_input[CONF_PASSWORD], api_root
    )

    config_entry_data = dict(user_input)
    config_entry_data[CONF_USER_TOKEN] = token.user_token
    config_entry_data[CONF_USER_TOKEN_EXPIRY] = token.expiry
    config_entry_data[CONF_UID] = token.user_id
    return config_entry_data


async def _async_try_validate(
    hass: HomeAssistant, user_input: dict[str, Any]
) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """Validate the input, returning (entry data, {}) or (None, form errors).

    Shared by the user, reconfigure and reauth steps so the mapping from
    failure to message lives in one place.
    """
    try:
        return await validate_input(hass, user_input), {}
    except WavespaUserDoesNotExistException:
        error = "user_does_not_exist"
    except WavespaIncorrectPasswordException:
        error = "incorrect_password"
    except (ClientError, TimeoutError):
        # Covers connection failures, HTTP errors from raise_for_status and
        # the request timeout - all "could not reach the service" to the user.
        error = "cannot_connect"
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception("Unexpected exception")
        error = "unknown"
    return None, {"base": error}


class WavespaConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for wavespa."""

    VERSION = CONFIG_VERSION

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        if user_input is None:
            return self.async_show_form(
                step_id="user", data_schema=_STEP_USER_DATA_SCHEMA
            )

        config_entry_data, errors = await _async_try_validate(self.hass, user_input)
        if config_entry_data is not None:
            # The account UID uniquely identifies the Wavespa account, so use
            # it to prevent the same account being added more than once.
            await self.async_set_unique_id(config_entry_data[CONF_UID])
            self._abort_if_unique_id_configured()

            return self.async_create_entry(
                title=user_input[CONF_USERNAME], data=config_entry_data
            )

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                _STEP_USER_DATA_SCHEMA, user_input
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> WavespaOptionsFlow:
        """Return the options flow for adjusting the wattage assumptions."""
        return WavespaOptionsFlow()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the credentials or API region without re-adding the entry.

        The README tells people to try the other region when their account is
        not found; without this, acting on that advice meant deleting the
        integration and losing all device and entity history.
        """
        reconfigure_entry = self._get_reconfigure_entry()

        if user_input is None:
            return self.async_show_form(
                step_id="reconfigure",
                data_schema=self.add_suggested_values_to_schema(
                    _STEP_USER_DATA_SCHEMA,
                    {
                        CONF_USERNAME: reconfigure_entry.data[CONF_USERNAME],
                        CONF_API_ROOT: reconfigure_entry.data[CONF_API_ROOT],
                    },
                ),
            )

        config_entry_data, errors = await _async_try_validate(self.hass, user_input)
        if config_entry_data is not None:
            # Reconfiguring must not silently repoint the entry at a different
            # account - that would strand every device already registered here.
            await self._async_check_same_account(reconfigure_entry, config_entry_data)

            return self.async_update_reload_and_abort(
                reconfigure_entry,
                unique_id=config_entry_data[CONF_UID],
                data_updates=config_entry_data,
            )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                _STEP_USER_DATA_SCHEMA, user_input
            ),
            errors=errors,
        )

    async def _async_check_same_account(
        self, entry: ConfigEntry, config_entry_data: dict[str, Any]
    ) -> None:
        """Abort with wrong_account unless the login is for the entry's account.

        Entries created before the integration set unique IDs have none, and
        comparing against that None refused every login, so reauthentication
        could never succeed for them. For those, fall back to the account UID
        stored in the entry's data; the caller then adopts it as the unique ID.
        """
        uid = config_entry_data[CONF_UID]
        await self.async_set_unique_id(uid)
        if entry.unique_id is not None:
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            return
        stored_uid = entry.data.get(CONF_UID)
        if stored_uid is not None and stored_uid != uid:
            raise AbortFlow("wrong_account")

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle re-authentication when stored credentials stop working."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm re-authentication by re-prompting for the password."""
        reauth_entry = self._get_reauth_entry()

        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=_STEP_REAUTH_DATA_SCHEMA,
                description_placeholders={
                    CONF_USERNAME: reauth_entry.data[CONF_USERNAME]
                },
            )

        # Reuse the stored username and API location; only the password
        # is re-entered.
        validate_data = {
            CONF_USERNAME: reauth_entry.data[CONF_USERNAME],
            CONF_API_ROOT: reauth_entry.data[CONF_API_ROOT],
            CONF_PASSWORD: user_input[CONF_PASSWORD],
        }

        config_entry_data, errors = await _async_try_validate(self.hass, validate_data)
        if config_entry_data is not None:
            # The account must match the one already configured.
            await self._async_check_same_account(reauth_entry, config_entry_data)

            return self.async_update_reload_and_abort(
                reauth_entry,
                unique_id=config_entry_data[CONF_UID],
                data_updates=config_entry_data,
            )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_STEP_REAUTH_DATA_SCHEMA,
            description_placeholders={CONF_USERNAME: reauth_entry.data[CONF_USERNAME]},
            errors=errors,
        )


class WavespaOptionsFlow(OptionsFlowWithReload):
    """Adjust the wattage assumptions, and optionally enable local control.

    The wattages are modelled, not metered: different models draw different
    amounts, and the EU and US variants differ on mains voltage alone. Because
    the numbers feed the Energy dashboard, a spa that does not match the
    defaults was silently accumulating wrong kWh with no supported way to
    correct it.

    The LAN host is blank by default. Local control needs an address that does
    not move, which is the user's job to arrange, so it is offered rather than
    assumed.

    OptionsFlowWithReload reloads the entry when the options change, so the
    sensors pick up new wattages, and the LAN session a new address, without
    an update listener.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        options = self.config_entry.options

        if user_input is None:
            return self._show_form(dict(options), str(options.get(CONF_LAN_HOST, "")))

        # The search box is an action, not a setting: it must never be stored.
        if user_input.pop(CONF_SEARCH_FOR_SPA, False):
            discovered = await self._async_discovered_host()
            return self._show_form(
                user_input,
                discovered or str(user_input.get(CONF_LAN_HOST, "")),
                errors=None if discovered else {"base": "no_spa_found"},
            )

        return self.async_create_entry(data=user_input)

    def _show_form(
        self,
        values: dict[str, Any],
        suggested_host: str,
        errors: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Render the options form, keeping whatever the user already typed."""
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_HEATER_WATTS,
                    default=values.get(CONF_HEATER_WATTS, DEFAULT_HEATER_WATTS),
                ): _WATTS_SELECTOR,
                vol.Required(
                    CONF_BUBBLES_WATTS,
                    default=values.get(CONF_BUBBLES_WATTS, DEFAULT_BUBBLES_WATTS),
                ): _WATTS_SELECTOR,
                vol.Required(
                    CONF_FILTER_WATTS,
                    default=values.get(CONF_FILTER_WATTS, DEFAULT_FILTER_WATTS),
                ): _WATTS_SELECTOR,
                # Empty is the supported way to turn local control back off,
                # which is why the saved host is a *suggested value* and not
                # the schema default. The frontend omits an emptied optional
                # field from the submitted data, so a default would resolve
                # right back to the old address and there would be no way to
                # switch local control off from the UI at all.
                vol.Optional(
                    CONF_LAN_HOST,
                    default="",
                    description={"suggested_value": suggested_host},
                ): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
                ),
                # Always presented unticked - ticking it is a one-off request
                # to go and look, not a preference to remember.
                vol.Optional(CONF_SEARCH_FOR_SPA, default=False): bool,
            }
        )
        return self.async_show_form(
            step_id="init", data_schema=schema, errors=errors or {}
        )

    async def _async_discovered_host(self) -> str:
        """Return a spa's address found by broadcast, or "" if unclear.

        Best-effort and quiet. Discovery is UDP only, so it costs none of the
        device's few connection slots and can be repeated freely - but plenty
        of networks swallow broadcast traffic, and finding nothing is normal
        rather than an error worth showing anyone.

        Deliberately suggests nothing when several devices answer: this
        integration attaches one address to one spa, so picking between them
        would be a guess, and a wrong guess puts one spa's readings on
        another.
        """
        try:
            broadcasts = await network.async_get_ipv4_broadcast_addresses(self.hass)
            found = await async_discover([str(address) for address in broadcasts])
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("Could not search the network for a spa: %s", err)
            return ""

        if len(found) == 1:
            _LOGGER.debug("Suggesting the spa found at %s", found[0].address)
            return found[0].address

        _LOGGER.debug(
            "Not suggesting an address: %d devices answered the broadcast",
            len(found),
        )
        return ""
