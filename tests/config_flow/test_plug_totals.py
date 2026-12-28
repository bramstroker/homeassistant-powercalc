from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.sensor import ATTR_STATE_CLASS, SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_DOMAIN,
    CONF_ENTITY_ID,
    CONF_NAME,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult, FlowResultType
from homeassistant.helpers import entity_registry as er
import pytest
import voluptuous as vol

from custom_components.powercalc.config_flow import Step
from custom_components.powercalc.const import (
    ATTR_ENTITIES,
    CONF_APPLIANCE_POWER_SENSOR,
    CONF_CREATE_ENERGY_SENSOR,
    CONF_GROUP_ENERGY_ENTITIES,
    CONF_GROUP_MEMBER_DEVICES,
    CONF_GROUP_POWER_ENTITIES,
    CONF_GROUP_TYPE,
    CONF_INCLUDE_NON_POWERCALC_SENSORS,
    DOMAIN,
    ENTRY_DATA_ENERGY_ENTITY,
    ENTRY_DATA_POWER_ENTITY,
    SERVICE_CALIBRATE_ENERGY,
    SERVICE_RESET_ENERGY,
    GroupType,
)
from custom_components.powercalc.flow_helper.flows.library import CONF_INCLUDE_APPLIANCE_POWER
from tests.common import (
    assert_entity_state,
    create_mock_group_entry,
    mock_device,
    mock_entities_in_registry,
    run_powercalc_setup,
    set_states,
)
from tests.config_flow.common import (
    confirm_auto_discovered_model,
    handle_options_flow_update,
    initialize_options_flow,
    submit_form_step,
    submit_options_step,
)

SWITCH = "switch.plug_pow_pc"
METER = "sensor.plug_pow_pc_power"
COUNTER = "sensor.plug_pow_pc_energy"
SELF_POWER = "sensor.plug_pow_pc_device_power"
SELF_ENERGY = "sensor.plug_pow_pc_device_energy"
TOTAL_POWER = "sensor.plug_pow_pc_total_power"
TOTAL_ENERGY = "sensor.plug_pow_pc_total_energy"
POWER = {"device_id": "plug", "original_device_class": SensorDeviceClass.POWER, "unit_of_measurement": "W"}
ENERGY = {
    "device_id": "plug",
    "original_device_class": SensorDeviceClass.ENERGY,
    "unit_of_measurement": "Wh",
    "capabilities": {ATTR_STATE_CLASS: SensorStateClass.TOTAL_INCREASING},
}


async def discover_plug(hass: HomeAssistant, extra: dict[str, dict] | None = None) -> FlowResult:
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
    await run_powercalc_setup(hass)
    flow = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]
    result = await confirm_auto_discovered_model(hass, flow)
    assert result["step_id"] == Step.PLUG_TOTALS
    assert result["data_schema"]({}) == {CONF_INCLUDE_APPLIANCE_POWER: False}
    return result


