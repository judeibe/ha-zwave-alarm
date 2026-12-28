"""Config flow for the Z-Wave Alarm integration (T035).

Prompts for the service's host and port, plus an optional access token for a service that enforces
authentication, and validates by calling `GET /api/v1/panel`, per contracts/ha-custom-component.md's
"Config flow" section. Reauth asks for a new token; reconfigure moves the entry to another host or port
without losing its entities.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigSubentryFlow, SubentryFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from zwave_alarm_client import CannotConnect, InvalidAuth, async_validate_connection
from homeassistant.helpers import selector

from .const import CONF_ACCESS_TOKEN, CONF_SHOW_IN_SIDEBAR, CONF_SSL, DEFAULT_PORT, DOMAIN, entry_token
from .sensor_settings import (
    SUBENTRY_SENSOR,
)

_LOGGER = logging.getLogger(__name__)

_TOKEN_SELECTOR = selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): int,
        vol.Optional(CONF_SSL, default=False): bool,
        vol.Optional(CONF_ACCESS_TOKEN): _TOKEN_SELECTOR,
    }
)

STEP_REAUTH_DATA_SCHEMA = vol.Schema({vol.Required(CONF_ACCESS_TOKEN): _TOKEN_SELECTOR})


def _reconfigure_schema(entry: config_entries.ConfigEntry) -> vol.Schema:
    """The user form pre-filled from the entry. The token is never echoed back: leaving it empty keeps the stored one."""
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=entry.data[CONF_HOST]): str,
            vol.Required(CONF_PORT, default=entry.data[CONF_PORT]): int,
            vol.Optional(CONF_SSL, default=entry.data.get(CONF_SSL, False)): bool,
            vol.Optional(CONF_ACCESS_TOKEN): _TOKEN_SELECTOR,
        }
    )


def _unique_id(host: str, port: int) -> str:
    return f"{host}:{port}"


class ZwaveAlarmConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Z-Wave Alarm."""

    VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> ZwaveAlarmOptionsFlow:
        return ZwaveAlarmOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: config_entries.ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        """One `sensor` subentry per Ring-supported sensor (quick entry is a sensor setting on the service)."""
        return {SUBENTRY_SENSOR: SensorSubentryFlow}

    async def _async_validate(self, host: str, port: int, secure: bool, token: str | None) -> str | None:
        """Probe the service; returns the form error key, or `None` when it answered."""
        try:
            await async_validate_connection(async_get_clientsession(self.hass), host, port, token, secure=secure)
        except InvalidAuth:
            return "invalid_auth"
        except CannotConnect:
            _LOGGER.debug("Cannot connect to Z-Wave Alarm service", exc_info=True)
            return "cannot_connect"
        return None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Collect connection details (and the token, when the service needs one) and validate them."""
        errors: dict[str, str] = {}

        if user_input is not None:
            data = {k: v for k, v in user_input.items() if k != CONF_ACCESS_TOKEN}
            if token := (user_input.get(CONF_ACCESS_TOKEN) or "").strip():
                data[CONF_ACCESS_TOKEN] = token
            error = await self._async_validate(data[CONF_HOST], data[CONF_PORT], data.get(CONF_SSL, False), token or None)
            if error is None:
                await self.async_set_unique_id(_unique_id(data[CONF_HOST], data[CONF_PORT]))
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=data[CONF_HOST], data=data)
            errors["base"] = error

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(STEP_USER_DATA_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> FlowResult:
        """The service refused the stored token (or the entry has none and now needs one)."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Ask only for a new token; host and port are unchanged, so the unique id stays."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            token = user_input[CONF_ACCESS_TOKEN].strip()
            error = await self._async_validate(entry.data[CONF_HOST], entry.data[CONF_PORT], entry.data.get(CONF_SSL, False), token)
            if error is None:
                return self.async_update_reload_and_abort(entry, data_updates={CONF_ACCESS_TOKEN: token})
            errors["base"] = error

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_REAUTH_DATA_SCHEMA,
            description_placeholders={"host": entry.data[CONF_HOST]},
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Move the entry to another host/port (e.g. from `192.168.1.5` to the app's internal hostname).

        The entry id never changes, and every entity and device unique id is built from it, so entities,
        history and automations survive. Only the entry's own unique id (`host:port`) follows the new address.
        HA's `_abort_if_unique_id_mismatch` would abort here (it requires the id to stay the same), so the
        clash check is done by hand: another entry already using the new address is refused.
        """
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            host, port, secure = user_input[CONF_HOST].strip(), user_input[CONF_PORT], user_input.get(CONF_SSL, False)
            token = (user_input.get(CONF_ACCESS_TOKEN) or "").strip() or entry_token(entry)
            new_id = _unique_id(host, port)
            if any(other.entry_id != entry.entry_id and other.unique_id == new_id for other in self._async_current_entries(include_ignore=True)):
                return self.async_abort(reason="already_configured")
            error = await self._async_validate(host, port, secure, token)
            if error is None:
                data_updates: dict[str, Any] = {CONF_HOST: host, CONF_PORT: port, CONF_SSL: secure}
                if token:
                    data_updates[CONF_ACCESS_TOKEN] = token
                return self.async_update_reload_and_abort(entry, unique_id=new_id, title=host, data_updates=data_updates)
            errors["base"] = error

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(_reconfigure_schema(entry), user_input),
            errors=errors,
        )


class ZwaveAlarmOptionsFlow(config_entries.OptionsFlow):
    """Options: whether the configuration panel appears in the sidebar."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = self.config_entry.options.get(CONF_SHOW_IN_SIDEBAR, True)
        return self.async_show_form(
            step_id="init", data_schema=vol.Schema({vol.Required(CONF_SHOW_IN_SIDEBAR, default=current): bool})
        )


class SensorSubentryFlow(ConfigSubentryFlow):
    """Add a supported sensor as its own entry (device); everything else is configured on that device."""

    def _sensors(self) -> list[dict[str, Any]]:
        coordinator = self.hass.data.get(DOMAIN, {}).get(self._get_entry().entry_id)
        data = getattr(coordinator, "data", None)
        return [s for z in (data.zones if data else []) for s in z["sensors"]]

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Pick which sensor to add. Its settings live as entities on the sensor's device, not in this flow."""
        taken = {sub.unique_id for sub in self._get_entry().subentries.values()}
        choices = {s["id"]: s["name"] for s in self._sensors() if s["id"] not in taken}
        if not choices:
            return self.async_abort(reason="no_supported_sensors")
        if user_input is not None:
            return self.async_create_entry(title=choices[user_input["sensor_id"]], data={}, unique_id=user_input["sensor_id"])
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required("sensor_id"): selector.SelectSelector(selector.SelectSelectorConfig(
                    options=[selector.SelectOptionDict(value=k, label=v) for k, v in choices.items()]))}
            ),
        )
