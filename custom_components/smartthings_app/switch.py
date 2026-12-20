"""Switch platform for the SmartThings App cloud bridge."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import API_URL, DOMAIN
from .coordinator import SmartThingsAppCoordinator, component_status

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class SwitchSpec:
    key: str
    component: str
    capability: str
    on_command: str
    off_command: str
    attribute: str = "switch"
    on_value: Any = "on"
    off_value: Any = "off"
    on_argument: Any = None
    off_argument: Any = None


SWITCHES: tuple[SwitchSpec, ...] = (
    SwitchSpec("icemaker_switch", "icemaker", "switch", "on", "off"),
    SwitchSpec(
        "power_cool",
        "main",
        "samsungce.powerCool",
        "activate",
        "deactivate",
        attribute="activated",
        on_value=True,
        off_value=False,
    ),
    SwitchSpec(
        "power_freeze",
        "main",
        "samsungce.powerFreeze",
        "activate",
        "deactivate",
        attribute="activated",
        on_value=True,
        off_value=False,
    ),
    SwitchSpec(
        "vacation_switch",
        "main",
        "samsungce.fridgeVacationMode",
        "setVacationMode",
        "setVacationMode",
        attribute="vacationMode",
        on_value="on",
        off_value="off",
        on_argument="on",
        off_argument="off",
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: SmartThingsAppCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(SmartThingsAppSwitch(hass, coordinator, spec) for spec in SWITCHES)


class SmartThingsAppSwitch(CoordinatorEntity[SmartThingsAppCoordinator], SwitchEntity):
    """A toggle backed by the SmartThings cloud commands API."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, coordinator: SmartThingsAppCoordinator, spec: SwitchSpec) -> None:
        super().__init__(coordinator)
        self.hass = hass
        self._spec = spec
        self._attr_unique_id = f"{coordinator.device_id}_{spec.key}"
        self._attr_translation_key = spec.key

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, self.coordinator.device_id)},
            "name": "Family Hub",
            "manufacturer": "Samsung Electronics",
            "model": "RS6HA8880S9/EF",
        }

    @property
    def is_on(self) -> bool | None:
        value = component_status(
            self.coordinator.data or {},
            self._spec.component,
            self._spec.capability,
            self._spec.attribute,
        )
        if value is None:
            return None
        return value in (self._spec.on_value, "on", True)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_send(self._spec.on_command, self._spec.on_argument)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_send(self._spec.off_command, self._spec.off_argument)

    async def _async_send(self, command: str, argument: Any = None) -> None:
        session = async_get_clientsession(self.hass)
        token = await self.coordinator._token()  # noqa: SLF001 - same integration
        url = f"{API_URL}/devices/{self.coordinator.device_id}/commands"
        payload = {
            "commands": [
                {
                    "component": self._spec.component,
                    "capability": self._spec.capability,
                    "command": command,
                    "arguments": [] if argument is None else [argument],
                }
            ]
        }
        async with session.post(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            json=payload,
            timeout=30,
        ) as resp:
            if resp.status not in (200, 201, 202):
                _LOGGER.error("SmartThings command failed: HTTP %s %s", resp.status, await resp.text())
        await self.coordinator.async_request_refresh()
