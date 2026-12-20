"""Config flow for the SmartThings App cloud bridge integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.hassio import HassioServiceInfo

from .const import (
    API_URL,
    CONF_BRIDGE_TOKEN,
    CONF_BRIDGE_URL,
    CONF_DEVICE_ID,
    CONF_SCAN_INTERVAL,
    DEFAULT_BRIDGE_URL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


class SmartThingsAppConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up the bridge by discovering the fridge through the app's token."""

    VERSION = 1

    def __init__(self) -> None:
        self._bridge_url = DEFAULT_BRIDGE_URL
        self._bridge_token: str | None = None
        self._devices: list[dict[str, Any]] = []
        self._reconfigure_entry: config_entries.ConfigEntry | None = None

    async def async_step_hassio(self, discovery_info: HassioServiceInfo) -> config_entries.ConfigFlowResult:
        """Auto-configure from the SmartThings Bridge addon discovery."""
        cfg = discovery_info.config or {}
        self._bridge_url = str(cfg.get(CONF_BRIDGE_URL) or DEFAULT_BRIDGE_URL).rstrip("/")
        self._bridge_token = cfg.get(CONF_BRIDGE_TOKEN) or None

        # Update existing entries in place (no network probe needed): unique_id,
        # entities and statistics are kept.
        entries = self.hass.config_entries.async_entries(DOMAIN)
        if entries:
            for entry in entries:
                options = {
                    k: v for k, v in entry.options.items() if k not in (CONF_BRIDGE_URL, CONF_BRIDGE_TOKEN)
                }
                options[CONF_BRIDGE_URL] = self._bridge_url
                options[CONF_BRIDGE_TOKEN] = self._bridge_token or ""
                self.hass.config_entries.async_update_entry(entry, options=options)
            return self.async_abort(reason="already_configured")

        try:
            self._devices = await self._fetch_devices()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Bridge discovery probe failed: %s", err)
            return self.async_abort(reason="cannot_connect")
        if not self._devices:
            return self.async_abort(reason="no_devices")
        return await self.async_step_device()

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Change bridge URL/token without deleting the entry (keeps unique_id and statistics)."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        current_url = entry.options.get(CONF_BRIDGE_URL, entry.data.get(CONF_BRIDGE_URL, DEFAULT_BRIDGE_URL))
        current_token = entry.options.get(CONF_BRIDGE_TOKEN, entry.data.get(CONF_BRIDGE_TOKEN))
        if user_input is not None:
            self._bridge_url = user_input[CONF_BRIDGE_URL].rstrip("/")
            self._bridge_token = (user_input.get(CONF_BRIDGE_TOKEN) or "").strip() or current_token
            try:
                self._devices = await self._fetch_devices()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Bridge reconfigure probe failed: %s", err)
                errors["base"] = "cannot_connect"
            else:
                device_id = entry.data[CONF_DEVICE_ID]
                new_data = {
                    **entry.data,
                    CONF_BRIDGE_URL: self._bridge_url,
                    CONF_BRIDGE_TOKEN: self._bridge_token,
                }
                new_options = {
                    k: v for k, v in entry.options.items() if k not in (CONF_BRIDGE_URL, CONF_BRIDGE_TOKEN)
                }
                new_options[CONF_BRIDGE_URL] = self._bridge_url
                new_options[CONF_BRIDGE_TOKEN] = self._bridge_token or ""
                return self.async_update_reload_and_abort(entry, data=new_data, options=new_options)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_BRIDGE_URL, default=current_url): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
                    ),
                    vol.Optional(CONF_BRIDGE_TOKEN): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
            description_placeholders={"token_state": "presente" if current_token else "assente"},
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._bridge_url = user_input[CONF_BRIDGE_URL].rstrip("/")
            self._bridge_token = user_input.get(CONF_BRIDGE_TOKEN) or None
            try:
                self._devices = await self._fetch_devices()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Bridge probe failed: %s", err)
                errors["base"] = "cannot_connect"
            else:
                if not self._devices:
                    errors["base"] = "no_devices"
                else:
                    return await self.async_step_device()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_BRIDGE_URL, default=self._bridge_url): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
                    ),
                    vol.Optional(CONF_BRIDGE_TOKEN): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def _fetch_devices(self) -> list[dict[str, Any]]:
        session = async_get_clientsession(self.hass)
        headers = {"X-Bridge-Token": self._bridge_token} if self._bridge_token else {}
        async with session.get(self._bridge_url + "/token", headers=headers, timeout=30) as resp:
            if resp.status != 200:
                raise RuntimeError(f"bridge HTTP {resp.status}")
            token_data = await resp.json()
        access_token = token_data.get("access_token")
        if not access_token:
            raise RuntimeError("bridge returned no token")
        auth = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
        async with session.get(f"{API_URL}/devices", headers=auth, timeout=30) as resp:
            if resp.status != 200:
                raise RuntimeError(f"SmartThings HTTP {resp.status}")
            data = await resp.json()
        return [
            {"device_id": item["deviceId"], "label": item.get("label") or item.get("name") or item["deviceId"]}
            for item in data.get("items", [])
        ]

    async def async_step_device(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            device_id = user_input[CONF_DEVICE_ID]
            await self.async_set_unique_id(device_id)
            self._abort_if_unique_id_configured()
            label = next(
                (d["label"] for d in self._devices if d["device_id"] == device_id),
                device_id,
            )
            return self.async_create_entry(
                title=label,
                data={
                    CONF_BRIDGE_URL: self._bridge_url,
                    CONF_BRIDGE_TOKEN: self._bridge_token,
                    CONF_DEVICE_ID: device_id,
                },
            )

        options = [selector.SelectOptionDict(value=d["device_id"], label=d["label"]) for d in self._devices]
        return self.async_show_form(
            step_id="device",
            data_schema=vol.Schema({vol.Required(CONF_DEVICE_ID): selector.SelectSelector(selector.SelectSelectorConfig(options=options))}),
        )

    @staticmethod
    def async_get_options_flow(entry: config_entries.ConfigEntry) -> SmartThingsAppOptionsFlow:
        return SmartThingsAppOptionsFlow()


class SmartThingsAppOptionsFlow(config_entries.OptionsFlow):
    """Options: polling interval and bridge connection."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        entry = self.config_entry
        if user_input is not None:
            options = dict(entry.options)
            options[CONF_SCAN_INTERVAL] = int(user_input[CONF_SCAN_INTERVAL])
            options[CONF_BRIDGE_URL] = user_input[CONF_BRIDGE_URL].rstrip("/")
            token_input = (user_input.get(CONF_BRIDGE_TOKEN) or "").strip()
            if token_input:
                options[CONF_BRIDGE_TOKEN] = token_input
            return self.async_create_entry(title="", data=options)

        current_interval = int(
            entry.options.get(
                CONF_SCAN_INTERVAL,
                entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            )
        )
        current_url = entry.options.get(
            CONF_BRIDGE_URL, entry.data.get(CONF_BRIDGE_URL, DEFAULT_BRIDGE_URL)
        )
        has_token = bool(entry.options.get(CONF_BRIDGE_TOKEN, entry.data.get(CONF_BRIDGE_TOKEN)))
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SCAN_INTERVAL, default=current_interval): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=5,
                            max=600,
                            step=1,
                            unit_of_measurement="s",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(CONF_BRIDGE_URL, default=current_url): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
                    ),
                    vol.Optional(CONF_BRIDGE_TOKEN): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    ),
                }
            ),
            description_placeholders={"token_state": "presente" if has_token else "assente"},
        )
