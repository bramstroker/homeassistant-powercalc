from unittest.mock import patch

from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.components import input_boolean, light
from homeassistant.components.utility_meter.const import DAILY
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_DOMAIN,
    CONF_ENABLED,
    CONF_ENTITY_ID,
    CONF_NAME,
    CONF_UNIQUE_ID,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ConfigValidationError, Unauthorized
from homeassistant.helpers.entity_registry import EntityRegistry
import pytest

from custom_components.powercalc import (
    CONF_DISCOVERY,
    DATA_DISCOVERY_MANAGER,
    DOMAIN_CONFIG,
    DiscoveryManager,
    repair_none_config_entries_issue,
)
from custom_components.powercalc.config_flow import PowercalcConfigFlow
from custom_components.powercalc.const import (
    ATTR_ENTITIES,
    CONF_CREATE_DOMAIN_GROUPS,
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_ENERGY_SENSORS,
    CONF_CREATE_UTILITY_METERS,
    CONF_FIXED,
    CONF_GROUP_MEMBER_SENSORS,
    CONF_GROUP_TYPE,
    CONF_MANUFACTURER,
    CONF_MODE,
    CONF_MODEL,
    CONF_POWER,
    CONF_POWER_TEMPLATE,
    CONF_SENSOR_TYPE,
    CONF_SENSORS,
    CONF_UTILITY_METER_TYPES,
    DOMAIN,
    DUMMY_ENTITY_ID,
    ENTRY_DATA_ENERGY_ENTITY,
    ENTRY_DATA_POWER_ENTITY,
    ENTRY_GLOBAL_CONFIG_UNIQUE_ID,
    SERVICE_CHANGE_GUI_CONFIGURATION,
    SERVICE_RELOAD,
    SERVICE_UPDATE_LIBRARY,
    GroupType,
    SensorType,
)
from custom_components.powercalc.sensor_registry import get_sensor_registry
from tests.common import create_mock_group_entry, mock_device_with_entities, set_states

from .common import (
    assert_entity_state,
    create_mock_config_entry,
    create_mocked_virtual_power_sensor_entry,
    get_simple_fixed_config,
    run_powercalc_setup,
)


async def test_domain_groups(hass: HomeAssistant, entity_registry: EntityRegistry) -> None:
    await set_states(hass, [("input_boolean.test", STATE_OFF)])

    domain_config = {
        CONF_DISCOVERY: {
            CONF_ENABLED: False,
        },
        CONF_CREATE_DOMAIN_GROUPS: [
            input_boolean.DOMAIN,
            light.DOMAIN,  # No light entities were created, so this group should not be created
        ],
    }

    await run_powercalc_setup(
        hass,
        get_simple_fixed_config("input_boolean.test", 100),
        domain_config,
    )

    assert_entity_state(hass, "sensor.all_input_boolean_power", attributes={ATTR_ENTITIES: {"sensor.test_power"}})

    assert_entity_state(hass, "sensor.all_light_power", STATE_UNAVAILABLE)

    entity_entry = entity_registry.async_get("sensor.all_input_boolean_power")
    assert entity_entry
    assert entity_entry.platform == "powercalc"


@pytest.mark.parametrize(
    "service,service_data",
    [
        (SERVICE_CHANGE_GUI_CONFIGURATION, {"field": CONF_CREATE_ENERGY_SENSOR, "value": "1"}),
        (SERVICE_UPDATE_LIBRARY, {}),
        (SERVICE_RELOAD, {}),
    ],
)
async def test_management_services_require_admin(
    hass: HomeAssistant,
    service: str,
    service_data: dict[str, str],
) -> None:
    await run_powercalc_setup(hass)
    await hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
    user = await hass.auth.async_create_user("Non-admin", group_ids=[GROUP_ID_USER])

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            service,
            service_data,
            blocking=True,
            context=Context(user_id=user.id),
        )


