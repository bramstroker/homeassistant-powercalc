from datetime import timedelta
import logging
from unittest.mock import PropertyMock, patch

from freezegun import freeze_time
from homeassistant.components.recorder import Recorder
from homeassistant.const import CONF_DEVICE, CONF_DOMAIN, CONF_ENTITIES, CONF_ENTITY_ID, CONF_NAME, CONF_UNIQUE_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry, DeviceRegistry
import homeassistant.helpers.entity_registry as er
from homeassistant.helpers.icon import async_get_icons
from homeassistant.util import dt as dt_util
import pytest

from custom_components.powercalc.common import create_source_entity
from custom_components.powercalc.const import (
    ATTR_ENTITIES,
    CONF_COST,
    CONF_COST_SENSOR_FRIENDLY_NAMING,
    CONF_CREATE_ACTIVE_GROUP,
    CONF_CREATE_COST_SENSOR,
    CONF_CREATE_COST_SENSORS,
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_GROUP,
    CONF_CREATE_STANDBY_ENERGY_SENSOR,
    CONF_CREATE_UTILITY_METERS,
    CONF_DAILY_FIXED_ENERGY,
    CONF_ENERGY_PRICE,
    CONF_ENERGY_SENSOR_ID,
    CONF_ENERGY_SENSOR_NAMING,
    CONF_FIXED,
    CONF_FOLLOW_DEVICE_NAME,
    CONF_GROUP_ENERGY_ENTITIES,
    CONF_GROUP_MEMBER_SENSORS,
    CONF_GROUP_POWER_ENTITIES,
    CONF_GROUP_TYPE,
    CONF_INCLUDE,
    CONF_MANUFACTURER,
    CONF_MODE,
    CONF_MODEL,
    CONF_POWER,
    CONF_POWER_SENSOR_FRIENDLY_NAMING,
    CONF_POWER_SENSOR_ID,
    CONF_POWER_SENSOR_NAMING,
    CONF_SENSOR_TYPE,
    CONF_SENSORS,
    CONF_STANDBY_ENERGY_SENSOR_NAMING,
    CONF_STANDBY_POWER,
    CONF_SUBTRACT_ENTITIES,
    CONF_UTILITY_METER_TARIFFS,
    CONF_UTILITY_METER_TYPES,
    CONF_VALUE,
    DOMAIN,
    ENTRY_GLOBAL_CONFIG_UNIQUE_ID,
    SERVICE_CALIBRATE_ENERGY,
    SERVICE_RELOAD,
    SERVICE_RESET_ENERGY,
    CalculationStrategy,
    GroupType,
    SensorType,
)
from custom_components.powercalc.device_binding import get_device_entry
from custom_components.powercalc.device_naming import get_device_naming_error
from custom_components.powercalc.flow_helper.common import Step
from tests.common import create_mock_config_entry, create_mock_group_entry, run_powercalc_setup
from tests.config_flow.common import handle_options_flow_update, initialize_options_flow
from tests.config_flow.test_global_configuration import create_mock_global_config_entry
from tests.ha_test import (
    MockConfigEntry,
    async_wait_recording_done,
    do_adhoc_statistics,
    get_start_time,
    statistics_during_period,
)
from tests.plug_totals import SELF_POWER, TOTAL_ENERGY, TOTAL_POWER, enable_plug_totals, setup_metered_plug


@pytest.fixture
def source_device(
    hass: HomeAssistant,
    device_registry: DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> DeviceEntry:
    source_entry = MockConfigEntry(domain="test")
    source_entry.add_to_hass(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=source_entry.entry_id,
        identifiers={("test", "patio")},
        name="Patio",
    )
    entity_registry.async_get_or_create(
        "light",
        "test",
        "source",
        device_id=device.id,
        suggested_object_id="patio",
        has_entity_name=True,
        original_name=None,
    )
    hass.states.async_set("light.patio", "on", {"brightness": 255})
    return device


def entry_config() -> dict:
    return {
        CONF_NAME: "Patio",
        CONF_ENTITY_ID: "light.patio",
        CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
        CONF_MODE: CalculationStrategy.FIXED,
        CONF_FIXED: {CONF_POWER: 50},
        CONF_CREATE_ENERGY_SENSOR: True,
        CONF_CREATE_STANDBY_ENERGY_SENSOR: True,
        CONF_STANDBY_POWER: 1,
        CONF_CREATE_UTILITY_METERS: True,
        CONF_UTILITY_METER_TYPES: ["daily", "monthly"],
        CONF_CREATE_COST_SENSOR: True,
        CONF_ENERGY_PRICE: 0.30,
    }


async def set_follow_device_name(hass: HomeAssistant, enabled: bool) -> None:
    entry = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, ENTRY_GLOBAL_CONFIG_UNIQUE_ID)
    if entry is None:
        entry = await create_mock_global_config_entry(hass, {})
    await handle_options_flow_update(hass, entry, Step.GLOBAL_CONFIGURATION, {CONF_FOLLOW_DEVICE_NAME: enabled})
    await hass.async_block_till_done()


async def test_translated_group_totals(hass: HomeAssistant, entity_registry: er.EntityRegistry) -> None:
    hass.config.language = "nl"
    await run_powercalc_setup(hass, domain_config={CONF_CREATE_ACTIVE_GROUP: True})
    icons = (await async_get_icons(hass, "entity", [DOMAIN]))[DOMAIN]["sensor"]
    for entity_id, name in {
        "sensor.all_standby_power": "Totaal stand-byvermogen",
        "sensor.all_standby_energy": "Totaal stand-byverbruik",
        "sensor.all_active_power": "Totaal actief vermogen",
        "sensor.all_active_energy": "Totaal actief verbruik",
    }.items():
        entry = entity_registry.async_get(entity_id)
        assert entry.has_entity_name
        assert hass.states.get(entity_id).name == name
        if entity_id.endswith("_energy"):
            assert icons[entry.translation_key]["default"] == icons["energy"]["default"]

    entity_registry.async_update_entity("sensor.all_standby_power", new_entity_id="sensor.my_standby", name="My total")
    await hass.async_block_till_done()
    with patch("homeassistant.config.load_yaml_config_file", return_value={DOMAIN: {CONF_CREATE_ACTIVE_GROUP: True}}):
        await hass.services.async_call(DOMAIN, SERVICE_RELOAD, blocking=True)
        await hass.async_block_till_done()
    assert hass.states.get("sensor.my_standby").name == "My total"
    assert hass.states.get("sensor.all_standby_energy").attributes["source"] == "sensor.my_standby"


async def reload_yaml(hass: HomeAssistant, config: dict, enabled: bool) -> None:
    yaml = {DOMAIN: {CONF_FOLLOW_DEVICE_NAME: enabled, CONF_SENSORS: [config.copy()]}}
    with patch("homeassistant.config.load_yaml_config_file", return_value=yaml):
        await hass.services.async_call(DOMAIN, SERVICE_RELOAD, blocking=True)
        await hass.async_block_till_done()


