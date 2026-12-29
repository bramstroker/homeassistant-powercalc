from datetime import timedelta
import logging
from unittest.mock import patch

from freezegun import freeze_time
from homeassistant.components import utility_meter
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.components.utility_meter.const import DAILY, DATA_UTILITY, HOURLY, QUARTER_HOURLY, YEARLY
from homeassistant.components.utility_meter.sensor import COLLECTING, PAUSED
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_ENTITIES,
    CONF_ENTITY_ID,
    CONF_NAME,
    CONF_UNIQUE_ID,
    STATE_OFF,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfEnergy,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_registry import EntityRegistry
from homeassistant.setup import async_setup_component
import homeassistant.util.dt as dt_util
import pytest

from custom_components.powercalc.const import (
    CONF_CREATE_GROUP,
    CONF_CREATE_UTILITY_METERS,
    CONF_ENERGY_SENSOR_ID,
    CONF_ENERGY_SENSOR_PRECISION,
    CONF_FIXED,
    CONF_MODE,
    CONF_POWER,
    CONF_POWER_SENSOR_ID,
    CONF_SENSOR_TYPE,
    CONF_SENSORS,
    CONF_UTILITY_METER_NET_CONSUMPTION,
    CONF_UTILITY_METER_TARIFFS,
    CONF_UTILITY_METER_TYPES,
    DOMAIN,
    SERVICE_CALIBRATE_UTILITY_METER,
    SERVICE_RELOAD,
    CalculationStrategy,
    SensorType,
)
from custom_components.powercalc.sensor_registry import get_sensor_registry
from tests.common import (
    assert_entity_state,
    async_advance_time,
    create_mock_config_entry,
    create_mocked_virtual_power_sensor_entry,
    mock_device,
    mock_entities_in_registry,
    run_powercalc_setup,
    set_states,
)


async def test_hourly_resets_reuse_removal_callback(hass: HomeAssistant) -> None:
    entry = await create_mocked_virtual_power_sensor_entry(
        hass,
        extra_config={
            CONF_FIXED: {CONF_POWER: 0},
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: [HOURLY],
        },
    )
    entity_id = "sensor.test_energy_hourly"
    meter = get_sensor_registry(hass).get_by_entity_id(entity_id)
    assert meter is not None
    with patch.object(meter, "async_on_remove", wraps=meter.async_on_remove) as register_cleanup:
        for hour in range(1, 4):
            await hass.services.async_call(
                DOMAIN, SERVICE_CALIBRATE_UTILITY_METER, {CONF_ENTITY_ID: entity_id, "value": "12.5"}, blocking=True
            )
            await async_advance_time(hass, timedelta(hours=hour))
            assert float(hass.states.get(entity_id).attributes["last_period"]) == 12.5
            assert float(hass.states.get(entity_id).state) == 0
        register_cleanup.assert_not_called()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await async_advance_time(hass, timedelta(hours=4))


async def test_calibrate_utility_meter(hass: HomeAssistant) -> None:
    await create_mocked_virtual_power_sensor_entry(hass, extra_config={CONF_CREATE_UTILITY_METERS: True})
    await hass.services.async_call(
        DOMAIN,
        SERVICE_CALIBRATE_UTILITY_METER,
        {CONF_ENTITY_ID: "sensor.test_energy_daily", "value": "12.5"},
        blocking=True,
    )
    assert float(hass.states.get("sensor.test_energy_daily").state) == 12.5


async def test_tariff_sensors_are_created(hass: HomeAssistant) -> None:
    await set_states(hass, [("input_boolean.test", STATE_OFF)])

    assert await async_setup_component(hass, utility_meter.DOMAIN, {})

    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "input_boolean.test",
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 50},
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TARIFFS: ["general", "peak", "offpeak"],
            CONF_UTILITY_METER_TYPES: [DAILY, HOURLY],
        },
    )

    assert_entity_state(hass, "select.test_energy_daily", "peak")

    assert_entity_state(
        hass,
        "sensor.test_energy_daily_peak",
        attributes={"tariff": "peak", "status": COLLECTING},
    )

    assert_entity_state(
        hass,
        "sensor.test_energy_daily_offpeak",
        attributes={"tariff": "offpeak", "status": PAUSED},
    )

    general_sensor_daily = hass.states.get("sensor.test_energy_daily")
    assert general_sensor_daily

    general_sensor_hourly = hass.states.get("sensor.test_energy_hourly")
    assert general_sensor_hourly

    assert_entity_state(hass, "select.test_energy_daily", "peak")

    await set_states(hass, [("select.test_energy_daily", "offpeak")])
    assert_entity_state(hass, "sensor.test_energy_daily_peak", attributes={"status": PAUSED})

    assert_entity_state(hass, "sensor.test_energy_daily_offpeak", attributes={"status": COLLECTING})