@pytest.mark.parametrize("capabilities", [ENERGY["capabilities"], None])
async def test_plug_meter_selection_and_hardware_energy(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, capabilities: dict[str, str] | None
) -> None:
    result = await discover_plug(
        hass,
        {
            COUNTER: {**ENERGY, "capabilities": capabilities},
            "sensor.energy_today": {**ENERGY, "platform": "tasmota"},
            "sensor.bad_unit": {**ENERGY, "unit_of_measurement": "W"},
            "sensor.cost": {**ENERGY, "capabilities": {ATTR_STATE_CLASS: SensorStateClass.MEASUREMENT}},
        },
    )
    counter_attributes = {ATTR_UNIT_OF_MEASUREMENT: "Wh", ATTR_STATE_CLASS: SensorStateClass.TOTAL_INCREASING}
    await set_states(hass, [(COUNTER, 2500, counter_attributes)])
    result = await submit_form_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    assert result["step_id"] == Step.APPLIANCE_POWER
    assert result["data_schema"]({}) == {CONF_APPLIANCE_POWER_SENSOR: METER}
    result = await submit_form_step(hass, result)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.data[ENTRY_DATA_POWER_ENTITY] == SELF_POWER
    assert entry.data[ENTRY_DATA_ENERGY_ENTITY] == SELF_ENERGY
    registry = er.async_get(hass)
    for entity_id in [TOTAL_POWER, TOTAL_ENERGY, SELF_POWER, SELF_ENERGY]:
        assert registry.async_get(entity_id).device_id == "plug"

    assert_entity_state(hass, TOTAL_POWER, "100.70", {ATTR_UNIT_OF_MEASUREMENT: "W"})
    assert_entity_state(
        hass, TOTAL_ENERGY, "2.5000", {ATTR_ENTITIES: {COUNTER, SELF_ENERGY}, ATTR_UNIT_OF_MEASUREMENT: "kWh"}
    )
    freezer.tick(timedelta(hours=1))
    # HA 2026.6 processes the relay, self-consumption and total updates in separate event loop turns.
    await set_states(hass, [(SWITCH, STATE_OFF), (METER, 0), (COUNTER, 2700, counter_attributes)], block_count=3)
    assert_entity_state(hass, TOTAL_POWER, "0.30")
    assert_entity_state(hass, TOTAL_ENERGY, "2.7007")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert_entity_state(hass, TOTAL_ENERGY, "2.7007")
    await set_states(hass, [(METER, STATE_UNAVAILABLE)])
    assert_entity_state(hass, TOTAL_POWER, STATE_UNAVAILABLE)


@pytest.mark.parametrize("counters", [{}, {COUNTER: ENERGY, "sensor.second_energy": ENERGY}])
async def test_integrate_total_power_and_group_selection(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, counters: dict[str, dict]
) -> None:
    result = await discover_plug(hass, counters)
    result = await submit_form_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    result = await submit_form_step(hass, result, {CONF_APPLIANCE_POWER_SENSOR: METER})
    await hass.async_block_till_done()

    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0), (SWITCH, STATE_OFF)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.1007", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})
    await create_mock_group_entry(hass, "Everything", {CONF_DOMAIN: "all", CONF_GROUP_TYPE: GroupType.DOMAIN})
    await create_mock_group_entry(
        hass,
        "Automatic",
        {
            CONF_GROUP_MEMBER_DEVICES: ["plug"],
            CONF_INCLUDE_NON_POWERCALC_SENSORS: True,
        },
    )
    for name in ["automatic", "everything"]:
        power = hass.states.get(f"sensor.{name}_power").attributes[ATTR_ENTITIES]
        energy = hass.states.get(f"sensor.{name}_energy").attributes[ATTR_ENTITIES]
        assert {METER, SELF_POWER} <= power
        assert {SELF_ENERGY, *counters} <= energy
        assert TOTAL_POWER not in power
        assert TOTAL_ENERGY not in energy
    await create_mock_group_entry(
        hass,
        "Explicit",
        {
            CONF_GROUP_POWER_ENTITIES: [TOTAL_POWER],
            CONF_GROUP_ENERGY_ENTITIES: [TOTAL_ENERGY],
        },
    )
    assert_entity_state(hass, "sensor.explicit_power", attributes={ATTR_ENTITIES: {TOTAL_POWER}})
    assert_entity_state(hass, "sensor.explicit_energy", attributes={ATTR_ENTITIES: {TOTAL_ENERGY}})


