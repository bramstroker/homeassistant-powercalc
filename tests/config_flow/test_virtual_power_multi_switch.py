from unittest.mock import AsyncMock

from homeassistant import data_entry_flow
from homeassistant.const import CONF_DEVICE, CONF_ENTITIES, CONF_ENTITY_ID, CONF_NAME, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.entity_registry import EntityRegistry, RegistryEntry
from homeassistant.helpers.selector import EntitySelector
import pytest
import voluptuous as vol

from custom_components.powercalc import DiscoveryManager
from custom_components.powercalc.common import SourceEntity
from custom_components.powercalc.config_flow import Step
from custom_components.powercalc.const import (
    CONF_AVAILABILITY_ENTITY,
    CONF_MANUFACTURER,
    CONF_MODE,
    CONF_MODEL,
    CONF_MULTI_SWITCH,
    CONF_POWER,
    CONF_POWER_OFF,
    CONF_SENSOR_TYPE,
    CONF_SUB_PROFILE,
    DUMMY_ENTITY_ID,
    ENTRY_DATA_POWER_ENTITY,
    CalculationStrategy,
    SensorType,
)
from custom_components.powercalc.power_profile.factory import get_power_profile
from custom_components.powercalc.power_profile.library import ModelInfo
from tests.common import (
    MockConfigEntry,
    assert_entity_state,
    create_mock_config_entry,
    mock_device,
    mock_device_with_entities,
    mock_devices,
    mock_entities_in_registry,
    run_powercalc_setup,
    set_states,
)
from tests.config_flow.common import (
    DEFAULT_UNIQUE_ID,
    confirm_auto_discovered_model,
    goto_virtual_power_strategy_step,
    handle_options_flow_update,
    initialize_discovery_flow,
    initialize_options_flow,
    select_menu_item,
    set_virtual_power_configuration,
)
from tests.ha_test import RegistryEntryWithDefaults, mock_registry


async def test_create_multi_switch_sensor_entry(hass: HomeAssistant, entity_registry: EntityRegistry) -> None:
    result = await goto_virtual_power_strategy_step(hass, CalculationStrategy.MULTI_SWITCH, {CONF_NAME: "test"})
    assert result.get("preview") is None
    result = await set_virtual_power_configuration(
        hass,
        result,
        {CONF_ENTITIES: ["switch.a", "switch.b"], CONF_POWER: 0.8, CONF_POWER_OFF: 0.5},
    )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    entry_data = result["data"]
    assert entry_data[CONF_SENSOR_TYPE] == SensorType.VIRTUAL_POWER
    assert entry_data[CONF_MODE] == CalculationStrategy.MULTI_SWITCH
    assert entry_data[CONF_MULTI_SWITCH] == {
        CONF_ENTITIES: ["switch.a", "switch.b"],
        CONF_POWER: 0.8,
        CONF_POWER_OFF: 0.5,
    }

    assert hass.states.get("sensor.test_power")
    assert hass.states.get("sensor.test_energy")

    assert entity_registry.async_get("sensor.test_power")


async def test_discovery_flow(
    hass: HomeAssistant,
) -> None:
    await run_powercalc_setup(hass)

    device_entry = mock_device_with_switches(hass, 2)

    result = await initialize_device_discovery_flow(hass, device_entry)

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == Step.AVAILABILITY_ENTITY

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_AVAILABILITY_ENTITY: "switch.test1"},
    )

    assert result["step_id"] == Step.MULTI_SWITCH

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ENTITIES: ["switch.test1", "switch.test2"]},
    )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_AVAILABILITY_ENTITY: "switch.test1",
        CONF_ENTITY_ID: DUMMY_ENTITY_ID,
        CONF_DEVICE: device_entry.id,
        CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
        CONF_MANUFACTURER: "test",
        CONF_MODEL: "multi_switch",
        CONF_NAME: "Test",
        CONF_MULTI_SWITCH: {
            CONF_ENTITIES: ["switch.test1", "switch.test2"],
        },
    }

    assert hass.states.get("sensor.test_device_power")

    await set_states(hass, [("switch.test1", STATE_ON)])
    assert_entity_state(hass, "sensor.test_device_power", "1.22")

    await set_states(hass, [("switch.test2", STATE_ON)])
    assert_entity_state(hass, "sensor.test_device_power", "1.95")