async def test_yaml_preserves_custom_name(
    hass: HomeAssistant, source_device: DeviceEntry, device_registry: DeviceRegistry, entity_registry: er.EntityRegistry
) -> None:
    config = {CONF_NAME: "Desk lamp", CONF_ENTITY_ID: "light.patio", CONF_FIXED: {CONF_POWER: 50}}
    await run_powercalc_setup(hass, config.copy())
    entity_registry.async_update_entity("sensor.desk_lamp_power", name="My reading light")
    device_registry.async_update_device(source_device.id, name_by_user="Garden")
    await hass.async_block_till_done()
    await reload_yaml(hass, config, True)
    assert entity_registry.async_get("sensor.desk_lamp_energy").original_name == "Desk lamp energy"
    assert entity_registry.async_get("sensor.desk_lamp_power").name == "My reading light"


async def test_yaml_follows_device_name(
    hass: HomeAssistant, source_device: DeviceEntry, device_registry: DeviceRegistry, entity_registry: er.EntityRegistry
) -> None:
    config = {CONF_ENTITY_ID: "light.patio", CONF_FIXED: {CONF_POWER: 50}}
    await run_powercalc_setup(hass, config.copy())
    entity_registry.async_update_entity("sensor.patio_energy", new_entity_id="sensor.my_energy")
    await hass.async_block_till_done()
    for enabled in [True, False]:
        await reload_yaml(hass, config, enabled)
        assert entity_registry.async_get("sensor.my_energy").has_entity_name
        assert hass.states.get("sensor.my_energy")
        if enabled:
            assert hass.states.get("sensor.patio_power").name == "Patio Power"
            device_registry.async_update_device(source_device.id, name_by_user="Terrace")
            await hass.async_block_till_done()
            assert hass.states.get("sensor.my_energy").name == "Terrace Energy"


async def test_yaml_channels_keep_distinct_names(
    hass: HomeAssistant, source_device: DeviceEntry, entity_registry: er.EntityRegistry
) -> None:
    entry = entity_registry.async_get_or_create(
        "light", "test", "second", device_id=source_device.id, suggested_object_id="second"
    )
    hass.states.async_set(entry.entity_id, "on")
    await run_powercalc_setup(
        hass,
        [
            {CONF_ENTITY_ID: "light.patio", CONF_FIXED: {CONF_POWER: 50}},
            {CONF_ENTITY_ID: entry.entity_id, CONF_FIXED: {CONF_POWER: 15}},
        ],
        {CONF_FOLLOW_DEVICE_NAME: True},
    )
    assert entity_registry.async_get("sensor.patio_power").has_entity_name
    assert entity_registry.async_get("sensor.second_power").has_entity_name
    assert hass.states.get("sensor.patio_power").name == "Patio Power"
    assert hass.states.get("sensor.second_power").name == "Patio second power"


@pytest.mark.parametrize("yaml", [True, False])
async def test_group_keeps_name_when_sharing_device_with_virtual_sensor(
    hass: HomeAssistant, source_device: DeviceEntry, entity_registry: er.EntityRegistry, yaml: bool
) -> None:
    if yaml:
        await run_powercalc_setup(
            hass, {CONF_ENTITY_ID: "light.patio", CONF_FIXED: {CONF_POWER: 50}}, {CONF_FOLLOW_DEVICE_NAME: True}
        )
    else:
        await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: True})
        await create_mock_config_entry(hass, entry_config())
    await create_mock_group_entry(
        hass, "Lighting", {CONF_DEVICE: source_device.id, CONF_GROUP_POWER_ENTITIES: ["sensor.patio_power"]}
    )
    assert entity_registry.async_get("sensor.patio_power").has_entity_name
    assert entity_registry.async_get("sensor.lighting_power").original_name == "Lighting power"


@pytest.mark.parametrize("summed", [True, False])
async def test_group_follows_assigned_device(
    hass: HomeAssistant,
    source_device: DeviceEntry,
    device_registry: DeviceRegistry,
    entity_registry: er.EntityRegistry,
    summed: bool,
) -> None:
    hass.states.async_set("sensor.lamp_power", "20")
    hass.states.async_set("sensor.lamp_energy", "10", {"unit_of_measurement": "kWh"})
    await create_mock_group_entry(
        hass,
        "Lighting",
        {
            CONF_DEVICE: source_device.id,
            CONF_GROUP_POWER_ENTITIES: ["sensor.lamp_power"],
            CONF_GROUP_ENERGY_ENTITIES: ["sensor.lamp_energy"] if summed else [],
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: ["daily"],
            CONF_UTILITY_METER_TARIFFS: ["peak", "offpeak"],
        },
    )
    entity_registry.async_update_entity("sensor.lighting_power", name="My lights")
    await set_follow_device_name(hass, True)
    device_registry.async_update_device(source_device.id, name_by_user="Garden")
    await hass.async_block_till_done()
    assert "My lights" in hass.states.get("sensor.lighting_power").name
    assert hass.states.get("sensor.lighting_energy").name == "Garden Energy"
    assert hass.states.get("sensor.lighting_energy_daily_peak").name == "Garden Energy daily peak"
    assert hass.states.get("select.lighting_energy_daily").name == "Garden Energy daily"
    await set_follow_device_name(hass, False)
    assert entity_registry.async_get("sensor.lighting_energy").original_name == "Lighting energy"


@pytest.mark.parametrize("yaml", [True, False])
async def test_standalone_cost_follows_energy_device(
    hass: HomeAssistant,
    source_device: DeviceEntry,
    device_registry: DeviceRegistry,
    entity_registry: er.EntityRegistry,
    yaml: bool,
) -> None:
    energy = entity_registry.async_get_or_create("sensor", "test", "meter", device_id=source_device.id)
    config = {CONF_NAME: "Consumption", CONF_ENERGY_PRICE: 0.25}
    if yaml:
        await run_powercalc_setup(
            hass,
            {**config, CONF_COST: {CONF_ENERGY_SENSOR_ID: energy.entity_id}},
            {CONF_FOLLOW_DEVICE_NAME: True},
        )
    else:
        await create_mock_config_entry(
            hass, {**config, CONF_SENSOR_TYPE: SensorType.COST, CONF_ENERGY_SENSOR_ID: energy.entity_id}
        )
        await set_follow_device_name(hass, True)
    device_registry.async_update_device(source_device.id, name_by_user="Garden")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.consumption_cost").name == "Garden Cost"
    assert entity_registry.async_get(energy.entity_id) == energy
    for value in ["10", "20"]:
        hass.states.async_set(energy.entity_id, value, {"unit_of_measurement": "kWh"})
        await hass.async_block_till_done()
    assert float(hass.states.get("sensor.consumption_cost").state) == 2.5
    if yaml:
        await reload_yaml(hass, {**config, CONF_COST: {CONF_ENERGY_SENSOR_ID: energy.entity_id}}, False)
    else:
        await set_follow_device_name(hass, False)
    assert float(hass.states.get("sensor.consumption_cost").state) == 2.5
    assert entity_registry.async_get("sensor.consumption_cost").original_name == "Consumption cost"


