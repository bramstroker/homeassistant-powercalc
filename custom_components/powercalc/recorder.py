"""Recorder platform for PowerCalc."""

from collections.abc import Iterator
from itertools import product

from homeassistant.const import CURRENCY_EURO
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import async_get_platforms

from .const import DOMAIN
from .sensors.cost import CURRENCY_CODES, EURO_CURRENCY_CODE, CostSensor


@callback
def async_custom_equivalent_units(hass: HomeAssistant) -> dict[str, dict[str | None, str]]:
    """Continue cost statistics recorded with earlier spellings of the same currency."""
    equivalent_units: dict[str, dict[str | None, str]] = {}
    for platform in async_get_platforms(hass, DOMAIN):
        for entity in platform.entities.values():
            if not isinstance(entity, CostSensor):
                continue
            code = entity.native_unit_of_measurement
            if code is not None and code in CURRENCY_CODES:
                equivalent_units[entity.entity_id] = dict.fromkeys(_legacy_currency_units(code), code)
    return equivalent_units


def _legacy_currency_units(code: str) -> Iterator[str]:
    """Older versions recorded the price unit verbatim, including mixed-case ISO codes."""
    if code == EURO_CURRENCY_CODE:
        yield CURRENCY_EURO
    for letters in product(*[(letter.lower(), letter) for letter in code]):
        unit = "".join(letters)
        if unit != code and unit != "GBp":
            yield unit
