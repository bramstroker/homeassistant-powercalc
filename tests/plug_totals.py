"""Shared setup for smart plug configuration and sensor tests."""

from homeassistant.components.sensor import ATTR_STATE_CLASS, SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult, FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import ConfigType

from custom_components.powercalc.config_flow import Step
from custom_components.powercalc.const import CONF_APPLIANCE_ENERGY_SENSOR, CONF_APPLIANCE_POWER_SENSOR, DOMAIN
from custom_components.powercalc.flow_helper.flows.library import CONF_INCLUDE_APPLIANCE_POWER
from tests.common import mock_device, mock_entities_in_registry, run_powercalc_setup, set_states
from tests.config_flow.common import confirm_auto_discovered_model, submit_form_step

SWITCH = "switch.plug_pow_pc"
METER = "sensor.plug_pow_pc_power"
COUNTER = "sensor.plug_pow_pc_energy"
SELF_POWER = "sensor.plug_pow_pc_device_power"
SELF_ENERGY = "sensor.plug_pow_pc_device_energy"
TOTAL_POWER = "sensor.plug_pow_pc_total_power"
TOTAL_ENERGY = "sensor.plug_pow_pc_total_energy"
SECOND_METER = "sensor.second_power"
POWER = {"device_id": "plug", "original_device_class": SensorDeviceClass.POWER, "unit_of_measurement": "W"}
ENERGY = {
    "device_id": "plug",
    "original_device_class": SensorDeviceClass.ENERGY,
    "unit_of_measurement": "Wh",
    "capabilities": {ATTR_STATE_CLASS: SensorStateClass.TOTAL_INCREASING},
}
KWH_COUNTER = {**ENERGY, "unit_of_measurement": "kWh"}
KWH = {ATTR_UNIT_OF_MEASUREMENT: "kWh", ATTR_STATE_CLASS: SensorStateClass.TOTAL_INCREASING}
WH = {ATTR_UNIT_OF_MEASUREMENT: "Wh", ATTR_STATE_CLASS: SensorStateClass.TOTAL_INCREASING}


async def discover_plug(
    hass: HomeAssistant, extra: dict[str, dict] | None = None, *, domain_config: ConfigType | None = None
) -> FlowResult:
    mock_device(hass, "plug", "test", "smart_switch_with_pm_new")
    mock_entities_in_registry(
        hass,
        {
            SWITCH: {"device_id": "plug"},
            METER: POWER,
            "sensor.disabled": {**POWER, "disabled_by": er.RegistryEntryDisabler.USER},
            "sensor.unrelated": {**POWER, "device_id": None},
            **(extra or {}),
        },
    )
    await set_states(hass, [(SWITCH, STATE_ON), (METER, 100, {ATTR_UNIT_OF_MEASUREMENT: "W"})])
    await run_powercalc_setup(hass, domain_config=domain_config)
    flow = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]
    result = await confirm_auto_discovered_model(hass, flow)
    assert result["step_id"] == Step.PLUG_TOTALS
    assert result["data_schema"]({}) == {CONF_INCLUDE_APPLIANCE_POWER: False}
    return result


async def enable_plug_totals(
    hass: HomeAssistant, result: FlowResult | None = None, meter_id: str = METER, *, energy_source: str | None = None
) -> ConfigEntry:
    if result is None:
        result = await discover_plug(hass)
    result = await submit_form_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    selection = {CONF_APPLIANCE_POWER_SENSOR: meter_id}
    if energy_source is not None:
        selection[CONF_APPLIANCE_ENERGY_SENSOR] = energy_source
    result = await submit_form_step(hass, result, selection)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    return result["result"]


async def setup_metered_plug(hass: HomeAssistant, *, initial_kwh: float | None = 2500) -> ConfigEntry:
    result = await discover_plug(hass, {COUNTER: KWH_COUNTER})
    if initial_kwh is not None:
        await set_states(hass, [(COUNTER, initial_kwh, KWH)])
    return await enable_plug_totals(hass, result)


async def reload_totals(hass: HomeAssistant, entry: ConfigEntry) -> None:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
