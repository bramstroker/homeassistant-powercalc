from datetime import timedelta
from unittest.mock import PropertyMock, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.sensor import ATTR_STATE_CLASS, SensorStateClass
from homeassistant.components.utility_meter.const import DAILY
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntry
from homeassistant.const import CONF_ENTITY_ID, CONF_NAME, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
import pytest
import voluptuous as vol

from custom_components.powercalc.config_flow import Step
from custom_components.powercalc.const import (
    CONF_APPLIANCE_ENERGY_SENSOR,
    CONF_APPLIANCE_POWER_SENSOR,
    CONF_CREATE_COST_SENSOR,
    CONF_CREATE_COST_SENSORS,
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_STANDBY_ENERGY_SENSOR,
    CONF_CREATE_UTILITY_METERS,
    CONF_ENERGY_PRICE,
    CONF_ENERGY_UPDATE_INTERVAL,
    CONF_GROUP_POWER_ENTITIES,
    CONF_HIDE_MEMBERS,
    CONF_UTILITY_METER_TARIFFS,
    CONF_UTILITY_METER_TYPES,
    DOMAIN,
    ENTRY_DATA_ENERGY_ENTITY,
    ENTRY_DATA_POWER_ENTITY,
)
from custom_components.powercalc.flow_helper.flows.library import CALCULATE_FROM_POWER, CONF_INCLUDE_APPLIANCE_POWER
from custom_components.powercalc.power_profile.power_profile import PowerProfile
from tests.common import assert_entity_state, create_mock_group_entry, set_states
from tests.config_flow.common import (
    handle_options_flow_update,
    initialize_options_flow,
    submit_form_step,
    submit_options_step,
)
from tests.plug_totals import (
    COUNTER,
    ENERGY,
    KWH,
    KWH_COUNTER,
    METER,
    POWER,
    SECOND_METER,
    SELF_ENERGY,
    SELF_POWER,
    SWITCH,
    TOTAL_ENERGY,
    TOTAL_POWER,
    WH,
    discover_plug,
    enable_plug_totals,
    reload_totals,
    setup_metered_plug,
)