@pytest.mark.parametrize("tariffs", [[], ["general", "peak", "offpeak"]])
async def test_follow_device_name_lifecycle(
    hass: HomeAssistant,
    source_device: DeviceEntry,
    device_registry: DeviceRegistry,
    entity_registry: er.EntityRegistry,
    tariffs: list[str],
) -> None:
    entry = await create_mock_config_entry(hass, {**entry_config(), CONF_UTILITY_METER_TARIFFS: tariffs})
    original_entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    assert all(item.has_entity_name for item in original_entries)
    assert entity_registry.async_get("sensor.patio_power").original_name == "Power"
    assert hass.states.get("sensor.patio_power").name == "Patio Power"

    icons = (await async_get_icons(hass, "entity", [DOMAIN]))[DOMAIN]["sensor"]
    for key in ["energy", "standby_energy", "cost"]:
        entity = entity_registry.async_get(f"sensor.patio_{key}")
        assert entity.original_icon is None
        assert entity.translation_key == key
        assert icons[key]["default"] == ("mdi:cash" if key == "cost" else "mdi:lightning-bolt")

    # Preserve a manually assigned ID, including the select used by tariff meters.
    entity_registry.async_update_entity("sensor.patio_energy", new_entity_id="sensor.my_energy")
    if tariffs:
        entity_registry.async_update_entity("select.patio_energy_daily", new_entity_id="select.my_tariff")
        assert entity_registry.async_get("select.my_tariff").device_id == source_device.id
    await hass.async_block_till_done()
    original_ids = {
        item.unique_id: item.entity_id for item in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    }

    await set_follow_device_name(hass, True)
    cycle = entity_registry.async_get("sensor.patio_energy_daily_cost")
    assert icons[cycle.translation_key]["default"] == "mdi:cash"
    if tariffs:
        peak = entity_registry.async_get("sensor.patio_energy_daily_peak_cost")
        assert icons[peak.translation_key]["default"] == "mdi:cash"
    for device_name in ["Terrace", "Garden"]:
        device_registry.async_update_device(source_device.id, name_by_user=device_name)
        await hass.async_block_till_done()
        assert hass.states.get("sensor.patio_power").name == f"{device_name} Power"
        assert hass.states.get("sensor.my_energy").name == f"{device_name} Energy"
        assert hass.states.get("sensor.patio_standby_energy").name == f"{device_name} Standby energy"
        assert hass.states.get("sensor.patio_cost").name == f"{device_name} Cost"
        assert hass.states.get("sensor.patio_energy_daily").name == f"{device_name} Energy daily"
        assert hass.states.get("sensor.patio_energy_daily_cost").name == f"{device_name} Energy daily cost"
        if tariffs:
            assert hass.states.get("select.my_tariff").name == f"{device_name} Energy daily"
            assert hass.states.get("sensor.patio_energy_daily_peak").name == f"{device_name} Energy daily peak"
            assert (
                hass.states.get("sensor.patio_energy_daily_peak_cost").name == f"{device_name} Energy daily peak cost"
            )
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.states.get("sensor.my_energy").name == f"{device_name} Energy"
        if tariffs:
            for tariff in ["offpeak", "peak"]:
                await hass.services.async_call(
                    "select",
                    "select_option",
                    {CONF_ENTITY_ID: "select.my_tariff", "option": tariff},
                    blocking=True,
                )
                await hass.async_block_till_done()
                assert hass.states.get(f"sensor.patio_energy_daily_{tariff}").attributes["status"] == "collecting"

    assert {
        item.unique_id: item.entity_id for item in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    } == original_ids
    assert entry.data[CONF_NAME] == entry.title == "Patio"
    assert hass.states.get("sensor.my_energy").attributes["source"] == "sensor.patio_power"

    await set_follow_device_name(hass, False)
    assert entity_registry.async_get("sensor.patio_power").original_name == "Power"
    assert entity_registry.async_get("sensor.my_energy").original_name == "Energy"
    assert hass.states.get("sensor.my_energy").name == "Garden Energy"
    if tariffs:
        assert entity_registry.async_get("select.my_tariff").device_id == source_device.id
    await set_follow_device_name(hass, True)
    assert hass.states.get("sensor.my_energy").name == "Garden Energy"


async def test_user_overrides_are_preserved(
    hass: HomeAssistant,
    source_device: DeviceEntry,
    device_registry: DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    await create_mock_config_entry(hass, entry_config())
    entity_registry.async_update_entity("sensor.patio_power", name="My consumption")
    for enabled in [True, False, True]:
        await set_follow_device_name(hass, enabled)
        device_registry.async_update_device(source_device.id, name_by_user="Terrace")
        await hass.async_block_till_done()
        assert entity_registry.async_get("sensor.patio_power").name == "My consumption"
        assert "My consumption" in hass.states.get("sensor.patio_power").name


@pytest.mark.parametrize("configured_device", [None, "missing"])
async def test_missing_device_falls_back_to_configured_names(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    configured_device: str | None,
) -> None:
    await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: True})
    config = entry_config()
    if configured_device:
        config[CONF_DEVICE] = configured_device
    with caplog.at_level(logging.WARNING, logger="custom_components.powercalc.device_naming"):
        await create_mock_config_entry(hass, config)
        await set_follow_device_name(hass, True)

    assert hass.states.get("sensor.patio_power").name == "Patio power"
    assert ("Cannot follow device name" in caplog.text) is (configured_device is not None)
    await set_follow_device_name(hass, False)


@pytest.mark.parametrize("explicit_device", [False, True])
async def test_unnamed_device_does_not_log_warning(
    hass: HomeAssistant,
    source_device: DeviceEntry,
    device_registry: DeviceRegistry,
    caplog: pytest.LogCaptureFixture,
    explicit_device: bool,
) -> None:
    device_registry.async_update_device(source_device.id, name=None, name_by_user=None)
    await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: True})
    config = entry_config()
    if explicit_device:
        config[CONF_DEVICE] = source_device.id
    with caplog.at_level(logging.WARNING, logger="custom_components.powercalc.device_naming"):
        await create_mock_config_entry(hass, config)

    assert hass.states.get("sensor.patio_power").name == "Patio power"
    assert "Cannot follow device name" not in caplog.text


