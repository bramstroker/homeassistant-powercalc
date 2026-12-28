"""Register Powercalc actions for Home Assistant."""

from functools import partial
import logging
from typing import Any

from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN, SensorEntity
from homeassistant.const import ATTR_ENTITY_ID, ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.service import async_register_admin_service, async_register_platform_entity_service

from .common import validate_is_number
from .configuration.yaml import async_reload_config
from .const import (
    ATTR_SOURCE_ENTITY,
    ATTR_SOURCE_GROUP,
    ATTR_STATE,
    CONF_VALUE,
    DOMAIN,
    SERVICE_ACTIVATE_PLAYBOOK,
    SERVICE_CALIBRATE_COST,
    SERVICE_CALIBRATE_ENERGY,
    SERVICE_CALIBRATE_UTILITY_METER,
    SERVICE_CHANGE_GUI_CONFIGURATION,
    SERVICE_DEBUG_GROUP,
    SERVICE_GET_ACTIVE_PLAYBOOK,
    SERVICE_GET_GROUP_ENTITIES,
    SERVICE_INCREASE_DAILY_ENERGY,
    SERVICE_RELOAD,
    SERVICE_RESET_COST,
    SERVICE_RESET_ENERGY,
    SERVICE_STOP_PLAYBOOK,
    SERVICE_SWITCH_SUB_PROFILE,
    SERVICE_UPDATE_LIBRARY,
)
from .discovery import get_discovery_manager
from .sensors.energy import VirtualEnergySensor
from .sensors.group.custom import GroupedSensor
from .sensors.group.standby import SumPowerSensor
from .service.gui_configuration import SERVICE_SCHEMA, change_gui_configuration
from .validation import vol

_LOGGER = logging.getLogger(__name__)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register actions once, even when no Powercalc sensors are loaded."""
    async_register_admin_service(
        hass, DOMAIN, SERVICE_CHANGE_GUI_CONFIGURATION, change_gui_configuration, schema=SERVICE_SCHEMA
    )
    async_register_admin_service(hass, DOMAIN, SERVICE_UPDATE_LIBRARY, _async_update_library)
    async_register_admin_service(hass, DOMAIN, SERVICE_RELOAD, _async_reload)

    register_sensor_action = partial(async_register_platform_entity_service, hass, DOMAIN, entity_domain=SENSOR_DOMAIN)
    for action in [SERVICE_RESET_ENERGY, SERVICE_RESET_COST]:
        register_sensor_action(action, schema={}, func="async_reset")

    for action in [SERVICE_CALIBRATE_ENERGY, SERVICE_CALIBRATE_COST, SERVICE_CALIBRATE_UTILITY_METER]:
        register_sensor_action(action, schema={vol.Required(CONF_VALUE): validate_is_number}, func="async_calibrate")

    register_sensor_action(
        SERVICE_INCREASE_DAILY_ENERGY,
        schema={vol.Required(CONF_VALUE): validate_is_number},
        func="async_increase",
    )
    register_sensor_action(
        SERVICE_SWITCH_SUB_PROFILE,
        schema={vol.Required("profile"): cv.string},
        func="async_switch_sub_profile",
    )
    register_sensor_action(
        SERVICE_ACTIVATE_PLAYBOOK,
        schema={vol.Required("playbook_id"): cv.string},
        func="async_activate_playbook",
    )
    register_sensor_action(SERVICE_STOP_PLAYBOOK, schema={}, func="async_stop_playbook")
    register_sensor_action(
        SERVICE_GET_ACTIVE_PLAYBOOK,
        schema={},
        func="get_active_playbook",
        supports_response=SupportsResponse.ONLY,
    )
    register_sensor_action(
        SERVICE_GET_GROUP_ENTITIES,
        schema={},
        func=async_get_group_entities,
        supports_response=SupportsResponse.ONLY,
    )
    register_sensor_action(
        SERVICE_DEBUG_GROUP,
        schema={},
        func=async_debug_group,
        supports_response=SupportsResponse.ONLY,
    )


async def _async_update_library(call: ServiceCall) -> None:
    _LOGGER.info("Updating library and rediscovering devices")
    await get_discovery_manager(call.hass).update_library_and_rediscover()


async def _async_reload(call: ServiceCall) -> None:
    await async_reload_config(call.hass)


def _resolve_group_sensor(entity: SensorEntity) -> GroupedSensor | SumPowerSensor:
    """Resolve the group itself or the source power group of an integrated energy sensor."""
    if isinstance(entity, GroupedSensor | SumPowerSensor):
        return entity
    if isinstance(entity, VirtualEnergySensor):
        source = entity.platform.entities.get(entity.source_entity_id)
        if isinstance(source, GroupedSensor | SumPowerSensor):
            return source
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="group_source_unavailable",
            translation_placeholders={"entity_id": entity.entity_id},
        )
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="not_group_sensor",
        translation_placeholders={"entity_id": entity.entity_id},
    )


# Home Assistant needs a coroutine to return a service response on its event loop.
async def async_get_group_entities(entity: SensorEntity, _call: ServiceCall) -> dict[str, Any]:  # NOSONAR
    """List members, identifying the source when an energy sensor integrates a power group."""
    group = _resolve_group_sensor(entity)
    response: dict[str, Any] = group.get_group_entities()
    if isinstance(entity, VirtualEnergySensor):
        response = {**response, ATTR_SOURCE_ENTITY: group.entity_id}
    return response


# Home Assistant needs a coroutine to return a service response on its event loop.
async def async_debug_group(entity: SensorEntity, _call: ServiceCall) -> dict[str, Any]:  # NOSONAR
    """Keep an integrated energy total separate from its source group's power readings."""
    group = _resolve_group_sensor(entity)
    response = group.debug_group()
    if isinstance(entity, VirtualEnergySensor):
        return {
            ATTR_STATE: str(entity.state),
            ATTR_UNIT_OF_MEASUREMENT: entity.native_unit_of_measurement,
            ATTR_SOURCE_GROUP: {ATTR_ENTITY_ID: group.entity_id, **response},
        }
    return response
