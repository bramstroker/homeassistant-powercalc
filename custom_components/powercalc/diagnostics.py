import logging
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import (
    CONF_ACCESS_TOKEN,
    CONF_API_KEY,
    CONF_CLIENT_SECRET,
    CONF_DEVICE,
    CONF_DEVICE_ID,
    CONF_HOST,
    CONF_LATITUDE,
    CONF_LONGITUDE,
    CONF_MAC,
    CONF_PASSWORD,
    CONF_TOKEN,
    CONF_UNIQUE_ID,
    CONF_URL,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.reload import async_integration_yaml_config
from homeassistant.helpers.typing import ConfigType

from custom_components.powercalc.const import (
    CONF_CUSTOM_MODEL_DIRECTORY,
    CONF_GROUP_MEMBER_DEVICES,
    CONF_PLAYBOOKS,
    CONF_SENSOR_TYPE,
    DOMAIN,
    SensorType,
)
from custom_components.powercalc.sensors.group.config_entry_utils import get_entries_excluding_global_config
from custom_components.powercalc.sensors.group.custom import resolve_entity_ids_recursively

from .runtime_data import PowercalcConfigEntry

_LOGGER = logging.getLogger(__name__)

TO_REDACT = {
    CONF_ACCESS_TOKEN,
    CONF_API_KEY,
    CONF_CLIENT_SECRET,
    CONF_CUSTOM_MODEL_DIRECTORY,
    CONF_DEVICE,
    CONF_DEVICE_ID,
    CONF_GROUP_MEMBER_DEVICES,
    CONF_HOST,
    CONF_LATITUDE,
    CONF_LONGITUDE,
    CONF_MAC,
    CONF_PASSWORD,
    CONF_PLAYBOOKS,
    CONF_TOKEN,
    CONF_UNIQUE_ID,
    CONF_URL,
    CONF_USERNAME,
    "discovery_keys",
    "serial_number",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: PowercalcConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""

    data: dict[str, Any] = {
        "entry": entry.as_dict(),
        "config_entry_count_per_type": get_count_by_sensor_type(hass),
        "yaml_config": await get_yaml_configuration(hass),
    }

    if entry.data.get(CONF_SENSOR_TYPE) == SensorType.GROUP:
        data["power_entities"] = await resolve_entity_ids_recursively(hass, entry, SensorDeviceClass.POWER)
        data["energy_entities"] = await resolve_entity_ids_recursively(hass, entry, SensorDeviceClass.ENERGY)

    return async_redact_data(data, TO_REDACT)


def get_count_by_sensor_type(hass: HomeAssistant) -> dict[SensorType, int]:
    count_per_type = {}
    entries = get_entries_excluding_global_config(hass)
    for e in entries:
        sensor_type = SensorType(e.data.get(CONF_SENSOR_TYPE, SensorType.VIRTUAL_POWER))
        if sensor_type not in count_per_type:
            count_per_type[sensor_type] = 0
        count_per_type[sensor_type] += 1
    return count_per_type


async def get_yaml_configuration(hass: HomeAssistant) -> ConfigType:
    """Return the YAML configuration for powercalc integration."""
    try:
        yaml_config = await async_integration_yaml_config(hass, DOMAIN)
        return yaml_config.get(DOMAIN, {})  # type: ignore
    except Exception:  # pragma: nocover
        _LOGGER.exception("Could not retrieve YAML config")
        return {}