async def test_tariff_sensors_created_for_gui_sensors(hass: HomeAssistant, entity_registry: EntityRegistry) -> None:
    entry1 = await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "switch.test",
            CONF_FIXED: {CONF_POWER: 50},
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TARIFFS: ["peak", "offpeak"],
            CONF_UTILITY_METER_TYPES: [DAILY],
        },
        title="Entry1",
    )

    entry2 = await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "switch.test2",
            CONF_FIXED: {CONF_POWER: 50},
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TARIFFS: ["peak", "offpeak"],
            CONF_UTILITY_METER_TYPES: [DAILY],
        },
        title="Entry2",
    )

    assert_entity_state(hass, "select.test_energy_daily", "peak")

    registry_entry = entity_registry.async_get("select.test_energy_daily")
    assert registry_entry
    assert registry_entry.platform == DOMAIN
    assert registry_entry.config_entry_id == entry1.entry_id

    registry_entry = entity_registry.async_get("select.test2_energy_daily")
    assert registry_entry
    assert registry_entry.platform == DOMAIN
    assert registry_entry.config_entry_id == entry2.entry_id

    assert await hass.config_entries.async_reload(entry1.entry_id)
    await hass.async_block_till_done()
    assert_entity_state(hass, "select.test_energy_daily", "peak")
    assert set(hass.states.async_entity_ids("select")) == {"select.test_energy_daily", "select.test2_energy_daily"}

    await hass.config_entries.async_remove(entry1.entry_id)
    assert "sensor.test_energy_daily" not in hass.data[DATA_UTILITY]
    assert "sensor.test2_energy_daily" in hass.data[DATA_UTILITY]
    assert_entity_state(hass, "select.test2_energy_daily", "peak")


async def test_utility_meter_is_not_created_twice(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR)
    power_sensor_id = "sensor.test_power"
    energy_sensor_id = "sensor.test_energy"
    utility_meter_id = "sensor.test_energy_daily"
    entity_registry = mock_entities_in_registry(
        hass,
        {
            power_sensor_id: {"name": "Test power", "platform": "powercalc"},
            energy_sensor_id: {"unique_id": "1234_energy", "name": "Test energy", "platform": "powercalc"},
            utility_meter_id: {"unique_id": "1234_energy_daily", "name": "Test energy daily", "platform": "powercalc"},
        },
    )

    sensor_config = {
        CONF_UNIQUE_ID: "1234",
        CONF_CREATE_UTILITY_METERS: True,
        CONF_UTILITY_METER_TYPES: [DAILY],
        CONF_POWER_SENSOR_ID: power_sensor_id,
        CONF_ENERGY_SENSOR_ID: energy_sensor_id,
    }
    await run_powercalc_setup(hass, sensor_config)
    await set_states(hass, [(energy_sensor_id, STATE_UNAVAILABLE)])
    assert_entity_state(hass, utility_meter_id, STATE_UNAVAILABLE)

    await create_mock_config_entry(hass, sensor_config)

    assert entity_registry.async_get(utility_meter_id)
    assert_entity_state(hass, utility_meter_id, STATE_UNAVAILABLE)
    assert len(caplog.records) == 0


@freeze_time("2026-07-01 10:00:00")
async def test_utility_meters_for_existing_energy_sensor_survive_yaml_reload(hass: HomeAssistant) -> None:
    power_sensor_id = "sensor.plug_power"
    energy_sensor_id = "sensor.plug_energy"
    meter_ids = ["sensor.plug_energy_daily", "sensor.plug_energy_yearly"]
    registry = mock_entities_in_registry(
        hass,
        {
            power_sensor_id: {"platform": "shelly"},
            energy_sensor_id: {"platform": "shelly", "name": "Plug energy"},
        },
    )
    group_config = {
        CONF_CREATE_GROUP: "Measured plugs",
        CONF_UTILITY_METER_TYPES: [DAILY],
        CONF_ENTITIES: [{CONF_POWER_SENSOR_ID: power_sensor_id, CONF_ENERGY_SENSOR_ID: energy_sensor_id}],
    }
    global_config = {
        CONF_CREATE_UTILITY_METERS: True,
        CONF_UTILITY_METER_TYPES: [DAILY, YEARLY],
        CONF_ENERGY_SENSOR_PRECISION: 2,
    }
    energy_attributes = {ATTR_UNIT_OF_MEASUREMENT: UnitOfEnergy.KILO_WATT_HOUR}
    await set_states(hass, [(energy_sensor_id, 4, energy_attributes)])
    await run_powercalc_setup(hass, group_config, global_config)
    await set_states(hass, [(energy_sensor_id, 6, energy_attributes)])

    registry_ids = {}
    for meter_id in meter_ids:
        assert_entity_state(hass, meter_id, "2.00")
        entry = registry.async_get(meter_id)
        assert entry
        registry_ids[meter_id] = entry.id

    with patch(
        "homeassistant.config.load_yaml_config_file",
        return_value={DOMAIN: {**global_config, CONF_SENSORS: [group_config]}},
    ):
        await hass.services.async_call(DOMAIN, SERVICE_RELOAD, blocking=True)
    await hass.async_block_till_done()

    for meter_id in meter_ids:
        assert_entity_state(hass, meter_id, "2.00")
        entry = registry.async_get(meter_id)
        assert entry
        assert entry.id == registry_ids[meter_id]

    await set_states(hass, [(energy_sensor_id, 7, energy_attributes)])

    for meter_id in meter_ids:
        assert_entity_state(hass, meter_id, "3.00")


