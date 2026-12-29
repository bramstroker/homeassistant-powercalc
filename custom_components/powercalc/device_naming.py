"""Resolve display names independently of the IDs generated during setup."""

from dataclasses import dataclass
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICE, CONF_ENTITY_ID, CONF_NAME
from homeassistant.core import HomeAssistant
import homeassistant.helpers.entity_registry as er
from homeassistant.helpers.translation import async_get_cached_translations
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
    DEFAULT_SELF_USAGE_ENERGY_NAME_PATTERN,
    DEFAULT_SELF_USAGE_POWER_NAME_PATTERN,
    DOMAIN,
    DOMAIN_CONFIG,
    ENTRY_DATA_DEVICE_PREFIX,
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


def translated_label(hass: HomeAssistant, key: str, fallback: str) -> str:
    translations = async_get_cached_translations(hass, hass.config.language, "common", DOMAIN)
    return translations.get(f"component.{DOMAIN}.common.{key}", fallback)


_PATTERNS = {
    "power": POWER_NAMING,
    "energy": ENERGY_NAMING,
    "standby_energy": STANDBY_ENERGY_NAMING,
    "cost": COST_NAMING,
}


@dataclass(frozen=True)
class EntityNaming:
    """Naming choices shared by one source or group and its related entities."""

    config: ConfigType
    source: str
    follow_device: bool = False
    meter_source: str | None = None
    plug_total: bool = False

    def resolve(self, hass: HomeAssistant, name: DeviceName, device: AnyDeviceEntry | None) -> DeviceName | str:
        device_name = (device.name_by_user or device.name) if device else None
        prefix = self.config.get(ENTRY_DATA_DEVICE_PREFIX, device_name) if device_name else None
        if name.translation_key.startswith("utility_meter_"):
            return self._meter_name(hass, name, prefix)
        if self.plug_total and name.translation_key == "cost":
            energy = self._render_name(hass, self._measurement_name("energy", prefix))
            pattern = COST_NAMING.friendly_pattern(self.config)
            if pattern != COST_NAMING.default_pattern:
                return pattern.format(energy)
            return DeviceName("named_cost", {"source": energy})
        return self._measurement_name(name.translation_key, prefix)

    def _measurement_name(self, key: str, prefix: str | None) -> DeviceName | str:
        naming = _PATTERNS[key]
        pattern = naming.friendly_pattern(self.config)
        if self.plug_total:
            key = f"total_{key}"
        elif key == "power" and pattern == DEFAULT_SELF_USAGE_POWER_NAME_PATTERN:
            key = "device_power"
        elif key == "energy" and pattern == DEFAULT_SELF_USAGE_ENERGY_NAME_PATTERN:
            key = "device_energy"
        elif pattern != naming.default_pattern:
            # Keep custom patterns intact, including text before the placeholder.
            return _remove_device_prefix(pattern.format(self.source), prefix)

        source = "" if self.follow_device and prefix else _remove_device_prefix(self.source, prefix)
        if source:
            return DeviceName(f"named_{key}", {"source": source})
        return DeviceName(key)

    def _meter_name(self, hass: HomeAssistant, name: DeviceName, prefix: str | None) -> DeviceName | str:
        placeholders = dict(name.placeholders or {})
        period = placeholders["period"]
        cycles = async_get_cached_translations(hass, hass.config.language, "selector", DOMAIN)
        placeholders["period"] = cycles.get(f"component.{DOMAIN}.selector.cycle.options.{period}", period)
        key = name.translation_key
        energy = self._measurement_name("energy", prefix)
        if self.meter_source and not (self.follow_device and prefix):
            energy = _remove_device_prefix(self.meter_source, prefix)
        if energy and energy != DeviceName("energy"):
            placeholders["source"] = self._render_name(hass, energy)
            key = f"named_{key}"

        pattern = COST_NAMING.friendly_pattern(self.config)
        if key.endswith("_cost") and pattern != COST_NAMING.default_pattern:
            meter = DeviceName(key.removesuffix("_cost"), placeholders)
            return pattern.format(self._render_name(hass, meter))
        return DeviceName(key, placeholders)

    @staticmethod
    def _render_name(hass: HomeAssistant, name: DeviceName | str) -> str:
        """Resolve a nested label before using it as a translation placeholder."""
        if isinstance(name, str):
            return name
        translations = async_get_cached_translations(hass, hass.config.language, "entity", DOMAIN)
        template = translations[f"component.{DOMAIN}.entity.sensor.{name.translation_key}.name"]
        return template.format(**(name.placeholders or {}))


def _remove_device_prefix(label: str, prefix: str | None) -> str:
    if not prefix:
        return label
    return "" if label == prefix else label.removeprefix(f"{prefix} ")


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
