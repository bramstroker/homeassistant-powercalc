from datetime import timedelta
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.const import CONF_DEVICE, CONF_ENABLED, CONF_ENTITY_ID, CONF_NAME, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
import homeassistant.helpers.entity_registry as er
from homeassistant.helpers.issue_registry import IssueRegistry
import pytest

from custom_components.powercalc import (
    CONF_DISCOVERY_EXCLUDE_SELF_USAGE_DEPRECATED,
    CONF_FORCE_UPDATE_FREQUENCY_DEPRECATED,
    CONF_GROUP_UPDATE_INTERVAL_DEPRECATED,
    DOMAIN,
    DeviceType,
    async_fix_legacy_profile_config_entry,
    async_migrate_entry,
)
from custom_components.powercalc.config_flow import PowercalcConfigFlow
from custom_components.powercalc.const import (
    CONF_CREATE_ENERGY_SENSOR,
    CONF_DISCOVERY,
    CONF_DISCOVERY_EXCLUDE_DEVICE_TYPES_DEPRECATED,
    CONF_ENABLE_AUTODISCOVERY_DEPRECATED,
    CONF_ENERGY_UPDATE_INTERVAL,
    CONF_EXCLUDE_DEVICE_TYPES,
    CONF_EXCLUDE_SELF_USAGE,
    CONF_FIXED,
    CONF_GROUP_ENERGY_UPDATE_INTERVAL,
    CONF_MANUFACTURER,
    CONF_MODE,
    CONF_MODEL,
    CONF_PLAYBOOK,
    CONF_PLAYBOOKS,
    CONF_POWER,
    CONF_POWER_SENSOR_CATEGORY,
    CONF_POWER_SENSOR_PRECISION,
    CONF_SENSOR_TYPE,
    CONF_STATE,
    CONF_STATE_TRIGGER,
    CONF_STATES_POWER,
    CONF_STATES_TRIGGER,
    DUMMY_ENTITY_ID,
    ENTRY_GLOBAL_CONFIG_UNIQUE_ID,
    CalculationStrategy,
    SensorType,
)
from custom_components.powercalc.power_profile.error import LibraryError
from custom_components.powercalc.power_profile.library import ModelInfo
from tests.common import migrate_legacy_entry, mock_devices, requires_composite_devices, run_powercalc_setup
from tests.ha_test import MockConfigEntry

COMPOSITE_ID = "composite00000000000000000000ab"


async def test_legacy_discovery_config_raises_issue(hass: HomeAssistant, issue_registry: IssueRegistry) -> None:
    await run_powercalc_setup(
        hass,
        {},
        {
            CONF_DISCOVERY_EXCLUDE_SELF_USAGE_DEPRECATED: True,
        },
    )

    assert issue_registry.async_get_issue(DOMAIN, "legacy_discovery_config")


async def test_legacy_update_interval_config_issue_raised(hass: HomeAssistant, issue_registry: IssueRegistry) -> None:
    await run_powercalc_setup(
        hass,
        {},
        {
            CONF_GROUP_UPDATE_INTERVAL_DEPRECATED: 80,
            CONF_FORCE_UPDATE_FREQUENCY_DEPRECATED: timedelta(minutes=15),
        },
    )

    assert issue_registry.async_get_issue(DOMAIN, "legacy_update_interval_config")

    global_config = hass.data[DOMAIN]["config"]
    assert global_config[CONF_GROUP_ENERGY_UPDATE_INTERVAL] == 80
    assert global_config[CONF_ENERGY_UPDATE_INTERVAL] == 900
    assert CONF_GROUP_UPDATE_INTERVAL_DEPRECATED not in global_config
    assert CONF_FORCE_UPDATE_FREQUENCY_DEPRECATED not in global_config


async def test_legacy_update_interval_config_issue_not_raised(
    hass: HomeAssistant,
    issue_registry: IssueRegistry,
) -> None:
    await run_powercalc_setup(hass)

    assert not issue_registry.async_get_issue(DOMAIN, "legacy_update_interval_config")


async def test_migrate_config_entry_playbooks(hass: HomeAssistant) -> None:
    """Test migration of a config entry to version 6"""
    mock_entry = await migrate_legacy_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_MODE: CalculationStrategy.PLAYBOOK,
            CONF_PLAYBOOK: {
                CONF_PLAYBOOKS: {
                    "evening_playbook": "evening_playbook.yaml",
                    "morning_playbook": "morning_playbook.yaml",
                },
            },
        },
        version=5,
    )
    assert mock_entry.data[CONF_PLAYBOOK][CONF_PLAYBOOKS] == [
        {"id": "evening_playbook", "path": "evening_playbook.yaml"},
        {"id": "morning_playbook", "path": "morning_playbook.yaml"},
    ]