async def test_change_and_disable_totals_preserves_original_entities(hass: HomeAssistant) -> None:
    result = await discover_plug(hass, {"sensor.second_power": POWER, COUNTER: ENERGY})
    result = await submit_form_step(hass, result)
    await hass.async_block_till_done()
    entry = result["result"]
    registry = er.async_get(hass)
    assert registry.async_get(TOTAL_POWER) is None
    assert registry.async_get(TOTAL_ENERGY) is None
    registry.async_update_entity(METER, hidden_by=er.RegistryEntryHider.INTEGRATION)
    registry.async_update_entity(SELF_POWER, hidden_by=er.RegistryEntryHider.USER)
    registry.async_update_entity(SELF_ENERGY, disabled_by=er.RegistryEntryDisabler.USER)
    originals = [registry.async_get(entity_id) for entity_id in [METER, COUNTER, SELF_POWER, SELF_ENERGY]]
    await set_states(hass, [("sensor.second_power", 42)])

    for selected, expected in [(METER, "100.70"), ("sensor.second_power", "42.70")]:
        result = await initialize_options_flow(hass, entry, Step.PLUG_TOTALS)
        result = await submit_options_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
        assert result["step_id"] == Step.APPLIANCE_POWER
        schema = result["data_schema"]
        assert set(schema.schema[CONF_APPLIANCE_POWER_SENSOR].config["include_entities"]) == {
            METER,
            "sensor.second_power",
        }
        if selected == METER:
            with pytest.raises(vol.Invalid):
                schema({})
        else:
            assert schema({}) == {CONF_APPLIANCE_POWER_SENSOR: METER}
        await submit_options_step(hass, result, {CONF_APPLIANCE_POWER_SENSOR: selected})
        await hass.async_block_till_done()
        assert_entity_state(hass, TOTAL_POWER, expected)
        assert registry.async_get(TOTAL_ENERGY)
    registry.async_update_entity(TOTAL_POWER, new_entity_id="sensor.renamed_total")
    await hass.async_block_till_done()
    await handle_options_flow_update(hass, entry, Step.PLUG_TOTALS, {CONF_INCLUDE_APPLIANCE_POWER: False})
    for entity_id in [TOTAL_POWER, "sensor.renamed_total", TOTAL_ENERGY]:
        assert registry.async_get(entity_id) is None
        assert hass.states.get(entity_id) is None
    for original in originals:
        current = registry.async_get(original.entity_id)
        assert current.id == original.id
        assert current.unique_id == original.unique_id
        assert current.hidden_by == original.hidden_by
        assert current.disabled_by == original.disabled_by


async def test_removed_meter_can_still_disable_totals(hass: HomeAssistant) -> None:
    result = await discover_plug(hass)
    result = await submit_form_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    result = await submit_form_step(hass, result)
    await hass.async_block_till_done()
    entry = result["result"]
    registry = er.async_get(hass)
    registry.async_update_entity(METER, new_entity_id="sensor.renamed_meter")
    await hass.async_block_till_done()
    assert entry.data[CONF_APPLIANCE_POWER_SENSOR] == "sensor.renamed_meter"
    result = await initialize_options_flow(hass, entry, Step.PLUG_TOTALS)
    result = await submit_options_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    registry.async_remove("sensor.renamed_meter")
    result = await submit_options_step(hass, result, {CONF_APPLIANCE_POWER_SENSOR: "sensor.renamed_meter"})
    assert result["step_id"] == Step.PLUG_TOTALS
    assert result["errors"] == {"base": "no_appliance_power_sensor"}
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    result = await submit_options_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: False})
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_APPLIANCE_POWER_SENSOR not in entry.data
    assert registry.async_get(TOTAL_POWER) is None


async def test_totals_without_self_energy(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    result = await discover_plug(hass, {COUNTER: ENERGY})
    result = await submit_form_step(hass, result)
    await hass.async_block_till_done()
    entry = result["result"]
    await handle_options_flow_update(
        hass, entry, Step.BASIC_OPTIONS, {CONF_CREATE_ENERGY_SENSOR: False, CONF_ENTITY_ID: SWITCH}
    )
    result = await initialize_options_flow(hass, entry, Step.PLUG_TOTALS)
    result = await submit_options_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    await submit_options_step(hass, result, {CONF_APPLIANCE_POWER_SENSOR: METER})
    await hass.async_block_till_done()
    assert ENTRY_DATA_ENERGY_ENTITY not in entry.data
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0)], block_count=2)
    assert_entity_state(hass, TOTAL_ENERGY, "0.1007")