@pytest.mark.parametrize("discovered", [True, False])
@pytest.mark.parametrize("selected_entities", [["switch.test1", "switch.test2"], []])
async def test_shelly_sub_profile_requires_switch_selection(
    hass: HomeAssistant,
    discovered: bool,
    selected_entities: list[str],
) -> None:
    """Sub-profile selection must still ask which relays to track, including an explicit empty selection."""
    await run_powercalc_setup(hass)
    device_entry = mock_device_with_switches(hass, 2, "shelly", "S4SW-002P16EU")

    if discovered:
        result = await initialize_device_discovery_flow(hass, device_entry)
    else:
        result = await select_menu_item(hass, Step.MENU_LIBRARY)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_ENTITY_ID: "switch.test1", CONF_NAME: "Test"},
        )
        result = await confirm_auto_discovered_model(hass, result)

    assert result["step_id"] == Step.AVAILABILITY_ENTITY
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_AVAILABILITY_ENTITY: "switch.test1"},
    )
    assert result["step_id"] == Step.SUB_PROFILE_PER_DEVICE
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_SUB_PROFILE: "wlan_+bt_+eco"},
    )

    assert result["step_id"] == Step.MULTI_SWITCH
    assert not result.get("errors")
    selector: EntitySelector = result["data_schema"].schema[CONF_ENTITIES]
    assert selector.config["include_entities"] == ["switch.test1", "switch.test2"]

    switch_input = {CONF_ENTITIES: selected_entities}
    if discovered:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], switch_input)
    else:
        result = await set_virtual_power_configuration(hass, result, switch_input)

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MODEL] == "S4SW-002P16EU/wlan_+bt_+eco"
    assert result["data"][CONF_MULTI_SWITCH] == switch_input
    await hass.async_block_till_done()

    power_entity_id = result["result"].data[ENTRY_DATA_POWER_ENTITY]
    await set_states(hass, [("switch.test1", STATE_ON), ("switch.test2", STATE_ON)])
    assert_entity_state(hass, power_entity_id, "1.02" if selected_entities else "0.40")


@pytest.mark.parametrize("configured_entities", [None, ["switch.test1"]])
async def test_shelly_sub_profile_can_configure_switches_in_options(
    hass: HomeAssistant,
    configured_entities: list[str] | None,
) -> None:
    """Changing a sub-profile also repairs entries created without a relay selection."""
    device_entry = mock_device_with_switches(hass, 2, "shelly", "S4SW-002P16EU")
    config = {
        CONF_ENTITY_ID: DUMMY_ENTITY_ID,
        CONF_DEVICE: device_entry.id,
        CONF_AVAILABILITY_ENTITY: "switch.test1",
        CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
        CONF_MANUFACTURER: "shelly",
        CONF_MODEL: "S4SW-002P16EU/wlan_+bt_+eco",
    }
    if configured_entities is not None:
        config[CONF_MULTI_SWITCH] = {CONF_ENTITIES: configured_entities}
    entry = await create_mock_config_entry(hass, config)

    result = await initialize_options_flow(hass, entry, Step.LIBRARY_OPTIONS)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_MANUFACTURER: "shelly"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_MODEL: "S4SW-002P16EU"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_AVAILABILITY_ENTITY: "switch.test1"},
    )
    assert result["step_id"] == Step.SUB_PROFILE_PER_DEVICE
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_SUB_PROFILE: "wlan"})

    assert result["step_id"] == Step.MULTI_SWITCH
    schema: vol.Schema = result["data_schema"]
    entity_key = next(iter(schema.schema))
    assert entity_key.default() == (configured_entities or ["switch.test1", "switch.test2"])

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_ENTITIES: ["switch.test1", "switch.test2"]},
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_MODEL] == "S4SW-002P16EU/wlan"
    assert entry.data[CONF_MULTI_SWITCH] == {CONF_ENTITIES: ["switch.test1", "switch.test2"]}


