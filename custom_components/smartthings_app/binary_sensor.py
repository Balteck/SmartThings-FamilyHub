"""Binary sensor platform for the SmartThings App cloud bridge."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import SmartThingsAppCoordinator, component_status


@dataclass(frozen=True)
class BinarySpec:
    key: str
    name: str
    component: str
    capability: str
    attribute: str
    device_class: BinarySensorDeviceClass | None = None
    on_value: Any = "open"


BINARY_SENSORS: tuple[BinarySpec, ...] = (
    BinarySpec("cooler_door", "Fridge door", "cooler", "contactSensor", "contact", BinarySensorDeviceClass.DOOR),
    BinarySpec("freezer_door", "Freezer door", "freezer", "contactSensor", "contact", BinarySensorDeviceClass.DOOR),
    BinarySpec(
        "energy_saving_mode",
        "Energy saving mode",
        "main",
        "samsungce.energyManagement",
        "energySavingMode",
        None,
        True,
    ),
    BinarySpec(
        "vacation_mode",
        "Vacation mode",
        "main",
        "samsungce.fridgeVacationMode",
        "vacationMode",
        on_value="on",
    ),
    BinarySpec(
        "update_available",
        "Update available",
        "main",
        "samsungce.softwareUpdate",
        "newVersionAvailable",
        BinarySensorDeviceClass.UPDATE,
        True,
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: SmartThingsAppCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(SmartThingsAppBinarySensor(coordinator, spec) for spec in BINARY_SENSORS)


class SmartThingsAppBinarySensor(CoordinatorEntity[SmartThingsAppCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: SmartThingsAppCoordinator, spec: BinarySpec) -> None:
        super().__init__(coordinator)
        self._spec = spec
        self._attr_unique_id = f"{coordinator.device_id}_{spec.key}"
        self._attr_translation_key = spec.key
        self._attr_device_class = spec.device_class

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
        return value == self._spec.on_value
