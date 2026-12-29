"""Runtime data for Powercalc config entries and the YAML platform."""

from collections.abc import Callable
from dataclasses import dataclass, field

from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.components.utility_meter.const import DATA_UTILITY, MeterInformation
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DATA_YAML_RUNTIME, DOMAIN


@dataclass(slots=True)
class PowercalcRuntimeData:
    """Entities awaiting platform setup and utility meters owned by this configuration."""

    meters: dict[str, MeterInformation] = field(default_factory=dict)
    pending_sensors: list[SensorEntity] = field(default_factory=list)
    pending_selects: list[SelectEntity] = field(default_factory=list)
    add_selects: AddEntitiesCallback | None = None
    flush_plug_energy: Callable[[], None] | None = None

    def clear_meters(self, hass: HomeAssistant) -> None:
        """Leave meters from other configurations and integrations intact."""
        for meter_id, info in self.meters.items():
            if hass.data[DATA_UTILITY].get(meter_id) is info:
                del hass.data[DATA_UTILITY][meter_id]
        self.meters.clear()
        self.pending_selects.clear()


type PowercalcConfigEntry = ConfigEntry[PowercalcRuntimeData]


def get_runtime_data(hass: HomeAssistant, entry: PowercalcConfigEntry | None) -> PowercalcRuntimeData:
    """YAML sensors share a platform lifetime independent of the UI entries."""
    if entry:
        return entry.runtime_data
    runtime: PowercalcRuntimeData = hass.data[DOMAIN][DATA_YAML_RUNTIME]
    return runtime
