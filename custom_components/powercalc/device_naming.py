"""Eligibility and relative names for opt-in device naming."""

from dataclasses import dataclass
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICE, CONF_ENTITY_ID, CONF_NAME
from homeassistant.core import HomeAssistant
import homeassistant.helpers.entity_registry as er
from homeassistant.helpers.typing import ConfigType

from .common import AnyDeviceEntry, SourceEntity, get_merged_sensor_configuration
from .configuration.entry import get_entry_config
from .const import (
    CONF_ENERGY_SENSOR_ID,
    CONF_FOLLOW_DEVICE_NAME,
    CONF_MODE,
    CONF_MULTI_SWITCH,
    CONF_POWER_SENSOR_ID,
    CONF_SENSOR_TYPE,
    DOMAIN,
    DOMAIN_CONFIG,
    CalculationStrategy,
    SensorType,
)
from .device_binding import get_device_entry
from .sensor_naming import COST_NAMING, ENERGY_NAMING, POWER_NAMING, STANDBY_ENERGY_NAMING
from .sensor_registry import creates_cost_sensor, get_sensor_registry

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class DeviceName:
    translation_key: str
    placeholders: dict[str, str] | None = None


def get_device_naming_error(
    hass: HomeAssistant,
    config: ConfigType,
    entry: ConfigEntry | None,
    source: SourceEntity | None,
    device: AnyDeviceEntry | None,
) -> str | None:
    """Validate the effective configuration without changing existing naming choices."""
    sensor_type = config.get(CONF_SENSOR_TYPE, SensorType.VIRTUAL_POWER)
    if sensor_type == SensorType.DAILY_ENERGY:
        sensor_type = SensorType.VIRTUAL_POWER
    if not _supports_device_naming(config, sensor_type):
        return "device_naming_unsupported"

    if device is None or not (device.name_by_user or device.name):
        return "device_naming_no_device"

    if config.get(CONF_MODE) == CalculationStrategy.MULTI_SWITCH or CONF_MULTI_SWITCH in config:
        return "device_naming_ambiguous"

    # A named channel is not the main feature of a device. Do not discard its qualifier.
    if sensor_type == SensorType.VIRTUAL_POWER and source:
        if entry is None and CONF_NAME in config:
            return "device_naming_custom_pattern"
        if source.entity_entry and source.entity_entry.has_entity_name and source.entity_entry.original_name:
            return "device_naming_ambiguous"

    patterns = (
        [COST_NAMING]
        if sensor_type == SensorType.COST
        else [POWER_NAMING, ENERGY_NAMING, COST_NAMING, STANDBY_ENERGY_NAMING]
    )
    if any(naming.friendly_pattern(config) != naming.default_pattern for naming in patterns):
        return "device_naming_custom_pattern"
    if _has_other_device_entry(hass, entry, device.id, sensor_type):
        return "device_naming_ambiguous"
    return None


def _supports_device_naming(config: ConfigType, sensor_type: SensorType) -> bool:
    if sensor_type == SensorType.GROUP:
        return bool(config.get(CONF_DEVICE))
    return sensor_type in [SensorType.VIRTUAL_POWER, SensorType.COST] and CONF_POWER_SENSOR_ID not in config


def _entry_uses_device(entry: ConfigEntry, device_id: str, source_entity_ids: set[str]) -> bool:
    configured_device: str | None = entry.data.get(CONF_DEVICE)
    if configured_device is not None:
        return configured_device == device_id
    sensor_type = entry.data.get(CONF_SENSOR_TYPE)
    if sensor_type == SensorType.GROUP:
        return False
    source_key = CONF_ENERGY_SENSOR_ID if sensor_type == SensorType.COST else CONF_ENTITY_ID
    return entry.data.get(source_key) in source_entity_ids


def _has_other_device_entry(
    hass: HomeAssistant, entry: ConfigEntry | None, device_id: str, sensor_type: SensorType
) -> bool:
    """Give virtual sensors priority over groups that would use the same labels."""
    competing_types = {sensor_type}
    if sensor_type in {SensorType.GROUP, SensorType.VIRTUAL_POWER}:
        competing_types.update({SensorType.VIRTUAL_POWER, SensorType.DAILY_ENERGY})
    source_entity_ids = {entity.entity_id for entity in er.async_entries_for_device(er.async_get(hass), device_id)}
    registry = get_sensor_registry(hass)
    yaml_count = sum(registry.count_yaml_sources(kind, source_entity_ids) for kind in competing_types)
    if yaml_count > (1 if entry is None else 0):
        return True
    for other in hass.config_entries.async_entries(DOMAIN):
        if other is entry or not _entry_uses_device(other, device_id, source_entity_ids):
            continue
        other_type = other.data.get(CONF_SENSOR_TYPE)
        if other_type in competing_types:
            return True
        if sensor_type == SensorType.COST and other_type in {
            SensorType.VIRTUAL_POWER,
            SensorType.DAILY_ENERGY,
            SensorType.GROUP,
        }:
            config = get_merged_sensor_configuration(
                hass.data[DOMAIN][DOMAIN_CONFIG], get_entry_config(other), validate=False
            )
            if creates_cost_sensor(config):
                return True
    return False


def should_follow_device_name(
    hass: HomeAssistant,
    config: ConfigType,
    entry: ConfigEntry | None,
    source: SourceEntity | None = None,
) -> bool:
    """Use the global naming option, retaining configured names for unsupported entries."""
    global_config = hass.data[DOMAIN][DOMAIN_CONFIG]
    if not global_config.get(CONF_FOLLOW_DEVICE_NAME):
        return False
    device = get_device_entry(hass, config, source, entry)
    if error := get_device_naming_error(hass, config, entry, source, device):
        configured_device_missing = (
            error == "device_naming_no_device" and config.get(CONF_DEVICE) is not None and device is None
        )
        log = _LOGGER.warning if configured_device_missing else _LOGGER.debug
        label = entry.title if entry else config.get(CONF_NAME) or config.get(CONF_ENTITY_ID)
        log("Cannot follow device name for %s: %s; using configured names", label, error)
        return False
    return True
