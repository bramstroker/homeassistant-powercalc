"""Recorder platform for PowerCalc."""

from homeassistant.const import CURRENCY_EURO
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import async_get_platforms

from .const import DOMAIN
from .sensors.cost import EURO_CURRENCY_CODE, CostSensor


@callback
def async_custom_equivalent_units(hass: HomeAssistant) -> dict[str, dict[str | None, str]]:
    """Continue cost statistics recorded with the legacy euro symbol."""
    return {
        entity.entity_id: {CURRENCY_EURO: EURO_CURRENCY_CODE}
        for platform in async_get_platforms(hass, DOMAIN)
        for entity in platform.entities.values()
        if isinstance(entity, CostSensor) and entity.native_unit_of_measurement == EURO_CURRENCY_CODE
    }