async def test_replacing_plug_does_not_keep_old_meter(hass: HomeAssistant) -> None:
    result = await discover_plug(hass)
    result = await submit_form_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    result = await submit_form_step(hass, result)
    await hass.async_block_till_done()
    entry = result["result"]
    await set_states(hass, [("switch.replacement", STATE_ON)])
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await submit_form_step(hass, result, {CONF_NAME: entry.title, CONF_ENTITY_ID: "switch.replacement"})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert CONF_APPLIANCE_POWER_SENSOR not in entry.data
    assert er.async_get(hass).async_get(TOTAL_POWER) is None
    assert_entity_state(hass, SELF_POWER, "0.70")


KWH = {ATTR_UNIT_OF_MEASUREMENT: "kWh", ATTR_STATE_CLASS: SensorStateClass.TOTAL_INCREASING}


async def setup_totals(hass: HomeAssistant, *, initial: int | None = 2500, second_meter: bool = False) -> ConfigEntry:
    extra = {COUNTER: {**ENERGY, "unit_of_measurement": "kWh"}}
    meter = METER
    if second_meter:
        meter = "sensor.second_power"
        extra[meter] = POWER
    result = await discover_plug(hass, extra)
    if initial is not None:
        await set_states(hass, [(COUNTER, initial, KWH)])
    if second_meter:
        await set_states(hass, [(meter, 42, {ATTR_UNIT_OF_MEASUREMENT: "W"})])
    result = await submit_form_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    result = await submit_form_step(hass, result, {CONF_APPLIANCE_POWER_SENSOR: meter})
    await hass.async_block_till_done()
    return result["result"]


