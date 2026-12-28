"""Select and validate the appliance meters paired with a smart plug."""

from homeassistant.components.sensor import (
    ATTR_STATE_CLASS,
    DOMAIN as SENSOR_DOMAIN,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICE, CONF_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter

from custom_components.powercalc.const import (
    CONF_APPLIANCE_ENERGY_SENSOR,
    CONF_APPLIANCE_POWER_SENSOR,
    DOMAIN,
    DUMMY_ENTITY_ID,
)


def clear_plug_meters(config: ConfigType) -> None:
    config.pop(CONF_APPLIANCE_POWER_SENSOR, None)
    config.pop(CONF_APPLIANCE_ENERGY_SENSOR, None)


def clear_plug_meters_if_device_changed(hass: HomeAssistant, entry: ConfigEntry, config: ConfigType) -> None:
    """Keep the selected meters only while the source stays on the same plug."""
    if CONF_APPLIANCE_POWER_SENSOR not in config:
        return
    if all(config.get(key) == entry.data.get(key) for key in [CONF_ENTITY_ID, CONF_DEVICE]):
        return
    registry = er.async_get(hass)
    meter = registry.async_get(config[CONF_APPLIANCE_POWER_SENSOR])
    source = registry.async_get(config.get(CONF_ENTITY_ID, DUMMY_ENTITY_ID))
    device_id = source.device_id if source else config.get(CONF_DEVICE)
    if not meter or not device_id or meter.device_id != device_id:
        clear_plug_meters(config)


def _find_device_meters(hass: HomeAssistant, device_id: str, device_class: SensorDeviceClass) -> list[er.RegistryEntry]:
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
        for entity in _find_device_meters(hass, device_id, SensorDeviceClass.POWER)
        if not entity.unit_of_measurement or entity.unit_of_measurement in PowerConverter.VALID_UNITS
    ]


def _get_single_power_meter_device_id(hass: HomeAssistant, meter_id: str) -> str | None:
    """A device with multiple power meters cannot reliably pair one with a counter."""
    meter = er.async_get(hass).async_get(meter_id)
    if not meter or not meter.device_id or find_appliance_power_sensors(hass, meter.device_id) != [meter_id]:
        return None
    return meter.device_id


def _is_energy_counter(hass: HomeAssistant, entity: er.RegistryEntry) -> bool:
    if entity.unit_of_measurement not in EnergyConverter.VALID_UNITS:
        return False
    if entity.platform == "tasmota" and entity.entity_id.endswith(("_today", "_yesterday")):
        return False
    state_class = (entity.capabilities or {}).get(ATTR_STATE_CLASS)
    if not state_class and (state := hass.states.get(entity.entity_id)):
        state_class = state.attributes.get(ATTR_STATE_CLASS)
    return state_class in {SensorStateClass.TOTAL, SensorStateClass.TOTAL_INCREASING}


def set_plug_meters(hass: HomeAssistant, config: ConfigType, meter_id: str) -> None:
    """Pair a counter only on explicit selection. Without one, integrate total power."""
    clear_plug_meters(config)
    config[CONF_APPLIANCE_POWER_SENSOR] = meter_id
    device_id = _get_single_power_meter_device_id(hass, meter_id)
    if not device_id:
        return

    counters = [
        entity.entity_id
        for entity in _find_device_meters(hass, device_id, SensorDeviceClass.ENERGY)
        if _is_energy_counter(hass, entity)
    ]
    if len(counters) == 1:
        config[CONF_APPLIANCE_ENERGY_SENSOR] = counters[0]


def get_configured_energy_counter(hass: HomeAssistant, config: ConfigType) -> er.RegistryEntry | None:
    """Validate the saved pair without selecting another counter during setup."""
    counter_id = config.get(CONF_APPLIANCE_ENERGY_SENSOR)
    if not counter_id:
        return None
    counter = er.async_get(hass).async_get(counter_id)
    if not counter or counter.disabled or not counter.device_id:
        return None
    if counter.device_id != _get_single_power_meter_device_id(hass, config[CONF_APPLIANCE_POWER_SENSOR]):
        return None
    return counter
