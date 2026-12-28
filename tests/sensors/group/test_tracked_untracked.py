from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import CONF_ENTITY_ID, CONF_NAME, CONF_UNIQUE_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry

from custom_components.powercalc.const import (
    CONF_CREATE_COST_SENSOR,
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_UTILITY_METERS,
    CONF_ENERGY_PRICE,
    CONF_FIXED,
    CONF_GROUP_POWER_ENTITIES,
    CONF_GROUP_TRACKED_AUTO,
    CONF_GROUP_TRACKED_POWER_ENTITIES,
    CONF_GROUP_TYPE,
    CONF_HIDE_MEMBERS,
    CONF_MAIN_POWER_SENSOR,
    CONF_POWER,
    CONF_SENSOR_TYPE,
    CONF_UTILITY_METER_TYPES,
    DOMAIN,
    DOMAIN_CONFIG,
    DUMMY_ENTITY_ID,
    GroupType,
    SensorType,
)
from custom_components.powercalc.runtime_data import PowercalcRuntimeData
from custom_components.powercalc.sensors.energy import VirtualEnergySensor
from custom_components.powercalc.sensors.group.custom import GroupedPowerSensor
from custom_components.powercalc.sensors.group.subtract import SubtractGroupSensor
from custom_components.powercalc.sensors.group.tracked_untracked import TrackedPowerSensorFactory
from custom_components.powercalc.sensors.utility_meter import VirtualUtilityMeter
from tests.common import (
    assert_entity_state,
    async_advance_time,
    create_mock_config_entry,
    mock_sensors_in_registry,
    run_powercalc_setup,
    set_states,
)
from tests.ha_test import MockConfigEntry


async def test_main_power_is_removed_from_tracked_entities(hass: HomeAssistant) -> None:
    factory = TrackedPowerSensorFactory(
        hass,
        MockConfigEntry(),
        {
            CONF_UNIQUE_ID: "abc",
            CONF_GROUP_TYPE: GroupType.TRACKED_UNTRACKED,
            CONF_GROUP_TRACKED_POWER_ENTITIES: ["sensor.1_power", "sensor.2_power", "sensor.main_power"],
            CONF_MAIN_POWER_SENSOR: "sensor.main_power",
        },
    )
    sensors = await factory.create_tracked_untracked_group_sensors()

    assert len(sensors) == 2
    tracked_sensor = sensors[0]
    assert isinstance(tracked_sensor, GroupedPowerSensor)
    assert tracked_sensor.entity_id == "sensor.tracked_power"
    assert tracked_sensor.entities == {"sensor.1_power", "sensor.2_power"}

    untracked_sensor = sensors[1]
    assert isinstance(untracked_sensor, SubtractGroupSensor)
    assert untracked_sensor.entity_id == "sensor.untracked_power"


async def test_energy_sensors_and_utility_meters_created(hass: HomeAssistant) -> None:
    entry = MockConfigEntry()
    entry.runtime_data = PowercalcRuntimeData()
    factory = TrackedPowerSensorFactory(
        hass,
        entry,
        {
            CONF_UNIQUE_ID: "abc",
            CONF_GROUP_TYPE: GroupType.TRACKED_UNTRACKED,
            CONF_GROUP_TRACKED_POWER_ENTITIES: ["sensor.1_power", "sensor.2_power", "sensor.main_power"],
            CONF_MAIN_POWER_SENSOR: "sensor.main_power",
            CONF_CREATE_ENERGY_SENSOR: True,
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: ["daily"],
        },
    )
    sensors = await factory.create_tracked_untracked_group_sensors()

    assert len(sensors) == 6
    assert isinstance(sensors[0], GroupedPowerSensor)
    assert sensors[0].entity_id == "sensor.tracked_power"
    assert isinstance(sensors[1], VirtualEnergySensor)
    assert sensors[1].entity_id == "sensor.tracked_energy"
    assert isinstance(sensors[2], VirtualUtilityMeter)
    assert sensors[2].entity_id == "sensor.tracked_energy_daily"
    assert isinstance(sensors[3], GroupedPowerSensor)
    assert sensors[3].entity_id == "sensor.untracked_power"
    assert isinstance(sensors[4], VirtualEnergySensor)
    assert sensors[4].entity_id == "sensor.untracked_energy"
    assert isinstance(sensors[5], VirtualUtilityMeter)
    assert sensors[5].entity_id == "sensor.untracked_energy_daily"


async def test_sensor_names_are_capitalized(hass: HomeAssistant) -> None:
    """Friendly names must not be lowercased. See #4500."""
    hass.data[DOMAIN] = {DOMAIN_CONFIG: {CONF_ENERGY_PRICE: 0.25}}
    entry = MockConfigEntry()
    entry.runtime_data = PowercalcRuntimeData()
    factory = TrackedPowerSensorFactory(
        hass,
        entry,
        {
            CONF_UNIQUE_ID: "abc",
            CONF_GROUP_TYPE: GroupType.TRACKED_UNTRACKED,
            CONF_GROUP_TRACKED_POWER_ENTITIES: ["sensor.1_power", "sensor.2_power"],
            CONF_MAIN_POWER_SENSOR: "sensor.main_power",
            CONF_CREATE_ENERGY_SENSOR: True,
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: ["daily"],
            CONF_CREATE_COST_SENSOR: True,
        },
    )
    sensors = await factory.create_tracked_untracked_group_sensors()

    assert [sensor.name for sensor in sensors] == [
        "Tracked power",
        "Tracked energy",
        "Tracked energy daily",
        "Tracked cost",
        "Tracked energy daily cost",
        "Untracked power",
        "Untracked energy",
        "Untracked energy daily",
        "Untracked cost",
        "Untracked energy daily cost",
    ]


