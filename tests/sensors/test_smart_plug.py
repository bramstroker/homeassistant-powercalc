from datetime import timedelta
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.sensor import ATTR_STATE_CLASS, SensorStateClass
from homeassistant.components.utility_meter.const import DAILY
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_DEVICE,
    CONF_DOMAIN,
    CONF_ENTITY_ID,
    CONF_NAME,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import EventStateChangedData, async_track_state_change_event
import pytest

from custom_components.powercalc.const import (
    ATTR_ENTITIES,
    CONF_APPLIANCE_ENERGY_SENSOR,
    CONF_APPLIANCE_POWER_SENSOR,
    CONF_CREATE_COST_SENSOR,
    CONF_CREATE_COST_SENSORS,
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_UTILITY_METERS,
    CONF_ENERGY_FILTER_OUTLIER_ENABLED,
    CONF_ENERGY_FILTER_OUTLIER_MAX,
    CONF_ENERGY_INTEGRATION_METHOD,
    CONF_ENERGY_PRICE,
    CONF_ENERGY_SENSOR_UNIT_PREFIX,
    CONF_ENERGY_UPDATE_INTERVAL,
    CONF_GROUP_ENERGY_ENTITIES,
    CONF_GROUP_MEMBER_DEVICES,
    CONF_GROUP_POWER_ENTITIES,
    CONF_GROUP_TYPE,
    CONF_HIDE_MEMBERS,
    CONF_INCLUDE_NON_POWERCALC_SENSORS,
    CONF_MANUFACTURER,
    CONF_MODEL,
    CONF_SENSOR_TYPE,
    CONF_UTILITY_METER_TARIFFS,
    CONF_UTILITY_METER_TYPES,
    DOMAIN,
    DUMMY_ENTITY_ID,
    SERVICE_CALIBRATE_ENERGY,
    SERVICE_RESET_ENERGY,
    GroupType,
    SensorType,
    UnitPrefix,
)
from custom_components.powercalc.flow_helper.flows.library import CALCULATE_FROM_POWER
from tests.common import (
    assert_entity_state,
    async_advance_time,
    create_mock_config_entry,
    create_mock_group_entry,
    mock_device,
    mock_entities_in_registry,
    run_powercalc_setup,
    set_states,
)
from tests.ha_test import async_fire_time_changed_exact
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


async def _run_plug_for_one_hour(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, counters: dict[str, dict]
) -> None:
    """Get a first energy reading for both the plug and the total."""
    result = await discover_plug(hass, counters)
    await enable_plug_totals(hass, result, energy_source=CALCULATE_FROM_POWER if len(counters) > 1 else None)

    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0), (SWITCH, STATE_OFF)], block_count=3)


@pytest.mark.parametrize("use_counter", [True, False])
async def test_meters_and_costs_use_total_energy(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, use_counter: bool
) -> None:
    freezer.move_to("2026-03-04 18:00:00")
    entry = await setup_metered_plug(hass, initial_kwh=100) if use_counter else await enable_plug_totals(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_CREATE_ENERGY_SENSOR: use_counter,
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: [DAILY],
            CONF_UTILITY_METER_TARIFFS: ["general", "peak", "offpeak"],
            CONF_CREATE_COST_SENSOR: True,
            CONF_ENERGY_PRICE: 2,
        },
    )
    await hass.async_block_till_done()
    daily = f"{TOTAL_ENERGY}_daily"
    cost = f"{TOTAL_ENERGY}_cost"
    assert hass.states.get(f"{SELF_ENERGY}_daily") is None
    assert hass.states.get("sensor.plug_pow_pc_cost") is None
    assert_entity_state(hass, "select.plug_pow_pc_total_energy_daily", "peak")
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(COUNTER, 100.1, KWH), (METER, 0), (SWITCH, STATE_OFF)], block_count=5)
    assert_entity_state(hass, TOTAL_ENERGY, "100.1007" if use_counter else "0.1007")
    assert_entity_state(hass, daily, "0.1007")
    assert_entity_state(hass, cost, "0.2014")
    assert_entity_state(hass, f"{daily}_cost", "0.2014")

    await reload_totals(hass, entry)
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 100), (SWITCH, STATE_ON)], block_count=5)
    assert_entity_state(hass, TOTAL_ENERGY, "100.1010" if use_counter else "0.1010")
    assert_entity_state(hass, daily, "0.1010")
    assert_entity_state(hass, f"{daily}_peak", "0.1010")
    assert_entity_state(hass, f"{daily}_offpeak", "0.0000")
    for entity_id in [cost, f"{daily}_cost", f"{daily}_peak_cost"]:
        assert_entity_state(hass, entity_id, "0.2020")