@pytest.mark.parametrize("use_group", [False, True], ids=["yaml", "ui_group"])
async def test_platform_tariff_select_with_device(
    hass: HomeAssistant,
    source_device: DeviceEntry,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
    use_group: bool,
) -> None:
    meter_config = {
        CONF_CREATE_UTILITY_METERS: True,
        CONF_UTILITY_METER_TYPES: ["daily"],
        CONF_UTILITY_METER_TARIFFS: ["peak", "offpeak"],
    }
    if use_group:
        member = await create_mock_config_entry(hass, {**entry_config(), CONF_CREATE_UTILITY_METERS: False})
        group = await create_mock_group_entry(
            hass,
            "Patio group",
            {
                CONF_DEVICE: source_device.id,
                CONF_GROUP_MEMBER_SENSORS: [member.entry_id],
                **meter_config,
            },
        )
        base_id = "patio_group_energy_daily"
    else:
        await run_powercalc_setup(
            hass,
            {
                CONF_ENTITY_ID: "light.patio",
                CONF_UNIQUE_ID: "patio",
                CONF_FIXED: {CONF_POWER: 50},
                **meter_config,
            },
        )
        base_id = "patio_energy_daily"

    select_id = f"select.{base_id}"
    assert hass.states.get(select_id).state == "peak"
    assert entity_registry.async_get(select_id).config_entry_id == (group.entry_id if use_group else None)
    assert entity_registry.async_get(select_id).device_id == source_device.id
    assert entity_registry.async_get(f"sensor.{base_id}_peak").device_id == source_device.id
    assert "attempts to attach a device to an entity without a config entry" not in caplog.text
    await hass.services.async_call(
        "select", "select_option", {CONF_ENTITY_ID: select_id, "option": "offpeak"}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(f"sensor.{base_id}_offpeak").attributes["status"] == "collecting"
    assert hass.states.get(f"sensor.{base_id}_peak").attributes["status"] == "paused"

    if use_group:
        await hass.config_entries.async_remove(group.entry_id)
        assert not hass.states.get(select_id)
        assert not entity_registry.async_get(select_id)


async def test_expected_ineligible_entry_does_not_log_warning(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: True})
    with caplog.at_level(logging.WARNING, logger="custom_components.powercalc.device_naming"):
        await create_mock_config_entry(
            hass,
            {
                CONF_NAME: "Daily energy",
                CONF_SENSOR_TYPE: SensorType.DAILY_ENERGY,
                CONF_DAILY_FIXED_ENERGY: {CONF_VALUE: 1},
            },
        )

    assert hass.states.get("sensor.daily_energy_energy") is not None
    assert "Cannot follow device name" not in caplog.text


async def test_global_naming_toggle_reloads_entries(
    hass: HomeAssistant,
    source_device: DeviceEntry,
    device_registry: DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    config = {**entry_config(), CONF_NAME: "Lamp"}
    entry = await create_mock_config_entry(hass, config)
    original_config = dict(entry.data)
    global_entry = await create_mock_global_config_entry(hass, {})
    assert await hass.config_entries.async_setup(global_entry.entry_id)
    await hass.async_block_till_done()
    original_ids = {
        item.unique_id: item.entity_id for item in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    }
    device_registry.async_update_device(source_device.id, name_by_user="Terrace")

    for enabled in [True, False, True]:
        await handle_options_flow_update(
            hass, global_entry, Step.GLOBAL_CONFIGURATION, {CONF_FOLLOW_DEVICE_NAME: enabled}
        )
        await hass.async_block_till_done()
        power_entry = entity_registry.async_get("sensor.lamp_power")
        assert power_entry.has_entity_name
        if enabled:
            assert hass.states.get("sensor.lamp_power").name == "Terrace Power"
        else:
            assert power_entry.original_name == "Lamp power"
            assert hass.states.get("sensor.lamp_power").name == "Terrace Lamp power"
        assert {
            item.unique_id: item.entity_id
            for item in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
        } == original_ids
        result = await initialize_options_flow(hass, entry, Step.BASIC_OPTIONS)
        assert CONF_FOLLOW_DEVICE_NAME not in result["data_schema"].schema

    assert dict(entry.data) == original_config


async def test_global_naming_allows_editing_unsupported_entries(hass: HomeAssistant) -> None:
    await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: True})
    entry = await create_mock_config_entry(hass, entry_config())
    assert hass.states.get("sensor.patio_power").name == "Patio power"
    await handle_options_flow_update(hass, entry, Step.BASIC_OPTIONS, {CONF_STANDBY_POWER: 2})
    await hass.async_block_till_done()
    assert entry.options[CONF_STANDBY_POWER] == 2
    assert CONF_FOLLOW_DEVICE_NAME not in entry.data
    assert hass.states.get("sensor.patio_power").name == "Patio power"


@pytest.mark.parametrize(
    "config,error",
    [
        ({CONF_SENSOR_TYPE: SensorType.GROUP}, "device_naming_unsupported"),
        ({CONF_DEVICE: "missing"}, "device_naming_no_device"),
        ({CONF_MODE: CalculationStrategy.MULTI_SWITCH}, "device_naming_ambiguous"),
        ({CONF_POWER_SENSOR_NAMING: "{} consumption"}, "device_naming_custom_pattern"),
        ({CONF_POWER_SENSOR_FRIENDLY_NAMING: "Power of {}"}, "device_naming_custom_pattern"),
        ({CONF_ENERGY_SENSOR_NAMING: "{} consumption"}, "device_naming_custom_pattern"),
        ({CONF_COST_SENSOR_FRIENDLY_NAMING: "Cost of {}"}, "device_naming_custom_pattern"),
        ({CONF_STANDBY_ENERGY_SENSOR_NAMING: "{} idle consumption"}, "device_naming_custom_pattern"),
        ({CONF_POWER_SENSOR_NAMING: "{} watts", CONF_POWER_SENSOR_FRIENDLY_NAMING: "{} power"}, None),
    ],
)
async def test_naming_eligibility(
    hass: HomeAssistant, source_device: DeviceEntry, config: dict, error: str | None
) -> None:
    entry = await create_mock_config_entry(hass, {**entry_config(), **config}, setup=False)
    source = create_source_entity("light.patio", hass)
    device = get_device_entry(hass, entry.data, source, entry)
    assert get_device_naming_error(hass, entry.data, entry, source, device) == error