async def test_switch_entities_automatically_populated_from_device(hass: HomeAssistant) -> None:
    """When setting up multi switch, the switch entities should be automatically populated from the device."""
    device_entry = mock_device_with_switches(hass, 4)

    result = await initialize_device_discovery_flow(hass, device_entry)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_AVAILABILITY_ENTITY: "switch.test1"},
    )

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == Step.MULTI_SWITCH

    expected_entities = ["switch.test1", "switch.test2", "switch.test3", "switch.test4"]

    data_schema: vol.Schema = result["data_schema"]
    select: EntitySelector = data_schema.schema[CONF_ENTITIES]
    assert select.config["include_entities"] == expected_entities

    schema_keys = list(data_schema.schema.keys())
    assert schema_keys[schema_keys.index(CONF_ENTITIES)].default() == expected_entities


async def test_switch_entities_from_child_devices(hass: HomeAssistant) -> None:
    """Switches of Shelly channel devices must be selectable for the parent device.

    The Shelly integration splits one physical multi-channel device into a parent device plus one
    child device per channel. Starting the flow from the parent must offer the switches that live
    on the channel children, and must not offer a switch that only hangs behind the same parent
    through ``via_device_id`` (a device behind a hub).
    """
    devices = mock_devices(
        hass,
        {
            "parent": {
                "manufacturer": "test",
                "model": "multi_switch",
                "name": "Test",
                "identifiers": {("shelly", "48F6EECD97B4")},
            },
            "channel0": {
                "manufacturer": "test",
                "model": "multi_switch",
                "name": "Test Channel 1",
                "identifiers": {("shelly", "48F6EECD97B4-switch:0")},
                "via_device_id": "parent",
            },
            "channel1": {
                "manufacturer": "test",
                "model": "multi_switch",
                "name": "Test Channel 2",
                "identifiers": {("shelly", "48F6EECD97B4-switch:1")},
                "via_device_id": "parent",
            },
            "hub-node": {
                "manufacturer": "test",
                "model": "multi_switch",
                "name": "Switch behind the hub",
                "identifiers": {("zwave_js", "node5")},
                "via_device_id": "parent",
            },
        },
    )

    entities: dict[str, RegistryEntry] = {}
    for entity_id, device_id in (
        ("switch.channel1", "channel0"),
        ("switch.channel2", "channel1"),
        ("switch.hub_node", "hub-node"),
    ):
        entities[entity_id] = RegistryEntryWithDefaults(
            entity_id=entity_id,
            unique_id=entity_id,
            device_id=device_id,
            platform="switch",
        )
    mock_registry(hass, entities)

    result = await initialize_device_discovery_flow(hass, devices["parent"])
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_AVAILABILITY_ENTITY: "switch.channel1"},
    )

    assert result["step_id"] == Step.MULTI_SWITCH
    data_schema: vol.Schema = result["data_schema"]
    select: EntitySelector = data_schema.schema[CONF_ENTITIES]
    assert select.config["include_entities"] == ["switch.channel1", "switch.channel2"]


async def test_switch_entities_from_a_channel_device_include_its_siblings(hass: HomeAssistant) -> None:
    """Starting the flow from one channel must offer every relay of the physical device.

    Users pick the entity they see, which for a Shelly multi-channel device is one channel. The
    picker has to resolve that channel to its parent device; otherwise the sibling relay is missing
    and the created sensor only covers one output.
    """
    shelly_entry = MockConfigEntry(domain="shelly")
    shelly_entry.add_to_hass(hass)
    devices = mock_devices(
        hass,
        {
            "parent": {
                "manufacturer": "test",
                "model": "multi_switch",
                "name": "Test",
                "config_entry_id": shelly_entry.entry_id,
                "identifiers": {("shelly", "48F6EECD97B4")},
            },
            "channel0": {
                "manufacturer": "test",
                "model": "multi_switch",
                "name": "Test Channel 1",
                "config_entry_id": shelly_entry.entry_id,
                "identifiers": {("shelly", "48F6EECD97B4-switch:0")},
                "via_device_id": "parent",
            },
            "channel1": {
                "manufacturer": "test",
                "model": "multi_switch",
                "name": "Test Channel 2",
                "config_entry_id": shelly_entry.entry_id,
                "identifiers": {("shelly", "48F6EECD97B4-switch:1")},
                "via_device_id": "parent",
            },
        },
    )

    entities: dict[str, RegistryEntry] = {}
    for entity_id, device_id in (("switch.channel1", "channel0"), ("switch.channel2", "channel1")):
        entities[entity_id] = RegistryEntryWithDefaults(
            entity_id=entity_id,
            unique_id=entity_id,
            device_id=device_id,
            platform="switch",
        )
    mock_registry(hass, entities)

    result = await initialize_device_discovery_flow(hass, devices["channel0"])
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_AVAILABILITY_ENTITY: "switch.channel1"},
    )

    assert result["step_id"] == Step.MULTI_SWITCH
    data_schema: vol.Schema = result["data_schema"]
    select: EntitySelector = data_schema.schema[CONF_ENTITIES]
    assert select.config["include_entities"] == ["switch.channel1", "switch.channel2"]