async def test_auto_tracking_entities(hass: HomeAssistant) -> None:
    """Test both entities from powercalc and other HA power entities are added."""
    mock_sensors_in_registry(hass, ["sensor.test1_power"])

    await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.GROUP,
            CONF_NAME: "Test2",
        },
        setup=False,
    )

    await create_mock_config_entry(
        hass,
        {
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_NAME: "Test3",
            CONF_FIXED: {CONF_POWER: 10},
        },
        setup=False,
    )

    await run_powercalc_setup(hass)

    factory = TrackedPowerSensorFactory(
        hass,
        MockConfigEntry(),
        {
            CONF_UNIQUE_ID: "abc",
            CONF_GROUP_TYPE: GroupType.TRACKED_UNTRACKED,
            CONF_GROUP_TRACKED_AUTO: True,
            CONF_MAIN_POWER_SENSOR: "sensor.main_power",
            CONF_CREATE_ENERGY_SENSOR: False,
            CONF_CREATE_UTILITY_METERS: False,
        },
    )
    entities = await factory.get_tracked_power_entities()
    assert entities == {"sensor.test1_power", "sensor.test3_power"}


async def test_entity_registry_updates(hass: HomeAssistant) -> None:
    """Test that the tracked power sensor is updated when power sensors are added or removed to the system"""
    entity_registry = mock_sensors_in_registry(
        hass,
        ["sensor.test1_power", "sensor.test2_power", "sensor.test3_power"],
        ["sensor.test1_energy"],
    )
    await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.GROUP,
            CONF_GROUP_TYPE: GroupType.TRACKED_UNTRACKED,
            CONF_NAME: "Tracked / Untracked",
            CONF_MAIN_POWER_SENSOR: "sensor.mains_power",
            CONF_GROUP_TRACKED_AUTO: True,
        },
    )
    await run_powercalc_setup(hass)

    await set_states(hass, [("sensor.test1_power", "10"), ("sensor.test2_power", "5"), ("sensor.test3_power", "10")])
    await hass.async_block_till_done()
    await async_advance_time(hass, 2)
    tracked_power_sensor = hass.data["sensor"].get_entity("sensor.tracked_power")
    assert tracked_power_sensor.entities == {"sensor.test1_power", "sensor.test2_power", "sensor.test3_power"}
    assert_entity_state(hass, "sensor.tracked_power", "25.00")

    # Remove one of the tracked entities from registry
    entity_registry.async_remove("sensor.test2_power")
    entity_registry.async_remove("sensor.test1_energy")  # for coverage
    # Change the entity_id of one of the tracked entities
    entity_registry.async_update_entity("sensor.test1_power", new_entity_id="sensor.test1_power_new")
    entity_registry.async_update_entity("sensor.test3_power", icon="mdi:power")  # irrelevant change for coverage

    await hass.async_block_till_done()
    await async_advance_time(hass, 2)
    tracked_power_sensor = hass.data["sensor"].get_entity("sensor.tracked_power")
    assert tracked_power_sensor.entities == {"sensor.test1_power_new", "sensor.test3_power"}
    assert_entity_state(hass, "sensor.tracked_power", "10.00")

    # Add a new power entity to registry
    entity_registry.async_get_or_create(
        "sensor",
        "sensor",
        "aaa",
        suggested_object_id="test4_power",
        original_device_class=SensorDeviceClass.POWER,
    )

    await hass.async_block_till_done()
    await async_advance_time(hass, 2)
    tracked_power_sensor = hass.data["sensor"].get_entity("sensor.tracked_power")
    assert tracked_power_sensor.entities == {"sensor.test1_power_new", "sensor.test3_power", "sensor.test4_power"}
    assert_entity_state(hass, "sensor.tracked_power", "10.00")


async def test_member_hidden_property_is_untouched(hass: HomeAssistant) -> None:
    """
    Test tracked group does not touch the hidden state of members
    see: https://github.com/bramstroker/homeassistant-powercalc/issues/3868
    """
    power_sensors = ["sensor.test1_power", "sensor.test2_power"]
    mock_sensors_in_registry(hass, power_sensors)
    await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.GROUP,
            CONF_GROUP_TYPE: GroupType.CUSTOM,
            CONF_NAME: "TestGroup",
            CONF_GROUP_POWER_ENTITIES: power_sensors,
            CONF_HIDE_MEMBERS: True,
        },
    )
    await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.GROUP,
            CONF_GROUP_TYPE: GroupType.TRACKED_UNTRACKED,
            CONF_NAME: "Tracked / Untracked",
            CONF_MAIN_POWER_SENSOR: "sensor.mains_power",
            CONF_GROUP_TRACKED_AUTO: True,
        },
    )
    await run_powercalc_setup(hass)

    entity_reg = entity_registry.async_get(hass)
    for entity_id in power_sensors:
        entry = entity_reg.async_get(entity_id)
        assert entry is not None
        assert entry.hidden_by == entity_registry.RegistryEntryHider.INTEGRATION
