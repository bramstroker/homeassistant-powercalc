from unittest.mock import patch

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntry, ConfigEntryState, ConfigFlowResult
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_DEVICE,
    CONF_DOMAIN,
    CONF_ENTITY_ID,
    CONF_NAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.translation import async_get_translations
import pytest

from custom_components.powercalc.const import (
    CONF_DAILY_ENERGY_VALUE,
    CONF_DAILY_FIXED_ENERGY,
    CONF_ENERGY_SENSOR_ID,
    CONF_FIXED,
    CONF_GROUP_POWER_ENTITIES,
    CONF_GROUP_TRACKED_AUTO,
    CONF_GROUP_TYPE,
    CONF_MAIN_POWER_SENSOR,
    CONF_MODE,
    CONF_POWER,
    CONF_SENSOR_TYPE,
    CONF_START_TIME,
    CONF_SUB_GROUPS,
    CONF_SUBTRACT_ENTITIES,
    CONF_VALUE,
    CONF_VALUE_TEMPLATE,
    DOMAIN,
    DUMMY_ENTITY_ID,
    ENTRY_GLOBAL_CONFIG_UNIQUE_ID,
    CalculationStrategy,
    GroupType,
    SensorType,
)
from tests.common import create_mock_config_entry, create_mock_group_entry


async def start(hass: HomeAssistant, entry: ConfigEntry) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )


async def test_reconfigure_cannot_duplicate_another_virtual_sensor(hass: HomeAssistant) -> None:
    hass.states.async_set("switch.desk", "on")
    settings = {
        CONF_ENTITY_ID: "switch.desk",
        CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
        CONF_MODE: CalculationStrategy.FIXED,
        CONF_FIXED: {CONF_POWER: 42},
    }
    await create_mock_config_entry(hass, {**settings, CONF_NAME: "Lamp"})
    fan = await create_mock_config_entry(hass, {**settings, CONF_NAME: "Fan"})
    form = await start(hass, fan)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {CONF_NAME: "Lamp", CONF_ENTITY_ID: "switch.desk"}
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert fan.data[CONF_NAME] == "Fan"


async def test_reconfigure_changes_source_in_place(hass: HomeAssistant) -> None:
    hass.states.async_set("switch.old", "off")
    hass.states.async_set("switch.new", "on")
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_NAME: "Desk",
            CONF_ENTITY_ID: "switch.old",
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 42},
        },
    )
    unique_id = entry.unique_id
    original = dict(entry.data)
    options = dict(entry.options)
    form = await start(hass, entry)
    assert form["step_id"] == "reconfigure"
    assert form["data_schema"]({}) == {CONF_NAME: "Desk", CONF_ENTITY_ID: "switch.old"}
    submit = hass.config_entries.flow.async_configure
    for name, source, errors in [
        (" ", "switch.new", {CONF_NAME: "invalid_name"}),
        ("Office", "switch.missing", {CONF_ENTITY_ID: "invalid_source"}),
    ]:
        form = await submit(form["flow_id"], {CONF_NAME: name, CONF_ENTITY_ID: source})
        assert form["errors"] == errors
        assert entry.data == original

    with patch.object(hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload) as reload_entry:
        result = await submit(form["flow_id"], {CONF_NAME: " Office ", CONF_ENTITY_ID: "switch.new"})
        await hass.async_block_till_done()
        reload_entry.assert_awaited_once_with(entry.entry_id)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    translations = await async_get_translations(hass, "en", "config", {DOMAIN})
    assert translations[f"component.{DOMAIN}.config.abort.{result['reason']}"]
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.unique_id == unique_id
    assert entry.title == "Office"
    assert entry.data[CONF_ENTITY_ID] == "switch.new"
    assert entry.data[CONF_FIXED] == original[CONF_FIXED]
    assert entry.options == options
    assert float(hass.states.get("sensor.desk_power").state) == 42
    hass.states.async_set("switch.new", "off")
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.desk_power").state) == 0


