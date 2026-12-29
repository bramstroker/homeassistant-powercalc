"""Naming patterns for sensor display names and entity IDs."""

from dataclasses import dataclass

from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN, SensorDeviceClass
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import async_generate_entity_id
import homeassistant.helpers.entity_registry as er
from homeassistant.helpers.typing import ConfigType

from .common import SourceEntity
from .const import (
    CONF_COST_SENSOR_FRIENDLY_NAMING,
    CONF_COST_SENSOR_NAMING,
    CONF_ENERGY_SENSOR_FRIENDLY_NAMING,
    CONF_ENERGY_SENSOR_NAMING,
    CONF_POWER_SENSOR_FRIENDLY_NAMING,
    CONF_POWER_SENSOR_NAMING,
    CONF_STANDBY_ENERGY_SENSOR_NAMING,
    DEFAULT_COST_NAME_PATTERN,
    DEFAULT_ENERGY_NAME_PATTERN,
    DEFAULT_POWER_NAME_PATTERN,
    DEFAULT_STANDBY_ENERGY_NAME_PATTERN,
    DOMAIN,
)


@dataclass(frozen=True)
class SensorNaming:
    naming_key: str
    default_pattern: str
    friendly_naming_key: str | None = None

    def friendly_pattern(self, config: ConfigType) -> str:
        """A friendly name override only affects the display name."""
        if self.friendly_naming_key and self.friendly_naming_key in config:
            return str(config[self.friendly_naming_key])
        return str(config.get(self.naming_key, self.default_pattern))

    def generate_name(
        self,
        config: ConfigType,
        source_entity: SourceEntity | None = None,
        *,
        name: str | None = None,
    ) -> str:
        if name is None:
            name = config.get(CONF_NAME)
        if name is None and source_entity:
            name = source_entity.name
        return self.friendly_pattern(config).format(name)

    @callback
    def generate_entity_id(
        self,
        hass: HomeAssistant,
        config: ConfigType,
        source_entity: SourceEntity | None = None,
        *,
        unique_id: str | None,
        object_id: str | None = None,
    ) -> str:
        if entity_id := get_entity_id_by_unique_id(hass, unique_id):
            return entity_id
        object_id = object_id or config.get(CONF_NAME)
        if object_id is None and source_entity:
            object_id = source_entity.object_id
        pattern = str(config.get(self.naming_key, self.default_pattern))
        return async_generate_entity_id(SENSOR_DOMAIN + ".{}", pattern.format(object_id), hass=hass)


POWER_NAMING = SensorNaming(CONF_POWER_SENSOR_NAMING, DEFAULT_POWER_NAME_PATTERN, CONF_POWER_SENSOR_FRIENDLY_NAMING)
ENERGY_NAMING = SensorNaming(CONF_ENERGY_SENSOR_NAMING, DEFAULT_ENERGY_NAME_PATTERN, CONF_ENERGY_SENSOR_FRIENDLY_NAMING)
COST_NAMING = SensorNaming(CONF_COST_SENSOR_NAMING, DEFAULT_COST_NAME_PATTERN, CONF_COST_SENSOR_FRIENDLY_NAMING)
STANDBY_ENERGY_NAMING = SensorNaming(CONF_STANDBY_ENERGY_SENSOR_NAMING, DEFAULT_STANDBY_ENERGY_NAME_PATTERN)


def generate_plug_total_unique_id(entry_id: str, device_class: SensorDeviceClass) -> str:
    power_unique_id = f"{entry_id}_total"
    if device_class == SensorDeviceClass.ENERGY:
        return f"{power_unique_id}_energy"
    return power_unique_id


def is_plug_total(entry_id: str, unique_id: str | None) -> bool:
    """Include the cost sensors, utility meters and tariff selects derived from total energy."""
    energy_id = generate_plug_total_unique_id(entry_id, SensorDeviceClass.ENERGY)
    return unique_id in {generate_plug_total_unique_id(entry_id, SensorDeviceClass.POWER), energy_id} or bool(
        unique_id and unique_id.startswith(f"{energy_id}_")
    )


def get_entity_id_by_unique_id(
    hass: HomeAssistant,
    unique_id: str | None,
) -> str | None:
    if unique_id is None:
        return None
    entity_reg = er.async_get(hass)
    return entity_reg.async_get_entity_id(SENSOR_DOMAIN, DOMAIN, unique_id)