@freeze_time("2026-07-01 10:00:00")
@pytest.mark.parametrize(
    "first_group_tariffs", [[], ["peak", "offpeak"]], ids=["shared-general-meter", "distinct-tariff-meters"]
)
async def test_nested_groups_preserve_utility_meters_for_shared_energy_source_on_reload(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    first_group_tariffs: list[str],
) -> None:
    caplog.set_level(logging.ERROR)
    energy_sensor_id = "sensor.plug_energy"
    meter_id = "sensor.plug_energy_daily"
    mock_entities_in_registry(
        hass,
        {
            "sensor.plug_power": {"platform": "shelly"},
            "sensor.plug_other_power": {"platform": "shelly"},
            energy_sensor_id: {"platform": "shelly", "name": "Plug energy"},
        },
    )
    first_group = {
        CONF_CREATE_GROUP: "First group",
        CONF_ENTITIES: [
            {
                CONF_POWER_SENSOR_ID: "sensor.plug_power",
                CONF_ENERGY_SENSOR_ID: energy_sensor_id,
                CONF_UTILITY_METER_TARIFFS: first_group_tariffs,
            },
        ],
    }
    second_group = {
        CONF_CREATE_GROUP: "Second group",
        CONF_ENTITIES: [{CONF_POWER_SENSOR_ID: "sensor.plug_other_power", CONF_ENERGY_SENSOR_ID: energy_sensor_id}],
    }
    root_group = {CONF_CREATE_GROUP: "Shared root", CONF_ENTITIES: [first_group]}
    global_config = {
        CONF_CREATE_UTILITY_METERS: True,
        CONF_UTILITY_METER_TYPES: [DAILY],
        CONF_ENERGY_SENSOR_PRECISION: 2,
    }
    energy_attributes = {ATTR_UNIT_OF_MEASUREMENT: UnitOfEnergy.KILO_WATT_HOUR}
    await run_powercalc_setup(hass, root_group, global_config)
    if first_group_tariffs:
        await set_states(hass, [(energy_sensor_id, 4, energy_attributes)])
        await set_states(hass, [(energy_sensor_id, 6, energy_attributes)])
        assert_entity_state(hass, f"{meter_id}_peak", "2.00")
    else:
        assert_entity_state(hass, meter_id, STATE_UNKNOWN)

    reload_group = {**root_group, CONF_ENTITIES: [first_group, second_group]}
    with patch(
        "homeassistant.config.load_yaml_config_file",
        return_value={DOMAIN: {**global_config, CONF_SENSORS: [reload_group]}},
    ):
        await hass.services.async_call(DOMAIN, SERVICE_RELOAD, blocking=True)
    await hass.async_block_till_done()

    await set_states(hass, [(energy_sensor_id, 6, energy_attributes)])
    await set_states(hass, [(energy_sensor_id, 8, energy_attributes)])

    assert_entity_state(hass, meter_id, "2.00")
    if first_group_tariffs:
        assert_entity_state(hass, f"{meter_id}_peak", "4.00", {"status": COLLECTING})
        assert_entity_state(hass, f"{meter_id}_offpeak", attributes={"status": PAUSED})
    assert not caplog.records


