"""Tests for the analytics module."""

from collections.abc import Generator
from datetime import timedelta
from unittest.mock import patch

import aiohttp
from freezegun import freeze_time
from homeassistant.config_entries import SOURCE_IGNORE, SOURCE_INTEGRATION_DISCOVERY
from homeassistant.const import CONF_DEVICE, CONF_ENTITIES, CONF_ENTITY_ID, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_registry import EntityRegistry
from homeassistant.setup import async_setup_component
from homeassistant.util import dt
import pytest

from custom_components.powercalc import (
    CONF_CREATE_STANDBY_GROUP,
    CONF_CREATE_UTILITY_METERS,
    CONF_SENSOR_TYPE,
    CONF_UTILITY_METER_TARIFFS,
    CONF_UTILITY_METER_TYPES,
    DeviceType,
)
from custom_components.powercalc.analytics.analytics import ENDPOINT_ANALYTICS, Analytics
from custom_components.powercalc.const import (
    CONF_CREATE_GROUP,
    CONF_ENABLE_ANALYTICS,
    CONF_GROUP_POWER_ENTITIES,
    CONF_MANUFACTURER,
    CONF_MODEL,
    CONF_POWER_SENSOR_ID,
    CONF_SENSORS,
    DATA_MEASURE_APP_COORDINATOR,
    DOMAIN,
    DOMAIN_CONFIG,
    DUMMY_ENTITY_ID,
    SERVICE_RELOAD,
    CalculationStrategy,
    EntityType,
    GroupType,
    PowerProfileSource,
    SensorType,
)
from custom_components.powercalc.discovery import DiscoveryStats, DiscoveryStatus, get_discovery_manager
from custom_components.powercalc.measure import MeasureAppCoordinator
from tests.common import (
    async_advance_time,
    create_mock_config_entry,
    create_mock_group_entry,
    get_simple_fixed_config,
    mock_devices,
    mock_entities_in_registry,
    run_powercalc_setup,
)
from tests.ha_test import AiohttpClientMocker, MockConfigEntry

MOCK_PAYLOAD = {
    "test": "data",
}


@pytest.fixture
def payload_mock() -> Generator[None]:
    with patch(
        "custom_components.powercalc.analytics.analytics.Analytics._prepare_payload",
        return_value=MOCK_PAYLOAD,
    ):
        yield


@pytest.fixture(autouse=True)
def enable_analytics(hass: HomeAssistant) -> Generator[None]:
    hass.data[DOMAIN] = {DOMAIN_CONFIG: {CONF_ENABLE_ANALYTICS: True}}
    return