async def test_total_costs_follow_renamed_energy_and_meter(hass: HomeAssistant) -> None:
    entry = await setup_metered_plug(hass, initial_kwh=10)
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: [DAILY],
            CONF_CREATE_COST_SENSOR: True,
            CONF_ENERGY_PRICE: 0.25,
        },
    )
    await hass.async_block_till_done()
    daily = f"{TOTAL_ENERGY}_daily"
    registry = er.async_get(hass)
    registry.async_update_entity(TOTAL_ENERGY, new_entity_id="sensor.renamed_total")
    registry.async_update_entity(daily, new_entity_id="sensor.renamed_daily")
    await hass.async_block_till_done()
    await async_advance_time(hass, 2)
    await set_states(hass, [(COUNTER, 11, KWH)], block_count=4)
    assert_entity_state(hass, "sensor.renamed_total", "11.0000")
    assert_entity_state(hass, "sensor.renamed_daily", "1.0000")
    assert_entity_state(hass, f"{TOTAL_ENERGY}_cost", "0.2500")
    assert_entity_state(hass, f"{daily}_cost", "0.2500")


async def test_hardware_counter_in_wh(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    result = await discover_plug(hass, {COUNTER: ENERGY})
    await set_states(hass, [(COUNTER, 2500, WH)])
    entry = await enable_plug_totals(hass, result)
    assert_entity_state(hass, TOTAL_POWER, "100.70", {ATTR_UNIT_OF_MEASUREMENT: "W"})
    assert_entity_state(
        hass, TOTAL_ENERGY, "2.5000", {ATTR_ENTITIES: {COUNTER, SELF_ENERGY}, ATTR_UNIT_OF_MEASUREMENT: "kWh"}
    )
    freezer.tick(timedelta(hours=1))
    # HA 2026.6 processes the relay, self-consumption and total updates in separate event loop turns.
    await set_states(hass, [(SWITCH, STATE_OFF), (METER, 0), (COUNTER, 2700, WH)], block_count=3)
    assert_entity_state(hass, TOTAL_POWER, "0.30")
    assert_entity_state(hass, TOTAL_ENERGY, "2.7007")
    await reload_totals(hass, entry)
    assert_entity_state(hass, TOTAL_ENERGY, "2.7007")
    await set_states(hass, [(METER, STATE_UNAVAILABLE)])
    assert_entity_state(hass, TOTAL_POWER, STATE_UNAVAILABLE)


@pytest.mark.parametrize("counters", [{}, {COUNTER: ENERGY, "sensor.second_energy": ENERGY}])
async def test_integrate_total_power_without_unique_counter(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, counters: dict[str, dict]
) -> None:
    await _run_plug_for_one_hour(hass, freezer, counters)
    assert_entity_state(hass, TOTAL_ENERGY, "0.1007", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})


async def _change_energy_prefix(hass: HomeAssistant, entry: ConfigEntry, prefix: UnitPrefix) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ENERGY_SENSOR_UNIT_PREFIX: prefix})
    await hass.async_block_till_done()


async def test_plug_total_inherits_global_prefix_and_respects_display_unit(hass: HomeAssistant) -> None:
    result = await discover_plug(
        hass, {COUNTER: KWH_COUNTER}, domain_config={CONF_ENERGY_SENSOR_UNIT_PREFIX: UnitPrefix.MEGA}
    )
    await set_states(hass, [(COUNTER, 2500, KWH)])
    entry = await enable_plug_totals(hass, result)
    assert_entity_state(hass, TOTAL_ENERGY, "2.5000", {ATTR_UNIT_OF_MEASUREMENT: "MWh"})

    registry = er.async_get(hass)
    registry.async_update_entity_options(TOTAL_ENERGY, "sensor", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})
    await hass.async_block_till_done()
    await _change_energy_prefix(hass, entry, UnitPrefix.NONE)
    await set_states(hass, [(COUNTER, 2501, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, attributes={ATTR_UNIT_OF_MEASUREMENT: "kWh"})
    assert float(hass.states.get(TOTAL_ENERGY).state) == 2501


@pytest.mark.parametrize("metered", [True, False])
async def test_plug_total_follows_energy_prefix(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, metered: bool
) -> None:
    """Keep both the total and the plug's own reading when switching units."""
    if metered:
        entry = await setup_metered_plug(hass, initial_kwh=0)
    else:
        entry = await enable_plug_totals(hass)
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 200), (COUNTER, 0.1, KWH), (SWITCH, STATE_OFF)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.1007", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})

    await _change_energy_prefix(hass, entry, UnitPrefix.NONE)
    assert_entity_state(hass, TOTAL_ENERGY, "100.7000", {ATTR_UNIT_OF_MEASUREMENT: "Wh"})
    assert_entity_state(hass, SELF_ENERGY, "0.7000", {ATTR_UNIT_OF_MEASUREMENT: "Wh"})
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0), (COUNTER, 0.3, KWH), (SWITCH, STATE_ON)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "301.0000")
    await _change_energy_prefix(hass, entry, UnitPrefix.KILO)
    assert_entity_state(hass, TOTAL_ENERGY, "0.3010", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})