async def test_rounding_digits(hass: HomeAssistant, entity_registry: EntityRegistry) -> None:
    """Test that the rounding digits configuration `energy_sensor_precision` is respected."""
    await create_mocked_virtual_power_sensor_entry(
        hass,
        unique_id="1234",
        extra_config={
            CONF_CREATE_UTILITY_METERS: True,
            CONF_ENERGY_SENSOR_PRECISION: 2,
        },
    )

    await set_states(hass, [("sensor.test_energy", 1, {ATTR_UNIT_OF_MEASUREMENT: UnitOfEnergy.KILO_WATT_HOUR})])
    now = dt_util.utcnow() + timedelta(seconds=10)
    with freeze_time(now):
        await set_states(
            hass,
            [
                (
                    "sensor.test_energy",
                    3,
                    {ATTR_UNIT_OF_MEASUREMENT: UnitOfEnergy.KILO_WATT_HOUR},
                    True,
                ),
            ],
        )
    registry_entry = entity_registry.async_get("sensor.test_energy_daily")
    assert registry_entry
    assert registry_entry.options == {"sensor": {"suggested_display_precision": 2}}

    assert_entity_state(
        hass,
        "sensor.test_energy_daily",
        "2.00",
        attributes={ATTR_UNIT_OF_MEASUREMENT: UnitOfEnergy.KILO_WATT_HOUR},
    )


async def test_utility_meters_not_duplicated_for_shared_energy_sensor(hass: HomeAssistant) -> None:
    """Two power sensors on one device resolve to the same related energy sensor.

    Only one set of utility meters must be created for it, not one set per configured sensor.
    See https://github.com/bramstroker/homeassistant-powercalc/issues/1799
    """
    power_sensor_id = "sensor.test_power"
    power_sensor2_id = "sensor.test2_power"
    energy_sensor_id = "sensor.test_energy"
    device_id = "some_device"
    mock_entities_in_registry(
        hass,
        {
            power_sensor_id: {
                "unique_id": "29742725-6F34-49F2-91DE-589951306E9F",
                "name": "Test power",
                "platform": "sensor",
                "device_id": device_id,
            },
            power_sensor2_id: {
                "unique_id": "A1CBB81F-A958-482B-A10E-1DAA0652796A",
                "name": "Test power2",
                "platform": "sensor",
                "device_id": device_id,
            },
            energy_sensor_id: {
                "unique_id": "4FA9B62F-E957-4366-B7DA-832C1D5F742D",
                "name": "Test energy",
                "platform": "sensor",
                "device_id": device_id,
                "device_class": SensorDeviceClass.ENERGY,
            },
        },
    )

    mock_device(hass, device_id, "foo", "bar")

    await run_powercalc_setup(
        hass,
        [
            {
                CONF_POWER_SENSOR_ID: power_sensor_id,
                CONF_NAME: "Test1",
            },
            {
                CONF_POWER_SENSOR_ID: power_sensor2_id,
                CONF_NAME: "Test2",
            },
        ],
        {
            CONF_CREATE_UTILITY_METERS: True,
        },
    )

    assert sorted(hass.states.async_entity_ids("sensor")) == [
        "sensor.all_standby_energy",
        "sensor.all_standby_energy_daily",
        "sensor.all_standby_energy_monthly",
        "sensor.all_standby_energy_weekly",
        "sensor.all_standby_power",
        "sensor.test_energy_daily",
        "sensor.test_energy_monthly",
        "sensor.test_energy_weekly",
    ]


async def test_net_consumption_option(hass: HomeAssistant) -> None:
    """Test that the net consumption option is respected."""
    with patch("custom_components.powercalc.sensors.utility_meter.VirtualUtilityMeter") as mock_utility_meter:
        await run_powercalc_setup(
            hass,
            {
                CONF_ENTITY_ID: "switch.test",
                CONF_MODE: CalculationStrategy.FIXED,
                CONF_FIXED: {CONF_POWER: 50},
                CONF_CREATE_UTILITY_METERS: True,
                CONF_UTILITY_METER_NET_CONSUMPTION: True,
            },
        )

        _, kwargs = mock_utility_meter.call_args
        assert kwargs["net_consumption"] is True


async def test_entity_id_is_slugified(hass: HomeAssistant, caplog: pytest.LogCaptureFixture) -> None:
    """Test that the entity_id is slugified."""

    caplog.set_level(logging.WARNING)

    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "switch.my_switch",
            CONF_UNIQUE_ID: "1234",
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 50},
            CONF_CREATE_UTILITY_METERS: True,
        },
        {
            CONF_UTILITY_METER_TYPES: [DAILY, QUARTER_HOURLY],
        },
    )

    assert hass.states.get("sensor.my_switch_energy_daily")
    assert hass.states.get("sensor.my_switch_energy_quarter_hourly")

    assert "Detected that custom integration 'powercalc' sets an invalid entity ID" not in caplog.text