async def test_unload_entry(hass: HomeAssistant, entity_registry: EntityRegistry) -> None:
    unique_id = "98493943242"
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_UNIQUE_ID: unique_id,
            CONF_NAME: "testentry",
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_FIXED: {CONF_POWER: 50},
        },
    )

    assert hass.states.get("sensor.testentry_power")
    assert entity_registry.async_get("sensor.testentry_power")

    await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_unknown_strategy_reports_setup_error(hass: HomeAssistant, caplog: pytest.LogCaptureFixture) -> None:
    entry = await create_mock_config_entry(
        hass,
        {CONF_ENTITY_ID: "switch.desk", CONF_MODE: "unknown_strategy"},
        setup=False,
    )
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.error_reason_translation_key == "invalid_sensor_config"
    assert "unknown_strategy" in caplog.text
    assert not entry.error_reason_translation_placeholders


async def test_config_entry_with_energy_disabled_globally(hass: HomeAssistant) -> None:
    await run_powercalc_setup(hass, domain_config={CONF_CREATE_ENERGY_SENSORS: False})
    entry = await create_mock_config_entry(hass, get_simple_fixed_config("switch.desk"))
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.desk_power")
    assert not hass.states.get("sensor.desk_energy")


async def test_global_configuration_does_not_load_inactive_sensors(hass: HomeAssistant) -> None:
    await run_powercalc_setup(hass)
    entry = await create_mock_config_entry(hass, get_simple_fixed_config("switch.desk"), setup=False)
    await create_mock_config_entry(hass, {}, unique_id=ENTRY_GLOBAL_CONFIG_UNIQUE_ID)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert not hass.states.get("sensor.desk_power")


async def test_sensor_registry_survives_global_entry_reload(hass: HomeAssistant) -> None:
    """Global configuration is optional and does not own the other entries' sensors."""
    await run_powercalc_setup(hass, get_simple_fixed_config("light.desk"))
    entry = await create_mock_config_entry(hass, get_simple_fixed_config("light.ceiling"))
    registry = get_sensor_registry(hass)
    expected = {"sensor.desk_power", "sensor.desk_energy", "sensor.ceiling_power", "sensor.ceiling_energy"}
    assert {sensor.entity_id for sensor in registry.get_by_domain("light")} == expected

    global_entry = await create_mock_config_entry(
        hass,
        {CONF_DISCOVERY: {CONF_ENABLED: False}},
        unique_id=ENTRY_GLOBAL_CONFIG_UNIQUE_ID,
    )
    assert await hass.config_entries.async_reload(global_entry.entry_id)
    assert await hass.config_entries.async_unload(global_entry.entry_id)
    assert get_sensor_registry(hass) is registry
    assert {sensor.entity_id for sensor in registry.get_by_domain("light")} == expected

    await hass.config_entries.async_remove(entry.entry_id)
    assert not registry.get_by_source_entity("light.ceiling")
    assert not registry.has_unique_id(entry.unique_id)
    assert registry.get_by_entity_id("sensor.ceiling_power") is None
    assert {sensor.entity_id for sensor in registry.get_by_domain("light")} == {
        "sensor.desk_power",
        "sensor.desk_energy",
    }


async def test_domain_group_after_reload_and_removal(hass: HomeAssistant) -> None:
    """Rebuilding a domain group must only pick up current sensors."""
    await set_states(hass, [("light.desk", STATE_ON)])
    await run_powercalc_setup(hass, get_simple_fixed_config("light.desk"))
    entry = await create_mock_config_entry(hass, get_simple_fixed_config("light.ceiling"))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.config_entries.async_remove(entry.entry_id)

    await create_mock_group_entry(hass, "Lights", {CONF_GROUP_TYPE: GroupType.DOMAIN, CONF_DOMAIN: "light"})
    assert_entity_state(hass, "sensor.lights_power", attributes={ATTR_ENTITIES: {"sensor.desk_power"}})