async def _reconfigure_switch(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await set_states(hass, [("switch.replacement", STATE_ON)])
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await submit_form_step(hass, result, {CONF_NAME: entry.title, CONF_ENTITY_ID: "switch.replacement"})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"


@pytest.mark.parametrize("capabilities", [ENERGY["capabilities"], None])
async def test_plug_meter_selection(hass: HomeAssistant, capabilities: dict[str, str] | None) -> None:
    result = await discover_plug(
        hass,
        {
            COUNTER: {**ENERGY, "capabilities": capabilities},
            "sensor.energy_today": {**ENERGY, "platform": "tasmota"},
            "sensor.bad_unit": {**ENERGY, "unit_of_measurement": "W"},
            "sensor.cost": {**ENERGY, "capabilities": {ATTR_STATE_CLASS: SensorStateClass.MEASUREMENT}},
        },
    )
    await set_states(hass, [(COUNTER, 2500, WH)])
    result = await submit_form_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    assert result["step_id"] == Step.APPLIANCE_POWER
    assert result["data_schema"]({}) == {CONF_APPLIANCE_POWER_SENSOR: METER, CONF_APPLIANCE_ENERGY_SENSOR: COUNTER}
    result = await submit_form_step(hass, result)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.data[CONF_APPLIANCE_POWER_SENSOR] == METER
    assert entry.data[CONF_APPLIANCE_ENERGY_SENSOR] == COUNTER
    assert entry.data[ENTRY_DATA_POWER_ENTITY] == SELF_POWER
    assert entry.data[ENTRY_DATA_ENERGY_ENTITY] == SELF_ENERGY
    registry = er.async_get(hass)
    for entity_id in [TOTAL_POWER, TOTAL_ENERGY, SELF_POWER, SELF_ENERGY]:
        assert registry.async_get(entity_id).device_id == "plug"
    for entity_id in [SELF_POWER, SELF_ENERGY]:
        assert registry.async_get(entity_id).hidden_by == er.RegistryEntryHider.INTEGRATION
        assert not registry.async_get(entity_id).disabled
    for entity_id in [TOTAL_POWER, TOTAL_ENERGY, METER, COUNTER]:
        assert not registry.async_get(entity_id).hidden


@pytest.mark.parametrize(
    "other_meters",
    [
        ["sensor.consumption_today", "sensor.consumption_this_month"],
        ["sensor.returned_energy"],
    ],
)
async def test_choose_lifetime_energy_meter(hass: HomeAssistant, other_meters: list[str]) -> None:
    result = await discover_plug(
        hass,
        {
            COUNTER: {**KWH_COUNTER, "original_name": "Lifetime consumption"},
            **dict.fromkeys(other_meters, KWH_COUNTER),
            "sensor.other_device": {**KWH_COUNTER, "device_id": None},
            "sensor.net": {**KWH_COUNTER, "capabilities": {ATTR_STATE_CLASS: SensorStateClass.TOTAL}},
        },
    )
    await set_states(hass, [(COUNTER, 10, KWH), (other_meters[0], 5, KWH)])
    result = await submit_form_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    schema = result["data_schema"]
    options = schema.schema[CONF_APPLIANCE_ENERGY_SENSOR].config["options"]
    assert {option["value"] for option in options} == {COUNTER, *other_meters, CALCULATE_FROM_POWER}
    assert options[-1]["label"] == "Calculate from power"
    with pytest.raises(vol.Invalid):
        schema({})
    with pytest.raises(vol.Invalid):
        schema({CONF_APPLIANCE_ENERGY_SENSOR: "sensor.other_device"})

    result = await submit_form_step(hass, result, {CONF_APPLIANCE_ENERGY_SENSOR: COUNTER})
    entry = result["result"]
    await hass.async_block_till_done()
    assert entry.data[CONF_APPLIANCE_ENERGY_SENSOR] == COUNTER
    assert_entity_state(hass, TOTAL_ENERGY, "10.0000")
    await reload_totals(hass, entry)
    await set_states(hass, [(other_meters[0], 6, KWH), (COUNTER, 10.1, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "10.1000")

    result = await initialize_options_flow(hass, entry, Step.PLUG_TOTALS)
    result = await submit_options_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    assert result["data_schema"]({})[CONF_APPLIANCE_ENERGY_SENSOR] == COUNTER
    await submit_options_step(hass, result, {CONF_APPLIANCE_ENERGY_SENSOR: CALCULATE_FROM_POWER})
    await hass.async_block_till_done()
    assert CONF_APPLIANCE_ENERGY_SENSOR not in entry.data
    await set_states(hass, [(COUNTER, 20, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "10.1000")


@pytest.mark.parametrize("pending_reset", [False, True])
async def test_reselecting_counter_does_not_count_consumption_twice(hass: HomeAssistant, pending_reset: bool) -> None:
    monthly = "sensor.consumption_this_month"
    result = await discover_plug(
        hass,
        {COUNTER: KWH_COUNTER, monthly: KWH_COUNTER},
        domain_config={
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: [DAILY],
            CONF_CREATE_COST_SENSORS: True,
            CONF_ENERGY_PRICE: 0.25,
        },
    )
    await set_states(hass, [(COUNTER, 2500, KWH), (monthly, 20, KWH)])
    entry = await enable_plug_totals(hass, result, energy_source=COUNTER)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0000")

    async def select_counter(entity_id: str) -> None:
        result = await initialize_options_flow(hass, entry, Step.PLUG_TOTALS)
        result = await submit_options_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
        await submit_options_step(hass, result, {CONF_APPLIANCE_ENERGY_SENSOR: entity_id})
        await hass.async_block_till_done()

    if pending_reset:
        await set_states(hass, [(COUNTER, 0, KWH)])
    await select_counter(monthly)
    reading = 10 if pending_reset else 2510
    await set_states(hass, [(COUNTER, reading, KWH), (monthly, 30, KWH)], block_count=4)
    assert_entity_state(hass, TOTAL_ENERGY, "2510.0000")

    await select_counter(COUNTER)
    assert_entity_state(hass, TOTAL_ENERGY, "2510.0000")
    assert_entity_state(hass, f"{TOTAL_ENERGY}_daily", "10.0000")
    assert_entity_state(hass, f"{TOTAL_ENERGY}_cost", "2.5000")
    await set_states(hass, [(COUNTER, reading + 1, KWH)], block_count=4)
    assert_entity_state(hass, TOTAL_ENERGY, "2511.0000")
    assert_entity_state(hass, f"{TOTAL_ENERGY}_daily_cost", "2.7500")


async def test_keep_explicit_power_integration_with_one_counter(hass: HomeAssistant) -> None:
    result = await discover_plug(hass, {COUNTER: KWH_COUNTER})
    entry = await enable_plug_totals(hass, result, energy_source=CALCULATE_FROM_POWER)
    assert CONF_APPLIANCE_ENERGY_SENSOR not in entry.data
    result = await initialize_options_flow(hass, entry, Step.PLUG_TOTALS)
    result = await submit_options_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    assert result["data_schema"]({})[CONF_APPLIANCE_ENERGY_SENSOR] == CALCULATE_FROM_POWER
    await submit_options_step(hass, result, {CONF_APPLIANCE_ENERGY_SENSOR: COUNTER})
    await hass.async_block_till_done()
    assert entry.data[CONF_APPLIANCE_ENERGY_SENSOR] == COUNTER


async def test_counter_removed_while_choosing_meter(hass: HomeAssistant) -> None:
    result = await discover_plug(hass, {COUNTER: ENERGY})
    result = await submit_form_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    er.async_get(hass).async_remove(COUNTER)
    result = await submit_form_step(hass, result, {CONF_APPLIANCE_ENERGY_SENSOR: COUNTER})
    assert result["step_id"] == Step.APPLIANCE_POWER
    assert result["data_schema"]({})[CONF_APPLIANCE_ENERGY_SENSOR] == CALCULATE_FROM_POWER


async def _setup_plug_without_totals(hass: HomeAssistant) -> ConfigEntry:
    result = await discover_plug(hass)
    entry = (await submit_form_step(hass, result))["result"]
    await hass.async_block_till_done()
    return entry


async def _enable_totals_in_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    result = await initialize_options_flow(hass, entry, Step.PLUG_TOTALS)
    result = await submit_options_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    await submit_options_step(hass, result, {CONF_APPLIANCE_POWER_SENSOR: METER})
    await hass.async_block_till_done()


async def test_switching_totals_keeps_meter_and_cost_histories_separate(hass: HomeAssistant) -> None:
    entry = await _setup_plug_without_totals(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: [DAILY],
            CONF_UTILITY_METER_TARIFFS: ["general", "peak"],
            CONF_CREATE_COST_SENSOR: True,
            CONF_ENERGY_PRICE: 0.25,
        },
    )
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    own = [f"{SELF_ENERGY}_daily", f"{SELF_ENERGY}_daily_cost", "sensor.plug_pow_pc_cost"]
    original_ids = [registry.async_get(entity_id).id for entity_id in own]
    await _enable_totals_in_options(hass, entry)
    derived = [
        f"{TOTAL_ENERGY}_daily",
        f"{TOTAL_ENERGY}_daily_peak_cost",
        f"{TOTAL_ENERGY}_cost",
        "select.plug_pow_pc_total_energy_daily",
    ]
    for entity_id in derived:
        assert registry.async_get(entity_id).device_id == "plug"
    for entity_id in own:
        assert registry.async_get(entity_id).hidden

    await handle_options_flow_update(hass, entry, Step.PLUG_TOTALS, {CONF_INCLUDE_APPLIANCE_POWER: False})
    for entity_id in derived:
        assert registry.async_get(entity_id) is None
    assert [registry.async_get(entity_id).id for entity_id in own] == original_ids
    for entity_id in own:
        assert not registry.async_get(entity_id).hidden
        assert hass.states.get(entity_id) is not None


async def test_plug_visibility_follows_totals_and_respects_user_changes(hass: HomeAssistant) -> None:
    entry = await _setup_plug_without_totals(hass)
    registry = er.async_get(hass)
    assert not registry.async_get(SELF_POWER).hidden
    assert not registry.async_get(SELF_ENERGY).hidden

    await _enable_totals_in_options(hass, entry)
    assert registry.async_get(SELF_POWER).hidden_by == er.RegistryEntryHider.INTEGRATION
    assert registry.async_get(SELF_ENERGY).hidden_by == er.RegistryEntryHider.INTEGRATION
    registry.async_update_entity(SELF_POWER, hidden_by=None)
    registry.async_update_entity(SELF_ENERGY, new_entity_id="sensor.renamed_energy")
    await reload_totals(hass, entry)
    assert not registry.async_get(SELF_POWER).hidden
    assert registry.async_get("sensor.renamed_energy").hidden

    await handle_options_flow_update(hass, entry, Step.PLUG_TOTALS, {CONF_INCLUDE_APPLIANCE_POWER: False})
    assert not registry.async_get(SELF_POWER).hidden
    assert not registry.async_get("sensor.renamed_energy").hidden

    await _enable_totals_in_options(hass, entry)
    assert not registry.async_get(SELF_POWER).hidden
    assert registry.async_get("sensor.renamed_energy").hidden


@pytest.mark.parametrize("group_first", [False, True])
async def test_group_and_plug_visibility_are_independent(hass: HomeAssistant, group_first: bool) -> None:
    entry = await _setup_plug_without_totals(hass)
    registry = er.async_get(hass)
    if not group_first:
        await _enable_totals_in_options(hass, entry)
    group = await create_mock_group_entry(
        hass, "Group", {CONF_GROUP_POWER_ENTITIES: [SELF_POWER], CONF_HIDE_MEMBERS: True}
    )
    if group_first:
        await _enable_totals_in_options(hass, entry)
        await hass.config_entries.async_remove(group.entry_id)
    else:
        await handle_options_flow_update(hass, entry, Step.PLUG_TOTALS, {CONF_INCLUDE_APPLIANCE_POWER: False})
    await hass.async_block_till_done()
    assert registry.async_get(SELF_POWER).hidden_by == er.RegistryEntryHider.INTEGRATION

    if group_first:
        await handle_options_flow_update(hass, entry, Step.PLUG_TOTALS, {CONF_INCLUDE_APPLIANCE_POWER: False})
    else:
        await hass.config_entries.async_remove(group.entry_id)
    await hass.async_block_till_done()
    assert not registry.async_get(SELF_POWER).hidden


async def test_only_last_group_restores_visibility_after_totals_are_disabled(hass: HomeAssistant) -> None:
    entry = await setup_metered_plug(hass)
    registry = er.async_get(hass)
    members = {CONF_GROUP_POWER_ENTITIES: [SELF_POWER], CONF_HIDE_MEMBERS: True}
    first = await create_mock_group_entry(hass, "Kitchen", members)
    second = await create_mock_group_entry(hass, "Downstairs", members)
    await handle_options_flow_update(hass, entry, Step.PLUG_TOTALS, {CONF_INCLUDE_APPLIANCE_POWER: False})

    await hass.config_entries.async_remove(first.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(SELF_POWER).hidden_by == er.RegistryEntryHider.INTEGRATION
    await hass.config_entries.async_remove(second.entry_id)
    await hass.async_block_till_done()
    assert not registry.async_get(SELF_POWER).hidden


async def test_group_reload_preserves_manual_plug_visibility(hass: HomeAssistant) -> None:
    await setup_metered_plug(hass)
    registry = er.async_get(hass)
    group = await create_mock_group_entry(
        hass, "Group", {CONF_GROUP_POWER_ENTITIES: [SELF_POWER], CONF_HIDE_MEMBERS: True}
    )
    registry.async_update_entity(SELF_POWER, hidden_by=None)
    await hass.config_entries.async_reload(group.entry_id)
    await hass.async_block_till_done()
    assert not registry.async_get(SELF_POWER).hidden


async def test_plug_totals_preserve_existing_integration_hiding(hass: HomeAssistant) -> None:
    entry = await _setup_plug_without_totals(hass)
    registry = er.async_get(hass)
    registry.async_update_entity(SELF_POWER, hidden_by=er.RegistryEntryHider.INTEGRATION)
    await _enable_totals_in_options(hass, entry)
    registry.async_update_entity(SELF_ENERGY, hidden_by=er.RegistryEntryHider.USER)
    await handle_options_flow_update(hass, entry, Step.PLUG_TOTALS, {CONF_INCLUDE_APPLIANCE_POWER: False})
    assert registry.async_get(SELF_POWER).hidden_by == er.RegistryEntryHider.INTEGRATION
    assert registry.async_get(SELF_ENERGY).hidden_by == er.RegistryEntryHider.USER


async def test_can_disable_totals_after_profile_loses_support(hass: HomeAssistant) -> None:
    entry = await setup_metered_plug(hass)
    with patch.object(PowerProfile, "supports_plug_totals", new_callable=PropertyMock, return_value=False):
        result = await initialize_options_flow(hass, entry, Step.PLUG_TOTALS)
        result = await submit_options_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
        assert result["errors"] == {"base": "no_appliance_power_sensor"}
        await submit_options_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: False})
        await hass.async_block_till_done()
        menu = await hass.config_entries.options.async_init(entry.entry_id)
        assert Step.PLUG_TOTALS not in menu["menu_options"]
    assert not er.async_get(hass).async_get(SELF_POWER).hidden


async def test_change_and_disable_totals_preserves_original_entities(hass: HomeAssistant) -> None:
    result = await discover_plug(hass, {SECOND_METER: POWER, COUNTER: ENERGY})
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
    await set_states(hass, [(SECOND_METER, 42)])

    for selected, expected in [(METER, "100.70"), (SECOND_METER, "42.70")]:
        result = await initialize_options_flow(hass, entry, Step.PLUG_TOTALS)
        result = await submit_options_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
        assert result["step_id"] == Step.APPLIANCE_POWER
        schema = result["data_schema"]
        assert set(schema.schema[CONF_APPLIANCE_POWER_SENSOR].config["include_entities"]) == {
            METER,
            SECOND_METER,
        }
        if selected == METER:
            with pytest.raises(vol.Invalid):
                schema({})
        else:
            assert schema({}) == {
                CONF_APPLIANCE_POWER_SENSOR: METER,
                CONF_APPLIANCE_ENERGY_SENSOR: CALCULATE_FROM_POWER,
            }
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
    entry = await setup_metered_plug(hass)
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
    await reload_totals(hass, entry)
    result = await submit_options_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: False})
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_APPLIANCE_POWER_SENSOR not in entry.data
    assert CONF_APPLIANCE_ENERGY_SENSOR not in entry.data
    assert registry.async_get(TOTAL_POWER) is None


@pytest.mark.parametrize("standby", [False, True])
async def test_totals_without_self_energy(hass: HomeAssistant, freezer: FrozenDateTimeFactory, standby: bool) -> None:
    result = await discover_plug(hass, {COUNTER: ENERGY})
    result = await submit_form_step(hass, result)
    await hass.async_block_till_done()
    entry = result["result"]
    await handle_options_flow_update(
        hass,
        entry,
        Step.BASIC_OPTIONS,
        {CONF_CREATE_ENERGY_SENSOR: False, CONF_CREATE_STANDBY_ENERGY_SENSOR: standby, CONF_ENTITY_ID: SWITCH},
    )
    result = await initialize_options_flow(hass, entry, Step.PLUG_TOTALS)
    result = await submit_options_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    assert result["data_schema"]({})[CONF_APPLIANCE_ENERGY_SENSOR] == CALCULATE_FROM_POWER
    await submit_options_step(hass, result, {CONF_APPLIANCE_POWER_SENSOR: METER})
    await hass.async_block_till_done()
    assert ENTRY_DATA_ENERGY_ENTITY not in entry.data
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0)], block_count=2)
    assert_entity_state(hass, TOTAL_ENERGY, "0.1007")