async def test_named_channels_and_multiple_entries_are_rejected(
    hass: HomeAssistant,
    source_device: DeviceEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    entry = await create_mock_config_entry(hass, entry_config(), setup=False)
    entity_registry.async_update_entity("light.patio", original_name="Left channel")
    source = create_source_entity("light.patio", hass)
    assert get_device_naming_error(hass, entry.data, entry, source, source_device) == "device_naming_ambiguous"
    entity_registry.async_update_entity("light.patio", original_name=None)
    source = create_source_entity("light.patio", hass)
    other = await create_mock_config_entry(hass, {**entry_config(), CONF_ENTITY_ID: "light.other"}, setup=False)
    assert get_device_naming_error(hass, entry.data, entry, source, source_device) is None
    entity_registry.async_get_or_create(
        "light",
        "test",
        "other",
        device_id=source_device.id,
        suggested_object_id="other",
    )
    assert get_device_naming_error(hass, entry.data, entry, source, source_device) == "device_naming_ambiguous"
    entity_registry.async_remove("light.other")
    hass.config_entries.async_update_entry(other, data={**other.data, CONF_DEVICE: source_device.id})
    assert get_device_naming_error(hass, entry.data, entry, source, source_device) == "device_naming_ambiguous"


async def test_global_naming_preserves_custom_patterns(
    hass: HomeAssistant, source_device: DeviceEntry, entity_registry: er.EntityRegistry
) -> None:
    await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: True})
    await create_mock_config_entry(hass, {**entry_config(), CONF_POWER_SENSOR_NAMING: "{} custom"})
    assert entity_registry.async_get("sensor.patio_custom").has_entity_name
    assert entity_registry.async_get("sensor.patio_custom").original_name == "custom"
    assert hass.states.get("sensor.patio_custom").name == "Patio custom"


@pytest.mark.parametrize("friendly_pattern", [None, "{} power"])
async def test_global_custom_pattern_with_device_naming(
    hass: HomeAssistant,
    source_device: DeviceEntry,
    entity_registry: er.EntityRegistry,
    friendly_pattern: str | None,
) -> None:
    global_entry = await create_mock_global_config_entry(hass, {CONF_POWER_SENSOR_NAMING: "{} Power"})
    config = entry_config()
    if friendly_pattern:
        config[CONF_POWER_SENSOR_FRIENDLY_NAMING] = friendly_pattern
    await create_mock_config_entry(hass, config)

    await handle_options_flow_update(
        hass,
        global_entry,
        Step.GLOBAL_CONFIGURATION,
        {CONF_FOLLOW_DEVICE_NAME: True, CONF_POWER_SENSOR_NAMING: "{} Power"},
    )
    await hass.async_block_till_done()

    power_entry = entity_registry.async_get("sensor.patio_power")
    assert power_entry.has_entity_name
    assert power_entry.original_name == "Power"
    assert hass.states.get("sensor.patio_power").name == "Patio Power"


async def test_reused_energy_entity_is_untouched(
    hass: HomeAssistant,
    source_device: DeviceEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: True})
    energy = entity_registry.async_get_or_create("sensor", "test", "existing_energy", original_name="Existing energy")
    await create_mock_config_entry(hass, {**entry_config(), CONF_ENERGY_SENSOR_ID: energy.entity_id})
    assert entity_registry.async_get(energy.entity_id) == energy
    assert hass.states.get("sensor.patio_power").name == "Patio Power"


async def test_global_naming_preserves_profile_patterns(
    hass: HomeAssistant, source_device: DeviceEntry, entity_registry: er.EntityRegistry
) -> None:
    await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: True})
    with patch(
        "custom_components.powercalc.power_profile.power_profile.PowerProfile.sensor_config",
        new_callable=PropertyMock,
        return_value={CONF_POWER_SENSOR_NAMING: "{} custom"},
    ):
        await create_mock_config_entry(hass, {**entry_config(), CONF_MANUFACTURER: "signify", CONF_MODEL: "LCT010"})
    assert entity_registry.async_get("sensor.patio_custom").has_entity_name
    assert entity_registry.async_get("sensor.patio_custom").original_name == "custom"
    assert hass.states.get("sensor.patio_custom").name == "Patio custom"


@pytest.mark.parametrize("energy_id", ["sensor.patio_energy", "sensor.patio_standby_energy"])
@pytest.mark.parametrize(
    "service,value", [(SERVICE_CALIBRATE_ENERGY, "100"), (SERVICE_CALIBRATE_ENERGY, "0"), (SERVICE_RESET_ENERGY, "0")]
)
async def test_corrected_energy_survives_naming_reload(
    hass: HomeAssistant, source_device: DeviceEntry, energy_id: str, service: str, value: str
) -> None:
    await create_mock_config_entry(hass, entry_config())
    await hass.services.async_call(
        DOMAIN, SERVICE_CALIBRATE_ENERGY, {CONF_ENTITY_ID: energy_id, "value": "100"}, blocking=True
    )
    service_data = {CONF_ENTITY_ID: energy_id}
    if service == SERVICE_CALIBRATE_ENERGY:
        service_data["value"] = value
    await hass.services.async_call(DOMAIN, service, service_data, blocking=True)
    for enabled in [True, False]:
        await set_follow_device_name(hass, enabled)
        assert float(hass.states.get(energy_id).state) == float(value)


# Only energy history is queried. Batch writes across reloads until async_wait_recording_done flushes them.
@pytest.mark.parametrize("recorder_config", [{"include": {"entities": ["sensor.patio_energy"]}, "commit_interval": 5}])
@pytest.mark.parametrize("yaml", [False, True])
async def test_totals_and_statistics_survive_naming_changes(
    hass: HomeAssistant,
    source_device: DeviceEntry,
    device_registry: DeviceRegistry,
    recorder_mock: Recorder,
    yaml: bool,
) -> None:
    await hass.async_start()
    recorder_mock.engine.echo = False
    start = get_start_time(dt_util.utcnow()) + timedelta(minutes=5)
    with freeze_time(start) as freezer:
        config = {**entry_config(), CONF_FIXED: {CONF_POWER: 3600}, CONF_STANDBY_POWER: 1800}
        if yaml:
            del config[CONF_NAME], config[CONF_SENSOR_TYPE]
            await run_powercalc_setup(hass, config.copy())
        else:
            await create_mock_config_entry(hass, config)
        energy_id = "sensor.patio_energy"
        for minute, state in [(1, "off"), (2, "on")]:
            freezer.move_to(start + timedelta(minutes=minute))
            hass.states.async_set("light.patio", state, {"brightness": 255})
            await async_wait_recording_done(hass)

        totals = {
            entity_id: hass.states.get(entity_id).state
            for entity_id in [
                energy_id,
                "sensor.patio_energy_daily",
                "sensor.patio_cost",
                "sensor.patio_energy_daily_cost",
            ]
        }
        assert all(float(value) > 0 for value in totals.values()), totals
        for enabled in [True, False, True]:
            if yaml:
                await reload_yaml(hass, config, enabled)
            else:
                await set_follow_device_name(hass, enabled)
            device_registry.async_update_device(source_device.id, name_by_user="Garden")
            await hass.async_block_till_done()
            assert {entity_id: hass.states.get(entity_id).state for entity_id in totals} == totals

        freezer.move_to(start + timedelta(minutes=6))
        do_adhoc_statistics(hass, start=start)
        await async_wait_recording_done(hass)
        hass.states.async_set("light.patio", "off", {"brightness": 255})
        await async_wait_recording_done(hass)
        final_energy = float(hass.states.get(energy_id).state)
        freezer.move_to(start + timedelta(minutes=11))
        do_adhoc_statistics(hass, start=start + timedelta(minutes=5))
        await async_wait_recording_done(hass)

        statistics = await hass.async_add_executor_job(
            lambda: statistics_during_period(hass, start, statistic_ids={energy_id}, period="5minute")
        )
        assert list(statistics) == [energy_id]
        initial_energy = float(totals[energy_id])
        assert final_energy > initial_energy
        assert [row["state"] for row in statistics[energy_id]] == [initial_energy, final_energy]
        assert statistics[energy_id][1]["sum"] - statistics[energy_id][0]["sum"] == pytest.approx(
            final_energy - initial_energy
        )
        assert hass.states.get(energy_id).name == "Garden Energy"