async def test_reconfigure_real_power(hass: HomeAssistant) -> None:
    hass.states.async_set(
        "sensor.power", "12", {ATTR_DEVICE_CLASS: SensorDeviceClass.POWER, ATTR_UNIT_OF_MEASUREMENT: "W"}
    )
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_NAME: "Test",
            CONF_SENSOR_TYPE: SensorType.REAL_POWER,
            CONF_ENTITY_ID: "sensor.power",
        },
        title="Custom title",
    )
    form = await start(hass, entry)
    submit = hass.config_entries.flow.async_configure
    form = await submit(form["flow_id"], {CONF_ENTITY_ID: "sensor.test_energy"})
    assert form["errors"] == {CONF_ENTITY_ID: "invalid_source"}
    form = await submit(form["flow_id"], {CONF_ENTITY_ID: "sensor.power", CONF_DEVICE: "missing"})
    assert form["errors"] == {CONF_DEVICE: "invalid_source"}
    result = await submit(form["flow_id"], {CONF_NAME: "Office", CONF_ENTITY_ID: "sensor.power"})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.title == "Custom title"
    assert entry.data[CONF_NAME] == "Office"
    assert CONF_DEVICE not in entry.data


async def test_reconfigure_failed_entry(hass: HomeAssistant) -> None:
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_NAME: "Invalid",
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {},
        },
        setup=False,
    )
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state == ConfigEntryState.SETUP_ERROR
    form = await start(hass, entry)
    assert CONF_ENTITY_ID not in form["data_schema"].schema
    with patch.object(hass.config_entries, "async_schedule_reload") as schedule:
        result = await hass.config_entries.flow.async_configure(form["flow_id"], {CONF_NAME: "Updated"})
        assert result["reason"] == "reconfigure_successful"
        schedule.assert_called_once_with(entry.entry_id)


async def test_reconfigure_daily_energy(hass: HomeAssistant) -> None:
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_NAME: "Test",
            CONF_SENSOR_TYPE: SensorType.DAILY_ENERGY,
            CONF_DAILY_FIXED_ENERGY: {CONF_VALUE_TEMPLATE: "{{ 5 }}"},
        },
    )
    form = await start(hass, entry)
    submit = hass.config_entries.flow.async_configure
    choices = form["data_schema"].schema[CONF_DAILY_ENERGY_VALUE].serialize()["selector"]["choose"]["choices"]
    assert next(iter(choices)) == CONF_VALUE_TEMPLATE
    form = await submit(form["flow_id"], {CONF_NAME: "Test"})
    assert form["errors"] == {"base": "daily_energy_mandatory"}
    result = await submit(form["flow_id"], {CONF_DAILY_ENERGY_VALUE: {"active_choice": CONF_VALUE, CONF_VALUE: 10}})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_DAILY_FIXED_ENERGY][CONF_VALUE] == 10
    assert CONF_VALUE_TEMPLATE not in entry.data[CONF_DAILY_FIXED_ENERGY]


async def test_reconfigure_cost(hass: HomeAssistant) -> None:
    entry = await create_mock_config_entry(
        hass, {CONF_NAME: "Cost", CONF_SENSOR_TYPE: SensorType.COST, CONF_ENERGY_SENSOR_ID: "sensor.old"}, setup=False
    )
    form = await start(hass, entry)
    hass.states.async_set("sensor.power", "10", {ATTR_DEVICE_CLASS: SensorDeviceClass.POWER})
    hass.states.async_set("sensor.energy", "10", {ATTR_DEVICE_CLASS: SensorDeviceClass.ENERGY})
    submit = hass.config_entries.flow.async_configure
    form = await submit(form["flow_id"], {CONF_ENERGY_SENSOR_ID: "sensor.power"})
    assert form["errors"] == {CONF_ENERGY_SENSOR_ID: "invalid_source"}
    result = await submit(form["flow_id"], {CONF_ENERGY_SENSOR_ID: "sensor.energy"})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_ENERGY_SENSOR_ID] == "sensor.energy"