async def test_migrate_config_entry_version_4(hass: HomeAssistant) -> None:
    """
    Test that a config entry is migrated from version 3 to version 4.
    """
    entry = await migrate_legacy_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_NAME: "testentry",
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_PLAYBOOK: {
                CONF_STATES_TRIGGER: {
                    "foo": "bar",
                },
            },
        },
        version=3,
    )
    assert entry.data == {
        CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
        CONF_NAME: "testentry",
        CONF_ENTITY_ID: DUMMY_ENTITY_ID,
        CONF_PLAYBOOK: {
            CONF_STATE_TRIGGER: {
                "foo": "bar",
            },
        },
    }


async def test_migrate_config_entry_version_5(hass: HomeAssistant) -> None:
    """
    Test that a config entry is migrated from version 4 to version 5.
    """
    entry = await migrate_legacy_entry(
        hass,
        {
            CONF_DISCOVERY_EXCLUDE_SELF_USAGE_DEPRECATED: True,
            CONF_DISCOVERY_EXCLUDE_DEVICE_TYPES_DEPRECATED: [DeviceType.COVER],
            CONF_ENABLE_AUTODISCOVERY_DEPRECATED: False,
        },
        version=4,
        unique_id=ENTRY_GLOBAL_CONFIG_UNIQUE_ID,
    )
    assert not entry.data
    assert entry.options == {
        CONF_DISCOVERY: {
            CONF_ENABLED: False,
            CONF_EXCLUDE_DEVICE_TYPES: [DeviceType.COVER],
            CONF_EXCLUDE_SELF_USAGE: True,
        },
    }


async def test_migrate_config_entry_states_power(hass: HomeAssistant) -> None:
    """Test migration of states_power from dict to list format (version 6 to 7)."""
    mock_entry = await migrate_legacy_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {
                CONF_STATES_POWER: {
                    "playing": 20,
                    "paused": 5,
                    "idle": 2,
                },
            },
        },
        version=6,
    )
    assert mock_entry.data[CONF_FIXED][CONF_STATES_POWER] == [
        {CONF_STATE: "playing", CONF_POWER: 20},
        {CONF_STATE: "paused", CONF_POWER: 5},
        {CONF_STATE: "idle", CONF_POWER: 2},
    ]


async def test_migrate_config_entry_removes_invalid_power_sensor_category(hass: HomeAssistant) -> None:
    """Test migration removes the no longer valid config entity category from power sensors."""
    mock_entry = await migrate_legacy_entry(
        hass,
        {
            CONF_POWER_SENSOR_CATEGORY: EntityCategory.CONFIG,
        },
        version=7,
    )

    assert CONF_POWER_SENSOR_CATEGORY not in mock_entry.options


async def test_migrate_config_entry_keeps_diagnostic_power_sensor_category(hass: HomeAssistant) -> None:
    """Test migration keeps still valid power sensor categories."""
    mock_entry = await migrate_legacy_entry(
        hass,
        {
            CONF_POWER_SENSOR_CATEGORY: EntityCategory.DIAGNOSTIC,
        },
        version=7,
    )

    assert mock_entry.options[CONF_POWER_SENSOR_CATEGORY] == EntityCategory.DIAGNOSTIC


@requires_composite_devices
@pytest.mark.parametrize("configured_device_id", [None, COMPOSITE_ID], ids=["source_entity", "configured_device"])
async def test_migrate_config_entry_removes_split_helper_device(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    configured_device_id: str | None,
) -> None:
    """Test migration removes a helper-owned split with the 2026.8 API."""
    source_entry = MockConfigEntry(domain="test")
    source_entry.add_to_hass(hass)
    powercalc_entry_data = {
        CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
        CONF_ENTITY_ID: "switch.source_switch",
        CONF_FIXED: {CONF_POWER: 50},
    }
    if configured_device_id is not None:
        powercalc_entry_data[CONF_DEVICE] = configured_device_id
    powercalc_entry = MockConfigEntry(domain=DOMAIN, data=powercalc_entry_data, version=8)
    powercalc_entry.add_to_hass(hass)

    devices = mock_devices(
        hass,
        {
            "source-device": {
                "config_entry_id": source_entry.entry_id,
                "identifiers": {("test", "source")},
                "composite_device_id": COMPOSITE_ID,
            },
            "helper-device": {
                "config_entry_id": powercalc_entry.entry_id,
                "identifiers": {(DOMAIN, "helper")},
                "composite_device_id": COMPOSITE_ID,
            },
        },
    )
    device_registry = dr.async_get(hass)
    source_device = devices["source-device"]
    helper_device = devices["helper-device"]
    helper_entity = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "test_power",
        config_entry=powercalc_entry,
        device_id=helper_device.id,
    )

    await async_migrate_entry(hass, powercalc_entry)

    assert device_registry.async_get(source_device.id)
    assert device_registry.async_get(helper_device.id) is None
    migrated_entity = entity_registry.async_get(helper_entity.entity_id)
    assert migrated_entity
    assert migrated_entity.device_id is None
    assert powercalc_entry.version == PowercalcConfigFlow.VERSION