async def test_yaml_group_reference_reuses_ui_sensor(
    hass: HomeAssistant, source_device: DeviceEntry, device_registry: DeviceRegistry
) -> None:
    await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: True})
    await create_mock_config_entry(hass, entry_config())
    assert hass.states.get("sensor.patio_power").name == "Patio Power"
    await reload_yaml(hass, {CONF_CREATE_GROUP: "Outdoor", CONF_ENTITIES: [{CONF_ENTITY_ID: "light.patio"}]}, True)
    assert er.async_get(hass).async_get("sensor.patio_power").has_entity_name
    device_registry.async_update_device(source_device.id, name_by_user="Terrace")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.patio_power").name == "Terrace Power"
    assert hass.states.get("sensor.patio_energy").name == "Terrace Energy"


async def test_included_channels_keep_distinct_names(
    hass: HomeAssistant, source_device: DeviceEntry, device_registry: DeviceRegistry, entity_registry: er.EntityRegistry
) -> None:
    device_registry.async_update_device(source_device.id, manufacturer="lidl", model="HG06462A")
    second = entity_registry.async_get_or_create(
        "light", "test", "second", device_id=source_device.id, suggested_object_id="second"
    )
    hass.states.async_set(second.entity_id, "on", {"brightness": 255})
    await run_powercalc_setup(hass, {CONF_INCLUDE: {CONF_DOMAIN: "light"}}, {CONF_FOLLOW_DEVICE_NAME: True})
    for suffix in ["power", "energy"]:
        assert hass.states.get(f"sensor.patio_{suffix}").name != hass.states.get(f"sensor.second_{suffix}").name


async def test_unregistered_daily_meters_keep_full_names(hass: HomeAssistant, source_device: DeviceEntry) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "light.patio",
            CONF_DAILY_FIXED_ENERGY: {CONF_VALUE: 1},
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: ["daily", "weekly"],
        },
        {CONF_FOLLOW_DEVICE_NAME: True},
    )
    for cycle in ["daily", "weekly"]:
        assert hass.states.get(f"sensor.patio_energy_{cycle}").name == f"Patio energy {cycle}"


@pytest.mark.parametrize("kind", ["virtual", "group", "yaml"])
async def test_standalone_cost_keeps_name_with_generated_cost(
    hass: HomeAssistant, source_device: DeviceEntry, entity_registry: er.EntityRegistry, kind: str
) -> None:
    meter = entity_registry.async_get_or_create("sensor", "test", "meter", device_id=source_device.id)
    if kind == "yaml":
        await run_powercalc_setup(
            hass,
            {
                CONF_ENTITY_ID: "light.patio",
                CONF_FIXED: {CONF_POWER: 50},
                CONF_CREATE_COST_SENSOR: True,
                CONF_ENERGY_PRICE: 0.25,
            },
            {CONF_FOLLOW_DEVICE_NAME: True},
        )
    else:
        await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: True})
        if kind == "group":
            await create_mock_group_entry(
                hass,
                "Patio",
                {
                    CONF_DEVICE: source_device.id,
                    CONF_GROUP_ENERGY_ENTITIES: [meter.entity_id],
                    CONF_CREATE_COST_SENSOR: True,
                    CONF_ENERGY_PRICE: 0.25,
                },
            )
        else:
            await create_mock_config_entry(hass, entry_config())
    await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.COST,
            CONF_NAME: "Consumption",
            CONF_ENERGY_SENSOR_ID: meter.entity_id,
            CONF_ENERGY_PRICE: 0.25,
        },
    )
    assert hass.states.get("sensor.patio_cost").name == "Patio Cost"
    assert entity_registry.async_get("sensor.consumption_cost").original_name == "Consumption cost"
    assert hass.states.get("sensor.consumption_cost").name.endswith("Consumption cost")


@pytest.mark.parametrize("subtract", [True, False], ids=["subtract", "physical"])
async def test_non_virtual_yaml_sources_do_not_block_naming(
    hass: HomeAssistant, source_device: DeviceEntry, entity_registry: er.EntityRegistry, subtract: bool
) -> None:
    meter = entity_registry.async_get_or_create("sensor", "test", "meter", device_id=source_device.id)
    hass.states.async_set(meter.entity_id, "20", {"unit_of_measurement": "W"})
    other = {CONF_ENTITY_ID: meter.entity_id}
    if subtract:
        other.update(
            {
                CONF_CREATE_GROUP: "Difference",
                CONF_GROUP_TYPE: GroupType.SUBTRACT,
                CONF_SUBTRACT_ENTITIES: ["sensor.other"],
            }
        )
    else:
        other[CONF_POWER_SENSOR_ID] = meter.entity_id
    await run_powercalc_setup(
        hass, [other, {CONF_ENTITY_ID: "light.patio", CONF_FIXED: {CONF_POWER: 50}}], {CONF_FOLLOW_DEVICE_NAME: True}
    )
    assert entity_registry.async_get("sensor.patio_power").has_entity_name
    assert hass.states.get("sensor.patio_power").name == "Patio Power"


@pytest.mark.parametrize("yaml", [True, False])
async def test_daily_energy_follows_device_with_its_meters(
    hass: HomeAssistant, source_device: DeviceEntry, device_registry: DeviceRegistry, yaml: bool
) -> None:
    config = {
        CONF_ENTITY_ID: "light.patio",
        CONF_DAILY_FIXED_ENERGY: {CONF_VALUE: 1},
        CONF_CREATE_UTILITY_METERS: True,
        CONF_UTILITY_METER_TYPES: ["daily"],
    }
    if yaml:
        await run_powercalc_setup(hass, {**config, CONF_UNIQUE_ID: "daily_patio"}, {CONF_FOLLOW_DEVICE_NAME: True})
    else:
        await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: True})
        await create_mock_config_entry(hass, {**config, CONF_SENSOR_TYPE: SensorType.DAILY_ENERGY, CONF_NAME: "Patio"})
    assert er.async_get(hass).async_get("sensor.patio_energy").has_entity_name
    device_registry.async_update_device(source_device.id, name_by_user="Terrace")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.patio_energy").name == "Terrace Energy"
    assert hass.states.get("sensor.patio_energy_daily").name == "Terrace Energy daily"