async def test_multi_switch_entry_started_from_a_channel_binds_the_physical_device(
    hass: HomeAssistant,
) -> None:
    """A multi switch entry must belong to the physical device, not to the channel it started from.

    The sensors of such an entry describe the whole device, so they have to show up on the device
    page of the strip or power strip instead of one of its outputs.
    """
    shelly_entry = MockConfigEntry(domain="shelly")
    shelly_entry.add_to_hass(hass)
    devices = mock_devices(
        hass,
        {
            "parent": {
                "manufacturer": "test",
                "model": "multi_switch",
                "name": "Test",
                "config_entry_id": shelly_entry.entry_id,
                "identifiers": {("shelly", "48F6EECD97B4")},
            },
            "channel0": {
                "manufacturer": "test",
                "model": "multi_switch",
                "name": "Test Channel 1",
                "config_entry_id": shelly_entry.entry_id,
                "identifiers": {("shelly", "48F6EECD97B4-switch:0")},
                "via_device_id": "parent",
            },
            "channel1": {
                "manufacturer": "test",
                "model": "multi_switch",
                "name": "Test Channel 2",
                "config_entry_id": shelly_entry.entry_id,
                "identifiers": {("shelly", "48F6EECD97B4-switch:1")},
                "via_device_id": "parent",
            },
        },
    )

    entities: dict[str, RegistryEntry] = {}
    for entity_id, device_id in (("switch.channel1", "channel0"), ("switch.channel2", "channel1")):
        entities[entity_id] = RegistryEntryWithDefaults(
            entity_id=entity_id,
            unique_id=entity_id,
            device_id=device_id,
            platform="switch",
        )
    mock_registry(hass, entities)

    result = await initialize_device_discovery_flow(hass, devices["channel0"])
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_AVAILABILITY_ENTITY: "switch.channel1"},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ENTITIES: ["switch.channel1", "switch.channel2"]},
    )
    while result["type"] == data_entry_flow.FlowResultType.FORM:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DEVICE] == devices["parent"].id


async def test_discovery_flow_once_per_unique_device(
    hass: HomeAssistant,
    mock_flow_init: AsyncMock,
) -> None:
    mock_device_with_switches(hass, 6)

    discovery_manager = DiscoveryManager(hass, {})
    await discovery_manager.start_discovery()

    assert len(mock_flow_init.mock_calls) == 1


async def test_options_flow(hass: HomeAssistant) -> None:
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_ENTITY_ID: "switch.test",
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_MODE: CalculationStrategy.MULTI_SWITCH,
            CONF_MULTI_SWITCH: {CONF_POWER: 10, CONF_POWER_OFF: 40, CONF_ENTITIES: ["switch.a", "switch.b"]},
        },
    )

    result = await initialize_options_flow(hass, entry, Step.MULTI_SWITCH)
    assert result.get("preview") is None

    await handle_options_flow_update(
        hass,
        entry,
        Step.MULTI_SWITCH,
        {CONF_POWER_OFF: 20, CONF_POWER: 5, CONF_ENTITIES: ["switch.a", "switch.c"]},
    )

    assert entry.data[CONF_MULTI_SWITCH] == {CONF_POWER: 5, CONF_POWER_OFF: 20, CONF_ENTITIES: ["switch.a", "switch.c"]}


