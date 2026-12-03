"""Explicitly confirm a cost sensor currency change."""

import asyncio
from typing import TYPE_CHECKING

from homeassistant.const import ATTR_ENTITY_ID, CONF_CURRENCY
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.target import TargetSelection, async_extract_referenced_entity_ids

from custom_components.powercalc.const import CONF_VALUE, DOMAIN, SERVICE_CHANGE_COST_CURRENCY
from custom_components.powercalc.sensors.cost import CostSensor, currency_from_price_unit
from custom_components.powercalc.unit import parse_decimal
from custom_components.powercalc.validation import vol

if TYPE_CHECKING:
    from homeassistant.util.json import JsonObjectType


def register_cost_currency_service(hass: HomeAssistant) -> None:
    async def change_currency(call: ServiceCall) -> ServiceResponse | None:
        balance = parse_decimal(call.data[CONF_VALUE])
        if balance is None or not balance.is_finite():
            raise ServiceValidationError("Starting balance must be a finite number")
        currency = currency_from_price_unit(call.data[CONF_CURRENCY])
        if currency is None:
            raise ServiceValidationError("Enter the new tariff currency")

        sensors = {
            entity.entity_id: entity
            for platform in async_get_platforms(hass, DOMAIN)
            for entity in platform.entities.values()
            if isinstance(entity, CostSensor)
        }
        selected = async_extract_referenced_entity_ids(hass, TargetSelection(call.data), expand_group=False)
        if missing := selected.referenced - sensors.keys():
            raise ServiceValidationError(
                f"These targets are not loaded Powercalc cost sensors: {', '.join(sorted(missing))}"
            )
        target_ids = selected.referenced | (selected.indirectly_referenced & sensors.keys())
        if not target_ids:
            raise ServiceValidationError("Select at least one Powercalc cost sensor")

        # Keep the caller's order for explicit entity IDs. Indirect targets are sets.
        explicit = dict.fromkeys(
            entity_id for entity_id in cv.ensure_list(call.data.get(ATTR_ENTITY_ID)) if entity_id in target_ids
        )
        targets = [*explicit, *sorted(target_ids - explicit.keys())]
        for entity_id in targets:
            sensors[entity_id].validate_currency_change(currency)

        archives: JsonObjectType = {}
        for entity_id in targets:
            # Once archiving starts, finish the switch even if the caller disconnects.
            task = hass.async_create_task(sensors[entity_id].async_change_currency(currency, balance))
            try:
                archives[entity_id] = await asyncio.shield(task)
            except Exception as err:
                if not archives:
                    raise
                completed = ", ".join(archives)
                raise HomeAssistantError(
                    f"Currency changed for {completed}. Could not change currency for {entity_id}: {err}"
                ) from err
        return {"archives": archives} if call.return_response else None

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_CHANGE_COST_CURRENCY,
        change_currency,
        supports_response=SupportsResponse.OPTIONAL,
        schema=cv.make_entity_service_schema(
            {
                vol.Required(CONF_CURRENCY): cv.string,
                vol.Optional(CONF_VALUE, default="0"): vol.Coerce(str),
            }
        ),
    )