async def reload_totals(hass: HomeAssistant, entry: ConfigEntry) -> None:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def test_late_counter_starts_at_current_reading(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    entry = await setup_totals(hass, initial=None)
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(SWITCH, STATE_OFF), (METER, 0)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.0007")
    await reload_totals(hass, entry)
    await set_states(hass, [(COUNTER, 2500, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.0007")
    await set_states(hass, [(COUNTER, 2500.1, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "0.1007")


async def test_counter_rename_preserves_increment(hass: HomeAssistant) -> None:
    entry = await setup_totals(hass)
    renamed = "sensor.renamed_counter"
    er.async_get(hass).async_update_entity(COUNTER, new_entity_id=renamed)
    hass.states.async_remove(COUNTER)
    await set_states(hass, [(renamed, 2510, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "2510.0000")
    await reload_totals(hass, entry)
    assert_entity_state(hass, TOTAL_ENERGY, "2510.0000")


async def test_ambiguous_power_meters_integrate_selected_meter(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_totals(hass, second_meter=True)
    assert_entity_state(hass, TOTAL_POWER, "42.70")
    er.async_get(hass).async_remove(METER)
    await reload_totals(hass, entry)
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [("sensor.second_power", 0), (COUNTER, 2510, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.0427")


@pytest.mark.parametrize("disabled", [[SELF_ENERGY], [SELF_POWER], [SELF_POWER, SELF_ENERGY]])
async def test_disabling_self_consumption_sensors_preserves_total(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, disabled: list[str]
) -> None:
    entry = await setup_totals(hass)
    registry = er.async_get(hass)
    await hass.services.async_call(
        DOMAIN, SERVICE_CALIBRATE_ENERGY, {ATTR_ENTITY_ID: SELF_ENERGY, "value": "1"}, blocking=True
    )
    await hass.async_block_till_done()
    assert_entity_state(hass, TOTAL_ENERGY, "2501.0000")
    for entity_id in disabled:
        registry.async_update_entity(entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    await reload_totals(hass, entry)
    assert_entity_state(hass, TOTAL_POWER, "100.70")
    assert_entity_state(hass, TOTAL_ENERGY, "2501.0000")
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0), (SWITCH, STATE_OFF), (COUNTER, 2500.1, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_POWER, "0.30")
    assert_entity_state(hass, TOTAL_ENERGY, "2501.1007")
    for entity_id in disabled:
        registry.async_update_entity(entity_id, disabled_by=None)
    await reload_totals(hass, entry)
    assert_entity_state(hass, TOTAL_ENERGY, "2501.1007")
    await set_states(hass, [(COUNTER, 2500.2, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "2501.2007")


async def test_reset_only_resets_total(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    entry = await setup_totals(hass)
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(SWITCH, STATE_OFF), (METER, 0)], block_count=3)
    await hass.services.async_call(DOMAIN, SERVICE_RESET_ENERGY, {ATTR_ENTITY_ID: TOTAL_ENERGY}, blocking=True)
    await hass.async_block_till_done()
    assert_entity_state(hass, SELF_ENERGY, "0.0007")
    assert_entity_state(hass, COUNTER, "2500")
    assert_entity_state(hass, TOTAL_ENERGY, "0.0000")
    await reload_totals(hass, entry)
    await set_states(hass, [(COUNTER, 2500.1, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.1000")


async def test_changing_switch_on_same_device_keeps_totals(hass: HomeAssistant) -> None:
    entry = await setup_totals(hass)
    er.async_get(hass).async_get_or_create(
        "switch", "switch", "replacement", suggested_object_id="replacement", device_id="plug"
    )
    await set_states(hass, [("switch.replacement", STATE_ON)])
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    await submit_form_step(hass, result, {CONF_NAME: entry.title, CONF_ENTITY_ID: "switch.replacement"})
    await hass.async_block_till_done()
    assert entry.data[CONF_APPLIANCE_POWER_SENSOR] == METER
    assert_entity_state(hass, TOTAL_POWER, "100.70")
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0000")


async def test_new_counter_does_not_replace_power_integration(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    result = await discover_plug(hass)
    result = await submit_form_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    result = await submit_form_step(hass, result)
    await hass.async_block_till_done()
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0)], block_count=3)
    er.async_get(hass).async_get_or_create(
        "sensor", "sensor", "late", suggested_object_id="plug_pow_pc_energy", **ENERGY
    )
    await set_states(hass, [(COUNTER, 2500, KWH)])
    await reload_totals(hass, result["result"])
    await set_states(hass, [(COUNTER, 2510, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "0.1007")


async def test_calibration_while_meter_unavailable(hass: HomeAssistant) -> None:
    await setup_totals(hass)
    await set_states(hass, [(COUNTER, STATE_UNAVAILABLE)])
    await hass.services.async_call(
        DOMAIN, SERVICE_CALIBRATE_ENERGY, {ATTR_ENTITY_ID: TOTAL_ENERGY, "value": "3.5"}, blocking=True
    )
    await set_states(hass, [(COUNTER, 2501, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "3.5000")
    await set_states(hass, [(COUNTER, 2501.1, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "3.6000")


async def test_removed_power_reading_stops_integration(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    result = await discover_plug(hass)
    result = await submit_form_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    await submit_form_step(hass, result)
    await hass.async_block_till_done()
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 50)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.1007")

    hass.states.async_remove(METER)
    await hass.async_block_till_done()
    assert_entity_state(hass, TOTAL_POWER, STATE_UNAVAILABLE)
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(SWITCH, STATE_OFF)], block_count=3)
    assert_entity_state(hass, TOTAL_POWER, STATE_UNAVAILABLE)
    await set_states(hass, [(METER, 0)], block_count=3)
    assert_entity_state(hass, TOTAL_POWER, "0.30")
    assert_entity_state(hass, TOTAL_ENERGY, "0.1007")


async def test_replacement_counter_reusing_entity_id_starts_new_baseline(hass: HomeAssistant) -> None:
    entry = await setup_totals(hass)
    registry = er.async_get(hass)
    registry.async_remove(COUNTER)
    hass.states.async_remove(COUNTER)
    await hass.async_block_till_done()
    await set_states(hass, [(COUNTER, 4000, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0000")
    hass.states.async_remove(COUNTER)
    replacement = registry.async_get_or_create(
        "sensor",
        "sensor",
        "replacement",
        suggested_object_id="plug_pow_pc_energy",
        **{**ENERGY, "unit_of_measurement": "kWh"},
    )
    assert replacement.entity_id == COUNTER
    await set_states(hass, [(COUNTER, 5000, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0000")
    await set_states(hass, [(COUNTER, 5000.1, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "2500.1000")
    await reload_totals(hass, entry)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.1000")