@pytest.mark.parametrize("create_cost", [True, False])
async def test_standalone_yaml_cost_respects_inherited_cost_setting(
    hass: HomeAssistant, source_device: DeviceEntry, entity_registry: er.EntityRegistry, create_cost: bool
) -> None:
    meter = entity_registry.async_get_or_create("sensor", "test", "consumption", device_id=source_device.id)
    await run_powercalc_setup(
        hass,
        [
            {CONF_NAME: "Consumption", CONF_COST: {CONF_ENERGY_SENSOR_ID: meter.entity_id}},
            {CONF_ENTITY_ID: "light.patio", CONF_FIXED: {CONF_POWER: 50}},
        ],
        {CONF_FOLLOW_DEVICE_NAME: True, CONF_CREATE_COST_SENSORS: create_cost, CONF_ENERGY_PRICE: 0.25},
    )
    if create_cost:
        assert hass.states.get("sensor.consumption_cost").name.endswith("Consumption cost")
    else:
        assert hass.states.get("sensor.consumption_cost").name == "Patio Cost"


async def test_standalone_cost_ignores_sensor_without_cost(
    hass: HomeAssistant, source_device: DeviceEntry, entity_registry: er.EntityRegistry
) -> None:
    meter = entity_registry.async_get_or_create("sensor", "test", "meter", device_id=source_device.id)
    await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: True})
    await create_mock_group_entry(
        hass,
        "Unassigned",
        {CONF_GROUP_ENERGY_ENTITIES: [meter.entity_id], CONF_CREATE_COST_SENSOR: True, CONF_ENERGY_PRICE: 0.25},
    )
    await create_mock_config_entry(hass, {**entry_config(), CONF_CREATE_COST_SENSOR: False})
    await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.COST,
            CONF_NAME: "Consumption",
            CONF_ENERGY_SENSOR_ID: meter.entity_id,
            CONF_ENERGY_PRICE: 0.25,
        },
    )
    assert hass.states.get("sensor.consumption_cost").name == "Patio Cost"


async def test_yaml_group_reuses_explicit_yaml_sensor(
    hass: HomeAssistant, source_device: DeviceEntry, device_registry: DeviceRegistry
) -> None:
    await run_powercalc_setup(
        hass,
        [
            {CONF_ENTITY_ID: "light.patio", CONF_FIXED: {CONF_POWER: 50}},
            {CONF_CREATE_GROUP: "Outdoor", CONF_ENTITIES: [{CONF_ENTITY_ID: "light.patio"}]},
        ],
        {CONF_FOLLOW_DEVICE_NAME: True},
    )
    device_registry.async_update_device(source_device.id, name_by_user="Terrace")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.patio_power").name == "Terrace Power"
    assert hass.states.get("sensor.outdoor_power").attributes[ATTR_ENTITIES] == {"sensor.patio_power"}


async def test_generated_cost_does_not_duplicate_active_standalone_name(
    hass: HomeAssistant, source_device: DeviceEntry, entity_registry: er.EntityRegistry
) -> None:
    meter = entity_registry.async_get_or_create("sensor", "test", "meter", device_id=source_device.id)
    await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: True})
    await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.COST,
            CONF_NAME: "Consumption",
            CONF_ENERGY_SENSOR_ID: meter.entity_id,
            CONF_ENERGY_PRICE: 0.25,
        },
    )
    await create_mock_config_entry(hass, {**entry_config(), CONF_NAME: "Lighting"})
    assert hass.states.get("sensor.consumption_cost").name == "Patio Cost"
    assert entity_registry.async_get("sensor.lighting_cost").original_name == "Lighting cost"
    assert hass.states.get("sensor.lighting_cost").name.endswith("Lighting cost")
    assert hass.states.get("sensor.lighting_power").name == "Patio Power"


@pytest.mark.parametrize("enabled", [True, False])
async def test_dutch_device_names_and_periods(
    hass: HomeAssistant,
    source_device: DeviceEntry,
    device_registry: DeviceRegistry,
    entity_registry: er.EntityRegistry,
    enabled: bool,
) -> None:
    hass.config.language = "nl"
    device_registry.async_update_device(source_device.id, name_by_user="Keuken")
    await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: enabled})
    entry = await create_mock_config_entry(
        hass, {**entry_config(), CONF_NAME: "Keuken", CONF_UTILITY_METER_TARIFFS: ["general", "Dal"]}
    )
    for entity_id, relative in {
        "sensor.keuken_power": "Vermogen",
        "sensor.keuken_energy": "Energie",
        "sensor.keuken_standby_energy": "Stand-by-energie",
        "sensor.keuken_cost": "Kosten",
        "sensor.keuken_energy_daily": "Energie per dag",
        "sensor.keuken_energy_daily_cost": "Energiekosten per dag",
        "sensor.keuken_energy_monthly_dal": "Energie per maand Dal",
        "sensor.keuken_energy_monthly_dal_cost": "Energiekosten per maand Dal",
        "select.keuken_energy_monthly": "Energie per maand",
    }.items():
        registered = entity_registry.async_get(entity_id)
        assert registered.has_entity_name
        assert registered.original_name == relative
        assert hass.states.get(entity_id).name == f"Keuken {relative}"

    device_registry.async_update_device(source_device.id, name_by_user="Eetkamer")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.keuken_power").name == "Eetkamer Vermogen"
    assert hass.states.get("select.keuken_energy_monthly").name == "Eetkamer Energie per maand"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.keuken_power").name == "Eetkamer Vermogen"