async def test_send_analytics_success(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Test the send_analytics method with a successful response."""

    aioclient_mock.post(ENDPOINT_ANALYTICS, json={}, status=204)

    await run_powercalc_setup(
        hass,
        [
            get_simple_fixed_config("switch.test", 50),
            {
                CONF_ENTITY_ID: "light.test",
                CONF_MANUFACTURER: "signify",
                CONF_MODEL: "LCT010",
            },
        ],
        {
            CONF_ENABLE_ANALYTICS: True,
            CONF_CREATE_STANDBY_GROUP: False,
        },
    )

    await async_advance_time(hass, timedelta(minutes=20))

    assert len(aioclient_mock.mock_calls) == 1
    mock_call = aioclient_mock.mock_calls[0]
    posted_json = mock_call[2]
    assert posted_json["language"] == "en"
    assert posted_json["custom_profile_count"] > 50
    assert posted_json["counts"]["by_config_type"] == {"yaml": 2}
    assert posted_json["counts"]["by_sensor_type"] == {SensorType.VIRTUAL_POWER: 2}
    assert posted_json["counts"]["by_manufacturer"] == {"signify": 1}
    assert posted_json["counts"]["by_model"] == {"signify:LCT010": 1}
    assert posted_json["counts"]["by_strategy"] == {CalculationStrategy.FIXED: 1, CalculationStrategy.LUT: 1}
    assert posted_json["counts"]["by_device_type"] == {DeviceType.LIGHT: 1}
    assert posted_json["counts"]["by_source_domain"] == {"light": 1, "switch": 1}
    assert posted_json["counts"]["by_entity_type"] == {EntityType.POWER_SENSOR: 2, EntityType.ENERGY_SENSOR: 2}
    assert posted_json["counts"]["by_power_profile_source"] == {
        PowerProfileSource.MANUAL: 1,
        PowerProfileSource.LIBRARY_BUILTIN: 1,
    }
    assert posted_json["has_measure_app"] is False


async def test_has_measure_app(hass: HomeAssistant) -> None:
    await run_powercalc_setup(hass)
    coordinator: MeasureAppCoordinator = hass.data[DOMAIN][DATA_MEASURE_APP_COORDINATOR]
    coordinator.async_process_event({"app_version": "1.2.3", "state": "idle"})

    analytics = Analytics(hass)
    payload = await analytics._prepare_payload()  # noqa: SLF001

    assert payload["has_measure_app"] is True
    coordinator.async_shutdown()


@pytest.mark.usefixtures("payload_mock")
async def test_install_id_is_stored(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.post(ENDPOINT_ANALYTICS, json={}, status=204)

    analytics = Analytics(hass)
    await analytics.load()

    # Sending analytics without an install_id known should generate a new uuid
    await analytics.send_analytics()
    install_id = analytics.install_id

    # Create fresh analytics instance. install_id should be used from store powercalc.analytics
    analytics = Analytics(hass)
    await analytics.load()
    assert install_id == analytics.install_id


@pytest.mark.usefixtures("payload_mock")
async def test_send_analytics_error_response(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the send_analytics method with an error response."""
    analytics = Analytics(hass)
    aioclient_mock.post(ENDPOINT_ANALYTICS, status=500)

    await analytics.send_analytics()

    assert aioclient_mock.call_count == 1
    assert f"Sending analytics failed with statuscode 500 from {ENDPOINT_ANALYTICS}" in caplog.text


@pytest.mark.usefixtures("payload_mock")
async def test_send_analytics_client_error(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the send_analytics method with a client error."""
    analytics = Analytics(hass)

    aioclient_mock.post(ENDPOINT_ANALYTICS, exc=aiohttp.ClientError("Test error"))

    await analytics.send_analytics()

    assert aioclient_mock.call_count == 1
    assert "Error sending analytics" in caplog.text


@pytest.mark.usefixtures("payload_mock")
async def test_send_analytics_timeout(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the send_analytics method with a timeout error."""
    analytics = Analytics(hass)

    aioclient_mock.post(ENDPOINT_ANALYTICS, exc=TimeoutError("Test timeout"))

    await analytics.send_analytics()

    assert aioclient_mock.call_count == 1
    assert "Timeout sending analytics" in caplog.text


@pytest.mark.usefixtures("payload_mock")
async def test_send_analytics_disabled(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Test that analytics are not sent when analytics_enabled is False."""
    analytics = Analytics(hass)

    hass.data[DOMAIN] = {DOMAIN_CONFIG: {CONF_ENABLE_ANALYTICS: False}}

    await analytics.send_analytics()

    assert aioclient_mock.call_count == 0


async def test_no_duplicate_count_after_entry_reload(hass: HomeAssistant) -> None:
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "light.test",
            CONF_MANUFACTURER: "signify",
            CONF_MODEL: "LCT010",
        },
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.config_entries.async_reload(entry.entry_id)

    analytics = Analytics(hass)
    payload = await analytics._prepare_payload()  # noqa: SLF001

    assert payload["counts"]["by_config_type"] == {"gui": 1}
    assert payload["counts"]["by_manufacturer"] == {"signify": 1}


async def test_no_duplicate_count_after_config_reload(hass: HomeAssistant) -> None:
    yaml_config = {
        DOMAIN: {
            CONF_SENSORS: [
                get_simple_fixed_config("switch.test", 50),
                {
                    CONF_ENTITIES: [
                        get_simple_fixed_config("switch.test2", 50),
                    ],
                },
            ],
            CONF_CREATE_STANDBY_GROUP: False,
        },
    }
    await async_setup_component(hass, DOMAIN, yaml_config)

    with patch("homeassistant.config.load_yaml_config_file", return_value=yaml_config):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_RELOAD,
            blocking=True,
        )

    analytics = Analytics(hass)
    payload = await analytics._prepare_payload()  # noqa: SLF001

    assert payload["counts"]["by_config_type"] == {"yaml": 2}


async def test_group_sizes_follow_loaded_entries(hass: HomeAssistant) -> None:
    members = {CONF_GROUP_POWER_ENTITIES: ["sensor.light_power"]}
    entry = await create_mock_group_entry(hass, "Kitchen", members)
    await create_mock_group_entry(hass, "House", members)
    analytics = Analytics(hass)
    for _ in range(2):
        assert await hass.config_entries.async_reload(entry.entry_id)
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert payload["group_sizes"] == {1: 2}

    await hass.config_entries.async_remove(entry.entry_id)
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert payload["group_sizes"] == {1: 1}
    assert payload["counts"]["by_group_type"][GroupType.CUSTOM] == 1


async def test_group_sizes(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_CREATE_GROUP: "group1",
            CONF_ENTITIES: [
                get_simple_fixed_config("switch.test1", 50),
                get_simple_fixed_config("switch.test2", 75),
                {
                    CONF_CREATE_GROUP: "group2",
                    CONF_ENTITIES: [
                        get_simple_fixed_config("switch.test3", 50),
                        get_simple_fixed_config("switch.test4", 50),
                        get_simple_fixed_config("switch.test5", 50),
                    ],
                },
            ],
        },
    )

    analytics = Analytics(hass)
    payload = await analytics._prepare_payload()  # noqa: SLF001

    type_states = payload["counts"]["by_sensor_type_state"]
    assert any(key.startswith("group_power:") for key in type_states)
    assert any(key.startswith("group_energy:") for key in type_states)
    assert sum(type_states.values()) == sum(payload["counts"]["by_sensor_state"].values())
    assert payload["group_sizes"] == {6: 1, 10: 1}
    assert payload["counts"]["by_group_type"] == {GroupType.CUSTOM: 2, GroupType.STANDBY: 1}
    assert payload["counts"]["by_config_type"] == {"yaml": 7}


async def test_entity_types(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        get_simple_fixed_config("switch.test1", 50),
        {
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: ["daily", "monthly"],
            CONF_UTILITY_METER_TARIFFS: ["peak", "offpeak"],
            CONF_CREATE_STANDBY_GROUP: False,
        },
    )

    analytics = Analytics(hass)
    payload = await analytics._prepare_payload()  # noqa: SLF001

    assert payload["counts"]["by_entity_type"] == {
        EntityType.POWER_SENSOR: 1,
        EntityType.ENERGY_SENSOR: 1,
        EntityType.UTILITY_METER: 4,
        EntityType.TARIFF_SELECT: 2,
    }
    assert payload["counts"]["by_config_type"] == {"yaml": 1}
    type_states = payload["counts"]["by_sensor_type_state"]
    assert sum(value for key, value in type_states.items() if key.startswith("utility_meter:")) == 4
    assert sum(value for key, value in type_states.items() if key.startswith("energy:")) == 1
    assert sum(type_states.values()) == 6
    assert sum(payload["counts"]["by_sensor_source_state"].values()) == 1


async def test_entity_counts_follow_loaded_entry(hass: HomeAssistant) -> None:
    entry = await create_mock_config_entry(
        hass,
        {
            **get_simple_fixed_config("switch.plug"),
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: ["daily", "monthly"],
            CONF_UTILITY_METER_TARIFFS: ["peak", "offpeak"],
        },
    )
    analytics = Analytics(hass)
    assert await hass.config_entries.async_reload(entry.entry_id)
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert payload["counts"]["by_entity_type"] == {
        EntityType.POWER_SENSOR: 1,
        EntityType.ENERGY_SENSOR: 1,
        EntityType.UTILITY_METER: 4,
        EntityType.TARIFF_SELECT: 2,
    }

    await hass.config_entries.async_remove(entry.entry_id)
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert not payload["counts"]["by_entity_type"]


async def test_install_date_from_registry(hass: HomeAssistant, entity_registry: EntityRegistry) -> None:
    await run_powercalc_setup(hass, {}, {CONF_CREATE_STANDBY_GROUP: False})
    analytics = Analytics(hass)
    with freeze_time("2021-01-01"):
        entity_registry.async_get_or_create("sensor", "other", "old_sensor")
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert "install_date" not in payload

    with freeze_time("2022-01-15"):
        entity_registry.async_get_or_create("sensor", DOMAIN, "powercalc_sensor")
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert payload["install_date"] == "2022-01-15T00:00:00Z"


async def test_install_date(hass: HomeAssistant) -> None:
    past_date = dt.parse_date("2023-01-15")
    with freeze_time(past_date):
        await create_mock_config_entry(
            hass,
            {
                CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
                CONF_ENTITY_ID: "light.test",
                CONF_MANUFACTURER: "test",
                CONF_MODEL: "lut_white",
            },
        )

    await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "light.test2",
            CONF_MANUFACTURER: "test",
            CONF_MODEL: "lut_white",
        },
    )

    analytics = Analytics(hass)
    payload = await analytics._prepare_payload()  # noqa: SLF001

    assert payload["install_date"] == "2023-01-15T00:00:00Z"


async def test_standby_group_sensor_is_not_marked_as_yaml(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {},
        {CONF_CREATE_STANDBY_GROUP: True},
    )

    analytics = Analytics(hass)
    payload = await analytics._prepare_payload()  # noqa: SLF001

    assert payload["counts"]["by_config_type"] == {}


async def test_power_profile_sources(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        [
            get_simple_fixed_config("switch.manual", 50),
            {
                CONF_ENTITY_ID: "light.library",
                CONF_MANUFACTURER: "signify",
                CONF_MODEL: "LCT010",
            },
        ],
        {
            CONF_CREATE_STANDBY_GROUP: False,
        },
    )

    analytics = Analytics(hass)
    payload = await analytics._prepare_payload()  # noqa: SLF001

    assert payload["counts"]["by_power_profile_source"] == {
        PowerProfileSource.MANUAL: 1,
        PowerProfileSource.LIBRARY_BUILTIN: 1,
    }


async def test_source_integration_counts(hass: HomeAssistant) -> None:
    mock_entities_in_registry(
        hass,
        {
            "light.lamp": {"platform": "hue"},
            "switch.custom": {"platform": "private_component"},
            "sensor.meter": {"platform": "mqtt"},
        },
    )
    await run_powercalc_setup(
        hass,
        [
            get_simple_fixed_config("switch.custom"),
            get_simple_fixed_config("switch.unregistered"),
            {CONF_POWER_SENSOR_ID: "sensor.meter", CONF_NAME: "Meter"},
        ],
    )
    entry = await create_mock_config_entry(
        hass,
        {
            **get_simple_fixed_config("light.lamp"),
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
        },
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    analytics = Analytics(hass)
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert payload["counts"]["by_source_integration"] == {"hue": 1, "mqtt": 1, "private_component": 1, "unknown": 1}

    await hass.config_entries.async_remove(entry.entry_id)
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert "hue" not in payload["counts"]["by_source_integration"]


async def test_device_source_integration(hass: HomeAssistant) -> None:
    owner = MockConfigEntry(domain="custom_plug")
    owner.add_to_hass(hass)
    mock_devices(
        hass,
        {
            "plug": {"config_entry_id": owner.entry_id},
            "orphan": {"config_entry_id": "missing"},
        },
    )
    for device_id in ["plug", "orphan"]:
        await create_mock_config_entry(
            hass,
            {
                **get_simple_fixed_config(DUMMY_ENTITY_ID),
                CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
                CONF_DEVICE: device_id,
                CONF_NAME: device_id,
            },
        )
    payload = await Analytics(hass)._prepare_payload()  # noqa: SLF001
    assert payload["counts"]["by_source_integration"] == {"custom_plug": 1, "unknown": 1}


async def test_discovery_outcomes_follow_last_scan(hass: HomeAssistant) -> None:
    mock_devices(
        hass,
        {
            "lamp": {"manufacturer": "signify", "model": "LCT010"},
            "unknown": {"manufacturer": "signify", "model": "private_model"},
            "no_model": {},
        },
    )
    mock_entities_in_registry(
        hass,
        {
            "light.lamp": {"device_id": "lamp"},
            "light.unknown": {"device_id": "unknown"},
            "light.no_model": {"device_id": "no_model"},
        },
    )
    await run_powercalc_setup(hass)
    analytics = Analytics(hass)
    manager = get_discovery_manager(hass)
    payload = await analytics._prepare_payload()  # noqa: SLF001
    counts = payload["counts"]
    assert counts["by_discovery_entity"] == {
        "low_priority_integration": 0,
        "no_model_info": 1,
        "no_profile_match": 1,
        "already_known": 0,
        "flows_initiated": 1,
        "errors": 0,
    }
    assert sum(counts["by_discovery_device"].values()) == 3
    assert sum(counts["by_discovery_config_entry"].values()) == 1

    await manager.start_discovery()
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert payload["counts"]["by_discovery_entity"] == {
        **counts["by_discovery_entity"],
        "already_known": 1,
        "flows_initiated": 0,
    }
    await manager.disable()
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert "by_discovery_entity" not in payload["counts"]


async def test_discovery_decisions(hass: HomeAssistant) -> None:
    await run_powercalc_setup(hass)
    await create_mock_config_entry(hass, {}, source=SOURCE_IGNORE, setup=False)
    await create_mock_config_entry(hass, {}, source=SOURCE_INTEGRATION_DISCOVERY, setup=False)
    await create_mock_config_entry(hass, {}, setup=False)
    payload = await Analytics(hass)._prepare_payload()  # noqa: SLF001
    assert payload["counts"]["by_discovery_decision"] == {"accepted": 1, "ignored": 1}


async def test_disabling_mid_scan_drops_discovery_counts(hass: HomeAssistant) -> None:
    await run_powercalc_setup(hass)
    manager = get_discovery_manager(hass)

    async def disable_during_scan(_candidates: object) -> DiscoveryStats:
        await manager.disable()
        return DiscoveryStats()

    with patch.object(manager, "perform_discovery", side_effect=disable_during_scan):
        await manager.start_discovery()
    assert manager.status == DiscoveryStatus.DISABLED
    payload = await Analytics(hass)._prepare_payload()  # noqa: SLF001
    assert "by_discovery_device" not in payload["counts"]
