"""Combine a smart plug's self-consumption with its appliance meter."""

from homeassistant.components.sensor import (
    ATTR_STATE_CLASS,
    DOMAIN as SENSOR_DOMAIN,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME, CONF_UNIQUE_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter

from custom_components.powercalc.const import (
    CONF_APPLIANCE_POWER_SENSOR,
    CONF_DISABLE_EXTENDED_ATTRIBUTES,
    CONF_ENERGY_INTEGRATION_METHOD,
    CONF_ENERGY_SENSOR_NAMING,
    CONF_ENERGY_SENSOR_PRECISION,
    CONF_ENERGY_SENSOR_UNIT_PREFIX,
    CONF_ENERGY_UPDATE_INTERVAL,
    CONF_GROUP_ENERGY_START_AT_ZERO,
    CONF_GROUP_ENERGY_UPDATE_INTERVAL,
    CONF_GROUP_POWER_UPDATE_INTERVAL,
    CONF_POWER_SENSOR_NAMING,
    CONF_POWER_SENSOR_PRECISION,
    DOMAIN,
    GroupType,
    UnitPrefix,
)
from custom_components.powercalc.sensor_naming import is_plug_total, plug_total_unique_id
from custom_components.powercalc.sensors.energy import EnergySensor
from custom_components.powercalc.sensors.group.custom import create_grouped_energy_sensor, create_grouped_power_sensor
from custom_components.powercalc.sensors.power import VirtualPowerSensor


def _device_meters(hass: HomeAssistant, device_id: str, device_class: SensorDeviceClass) -> list[er.RegistryEntry]:
    return [
        entity
        for entity in er.async_entries_for_device(er.async_get(hass), device_id)
        if entity.domain == SENSOR_DOMAIN
        and entity.platform not in {DOMAIN, "utility_meter"}
        and (entity.device_class or entity.original_device_class) == device_class
    ]


def find_appliance_power_sensors(hass: HomeAssistant, device_id: str | None) -> list[str]:
    if not device_id:
        return []
    return [
        entity.entity_id
        for entity in _device_meters(hass, device_id, SensorDeviceClass.POWER)
        if not entity.unit_of_measurement or entity.unit_of_measurement in PowerConverter.VALID_UNITS
    ]


def _energy_members(hass: HomeAssistant, meter_id: str, self_energy: EnergySensor | None) -> set[str]:
    """Only use a hardware counter when both cumulative readings are available."""
    registry = er.async_get(hass)
    if not self_energy:
        return set()
    own = registry.async_get(self_energy.entity_id)
    if own and own.disabled:
        return set()
    meter = registry.async_get(meter_id)
    if not meter or not meter.device_id:
        return set()

    counters = []
    for entity in _device_meters(hass, meter.device_id, SensorDeviceClass.ENERGY):
        if entity.unit_of_measurement not in EnergyConverter.VALID_UNITS:
            continue
        if entity.platform == "tasmota" and entity.entity_id.endswith(("_today", "_yesterday")):
            continue
        state_class = (entity.capabilities or {}).get(ATTR_STATE_CLASS)
        if not state_class and (state := hass.states.get(entity.entity_id)):
            state_class = state.attributes.get(ATTR_STATE_CLASS)
        if state_class in {SensorStateClass.TOTAL, SensorStateClass.TOTAL_INCREASING}:
            counters.append(entity.entity_id)
    return {self_energy.entity_id, counters[0]} if len(counters) == 1 else set()


def create_plug_totals(
    hass: HomeAssistant,
    entry: ConfigEntry,
    sensor_config: ConfigType,
    self_power: VirtualPowerSensor,
    self_energy: EnergySensor | None,
) -> list[Entity]:
    """Reuse group calculations without applying group visibility or creating extra utility meters."""
    meter_id = sensor_config[CONF_APPLIANCE_POWER_SENSOR]
    name = sensor_config.get(CONF_NAME) or entry.title
    config: ConfigType = {
        CONF_UNIQUE_ID: plug_total_unique_id(entry.entry_id),
        CONF_POWER_SENSOR_NAMING: "{} Total power",
        CONF_ENERGY_SENSOR_NAMING: "{} Total energy",
        CONF_ENERGY_SENSOR_UNIT_PREFIX: UnitPrefix.KILO,
        CONF_GROUP_ENERGY_START_AT_ZERO: False,
        CONF_GROUP_POWER_UPDATE_INTERVAL: 0,
        CONF_GROUP_ENERGY_UPDATE_INTERVAL: 0,
    }
    for key in [
        CONF_DISABLE_EXTENDED_ATTRIBUTES,
        CONF_POWER_SENSOR_PRECISION,
        CONF_ENERGY_SENSOR_PRECISION,
        CONF_ENERGY_INTEGRATION_METHOD,
        CONF_ENERGY_UPDATE_INTERVAL,
    ]:
        if key in sensor_config:
            config[key] = sensor_config[key]

    power = create_grouped_power_sensor(hass, name, GroupType.CUSTOM, config, {self_power.entity_id, meter_id})
    power.require_all_members = True
    energy = create_grouped_energy_sensor(
        hass, name, GroupType.CUSTOM, config, _energy_members(hass, meter_id, self_energy), power
    )
    return [power, energy]


def remove_plug_totals(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove only this entry's two totals, including ones renamed by the user."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if is_plug_total(entry.entry_id, entity.unique_id):
            registry.async_remove(entity.entity_id)