async def test_dutch_unregistered_daily_sensor_and_tariff(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    hass.config.language = "nl"
    await run_powercalc_setup(
        hass,
        {
            CONF_NAME: "Boiler",
            CONF_DAILY_FIXED_ENERGY: {CONF_VALUE: 1},
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: ["quarter-hourly"],
            CONF_UTILITY_METER_TARIFFS: ["Spits"],
            CONF_CREATE_COST_SENSOR: True,
            CONF_ENERGY_PRICE: 0.25,
        },
    )
    for entity_id, label in {
        "sensor.boiler_power": "Boiler Vermogen",
        "sensor.boiler_energy": "Boiler Energie",
        "sensor.boiler_cost": "Boiler Kosten",
        "sensor.boiler_energy_quarter_hourly_spits": "Boiler Energie per kwartier Spits",
        "sensor.boiler_energy_quarter_hourly_spits_cost": "Boiler Energie - kosten per kwartier Spits",
        "select.boiler_energy_quarter_hourly": "Boiler Energie per kwartier",
    }.items():
        assert entity_registry.async_get(entity_id) is None
        assert hass.states.get(entity_id).name == label


async def test_dutch_group_custom_patterns_and_tariff(hass: HomeAssistant, entity_registry: er.EntityRegistry) -> None:
    hass.config.language = "nl"
    await create_mock_group_entry(
        hass,
        "Buiten",
        {
            CONF_GROUP_POWER_ENTITIES: ["sensor.light_power"],
            CONF_ENERGY_SENSOR_NAMING: "{} kWh",
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: ["weekly"],
            CONF_UTILITY_METER_TARIFFS: ["WeekEnd"],
            CONF_CREATE_COST_SENSOR: True,
            CONF_COST_SENSOR_FRIENDLY_NAMING: "Prijs van {}",
            CONF_ENERGY_PRICE: 0.35,
        },
    )
    for entity_id, label in {
        "sensor.buiten_power": "Buiten Vermogen",
        "sensor.buiten_kwh": "Buiten kWh",
        "sensor.buiten_cost": "Prijs van Buiten",
        "sensor.buiten_kwh_weekly_weekend": "Buiten kWh per week WeekEnd",
        "sensor.buiten_kwh_weekly_weekend_cost": "Prijs van Buiten kWh per week WeekEnd",
        "select.buiten_kwh_weekly": "Buiten kWh per week",
    }.items():
        assert entity_registry.async_get(entity_id).has_entity_name
        assert hass.states.get(entity_id).name == label


async def test_named_channel_after_device_rename(
    hass: HomeAssistant, source_device: DeviceEntry, device_registry: DeviceRegistry, entity_registry: er.EntityRegistry
) -> None:
    hass.config.language = "nl"
    entity_registry.async_update_entity("light.patio", original_name="Links")
    await run_powercalc_setup(
        hass, {CONF_ENTITY_ID: "light.patio", CONF_FIXED: {CONF_POWER: 10}}, {CONF_FOLLOW_DEVICE_NAME: True}
    )
    assert entity_registry.async_get("sensor.patio_power").original_name == "Links Vermogen"
    assert hass.states.get("sensor.patio_power").name == "Patio Links Vermogen"
    device_registry.async_update_device(source_device.id, name_by_user="Tuin")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.patio_power").name == "Tuin Links Vermogen"


@pytest.mark.parametrize("yaml", [True, False])
async def test_named_sensors_sharing_source(
    hass: HomeAssistant, source_device: DeviceEntry, entity_registry: er.EntityRegistry, yaml: bool
) -> None:
    hass.config.language = "nl"
    configs = [
        {CONF_ENTITY_ID: "light.patio", CONF_NAME: name, CONF_UNIQUE_ID: name, CONF_FIXED: {CONF_POWER: 10}}
        for name in ["Lamp", "Ventilator"]
    ]
    if yaml:
        await run_powercalc_setup(hass, configs, {CONF_FOLLOW_DEVICE_NAME: True})
    else:
        await create_mock_global_config_entry(hass, {CONF_FOLLOW_DEVICE_NAME: True})
        entries = [
            await create_mock_config_entry(hass, {**config, CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER}, setup=False)
            for config in configs
        ]
        assert await hass.config_entries.async_setup(entries[0].entry_id)
        await hass.async_block_till_done()
    for name in ["Lamp", "Ventilator"]:
        entity_id = f"sensor.{name.lower()}_power"
        assert entity_registry.async_get(entity_id).original_name == f"{name} Vermogen"
        assert hass.states.get(entity_id).name == f"Patio {name} Vermogen"


async def test_upgrade_legacy_yaml_registry_entry(
    hass: HomeAssistant, source_device: DeviceEntry, entity_registry: er.EntityRegistry
) -> None:
    hass.config.language = "nl"
    previous = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "source",
        suggested_object_id="my_lamp",
        device_id=source_device.id,
        has_entity_name=False,
        original_name="Patio power",
    )
    entity_registry.async_update_entity(previous.entity_id, name="Eigen meting")
    config = {CONF_ENTITY_ID: "light.patio", CONF_FIXED: {CONF_POWER: 10}}
    await run_powercalc_setup(hass, config.copy())
    await reload_yaml(hass, config, False)
    updated = entity_registry.async_get(previous.entity_id)
    assert updated.id == previous.id
    assert updated.unique_id == previous.unique_id
    assert updated.device_id == source_device.id
    assert updated.has_entity_name
    assert updated.original_name == "Vermogen"
    assert updated.name == "Eigen meting"
    # Before HA 2026.11, a user override replaces the entire friendly name.
    assert hass.states.get(previous.entity_id).name.removeprefix("Patio ") == "Eigen meting"
    assert hass.states.get("sensor.patio_power") is None

    entity_registry.async_update_entity(previous.entity_id, name=None)
    await hass.async_block_till_done()
    assert hass.states.get(previous.entity_id).name == "Patio Vermogen"


async def test_ui_channel_keeps_qualifier_after_rename_and_reload(
    hass: HomeAssistant, source_device: DeviceEntry, device_registry: DeviceRegistry, entity_registry: er.EntityRegistry
) -> None:
    entity_registry.async_update_entity("light.patio", original_name="Left")
    entry = await create_mock_config_entry(hass, {**entry_config(), CONF_NAME: "Patio Left"})
    assert hass.states.get("sensor.patio_left_power").name == "Patio Left power"
    device_registry.async_update_device(source_device.id, name_by_user="Garden")
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.patio_left_power").name == "Garden Left power"
    assert hass.states.get("sensor.patio_left_energy_daily_cost").name == "Garden Left energy daily cost"
    assert entry.data[CONF_NAME] == "Patio Left"


@pytest.mark.parametrize("use_counter", [True, False])
async def test_translated_plug_totals(hass: HomeAssistant, use_counter: bool) -> None:
    hass.config.language = "nl"
    entry = await setup_metered_plug(hass) if use_counter else await enable_plug_totals(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: ["daily"],
            CONF_UTILITY_METER_TARIFFS: ["general", "Dal"],
            CONF_CREATE_COST_SENSOR: True,
            CONF_ENERGY_PRICE: 0.25,
            CONF_COST_SENSOR_FRIENDLY_NAMING: "Prijs van {}",
        },
    )
    await hass.async_block_till_done()
    for entity_id, label in {
        SELF_POWER: "Apparaatvermogen",
        TOTAL_POWER: "Totaal vermogen",
        TOTAL_ENERGY: "Totale energie",
        f"{TOTAL_ENERGY}_daily": "Totale energie per dag",
        f"{TOTAL_ENERGY}_daily_dal": "Totale energie per dag Dal",
        "select.plug_pow_pc_total_energy_daily": "Totale energie per dag",
    }.items():
        assert hass.states.get(entity_id).name == f"{entry.title} {label}"
    assert hass.states.get(f"{TOTAL_ENERGY}_cost").name == f"Prijs van {entry.title} Totale energie"
