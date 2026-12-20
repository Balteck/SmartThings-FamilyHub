"""Sensor platform for the SmartThings App cloud bridge."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import SmartThingsAppCoordinator, component_status


@dataclass(frozen=True)
class SensorSpec:
    key: str
    name: str
    component: str
    capability: str
    attribute: str
    unit: str | None = None
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = None
    scale: float = 1
    precision: int = 1
    options: tuple[str, ...] | None = None


SENSORS: tuple[SensorSpec, ...] = (
    SensorSpec("cooler_temperature", "Fridge temperature", "cooler", "temperatureMeasurement", "temperature", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT),
    SensorSpec("freezer_temperature", "Freezer temperature", "freezer", "temperatureMeasurement", "temperature", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT),
    SensorSpec("power", "Power", "main", "powerConsumptionReport", "power", "W", SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT, 0.1),
    SensorSpec("energy", "Total energy", "main", "powerConsumptionReport", "energy", "kWh", SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING, 0.001, 3),
    SensorSpec("last_month_energy", "Last month energy", "main", "samsungce.energyManagement", "lastMonthEnergyConsumption", "kWh", SensorDeviceClass.ENERGY, None, 0.001, 3),
    SensorSpec("this_month_energy", "This month energy", "main", "samsungce.energyManagement", "thisMonthEnergyConsumption", "kWh", SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING, 0.001, 3),
    SensorSpec("water_filter_usage", "Water filter usage", "main", "custom.waterFilter", "waterFilterUsage", PERCENTAGE, None, SensorStateClass.MEASUREMENT),
    SensorSpec(
        "water_filter_status",
        "Water filter status",
        "main",
        "custom.waterFilter",
        "waterFilterStatus",
        None,
        SensorDeviceClass.ENUM,
        None,
        options=("normal", "replace", "wash", "notused"),
    ),
    SensorSpec(
        "icemaker_state",
        "Ice maker state",
        "icemaker",
        "samsungce.fridgeIcemakerOperatingState",
        "operatingState",
        None,
        SensorDeviceClass.ENUM,
        None,
        options=("running", "ready"),
    ),
    SensorSpec("software_version", "Software version", "main", "samsungce.softwareVersion", "versions", None, None, None),
    SensorSpec("firmware_version", "Firmware version", "main", "samsungce.softwareVersion", "versions", None, None, None),
)


def _migrate_energy_unit(hass: HomeAssistant, device_id: str) -> None:
    """Move the energy entity registry entry from the old native unit Wh to kWh."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{device_id}_energy")
    if not entity_id or (entry := registry.async_get(entity_id)) is None:
        return
    if entry.unit_of_measurement == "Wh":
        entry = registry.async_update_entity(entity_id, unit_of_measurement="kWh")
    if "sensor.private" in entry.options:
        entry = registry.async_update_entity_options(
            entity_id, "sensor.private", None
        )
    sensor_options = dict(entry.options.get("sensor") or {})
    if sensor_options.get("unit_of_measurement") == "Wh":
        sensor_options["unit_of_measurement"] = "kWh"
    if sensor_options.get("suggested_display_precision") not in (None, 3):
        sensor_options["suggested_display_precision"] = 3
    if sensor_options:
        registry.async_update_entity_options(entity_id, "sensor", sensor_options)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: SmartThingsAppCoordinator = hass.data[DOMAIN][entry.entry_id]
    _migrate_energy_unit(hass, coordinator.device_id)
    async_add_entities(SmartThingsAppSensor(coordinator, spec) for spec in SENSORS)


class SmartThingsAppSensor(CoordinatorEntity[SmartThingsAppCoordinator], SensorEntity):
    """A sensor backed by a SmartThings capability attribute."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: SmartThingsAppCoordinator, spec: SensorSpec) -> None:
        super().__init__(coordinator)
        self._spec = spec
        self._attr_unique_id = f"{coordinator.device_id}_{spec.key}"
        self._attr_translation_key = spec.key
        self._attr_native_unit_of_measurement = spec.unit
        self._attr_device_class = spec.device_class
        self._attr_state_class = spec.state_class
        if spec.options is not None:
            self._attr_options = list(spec.options)
        if spec.scale != 1:
            self._attr_suggested_display_precision = spec.precision

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, self.coordinator.device_id)},
            "name": "Family Hub",
            "manufacturer": "Samsung Electronics",
            "model": "RS6HA8880S9/EF",
        }

    @property
    def native_value(self):
        data = self.coordinator.data or {}
        if self._spec.capability == "powerConsumptionReport":
            report = component_status(
                data, self._spec.component, "powerConsumptionReport", "powerConsumption"
            )
            value = report.get(self._spec.attribute) if isinstance(report, dict) else None
        else:
            value = component_status(
                data, self._spec.component, self._spec.capability, self._spec.attribute
            )
        if self._spec.key in ("software_version", "firmware_version") and isinstance(value, list):
            wanted = "Software" if self._spec.key == "software_version" else "Firmware"
            matches = [
                item.get("versionNumber")
                for item in value
                if isinstance(item, dict) and item.get("swType") == wanted
            ]
            for version in matches:
                if version:
                    return version
            return matches[0] if matches else None
        if self._spec.scale != 1 and isinstance(value, (int, float)):
            return round(value * self._spec.scale, self._spec.precision)
        return value
