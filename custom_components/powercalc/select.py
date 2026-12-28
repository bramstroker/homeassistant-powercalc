"""Tariff selection for Powercalc utility meters."""

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

from .runtime_data import PowercalcConfigEntry, get_runtime_data

# The tariff select doesn't poll, so updates don't have to be serialized.
PARALLEL_UPDATES = 0


def _setup_selects(
    hass: HomeAssistant,
    entry: PowercalcConfigEntry | None,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """The sensor and select platforms can finish setup in either order."""
    runtime = get_runtime_data(hass, entry)
    runtime.add_selects = async_add_entities
    if runtime.pending_selects:
        async_add_entities(runtime.pending_selects)
        runtime.pending_selects = []


async def async_setup_platform(
    hass: HomeAssistant,
    _config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    _discovery_info: DiscoveryInfoType | None = None,
) -> None:
    _setup_selects(hass, None, async_add_entities)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PowercalcConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    _setup_selects(hass, entry, async_add_entities)
