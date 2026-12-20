"""Data coordinator for the SmartThings App cloud bridge."""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import API_URL, CONF_BRIDGE_TOKEN, CONF_BRIDGE_URL, CONF_DEVICE_ID, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL, DOMAIN

_LOGGER = logging.getLogger(__name__)


class SmartThingsAppCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fetch device status using the JWT provided by the Windows bridge."""

    def __init__(self, hass: HomeAssistant, entry) -> None:
        self._entry = entry
        self._session = async_get_clientsession(hass)
        self.device_id: str = entry.data[CONF_DEVICE_ID]
        interval = entry.options.get(CONF_SCAN_INTERVAL, entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{self.device_id}",
            update_interval=timedelta(seconds=int(interval)),
        )

    def _effective(self, key: str, default=None):
        return self._entry.options.get(key, self._entry.data.get(key, default))

    async def _token(self) -> str:
        url = self._effective(CONF_BRIDGE_URL).rstrip("/") + "/token"
        headers = {}
        token = self._effective(CONF_BRIDGE_TOKEN)
        if token:
            headers["X-Bridge-Token"] = token
        try:
            async with self._session.get(url, headers=headers, timeout=30) as resp:
                if resp.status != 200:
                    raise UpdateFailed(f"Bridge returned HTTP {resp.status}: {await resp.text()}")
                data = await resp.json()
        except UpdateFailed:
            raise
        except Exception as err:
            raise UpdateFailed(f"Cannot reach SmartThings bridge at {url}: {err}") from err
        access_token = data.get("access_token")
        if not access_token:
            raise UpdateFailed("Bridge returned no access_token")
        return access_token

    async def _async_update_data(self) -> dict[str, Any]:
        access_token = await self._token()
        url = f"{API_URL}/devices/{self.device_id}/status"
        try:
            async with self._session.get(
                url,
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                timeout=30,
            ) as resp:
                if resp.status == 401:
                    raise UpdateFailed("SmartThings rejected the app token (401)")
                if resp.status != 200:
                    raise UpdateFailed(f"SmartThings returned HTTP {resp.status}: {await resp.text()}")
                return await resp.json()
        except UpdateFailed:
            raise
        except Exception as err:
            raise UpdateFailed(f"SmartThings API request failed: {err}") from err


def component_status(data: dict[str, Any], component: str, capability: str, attribute: str, default=None):
    """Return a capability attribute value from a SmartThings status payload."""
    value = (
        data.get("components", {})
        .get(component, {})
        .get(capability, {})
        .get(attribute, {})
        .get("value", default)
    )
    return value
