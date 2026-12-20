"""Number platform for writable temperature setpoints."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import API_URL, DOMAIN
from .coordinator import SmartThingsAppCoordinator, component_status

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class SetpointSpec:
    key: str
    component: str
    fallback_min: float
    fallback_max: float


SETPOINTS: tuple[SetpointSpec, ...] = (
    SetpointSpec("cooler_setpoint", "cooler", 1, 7),
    SetpointSpec("freezer_setpoint", "freezer", -23, -15),
)


def _cleanup_legacy_setpoint_sensors(hass: HomeAssistant, device_id: str) -> None:
    """Remove read-only setpoint sensors migrated to the number platform."""
    registry = er.async_get(hass)
    for spec in SETPOINTS:
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{device_id}_{spec.key}")
        if entity_id:
            registry.async_remove(entity_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: SmartThingsAppCoordinator = hass.data[DOMAIN][entry.entry_id]
    _cleanup_legacy_setpoint_sensors(hass, coordinator.device_id)
    async_add_entities(SmartThingsAppSetpoint(hass, coordinator, spec) for spec in SETPOINTS)


class SmartThingsAppSetpoint(CoordinatorEntity[SmartThingsAppCoordinator], NumberEntity):
    """Writable SmartThings thermostat cooling setpoint."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_mode = NumberMode.BOX
    _attr_native_step = 1

    def __init__(self, hass: HomeAssistant, coordinator: SmartThingsAppCoordinator, spec: SetpointSpec) -> None:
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

    def _range_from_status(self) -> tuple[float, float] | None:
        data = self.coordinator.data or {}
        component = data.get("components", {}).get(self._spec.component, {})
        rng = component.get("thermostatCoolingSetpoint", {}).get("coolingSetpointRange", {}).get("value")
        if isinstance(rng, dict):
            minimum, maximum = rng.get("minimum"), rng.get("maximum")
            if isinstance(minimum, (int, float)) and isinstance(maximum, (int, float)):
                return float(minimum), float(maximum)
        control = component.get("custom.thermostatSetpointControl", {})
        minimum = control.get("minimumSetpoint", {}).get("value")
        maximum = control.get("maximumSetpoint", {}).get("value")
        if isinstance(minimum, (int, float)) and isinstance(maximum, (int, float)):
            return float(minimum), float(maximum)
        return None

    @property
    def native_min_value(self) -> float:
        rng = self._range_from_status()
        return rng[0] if rng else float(self._spec.fallback_min)

    @property
    def native_max_value(self) -> float:
        rng = self._range_from_status()
        return rng[1] if rng else float(self._spec.fallback_max)

    @property
    def native_value(self) -> float | None:
        value = component_status(
            self.coordinator.data or {},
            self._spec.component,
            "thermostatCoolingSetpoint",
            "coolingSetpoint",
        )
        if isinstance(value, (int, float)):
            return float(value)
        return None

    async def async_set_native_value(self, value: float) -> None:
        minimum, maximum = self.native_min_value, self.native_max_value
        if not minimum <= value <= maximum:
            raise HomeAssistantError(f"Setpoint {value} outside range {minimum}..{maximum}")
        session = async_get_clientsession(self.hass)
        token = await self.coordinator._token()  # noqa: SLF001 - same integration
        url = f"{API_URL}/devices/{self.coordinator.device_id}/commands"
        payload = {
            "commands": [
                {
                    "component": self._spec.component,
                    "capability": "thermostatCoolingSetpoint",
                    "command": "setCoolingSetpoint",
                    "arguments": [value],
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
                body = await resp.text()
                _LOGGER.error(
                    "SmartThings setpoint command failed: HTTP %s %s",
                    resp.status,
                    body,
                )
                raise HomeAssistantError(
                    f"SmartThings setpoint command failed: HTTP {resp.status}"
                )
        await self.coordinator.async_request_refresh()