async def test_domain_group_with_utility_meter(
    hass: HomeAssistant,
) -> None:
    """
    See https://github.com/bramstroker/homeassistant-powercalc/issues/939
    """
    mock_device_with_entities(hass, "light.testb", "signify", "LCA001")

    await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_MANUFACTURER: "signify",
            CONF_MODEL: "LCA001",
            CONF_UNIQUE_ID: "1234",
            CONF_ENTITY_ID: "light.testb",
        },
        setup=False,
    )

    domain_config = {
        CONF_CREATE_DOMAIN_GROUPS: [light.DOMAIN],
        CONF_CREATE_UTILITY_METERS: True,
        CONF_UTILITY_METER_TYPES: [DAILY],
    }

    await run_powercalc_setup(hass, {}, domain_config)

    assert hass.states.get("sensor.all_light_power")
    assert hass.states.get("sensor.all_light_energy")
    assert not hass.states.get("sensor.all_light_energy_2")
    assert hass.states.get("sensor.all_light_energy_daily")


async def test_create_config_entry_without_energy_sensor(
    hass: HomeAssistant,
) -> None:
    """
    See https://github.com/bramstroker/homeassistant-powercalc/issues/1544
    """
    template = "{{ 100 * 20 | float}}"

    entry = await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_NAME: "testentry",
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_FIXED: {CONF_POWER: template, CONF_POWER_TEMPLATE: template},
        },
    )

    new_entry = hass.config_entries.async_get_entry(entry.entry_id)
    assert new_entry.options == {CONF_CREATE_ENERGY_SENSOR: True}
    assert new_entry.data == {
        ENTRY_DATA_ENERGY_ENTITY: "sensor.testentry_energy",
        ENTRY_DATA_POWER_ENTITY: "sensor.testentry_power",
        CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
        CONF_NAME: "testentry",
        CONF_ENTITY_ID: DUMMY_ENTITY_ID,
        CONF_FIXED: {
            CONF_POWER_TEMPLATE: template,
        },
    }
    assert new_entry.version == PowercalcConfigFlow.VERSION


async def test_repair_issue_with_none_sensors(hass: HomeAssistant) -> None:
    """
    Test that none named sensors that were created because of a bug are removed on start up.
    See https://github.com/bramstroker/homeassistant-powercalc/issues/2281
    """
    power_entry = await create_mocked_virtual_power_sensor_entry(hass, "Power")

    none_entries = [
        await create_mock_group_entry(
            hass,
            "None",
            {CONF_GROUP_MEMBER_SENSORS: [power_entry.entry_id]},
            unique_id="None",
            title="None",
        )
        for _ in range(10)
    ]

    for entry in none_entries:
        assert hass.config_entries.async_get_entry(entry.entry_id)
    assert hass.states.get("sensor.none_power")
    assert hass.states.get("sensor.none_energy")

    await repair_none_config_entries_issue(hass)

    for entry in none_entries:
        assert not hass.config_entries.async_get_entry(entry.entry_id)
    assert not hass.states.get("sensor.none_power")
    assert not hass.states.get("sensor.none_energy")


async def test_powercalc_initialized_on_global_config_entry(hass: HomeAssistant) -> None:
    await create_mock_config_entry(
        hass,
        {
            CONF_DISCOVERY: {
                CONF_ENABLED: True,
            },
        },
        unique_id=ENTRY_GLOBAL_CONFIG_UNIQUE_ID,
    )

    assert isinstance(hass.data[DOMAIN][DATA_DISCOVERY_MANAGER], DiscoveryManager)


async def test_reload_invalid_yaml_preserves_sensors(hass: HomeAssistant) -> None:
    await set_states(hass, [("light.desk", STATE_ON)])
    await run_powercalc_setup(hass, get_simple_fixed_config("light.desk", 42))
    await create_mocked_virtual_power_sensor_entry(hass, name="Office")
    assert_entity_state(hass, "sensor.desk_power", "42.00")
    assert_entity_state(hass, "sensor.office_power", "50.00")

    invalid_config = {DOMAIN: {CONF_SENSORS: [{CONF_ENTITY_ID: "invalid"}]}}
    with (
        patch("homeassistant.config.load_yaml_config_file", return_value=invalid_config),
        pytest.raises(ConfigValidationError),
    ):
        await hass.services.async_call(DOMAIN, SERVICE_RELOAD, blocking=True)

    await set_states(hass, [("light.desk", STATE_OFF)])
    assert_entity_state(hass, "sensor.desk_power", "0.00")
    assert_entity_state(hass, "sensor.office_power", "50.00")


