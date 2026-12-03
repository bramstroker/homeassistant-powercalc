"""Explicitly confirm a cost sensor currency change."""

import asyncio
from typing import TYPE_CHECKING

from homeassistant.const import ATTR_ENTITY_ID, CONF_CURRENCY
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.service import async_register_admin_service

from custom_components.powercalc.const import CONF_VALUE, DOMAIN, SERVICE_CHANGE_COST_CURRENCY
from custom_components.powercalc.sensors.cost import CostSensor
from custom_components.powercalc.unit import parse_decimal
from custom_components.powercalc.validation import vol

if TYPE_CHECKING:
    from homeassistant.util.json import JsonObjectType


def register_cost_currency_service(hass: HomeAssistant) -> None:
    async def change_currency(call: ServiceCall) -> ServiceResponse | None:
        balance = parse_decimal(call.data[CONF_VALUE])
        if balance is None or not balance.is_finite():
            raise ServiceValidationError("Starting balance must be a finite number")
        sensors = {
            entity.entity_id: entity
            for platform in async_get_platforms(hass, DOMAIN)
            for entity in platform.entities.values()
            if isinstance(entity, CostSensor)
        }
        targets = dict.fromkeys(call.data[ATTR_ENTITY_ID])
        for entity_id in targets:
            if entity_id not in sensors:
                raise ServiceValidationError(f"{entity_id} is not a loaded Powercalc cost sensor")
            sensors[entity_id].validate_currency_change(call.data[CONF_CURRENCY])
        archives: JsonObjectType = {}
        for entity_id in targets:
            # Once archiving starts, finish the switch even if the caller disconnects.
            task = hass.async_create_task(sensors[entity_id].async_change_currency(call.data[CONF_CURRENCY], balance))
            archives[entity_id] = await asyncio.shield(task)
        return {"archives": archives} if call.return_response else None

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_CHANGE_COST_CURRENCY,
        change_currency,
        supports_response=SupportsResponse.OPTIONAL,
        schema=vol.Schema(
            {
                vol.Required(ATTR_ENTITY_ID): cv.entity_ids,
                vol.Required(CONF_CURRENCY): cv.string,
                vol.Optional(CONF_VALUE, default="0"): vol.Coerce(str),
            }
        ),
    )
