"""Recorder platform for PowerCalc."""

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import async_get_platforms

from .const import DOMAIN
from .sensors.cost import CostSensor


@callback
def async_custom_equivalent_units(hass: HomeAssistant) -> dict[str, dict[str | None, str]]:
    """Continue cost statistics when equivalent currency units were used."""
    equivalent_units: dict[str, dict[str | None, str]] = {}
    for platform in async_get_platforms(hass, DOMAIN):
        for entity in platform.entities.values():
            if isinstance(entity, CostSensor) and (units := entity.equivalent_currency_units()):
                equivalent_units[entity.entity_id] = units
    return equivalent_units