@requires_composite_devices
async def test_migrate_config_entry_removes_legacy_device_link(hass: HomeAssistant) -> None:
    """Test migration removes the legacy device link on older HA versions."""
    powercalc_entry = MockConfigEntry(domain=DOMAIN, version=8)
    powercalc_entry.add_to_hass(hass)
    device_entry = mock_devices(
        hass,
        {"source-device": {"config_entry_id": powercalc_entry.entry_id, "identifiers": {("test", "source")}}},
    )["source-device"]
    remove_legacy_link = Mock()

    with (
        patch("custom_components.powercalc.migrate.helper_integration.async_remove_helper_devices", None),
        patch(
            "custom_components.powercalc.migrate.helper_integration.async_remove_helper_config_entry_from_source_device",
            remove_legacy_link,
        ),
    ):
        await async_migrate_entry(hass, powercalc_entry)

    remove_legacy_link.assert_called_once_with(
        hass,
        helper_config_entry_id=powercalc_entry.entry_id,
        source_device_id=device_entry.id,
    )


@pytest.mark.parametrize(
    "input_model, migrated_profile, expected_model, expect_update",
    [
        ("33955", ModelInfo("eglo", "900053"), "900053", True),
        ("33955/default", ModelInfo("eglo", "900053"), "900053/default", True),
        ("Totari-Z 380", None, "Totari-Z 380", False),
        ("900053", ModelInfo("eglo", "900053"), "900053", False),
    ],
)
async def test_fix_legacy_library_model_reference(
    hass: HomeAssistant,
    input_model: str,
    migrated_profile: ModelInfo | None,
    expected_model: str,
    expect_update: bool,
) -> None:
    """Test always-on normalization of legacy library model ids."""
    mock_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_MANUFACTURER: "eglo",
            CONF_MODEL: input_model,
        },
        version=PowercalcConfigFlow.VERSION,
    )
    mock_entry.add_to_hass(hass)

    library = Mock()
    library.find_model_migration = AsyncMock(return_value=migrated_profile)
    library.get_profile = AsyncMock(side_effect=LibraryError("not in the mocked library"))

    with (
        patch("custom_components.powercalc.migrate.ProfileLibrary.factory", AsyncMock(return_value=library)),
        patch.object(
            hass.config_entries,
            "async_update_entry",
            wraps=hass.config_entries.async_update_entry,
        ) as mock_update_entry,
    ):
        await async_fix_legacy_profile_config_entry(hass, mock_entry)

    if expect_update:
        mock_update_entry.assert_called_once()
    else:
        mock_update_entry.assert_not_called()

    assert mock_entry.version == PowercalcConfigFlow.VERSION
    assert mock_entry.data[CONF_MODEL] == expected_model


async def test_migrate_settings_to_options(hass: HomeAssistant) -> None:
    definition = {
        CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
        CONF_ENTITY_ID: "switch.desk",
        CONF_FIXED: {CONF_POWER: 12},
        "profile_input": "desk",
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=9,
        data={**definition, CONF_CREATE_ENERGY_SENSOR: True, CONF_POWER_SENSOR_PRECISION: 0},
        options={CONF_CREATE_ENERGY_SENSOR: False, "custom_option": 1},
    )
    entry.add_to_hass(hass)
    for _ in range(2):
        assert await async_migrate_entry(hass, entry)
        assert entry.data == definition
        assert entry.options == {CONF_CREATE_ENERGY_SENSOR: False, CONF_POWER_SENSOR_PRECISION: 0, "custom_option": 1}
        assert entry.version == PowercalcConfigFlow.VERSION