async def test_regression_2612(hass: HomeAssistant) -> None:
    """
    See #2612
    When the source entity had manufacturer and model information the multi switch setup would fail
    And raise error "Model not found in library" in the logs
    """

    mock_device_with_entities(
        hass,
        "switch.test",
        "_TZ3000_u3oupgdy",
        "TS0004",
        unique_id=DEFAULT_UNIQUE_ID,
    )

    await create_mock_config_entry(
        hass,
        {
            CONF_ENTITY_ID: "switch.test",
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_MODE: CalculationStrategy.MULTI_SWITCH,
            CONF_MULTI_SWITCH: {
                CONF_POWER: 10,
                CONF_POWER_OFF: 40,
                CONF_ENTITIES: ["switch.a", "switch.b"],
            },
            CONF_NAME: "Foo bar",
        },
    )

    await run_powercalc_setup(hass)

    assert hass.states.get("sensor.foo_bar_power")
    assert hass.states.get("sensor.foo_bar_energy")


async def test_setup_without_switches(
    hass: HomeAssistant,
) -> None:
    """
    See https://github.com/bramstroker/homeassistant-powercalc/issues/3218

    Shelly 2.5 can have detached switches
    Allow the user to setup this multi_switch profile without selecting any switches
    """
    device_entry = mock_device_with_switches(hass, 0)

    result = await initialize_device_discovery_flow(hass, device_entry)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {},
    )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY

    assert_entity_state(hass, "sensor.test_device_power", "0.50")


async def test_light_switches_selectable(hass: HomeAssistant) -> None:
    """
    Some integrations allow you to change the type of a switch to light.
    Make sure that light entities are also selectable in the multi switch setup
    """
    device_id = "abcdef"
    device_entry = mock_device(hass, device_id, model="multi_switch", name="Test")
    mock_entities_in_registry(
        hass,
        {
            "switch.test1": {"id": "switch.test1", "unique_id": f"{device_id}1", "device_id": device_id},
            "light.test2": {"id": "light.test2", "unique_id": f"{device_id}2", "device_id": device_id},
        },
    )

    result = await initialize_device_discovery_flow(hass, device_entry)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_AVAILABILITY_ENTITY: "switch.test1"},
    )

    data_schema: vol.Schema = result["data_schema"]
    entities_select: EntitySelector = data_schema.schema["entities"]
    options = entities_select.config["include_entities"]
    assert options == ["switch.test1", "light.test2"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ENTITIES: ["switch.test1", "light.test2"]},
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY


async def initialize_device_discovery_flow(hass: HomeAssistant, device_entry: DeviceEntry) -> FlowResult:
    source_entity = SourceEntity(
        object_id=device_entry.name,
        name=device_entry.name,
        entity_id=DUMMY_ENTITY_ID,
        domain="sensor",
        device_entry=device_entry,
    )

    power_profiles = [
        await get_power_profile(
            hass,
            {},
            source_entity,
            ModelInfo(device_entry.manufacturer, device_entry.model),
        ),
    ]
    return await initialize_discovery_flow(
        hass,
        source_entity,
        power_profiles,
        confirm_autodiscovered_model=True,
    )


def mock_device_with_switches(
    hass: HomeAssistant,
    num_switches: int = 2,
    manufacturer: str = "test",
    model: str = "multi_switch",
) -> DeviceEntry:
    device_id = "abcdef"
    device_entry = mock_device(hass, device_id, manufacturer, model, name="Test")

    entities: dict[str, RegistryEntry] = {}
    for i in range(num_switches):
        entity_id = f"switch.test{i + 1}"
        entry = RegistryEntryWithDefaults(
            id=entity_id,
            entity_id=entity_id,
            unique_id=f"{device_id}{i + 1}",
            device_id=device_id,
            platform="switch",
        )
        entities[entity_id] = entry

    mock_registry(
        hass,
        entities,
    )

    return device_entry