async def test_reconfigure_group(hass: HomeAssistant) -> None:
    entry = await create_mock_group_entry(hass, "Test", {CONF_GROUP_POWER_ENTITIES: ["sensor.old"]}, setup=False)
    child = await create_mock_group_entry(hass, "Child", setup=False)
    parent = await create_mock_group_entry(hass, "Parent", {CONF_SUB_GROUPS: [entry.entry_id]}, setup=False)
    form = await start(hass, entry)
    submit = hass.config_entries.flow.async_configure
    form = await submit(form["flow_id"], {CONF_NAME: "Room"})
    assert form["errors"] == {"base": "group_mandatory"}
    form = await submit(form["flow_id"], {CONF_SUB_GROUPS: [parent.entry_id]})
    assert form["errors"] == {CONF_SUB_GROUPS: "invalid_source"}
    result = await submit(form["flow_id"], {CONF_SUB_GROUPS: [child.entry_id, child.entry_id]})
    assert result["reason"] == "reconfigure_successful"
    assert CONF_GROUP_POWER_ENTITIES not in entry.data
    assert child.entry_id in entry.data[CONF_SUB_GROUPS]


async def test_reconfigure_subtract(hass: HomeAssistant) -> None:
    entry = await create_mock_group_entry(
        hass, "Room", {CONF_GROUP_TYPE: GroupType.SUBTRACT, CONF_ENTITY_ID: "sensor.main"}, setup=False
    )
    form = await start(hass, entry)
    form = await hass.config_entries.flow.async_configure(form["flow_id"], {CONF_SUBTRACT_ENTITIES: ["sensor.main"]})
    assert form["errors"] == {CONF_SUBTRACT_ENTITIES: "invalid_source"}


@pytest.mark.parametrize(
    "kind, field", [(GroupType.DOMAIN, CONF_DOMAIN), (GroupType.TRACKED_UNTRACKED, CONF_MAIN_POWER_SENSOR)]
)
async def test_reconfigure_group_source(hass: HomeAssistant, kind: GroupType, field: str) -> None:
    entry = await create_mock_group_entry(hass, "Test", {CONF_GROUP_TYPE: kind}, setup=False)
    form = await start(hass, entry)
    assert field in form["data_schema"].schema


async def test_global_config_uses_options(hass: HomeAssistant) -> None:
    entry = await create_mock_config_entry(hass, {}, unique_id=ENTRY_GLOBAL_CONFIG_UNIQUE_ID, setup=False)
    result = await start(hass, entry)
    assert result["reason"] == "global_options"


async def test_reconfigure_daily_energy_preserves_start_time(hass: HomeAssistant) -> None:
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_NAME: "Pump",
            CONF_SENSOR_TYPE: SensorType.DAILY_ENERGY,
            CONF_DAILY_FIXED_ENERGY: {CONF_VALUE: 1, CONF_START_TIME: "08:00:00"},
        },
        setup=False,
    )
    form = await start(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {CONF_DAILY_ENERGY_VALUE: {"active_choice": CONF_VALUE, CONF_VALUE: 2}}
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_DAILY_FIXED_ENERGY][CONF_START_TIME] == "08:00:00"
    assert entry.data[CONF_DAILY_FIXED_ENERGY][CONF_VALUE] == 2


async def test_reconfigure_tracked_group_clears_main_sensor(hass: HomeAssistant) -> None:
    entry = await create_mock_group_entry(
        hass,
        "Tracked / Untracked",
        {
            CONF_GROUP_TYPE: GroupType.TRACKED_UNTRACKED,
            CONF_GROUP_TRACKED_AUTO: True,
            CONF_MAIN_POWER_SENSOR: "sensor.mains",
        },
        setup=False,
    )
    form = await start(hass, entry)
    result = await hass.config_entries.flow.async_configure(form["flow_id"], {})
    assert result["reason"] == "reconfigure_successful"
    assert CONF_MAIN_POWER_SENSOR not in entry.data
    assert entry.data[CONF_GROUP_TRACKED_AUTO] is True
    assert entry.data[CONF_NAME] == entry.title == "Tracked / Untracked"


async def test_reconfigure_device_profile_keeps_source(hass: HomeAssistant) -> None:
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_NAME: "Desk",
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "switch.channel_1",
            CONF_DEVICE: "switch_bank",
        },
        setup=False,
    )
    form = await start(hass, entry)
    assert CONF_ENTITY_ID not in form["data_schema"].schema
    result = await hass.config_entries.flow.async_configure(form["flow_id"], {CONF_NAME: "Workstation"})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_ENTITY_ID] == "switch.channel_1"
    assert entry.data[CONF_DEVICE] == "switch_bank"
    assert entry.title == "Workstation"
