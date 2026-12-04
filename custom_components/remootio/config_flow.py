"""Config flow for Remootio integration."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    CannotConnect,
    InvalidAuth,
    RemootioAPI,
    normalize_api_key,
    normalize_device_host,
)
from .const import (
    CONF_API_AUTH_KEY,
    CONF_API_SECRET_KEY,
    CONF_PARTY_DURATION,
    CONF_TRAVEL_TIME,
    DEFAULT_NAME,
    DEFAULT_PARTY_DURATION,
    DEFAULT_TRAVEL_TIME,
    DOMAIN,
    MAX_PARTY_DURATION,
    MAX_TRAVEL_TIME,
    MIN_PARTY_DURATION,
    MIN_TRAVEL_TIME,
    bounded_int,
)

_LOGGER = logging.getLogger(__name__)

_SECRET_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD)
)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_API_SECRET_KEY): _SECRET_SELECTOR,
        vol.Required(CONF_API_AUTH_KEY): _SECRET_SELECTOR,
        vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
    }
)


def _normalize_config_input(user_input: dict[str, Any]) -> dict[str, str]:
    """Normalize host and API keys in place. Return field errors."""
    errors: dict[str, str] = {}
    try:
        user_input[CONF_HOST] = normalize_device_host(user_input[CONF_HOST])
    except ValueError:
        errors["host"] = "invalid_host"
    for field in (CONF_API_SECRET_KEY, CONF_API_AUTH_KEY):
        try:
            user_input[field] = normalize_api_key(user_input[field])
        except ValueError:
            errors[field] = "invalid_key"
    return errors


async def validate_input(data: dict[str, Any]) -> dict[str, Any]:
    """Validate the user input allows us to connect."""
    api = RemootioAPI(
        host=data[CONF_HOST],
        api_secret_key=data[CONF_API_SECRET_KEY],
        api_auth_key=data[CONF_API_AUTH_KEY],
    )
    await api.async_validate_connection()
    return {"title": data.get(CONF_NAME, DEFAULT_NAME)}


class RemootioOptionsFlow(OptionsFlow):
    """Travel time and party-mode duration.

    OptionsFlow.__init__ has taken a config_entry argument on some Home
    Assistant versions and not on others. Keep the entry we were given and
    call the base constructor with no arguments when it allows that.
    """

    def __init__(self, config_entry: ConfigEntry | None = None) -> None:
        """Store the entry. Do not rely on the base constructor to do it."""
        try:
            super().__init__()
        except TypeError:
            super().__init__(config_entry)
        self._config_entry = config_entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        """Edit travel time and how long party mode holds the output."""
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    CONF_TRAVEL_TIME: bounded_int(
                        user_input.get(CONF_TRAVEL_TIME),
                        DEFAULT_TRAVEL_TIME,
                        MIN_TRAVEL_TIME,
                        MAX_TRAVEL_TIME,
                    ),
                    CONF_PARTY_DURATION: bounded_int(
                        user_input.get(CONF_PARTY_DURATION),
                        DEFAULT_PARTY_DURATION,
                        MIN_PARTY_DURATION,
                        MAX_PARTY_DURATION,
                    ),
                },
            )

        entry = self._config_entry
        if entry is None:
            entry = self.config_entry
        options = entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_TRAVEL_TIME,
                        default=options.get(CONF_TRAVEL_TIME, DEFAULT_TRAVEL_TIME),
                    ): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=MIN_TRAVEL_TIME, max=MAX_TRAVEL_TIME),
                    ),
                    vol.Required(
                        CONF_PARTY_DURATION,
                        default=options.get(CONF_PARTY_DURATION, DEFAULT_PARTY_DURATION),
                    ): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=MIN_PARTY_DURATION, max=MAX_PARTY_DURATION),
                    ),
                }
            ),
        )


class RemootioConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Remootio."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> RemootioOptionsFlow:
        """Return the options flow."""
        return RemootioOptionsFlow(config_entry)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            errors.update(_normalize_config_input(user_input))
            if not errors:
                await self.async_set_unique_id(user_input[CONF_HOST])
                self._abort_if_unique_id_configured()

            if not errors:
                try:
                    info = await validate_input(user_input)
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except InvalidAuth:
                    errors["base"] = "invalid_auth"
                except Exception:
                    _LOGGER.exception("Unexpected exception")
                    errors["base"] = "unknown"
                else:
                    return self.async_create_entry(title=info["title"], data=user_input)

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration."""
        errors: dict[str, str] = {}

        if user_input is not None:
            errors.update(_normalize_config_input(user_input))
            if not errors:
                try:
                    info = await validate_input(user_input)
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except InvalidAuth:
                    errors["base"] = "invalid_auth"
                except Exception:
                    _LOGGER.exception("Unexpected exception")
                    errors["base"] = "unknown"
                else:
                    return self.async_update_reload_and_abort(
                        self._get_reconfigure_entry(),
                        data_updates=user_input,
                    )

        reconfigure_entry = self._get_reconfigure_entry()
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_HOST, default=reconfigure_entry.data.get(CONF_HOST, "")
                    ): str,
                    vol.Required(CONF_API_SECRET_KEY): _SECRET_SELECTOR,
                    vol.Required(CONF_API_AUTH_KEY): _SECRET_SELECTOR,
                    vol.Optional(
                        CONF_NAME,
                        default=reconfigure_entry.data.get(CONF_NAME, DEFAULT_NAME),
                    ): str,
                }
            ),
            errors=errors,
        )