async def test_replacing_plug_does_not_keep_old_meter(hass: HomeAssistant) -> None:
    entry = await setup_metered_plug(hass)
    await _reconfigure_switch(hass, entry)
    assert CONF_APPLIANCE_POWER_SENSOR not in entry.data
    assert CONF_APPLIANCE_ENERGY_SENSOR not in entry.data
    assert er.async_get(hass).async_get(TOTAL_POWER) is None
    assert_entity_state(hass, SELF_POWER, "0.70")


async def test_changing_switch_on_same_device_keeps_totals(hass: HomeAssistant) -> None:
    entry = await setup_metered_plug(hass)
    er.async_get(hass).async_get_or_create(
        "switch", "switch", "replacement", suggested_object_id="replacement", device_id="plug"
    )
    await _reconfigure_switch(hass, entry)
    assert entry.data[CONF_APPLIANCE_POWER_SENSOR] == METER
    assert entry.data[CONF_APPLIANCE_ENERGY_SENSOR] == COUNTER
    assert_entity_state(hass, TOTAL_POWER, "100.70")
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0000")


async def test_switching_from_explicit_integration_keeps_elapsed_interval(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    result = await discover_plug(hass, {COUNTER: KWH_COUNTER}, domain_config={CONF_ENERGY_UPDATE_INTERVAL: 300})
    await set_states(hass, [(COUNTER, 10, KWH)])
    entry = await enable_plug_totals(hass, result, energy_source=CALCULATE_FROM_POWER)
    freezer.tick(timedelta(minutes=4))
    result = await initialize_options_flow(hass, entry, Step.PLUG_TOTALS)
    result = await submit_options_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
    await submit_options_step(hass, result, {CONF_APPLIANCE_ENERGY_SENSOR: COUNTER})
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    await set_states(hass, [(COUNTER, 10.01, KWH)], block_count=5)
    assert_entity_state(hass, TOTAL_ENERGY, "0.0084")


async def test_plug_metering_guidance(hass: HomeAssistant) -> None:
    scope = {"power": "load_only", "energy": "configurable", "notes": "Check parameter 7."}
    with patch.object(PowerProfile, "metering_scope", new_callable=PropertyMock, return_value=scope):
        result = await discover_plug(hass)
        description = result["description_placeholders"]["metering_scope"]
        assert "**W** — Connected load only" in description
        assert "**kWh** — Check whether" in description
        assert "Check parameter 7." in description
        result = await submit_form_step(hass, result, {CONF_INCLUDE_APPLIANCE_POWER: True})
        assert result["description_placeholders"]["metering_scope"] == description