async def test_reload_service_yaml_sensors(hass: HomeAssistant) -> None:
    """Test we can use the reload service to apply new yaml sensor configuration."""
    await run_powercalc_setup(hass, [get_simple_fixed_config("light.test"), get_simple_fixed_config("light.old")])

    new_config = {
        DOMAIN: {
            CONF_CREATE_DOMAIN_GROUPS: [light.DOMAIN],
            CONF_SENSORS: [
                {
                    CONF_ENTITY_ID: "light.test",
                    CONF_FIXED: {CONF_POWER: 100},
                },
                {
                    CONF_ENTITY_ID: "light.new",
                    CONF_FIXED: {CONF_POWER: 100},
                },
            ],
        },
    }

    await set_states(hass, [("light.test", STATE_ON)])
    with patch("homeassistant.config.load_yaml_config_file", return_value=new_config):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_RELOAD,
            blocking=True,
        )

        await hass.async_block_till_done()
        assert_entity_state(hass, "sensor.test_power", "100.00")

        assert hass.states.get("sensor.new_power")
        assert_entity_state(
            hass,
            "sensor.all_light_power",
            attributes={ATTR_ENTITIES: {"sensor.test_power", "sensor.new_power"}},
        )


async def test_reload_service_global_configuration(hass: HomeAssistant) -> None:
    """
    Test new global configuration is applied correctly.
    Also verify utility meters are created after setting this to true
    """
    initial_config = {CONF_DISCOVERY: {CONF_ENABLED: True}, CONF_CREATE_UTILITY_METERS: False}
    new_config = {CONF_DISCOVERY: {CONF_ENABLED: False}, CONF_CREATE_UTILITY_METERS: True}

    sensor_config = get_simple_fixed_config("light.test", 50)

    await run_powercalc_setup(hass, sensor_config, initial_config)
    assert not hass.states.get("sensor.test_energy_daily")
    with patch(
        "homeassistant.config.load_yaml_config_file",
        return_value={DOMAIN: {**new_config, CONF_SENSORS: [sensor_config]}},
    ):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_RELOAD,
            blocking=True,
        )

        domain_config = hass.data[DOMAIN][DOMAIN_CONFIG]
        assert not domain_config[CONF_DISCOVERY][CONF_ENABLED]
        assert domain_config[CONF_CREATE_UTILITY_METERS]

        assert hass.states.get("sensor.test_power")
        assert hass.states.get("sensor.test_energy")
        assert hass.states.get("sensor.test_energy_daily")


async def test_reload_service_config_entries(hass: HomeAssistant) -> None:
    """Test config entries are reloaded upon calling reload service."""

    await run_powercalc_setup(hass)

    config_entry = await create_mocked_virtual_power_sensor_entry(hass)

    hass.config_entries.async_update_entry(config_entry, data={**config_entry.data, CONF_FIXED: {CONF_POWER: 100}})

    with patch("homeassistant.config.load_yaml_config_file", return_value={DOMAIN: {}}):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_RELOAD,
            blocking=True,
        )

        await hass.async_block_till_done()

        assert_entity_state(hass, "sensor.test_power", "100.00")


async def test_reload_service_powercalc_removed(hass: HomeAssistant) -> None:
    """
    Test reload when powercalc is removed from configuration.
    Reload service should not give an error and entities must be removed
    """
    await run_powercalc_setup(hass, {CONF_ENTITY_ID: "light.test", CONF_FIXED: {CONF_POWER: 50}})

    with patch("homeassistant.config.load_yaml_config_file", return_value={}):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_RELOAD,
            blocking=True,
        )

        assert not hass.states.get("sensor.test_power")