async def test_total_power_display_unit_does_not_change_energy(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await enable_plug_totals(hass)
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 200)], block_count=3)
    registry = er.async_get(hass)
    registry.async_update_entity_options(TOTAL_POWER, "sensor", {ATTR_UNIT_OF_MEASUREMENT: "kW"})
    await hass.async_block_till_done()
    assert_entity_state(hass, TOTAL_POWER, attributes={ATTR_UNIT_OF_MEASUREMENT: "kW"})
    assert_entity_state(hass, TOTAL_ENERGY, "0.1007", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})

    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.3014", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})
    await reload_totals(hass, entry)
    assert_entity_state(hass, TOTAL_ENERGY, "0.3014", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})


async def test_rounded_self_usage_does_not_change_total_across_units(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_metered_plug(hass)
    freezer.tick(timedelta(minutes=5))
    await set_states(hass, [(SWITCH, STATE_OFF)], block_count=3)
    assert_entity_state(hass, SELF_ENERGY, "0.0001")
    for prefix in [UnitPrefix.MEGA, UnitPrefix.KILO]:
        await _change_energy_prefix(hass, entry, prefix)
        await _change_energy_prefix(hass, entry, UnitPrefix.NONE)
        assert_entity_state(hass, TOTAL_ENERGY, "2500000.0583", {ATTR_UNIT_OF_MEASUREMENT: "Wh"})


async def test_unchanged_plug_power_still_integrates_at_interval(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    result = await discover_plug(hass, domain_config={CONF_ENERGY_UPDATE_INTERVAL: 300})
    await enable_plug_totals(hass, result)
    changes: list[str] = []

    @callback
    def track_change(event: Event[EventStateChangedData]) -> None:
        changes.append(event.data["new_state"].state)

    unsubscribe = async_track_state_change_event(hass, TOTAL_POWER, track_change)
    try:
        for quality in range(10):
            freezer.tick(timedelta(seconds=30))
            await set_states(
                hass, [(METER, 100, {ATTR_UNIT_OF_MEASUREMENT: "W", "linkquality": quality})], block_count=3
            )
        assert not changes
        async_fire_time_changed_exact(hass)
        assert_entity_state(hass, TOTAL_ENERGY, "0.0084")
        # No reports at all during the next interval.
        freezer.tick(timedelta(minutes=5))
        async_fire_time_changed_exact(hass)
        assert_entity_state(hass, TOTAL_ENERGY, "0.0168")
        await set_states(hass, [(METER, 0)], block_count=3)
        assert changes == ["0.70"]
    finally:
        unsubscribe()


async def test_plug_total_changes_unit_and_calculation_together(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_metered_plug(hass, initial_kwh=2.5)
    registry = er.async_get(hass)
    registry.async_update_entity(COUNTER, disabled_by=er.RegistryEntryDisabler.USER)
    await _change_energy_prefix(hass, entry, UnitPrefix.NONE)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0000", {ATTR_UNIT_OF_MEASUREMENT: "Wh"})
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "2600.7000")

    registry.async_update_entity(COUNTER, disabled_by=None)
    await _change_energy_prefix(hass, entry, UnitPrefix.KILO)
    await set_states(hass, [(COUNTER, 2.6, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "2.6007", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})
    await set_states(hass, [(COUNTER, 2.7, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "2.7007")


async def test_plug_total_converts_pending_counter_reset(hass: HomeAssistant) -> None:
    entry = await setup_metered_plug(hass, initial_kwh=2.5)
    await _change_energy_prefix(hass, entry, UnitPrefix.NONE)
    await set_states(hass, [(COUNTER, 100, WH), (COUNTER, STATE_UNAVAILABLE)])
    await _change_energy_prefix(hass, entry, UnitPrefix.KILO)
    await set_states(hass, [(COUNTER, 0.2, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "2.7000")


@pytest.mark.parametrize("enabled, expected_kwh", [(True, "0.0006"), (False, "0.0027")])
async def test_integrated_total_respects_outlier_settings(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, enabled: bool, expected_kwh: str
) -> None:
    entry = await enable_plug_totals(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={**entry.options, CONF_ENERGY_FILTER_OUTLIER_ENABLED: enabled, CONF_ENERGY_FILTER_OUTLIER_MAX: 200},
    )
    await hass.async_block_till_done()

    # Warm up the filter, then inject a spike above the configured limit but below the default of 1000 W.
    for watts in [4.4, 4.1, 4.6, 4.2, 4.5, 4.4, 4.5, 4.1, 4.0, 4.2, 505, 4]:
        freezer.tick(timedelta(seconds=15))
        await set_states(hass, [(METER, watts, {ATTR_UNIT_OF_MEASUREMENT: "W"})], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, expected_kwh)


@pytest.mark.parametrize("counters", [{}, {COUNTER: ENERGY}, {COUNTER: ENERGY, "sensor.second_energy": ENERGY}])
async def test_groups_only_include_plug_totals_when_explicitly_selected(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, counters: dict[str, dict]
) -> None:
    await _run_plug_for_one_hour(hass, freezer, counters)
    await create_mock_group_entry(hass, "Everything", {CONF_DOMAIN: "all", CONF_GROUP_TYPE: GroupType.DOMAIN})
    await create_mock_group_entry(
        hass,
        "Automatic",
        {
            CONF_GROUP_MEMBER_DEVICES: ["plug"],
            CONF_HIDE_MEMBERS: False,
            CONF_INCLUDE_NON_POWERCALC_SENSORS: True,
        },
    )
    for entity_id in [SELF_POWER, SELF_ENERGY]:
        assert er.async_get(hass).async_get(entity_id).hidden_by == er.RegistryEntryHider.INTEGRATION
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


async def test_late_counter_starts_at_current_reading(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    entry = await setup_metered_plug(hass, initial_kwh=None)
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(SWITCH, STATE_OFF), (METER, 0)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.0007")
    await reload_totals(hass, entry)
    await set_states(hass, [(COUNTER, 2500, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.0007")
    await set_states(hass, [(COUNTER, 2500.1, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "0.1007")


async def test_decreasing_total_is_not_a_consumption_counter(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    total = {**KWH, ATTR_STATE_CLASS: SensorStateClass.TOTAL}
    result = await discover_plug(hass, {COUNTER: {**KWH_COUNTER, "capabilities": None}})
    await set_states(hass, [(COUNTER, 10, total)])
    entry = await enable_plug_totals(hass, result)
    assert CONF_APPLIANCE_ENERGY_SENSOR not in entry.data
    await set_states(hass, [(COUNTER, 8, total), (COUNTER, 8.5, total)])
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.1007")


@pytest.mark.parametrize("reload_entry", [True, False])
async def test_saved_counter_becoming_total_switches_to_integration(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, reload_entry: bool
) -> None:
    entry = await setup_metered_plug(hass, initial_kwh=10)
    total = {**KWH, ATTR_STATE_CLASS: SensorStateClass.TOTAL}
    if reload_entry:
        er.async_get(hass).async_update_entity(COUNTER, capabilities={ATTR_STATE_CLASS: SensorStateClass.TOTAL})
        await reload_totals(hass, entry)
    await set_states(hass, [(COUNTER, 8, total)], block_count=3)
    await set_states(hass, [(COUNTER, 8.5, total)], block_count=3)
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "10.1007")


async def test_invalid_counter_readings_preserve_last_valid_total(hass: HomeAssistant) -> None:
    await setup_metered_plug(hass)
    for reading in ["invalid", "NaN", -1]:
        await set_states(hass, [(COUNTER, reading, KWH)])
        assert_entity_state(hass, TOTAL_ENERGY, "2500.0000")
    await set_states(hass, [(COUNTER, 2500.1, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "2500.1000")


async def test_plug_renames_are_applied_together(hass: HomeAssistant) -> None:
    entry = await setup_metered_plug(hass)
    registry = er.async_get(hass)
    with patch.object(hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload) as reload_entry:
        registry.async_update_entity(METER, new_entity_id="sensor.new_power")
        registry.async_update_entity(COUNTER, new_entity_id="sensor.new_energy")
        await set_states(hass, [("sensor.new_power", 50), ("sensor.new_energy", 2501, KWH)], block_count=3)
        await async_advance_time(hass, 2)
        reload_entry.assert_awaited_once_with(entry.entry_id)
    assert_entity_state(hass, TOTAL_POWER, "50.70")
    assert_entity_state(hass, TOTAL_ENERGY, "2501.0000")


async def test_counter_rename_preserves_increment(hass: HomeAssistant) -> None:
    entry = await setup_metered_plug(hass)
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
    result = await discover_plug(hass, {COUNTER: KWH_COUNTER, SECOND_METER: POWER})
    await set_states(hass, [(COUNTER, 2500, KWH), (SECOND_METER, 42, {ATTR_UNIT_OF_MEASUREMENT: "W"})])
    entry = await enable_plug_totals(hass, result, SECOND_METER)
    assert_entity_state(hass, TOTAL_POWER, "42.70")
    er.async_get(hass).async_remove(METER)
    await reload_totals(hass, entry)
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(SECOND_METER, 0), (COUNTER, 2510, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.0427")


@pytest.mark.parametrize("disabled", [COUNTER, SELF_ENERGY])
async def test_plug_integrates_until_counter_catches_up(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, disabled: str
) -> None:
    entry = await setup_metered_plug(hass)
    registry = er.async_get(hass)
    registry.async_update_entity(disabled, disabled_by=er.RegistryEntryDisabler.USER)
    if disabled == COUNTER:
        hass.states.async_remove(COUNTER)
    await hass.async_block_till_done()
    await async_advance_time(hass, 2)

    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 200)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.1007")

    registry.async_update_entity(disabled, disabled_by=None)
    await hass.async_block_till_done()
    await async_advance_time(hass, 31)
    if disabled == SELF_ENERGY:
        # A change in signal quality alone does not provide a fresh reading.
        await set_states(hass, [(COUNTER, 2500, {**KWH, "linkquality": 75})], block_count=3)
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 100)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.3014")

    await reload_totals(hass, entry)
    await set_states(hass, [(COUNTER, STATE_UNAVAILABLE), (COUNTER, "invalid", KWH)])
    await reload_totals(hass, entry)
    freezer.tick(timedelta(hours=1))
    # No power event before the first fresh reading. Include this hour exactly once.
    await set_states(hass, [(COUNTER, 2500.4, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.4021")
    await set_states(hass, [(COUNTER, 2500.5, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.5021")


async def test_constant_load_is_integrated_across_counter_reload(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    result = await discover_plug(hass, {COUNTER: KWH_COUNTER}, domain_config={CONF_ENERGY_UPDATE_INTERVAL: 300})
    await set_states(hass, [(COUNTER, 2500, KWH)])
    await enable_plug_totals(hass, result)
    registry = er.async_get(hass)
    registry.async_update_entity(COUNTER, disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()
    await async_advance_time(hass, 2)
    freezer.tick(timedelta(minutes=5))
    async_fire_time_changed_exact(hass)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0084")

    freezer.tick(timedelta(minutes=2))
    registry.async_update_entity(COUNTER, disabled_by=None)
    await hass.async_block_till_done()
    await async_advance_time(hass, 2)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0117")
    freezer.tick(timedelta(minutes=3))
    await set_states(hass, [(COUNTER, 2500.02, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0168")


async def test_unavailable_counter_keeps_its_baseline(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await setup_metered_plug(hass)
    await set_states(hass, [(COUNTER, STATE_UNAVAILABLE)])
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0), (SWITCH, STATE_OFF)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0007")
    await set_states(hass, [(COUNTER, 2500.1, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "2500.1007")


@pytest.mark.parametrize("disabled", [[SELF_ENERGY], [SELF_POWER], [SELF_POWER, SELF_ENERGY]])
async def test_disabling_self_consumption_sensors_preserves_total(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, disabled: list[str]
) -> None:
    await setup_metered_plug(hass)
    registry = er.async_get(hass)
    await hass.services.async_call(
        DOMAIN, SERVICE_CALIBRATE_ENERGY, {ATTR_ENTITY_ID: SELF_ENERGY, "value": "1"}, blocking=True
    )
    await hass.async_block_till_done()
    assert_entity_state(hass, TOTAL_ENERGY, "2501.0000")
    for entity_id in disabled:
        registry.async_update_entity(entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()
    await async_advance_time(hass, 2)
    assert_entity_state(hass, TOTAL_POWER, "100.70")
    assert_entity_state(hass, TOTAL_ENERGY, "2501.0000")
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0), (SWITCH, STATE_OFF), (COUNTER, 2500.1, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_POWER, "0.30")
    assert_entity_state(hass, TOTAL_ENERGY, "2501.1007")
    for entity_id in disabled:
        registry.async_update_entity(entity_id, disabled_by=None)
    await hass.async_block_till_done()
    await async_advance_time(hass, 31)
    assert_entity_state(hass, TOTAL_ENERGY, "2501.1007")
    await set_states(hass, [(COUNTER, 2500.2, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "2501.2007")


@pytest.mark.parametrize("entity_id", [SELF_POWER, SELF_ENERGY, TOTAL_POWER])
async def test_renamed_powercalc_input_keeps_counting(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, entity_id: str
) -> None:
    if entity_id == TOTAL_POWER:
        await enable_plug_totals(hass)
    else:
        await setup_metered_plug(hass)
    er.async_get(hass).async_update_entity(entity_id, new_entity_id="sensor.renamed")
    await hass.async_block_till_done()
    await async_advance_time(hass, 2)

    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0), (SWITCH, STATE_OFF), (COUNTER, 2500.1, KWH)], block_count=3)
    assert_entity_state(hass, "sensor.renamed" if entity_id == TOTAL_POWER else TOTAL_POWER, "0.30")
    assert_entity_state(hass, TOTAL_ENERGY, "0.1007" if entity_id == TOTAL_POWER else "2500.1007")


async def test_reset_only_resets_total(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    entry = await setup_metered_plug(hass)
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


async def test_reset_offline_uses_first_readings_as_baselines(hass: HomeAssistant) -> None:
    await setup_metered_plug(hass)
    await hass.services.async_call(
        DOMAIN, SERVICE_CALIBRATE_ENERGY, {ATTR_ENTITY_ID: SELF_ENERGY, "value": "5"}, blocking=True
    )
    await hass.async_block_till_done()
    assert_entity_state(hass, TOTAL_ENERGY, "2505.0000")
    await set_states(
        hass,
        [(SWITCH, STATE_UNAVAILABLE), (METER, STATE_UNAVAILABLE), (COUNTER, STATE_UNAVAILABLE, KWH)],
        block_count=3,
    )
    assert_entity_state(hass, SELF_ENERGY, STATE_UNAVAILABLE)
    await hass.services.async_call(DOMAIN, SERVICE_RESET_ENERGY, {ATTR_ENTITY_ID: TOTAL_ENERGY}, blocking=True)
    await hass.async_block_till_done()
    assert_entity_state(hass, TOTAL_ENERGY, "0.0000")

    await set_states(hass, [(SWITCH, STATE_ON), (METER, 100), (COUNTER, 2500, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.0000")
    await set_states(hass, [(COUNTER, 2500.1, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "0.1000")


@pytest.mark.parametrize("calibrated_kwh", ["3", "4.8", "0"])
async def test_lower_self_usage_calibration_preserves_total(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, calibrated_kwh: str
) -> None:
    await setup_metered_plug(hass)
    for value in ["5", calibrated_kwh]:
        await hass.services.async_call(
            DOMAIN, SERVICE_CALIBRATE_ENERGY, {ATTR_ENTITY_ID: SELF_ENERGY, "value": value}, blocking=True
        )
        await hass.async_block_till_done()
        assert_entity_state(hass, TOTAL_ENERGY, "2505.0000")

    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(SWITCH, STATE_OFF), (METER, 0)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "2505.0007")


@pytest.mark.parametrize("dip", [2499.9, 2250, 0])
async def test_temporary_counter_dips_do_not_add_energy(hass: HomeAssistant, dip: float) -> None:
    entry = await setup_metered_plug(hass)
    await set_states(hass, [(COUNTER, dip, KWH)])
    await reload_totals(hass, entry)
    for reading in [2500, dip, 2500, 2500.1]:
        await set_states(hass, [(COUNTER, reading, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "2500.1000")


@pytest.mark.parametrize("first_reading", [0, 0.1])
async def test_counter_reset_needs_a_second_increasing_reading(hass: HomeAssistant, first_reading: float) -> None:
    entry = await setup_metered_plug(hass)
    await set_states(hass, [(COUNTER, first_reading, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0000")
    await set_states(hass, [(COUNTER, STATE_UNAVAILABLE)])
    await reload_totals(hass, entry)
    await set_states(hass, [(COUNTER, 0.2, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "2500.2000")
    await set_states(hass, [(COUNTER, 0.3, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "2500.3000")


async def test_new_counter_does_not_replace_power_integration(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await enable_plug_totals(hass)
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0)], block_count=3)
    er.async_get(hass).async_get_or_create(
        "sensor", "sensor", "late", suggested_object_id="plug_pow_pc_energy", **KWH_COUNTER
    )
    await set_states(hass, [(COUNTER, 2500, KWH)])
    await reload_totals(hass, entry)
    await set_states(hass, [(COUNTER, 2510, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "0.1007")


async def test_calibration_while_meter_unavailable(hass: HomeAssistant) -> None:
    await setup_metered_plug(hass)
    await set_states(hass, [(COUNTER, STATE_UNAVAILABLE)])
    await hass.services.async_call(
        DOMAIN, SERVICE_CALIBRATE_ENERGY, {ATTR_ENTITY_ID: TOTAL_ENERGY, "value": "3.5"}, blocking=True
    )
    await set_states(hass, [(COUNTER, 2501, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "3.5000")
    await set_states(hass, [(COUNTER, 2501.1, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "3.6000")


async def test_removed_power_reading_stops_integration(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await enable_plug_totals(hass)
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
    entry = await setup_metered_plug(hass)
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
        **KWH_COUNTER,
    )
    assert replacement.entity_id == COUNTER
    await set_states(hass, [(COUNTER, 5000, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0000")
    await set_states(hass, [(COUNTER, 5000.1, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "2500.1000")
    await reload_totals(hass, entry)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.1000")


@pytest.mark.parametrize("change", ["disabled_counter", "extra_power_meter"])
async def test_saved_pair_must_still_be_usable(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, change: str
) -> None:
    entry = await setup_metered_plug(hass)
    registry = er.async_get(hass)
    if change == "disabled_counter":
        registry.async_update_entity(COUNTER, disabled_by=er.RegistryEntryDisabler.USER)
    else:
        registry.async_get_or_create("sensor", "sensor", "second_power", suggested_object_id="second_power", **POWER)
    await reload_totals(hass, entry)
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0), (COUNTER, 2510, KWH)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.1007")


async def test_device_discovered_plug_uses_on_power_without_relay(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    mock_device(hass, "plug", "laundrify", "M01", name="Washer")
    mock_entities_in_registry(hass, {METER: POWER})
    await set_states(hass, [(METER, 100, {ATTR_UNIT_OF_MEASUREMENT: "W"})])
    await run_powercalc_setup(hass)
    await create_mock_config_entry(
        hass,
        {
            CONF_NAME: "Washer",
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_DEVICE: "plug",
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_MANUFACTURER: "laundrify",
            CONF_MODEL: "M01",
            CONF_APPLIANCE_POWER_SENSOR: METER,
        },
    )
    assert_entity_state(hass, "sensor.washer_total_power", "100.98")
    er.async_get(hass).async_update_entity("sensor.washer_device_power", disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()
    await async_advance_time(hass, 2)
    assert_entity_state(hass, "sensor.washer_total_power", "100.98", {ATTR_ENTITIES: {METER}})
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 0)], block_count=3)
    assert_entity_state(hass, "sensor.washer_total_power", "0.98")
    assert_entity_state(hass, "sensor.washer_total_energy", "0.1010")


async def test_daily_cost_preserved_across_prefix_change(hass: HomeAssistant) -> None:
    result = await discover_plug(
        hass,
        {COUNTER: KWH_COUNTER},
        domain_config={
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: [DAILY],
            CONF_UTILITY_METER_TARIFFS: ["general", "peak", "offpeak"],
            CONF_CREATE_COST_SENSORS: True,
            CONF_ENERGY_PRICE: 0.25,
        },
    )
    await set_states(hass, [(COUNTER, 2500, KWH)])
    entry = await enable_plug_totals(hass, result)
    daily = TOTAL_ENERGY + "_daily"
    await set_states(hass, [(COUNTER, 2501, KWH)], block_count=4)
    assert_entity_state(hass, daily, "1.0000")
    await _change_energy_prefix(hass, entry, UnitPrefix.NONE)
    await set_states(hass, [(COUNTER, 2502, KWH)], block_count=4)
    assert_entity_state(hass, TOTAL_ENERGY + "_cost", "0.5000")
    assert_entity_state(hass, daily, "2000.0000", {ATTR_UNIT_OF_MEASUREMENT: "Wh"})
    assert_entity_state(hass, f"{daily}_cost", "0.5000")
    await hass.services.async_call(
        "select",
        "select_option",
        {CONF_ENTITY_ID: "select.plug_pow_pc_total_energy_daily", "option": "offpeak"},
        blocking=True,
    )
    await hass.async_block_till_done()
    await set_states(hass, [(COUNTER, 2502.5, KWH)], block_count=4)
    assert_entity_state(hass, f"{daily}_offpeak", "500.0000")
    await _change_energy_prefix(hass, entry, UnitPrefix.KILO)
    await set_states(hass, [(COUNTER, 2503, KWH)], block_count=4)
    assert_entity_state(hass, daily, "3.0000", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})
    assert_entity_state(hass, f"{daily}_cost", "0.7500")


@pytest.mark.parametrize("dip", [0, 2499])
async def test_reset_during_dip_does_not_recount_lifetime_energy(hass: HomeAssistant, dip: int) -> None:
    await setup_metered_plug(hass)
    await set_states(hass, [(COUNTER, dip, KWH)])
    await hass.services.async_call(DOMAIN, SERVICE_RESET_ENERGY, {ATTR_ENTITY_ID: TOTAL_ENERGY}, blocking=True)
    await hass.async_block_till_done()
    await set_states(hass, [(COUNTER, 2500, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "0.0000")
    await set_states(hass, [(COUNTER, 2500.1, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "0.1000")


@pytest.mark.parametrize("method", ["left", "trapezoidal", "right"])
async def test_recovery_does_not_bill_offline_interval(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, method: str
) -> None:
    result = await discover_plug(hass, domain_config={CONF_ENERGY_INTEGRATION_METHOD: method})
    await enable_plug_totals(hass, result)
    hass.states.async_remove(METER)
    await hass.async_block_till_done()
    assert_entity_state(hass, TOTAL_POWER, STATE_UNAVAILABLE)
    freezer.tick(timedelta(hours=1))
    await set_states(hass, [(METER, 1000, {ATTR_UNIT_OF_MEASUREMENT: "W"})], block_count=4)
    assert_entity_state(hass, TOTAL_ENERGY, "0.0000")


@pytest.mark.parametrize("interval", [0, 600])
async def test_reset_ignores_energy_from_before_reset(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, interval: int
) -> None:
    result = await discover_plug(hass, domain_config={CONF_ENERGY_UPDATE_INTERVAL: interval})
    await enable_plug_totals(hass, result)
    freezer.tick(timedelta(minutes=4))
    await hass.services.async_call(DOMAIN, SERVICE_RESET_ENERGY, {ATTR_ENTITY_ID: TOTAL_ENERGY}, blocking=True)
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    await set_states(hass, [(METER, 0)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.0017")
    freezer.tick(timedelta(minutes=1))
    await set_states(hass, [(METER, 100)], block_count=3)
    assert_entity_state(hass, TOTAL_ENERGY, "0.0017")


async def test_metered_total_reset_excludes_earlier_self_consumption(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    await setup_metered_plug(hass)
    freezer.tick(timedelta(minutes=4))
    await hass.services.async_call(DOMAIN, SERVICE_RESET_ENERGY, {ATTR_ENTITY_ID: TOTAL_ENERGY}, blocking=True)
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    await set_states(hass, [(SWITCH, STATE_OFF)], block_count=4)
    assert_entity_state(hass, TOTAL_ENERGY, "0.0000")


async def test_calibration_starts_new_periodic_interval(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    result = await discover_plug(hass, domain_config={CONF_ENERGY_UPDATE_INTERVAL: 300})
    await enable_plug_totals(hass, result)
    freezer.tick(timedelta(minutes=4))
    await hass.services.async_call(
        DOMAIN, SERVICE_CALIBRATE_ENERGY, {ATTR_ENTITY_ID: TOTAL_ENERGY, "value": "3"}, blocking=True
    )
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed_exact(hass)
    assert_entity_state(hass, TOTAL_ENERGY, "3.0017")


async def test_power_sensor_id_reused_on_another_device(hass: HomeAssistant) -> None:
    entry = await enable_plug_totals(hass)
    registry = er.async_get(hass)
    registry.async_remove(METER)
    hass.states.async_remove(METER)
    await hass.async_block_till_done()
    mock_device(hass, "another", "test", "smart_switch_with_pm_new")
    new = registry.async_get_or_create(
        "sensor", "sensor", "replacement", suggested_object_id="plug_pow_pc_power", **{**POWER, "device_id": "another"}
    )
    assert new.entity_id == METER
    await set_states(hass, [(METER, 500, {ATTR_UNIT_OF_MEASUREMENT: "W"})], block_count=4)
    assert_entity_state(hass, TOTAL_POWER, STATE_UNAVAILABLE)
    await reload_totals(hass, entry)
    assert_entity_state(hass, TOTAL_POWER, STATE_UNAVAILABLE)


@pytest.mark.parametrize("create", [False, True])
async def test_second_power_channel_invalidates_counter_pair(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, create: bool
) -> None:
    await setup_metered_plug(hass)
    registry = er.async_get(hass)
    if create:
        registry.async_get_or_create("sensor", "sensor", "second_power", suggested_object_id="second_power", **POWER)
        second = SECOND_METER
    else:
        registry.async_update_entity("sensor.disabled", disabled_by=None)
        second = "sensor.disabled"
    await hass.async_block_till_done()
    await async_advance_time(hass, 32)
    await set_states(hass, [(second, 500, {ATTR_UNIT_OF_MEASUREMENT: "W"})], block_count=3)
    freezer.tick(timedelta(minutes=5))
    await set_states(hass, [(METER, 0), (COUNTER, 2500.05, KWH)], block_count=4)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0084")
    registry.async_remove(second)
    await hass.async_block_till_done()
    await async_advance_time(hass, 2)
    await set_states(hass, [(COUNTER, 2500.06, KWH), (COUNTER, 2500.07, KWH)], block_count=4)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0284")


async def test_removing_counter_from_registry_switches_to_integration(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    await setup_metered_plug(hass)
    registry = er.async_get(hass)
    registry.async_remove(COUNTER)
    hass.states.async_remove(COUNTER)
    await hass.async_block_till_done()
    await async_advance_time(hass, 2)
    freezer.tick(timedelta(minutes=5))
    await set_states(hass, [(METER, 0)], block_count=4)
    assert_entity_state(hass, TOTAL_ENERGY, "2500.0084")


async def test_removing_unrelated_meter_does_not_reload_plug(hass: HomeAssistant) -> None:
    await setup_metered_plug(hass)
    with patch.object(hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload) as reload_entry:
        er.async_get(hass).async_remove("sensor.unrelated")
        await hass.async_block_till_done()
        await async_advance_time(hass, 2)
        reload_entry.assert_not_awaited()
    await set_states(hass, [(COUNTER, 2500.1, KWH)])
    assert_entity_state(hass, TOTAL_ENERGY, "2500.1000")
