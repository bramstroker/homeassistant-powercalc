from unittest.mock import patch

from homeassistant.components.diagnostics import REDACTED
from homeassistant.const import CONF_DEVICE, CONF_ENABLED, CONF_ENTITY_ID, CONF_NAME, CONF_TOKEN, CONF_UNIQUE_ID
from homeassistant.core import HomeAssistant

from custom_components.powercalc import CONF_DISCOVERY, CONF_SENSOR_TYPE, SensorType
from custom_components.powercalc.const import (
    CONF_CUSTOM_MODEL_DIRECTORY,
    CONF_FIXED,
    CONF_GROUP_MEMBER_SENSORS,
    CONF_MODE,
    CONF_POWER,
    CONF_SENSORS,
    DOMAIN,
    CalculationStrategy,
)
from custom_components.powercalc.diagnostics import async_get_config_entry_diagnostics
from tests.common import create_mock_config_entry
from tests.ha_test import MockConfigEntry


async def test_diagnostics(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    mock_config_entry.add_to_hass(hass)
    diagnostics_data = await async_get_config_entry_diagnostics(hass, mock_config_entry)
    assert diagnostics_data == {
        "entry": {**mock_config_entry.as_dict(), CONF_UNIQUE_ID: REDACTED, "discovery_keys": REDACTED},
        "config_entry_count_per_type": {
            SensorType.VIRTUAL_POWER: 1,
        },
        "yaml_config": {
            CONF_DISCOVERY: {
                CONF_ENABLED: True,
            },
        },
    }


async def test_group_entities_are_included_in_diagnostics(hass: HomeAssistant) -> None:
    member_entry = await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "light.test",
            CONF_NAME: "Test",
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 50},
        },
    )
    group_entry = await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.GROUP,
            CONF_GROUP_MEMBER_SENSORS: [member_entry.entry_id],
        },
    )

    diagnostics_data = await async_get_config_entry_diagnostics(hass, group_entry)
    assert diagnostics_data == {
        "entry": {**group_entry.as_dict(), CONF_UNIQUE_ID: REDACTED, "discovery_keys": REDACTED},
        "energy_entities": {"sensor.test_energy"},
        "power_entities": {"sensor.test_power"},
        "config_entry_count_per_type": {
            SensorType.VIRTUAL_POWER: 1,
            SensorType.GROUP: 1,
        },
        "yaml_config": {
            CONF_DISCOVERY: {
                CONF_ENABLED: True,
            },
        },
    }


async def test_sensitive_data_is_redacted_without_modifying_configuration(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_DEVICE: "device-id", CONF_ENTITY_ID: "light.test"},
        options={CONF_TOKEN: "private-token"},
        unique_id="device-serial",
    )
    entry.add_to_hass(hass)
    sensor = {CONF_CUSTOM_MODEL_DIRECTORY: "/private/profiles", CONF_POWER: 42}
    yaml = {DOMAIN: {CONF_SENSORS: [sensor]}}
    with patch("custom_components.powercalc.diagnostics.async_integration_yaml_config", return_value=yaml):
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["entry"][CONF_UNIQUE_ID] == REDACTED
    assert diagnostics["entry"]["data"] == {CONF_DEVICE: REDACTED, CONF_ENTITY_ID: "light.test"}
    assert diagnostics["entry"]["options"] == {CONF_TOKEN: REDACTED}
    assert diagnostics["yaml_config"][CONF_SENSORS] == [{CONF_CUSTOM_MODEL_DIRECTORY: REDACTED, CONF_POWER: 42}]
    assert entry.data[CONF_DEVICE] == "device-id"
    assert entry.options[CONF_TOKEN] == "private-token"
    assert sensor[CONF_CUSTOM_MODEL_DIRECTORY] == "/private/profiles"
