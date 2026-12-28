"""Set up YAML sensors and automatic groups at startup and on reload."""

import asyncio
from functools import partial
import logging
from typing import Any

from homeassistant.const import CONF_DOMAIN, EVENT_HOMEASSISTANT_STARTED, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers.discovery import async_load_platform
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.reload import async_integration_yaml_config
from homeassistant.helpers.typing import ConfigType

from custom_components.powercalc.const import (
    CONF_CREATE_ACTIVE_GROUP,
    CONF_CREATE_DOMAIN_GROUPS,
    CONF_CREATE_STANDBY_GROUP,
    CONF_INCLUDE,
    CONF_SENSORS,
    DATA_ANALYTICS,
    DATA_MISSING_ENTITY_REPAIRS,
    DATA_YAML_CONFIG,
    DATA_YAML_RUNTIME,
    DISCOVERY_TYPE,
    DOMAIN,
    DOMAIN_CONFIG,
    PowercalcDiscoveryType,
)
from custom_components.powercalc.sensor_registry import get_sensor_registry

from .global_config import get_global_configuration

_LOGGER = logging.getLogger(__name__)


async def async_reload_config(hass: HomeAssistant) -> None:
    """Reload YAML sensors, config entries and automatic groups."""
    reload_config = await async_integration_yaml_config(hass, DOMAIN)
    reset_platforms = async_get_platforms(hass, DOMAIN)
    for reset_platform in reset_platforms:
        await reset_platform.async_reset()
    hass.data[DOMAIN][DATA_MISSING_ENTITY_REPAIRS].track_yaml((reload_config or {}).get(DOMAIN, {}))
    hass.data[DOMAIN][DATA_YAML_RUNTIME].clear_meters(hass)
    get_sensor_registry(hass).clear()
    if not reload_config:
        return  # pragma: nocover

    hass.data[DOMAIN][DATA_ANALYTICS] = {}
    hass.data[DOMAIN][DATA_YAML_CONFIG] = reload_config.get(DOMAIN, {})
    hass.data[DOMAIN][DOMAIN_CONFIG] = get_global_configuration(hass, reload_config)

    # Reload YAML sensors if any
    if DOMAIN in reload_config:
        get_sensor_registry(hass).index_yaml_sources(hass, hass.data[DOMAIN][DOMAIN_CONFIG])
        for sensor_config in reload_config[DOMAIN].get(CONF_SENSORS, []):
            sensor_config.update({DISCOVERY_TYPE: PowercalcDiscoveryType.USER_YAML})
            await _async_load_yaml_sensor(hass, sensor_config, reload_config)

    # Reload all config entries
    for entry in hass.config_entries.async_entries(DOMAIN):
        _LOGGER.debug("Reloading config entry %s", entry.entry_id)
        await hass.config_entries.async_reload(entry.entry_id)

    global_config = hass.data[DOMAIN][DOMAIN_CONFIG]
    setup_domain_groups(hass, global_config)
    await create_standby_group(hass, global_config)


async def create_standby_group(
    hass: HomeAssistant,
    domain_config: ConfigType,
    event: Event[Any] | None = None,
) -> None:
    create_standby_group_enabled = bool(domain_config.get(CONF_CREATE_STANDBY_GROUP, True))
    create_active_group_enabled = bool(domain_config.get(CONF_CREATE_ACTIVE_GROUP, False))
    if not create_standby_group_enabled and not create_active_group_enabled:
        return
    hass.async_create_task(
        async_load_platform(
            hass,
            Platform.SENSOR,
            DOMAIN,
            {
                DISCOVERY_TYPE: PowercalcDiscoveryType.STANDBY_GROUP,
                CONF_CREATE_STANDBY_GROUP: create_standby_group_enabled,
                CONF_CREATE_ACTIVE_GROUP: create_active_group_enabled,
            },
            domain_config,
        ),
    )


def setup_standby_group(hass: HomeAssistant, domain_config: ConfigType) -> None:
    hass.bus.async_listen_once(
        EVENT_HOMEASSISTANT_STARTED,
        partial(create_standby_group, hass, domain_config),
    )


def setup_domain_groups(hass: HomeAssistant, global_config: ConfigType) -> None:
    domain_groups: list[str] | None = global_config.get(CONF_CREATE_DOMAIN_GROUPS)
    if not domain_groups:
        return

    _LOGGER.debug("Setting up domain based group sensors..")
    for domain in domain_groups:
        hass.async_create_task(
            async_load_platform(
                hass,
                Platform.SENSOR,
                DOMAIN,
                {
                    DISCOVERY_TYPE: PowercalcDiscoveryType.DOMAIN_GROUP,
                    CONF_DOMAIN: domain,
                },
                global_config,
            ),
        )


async def setup_yaml_sensors(
    hass: HomeAssistant,
    config: ConfigType,
    domain_config: ConfigType,
) -> None:
    sensors: list[ConfigType] = domain_config.get(CONF_SENSORS, [])
    get_sensor_registry(hass).index_yaml_sources(hass, domain_config)
    primary_sensors = []
    secondary_sensors = []

    for sensor_config in sensors:
        sensor_config.update({DISCOVERY_TYPE: PowercalcDiscoveryType.USER_YAML})

        if CONF_INCLUDE in sensor_config:
            secondary_sensors.append(sensor_config)
        else:
            primary_sensors.append(sensor_config)

    async def _load_secondary_sensors(_: Event) -> None:
        """Load secondary sensors after primary sensors."""
        await asyncio.gather(
            *(
                hass.async_create_task(_async_load_yaml_sensor(hass, sensor_config, config))
                for sensor_config in secondary_sensors
            ),
        )

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _load_secondary_sensors)

    await asyncio.gather(
        *(
            hass.async_create_task(_async_load_yaml_sensor(hass, sensor_config, config))
            for sensor_config in primary_sensors
        ),
    )


async def _async_load_yaml_sensor(hass: HomeAssistant, sensor_config: ConfigType, config: ConfigType) -> None:
    await async_load_platform(hass, Platform.SENSOR, DOMAIN, sensor_config, config)
