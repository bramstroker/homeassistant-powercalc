"""Sensor health snapshots for opt-in analytics."""

from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import CONF_NAME, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity_registry import EntityRegistry

from custom_components.powercalc.analytics.analytics import ENDPOINT_ANALYTICS, Analytics
from custom_components.powercalc.analytics.health import ProfileDownloadResult, record_profile_download
from custom_components.powercalc.const import (
    CONF_CREATE_COST_SENSOR,
    CONF_CREATE_ENERGY_SENSORS,
    CONF_CREATE_STANDBY_GROUP,
    CONF_DAILY_FIXED_ENERGY,
    CONF_ENABLE_ANALYTICS,
    CONF_ENERGY_PRICE,
    CONF_SENSOR_TYPE,
    CONF_VALUE,
    DOMAIN,
    DUMMY_ENTITY_ID,
    ENTRY_GLOBAL_CONFIG_UNIQUE_ID,
    SensorType,
)
from custom_components.powercalc.measure import MEASURE_STATUS_EVENT
from tests.common import create_mock_config_entry, get_simple_fixed_config, run_powercalc_setup
from tests.ha_test import AiohttpClientMocker, MockConfigEntry


async def test_health_tracks_live_sensors_and_sources(hass: HomeAssistant, entity_registry: EntityRegistry) -> None:
    hass.states.async_set("switch.desk", STATE_ON)
    hass.states.async_set("switch.fan", STATE_UNAVAILABLE)
    hass.states.async_set("switch.lamp", STATE_UNKNOWN)
    hass.states.async_set("sensor.other_integration", STATE_UNAVAILABLE)
    entity_registry.async_get_or_create("switch", "test", "registered", suggested_object_id="registered")
    await run_powercalc_setup(
        hass,
        [
            get_simple_fixed_config("switch.desk"),
            get_simple_fixed_config("switch.fan"),
            get_simple_fixed_config("switch.lamp"),
            get_simple_fixed_config("switch.gone"),
            get_simple_fixed_config("switch.registered"),
            {**get_simple_fixed_config(DUMMY_ENTITY_ID), CONF_NAME: "Constant"},
        ],
        {CONF_CREATE_STANDBY_GROUP: False, CONF_CREATE_ENERGY_SENSORS: False},
    )
    analytics = Analytics(hass)
    hass.states.async_set("sensor.lamp_power", STATE_UNKNOWN)
    payload = await analytics._prepare_payload()  # noqa: SLF001
    counts = payload["counts"]
    assert counts["by_sensor_state"] == {"available": 2, "unavailable": 3, "unknown": 1}
    assert counts["by_source_state"] == {"available": 1, "unavailable": 2, "unknown": 1, "missing": 1}

    assert counts["by_sensor_type_state"] == {
        "virtual_power:available": 2,
        "virtual_power:unavailable": 3,
        "virtual_power:unknown": 1,
    }
    assert counts["by_sensor_source_state"] == {
        "available:available": 1,
        "unavailable:unavailable": 2,
        "unknown:unknown": 1,
        "unavailable:missing": 1,
    }

    hass.states.async_set("switch.gone", STATE_ON)
    await hass.async_block_till_done()
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert payload["counts"]["by_source_state"] == {"available": 2, "unavailable": 2, "unknown": 1}
    assert payload["counts"]["by_sensor_state"]["available"] == 3
    assert payload["counts"]["by_sensor_source_state"]["available:available"] == 2
    assert "unavailable:missing" not in payload["counts"]["by_sensor_source_state"]


async def test_daily_energy_and_cost_sensors_have_distinct_kinds(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {CONF_NAME: "Camera", CONF_DAILY_FIXED_ENERGY: {CONF_VALUE: 0.05}, CONF_CREATE_COST_SENSOR: True},
        {CONF_CREATE_STANDBY_GROUP: False, CONF_ENERGY_PRICE: 0.25},
    )
    counts = (await Analytics(hass)._prepare_payload())["counts"]  # noqa: SLF001
    assert {key.split(":")[0] for key in counts["by_sensor_type_state"]} == {"daily_energy", "virtual_power", "cost"}
    assert not counts["by_sensor_source_state"]


async def test_measure_status_is_counted_as_other_without_a_source(hass: HomeAssistant) -> None:
    await run_powercalc_setup(hass, domain_config={CONF_CREATE_STANDBY_GROUP: False})
    hass.bus.async_fire(MEASURE_STATUS_EVENT, {"app_version": "1.2.3", "state": "running"})
    await hass.async_block_till_done()
    counts = (await Analytics(hass)._prepare_payload())["counts"]  # noqa: SLF001
    assert counts["by_sensor_type_state"] == {"other:available": 1}
    assert not counts["by_sensor_source_state"]


async def test_health_pairs_each_sensor_with_its_own_source(hass: HomeAssistant) -> None:
    hass.states.async_set("switch.desk", STATE_ON)
    hass.states.async_set("switch.fan", STATE_UNAVAILABLE)
    await run_powercalc_setup(
        hass,
        [get_simple_fixed_config("switch.desk"), get_simple_fixed_config("switch.fan")],
        {CONF_CREATE_STANDBY_GROUP: False, CONF_CREATE_ENERGY_SENSORS: False},
    )
    hass.states.async_set("sensor.desk_power", STATE_UNAVAILABLE)
    hass.states.async_set("sensor.fan_power", "0")
    payload = await Analytics(hass)._prepare_payload()  # noqa: SLF001
    assert payload["counts"]["by_sensor_source_state"] == {"unavailable:available": 1, "available:unavailable": 1}


async def test_one_source_outage_affects_power_and_energy(hass: HomeAssistant) -> None:
    hass.states.async_set("switch.desk", STATE_ON)
    await run_powercalc_setup(hass, get_simple_fixed_config("switch.desk"), {CONF_CREATE_STANDBY_GROUP: False})
    analytics = Analytics(hass)
    hass.states.async_set("switch.desk", STATE_UNAVAILABLE)
    await hass.async_block_till_done()
    counts = (await analytics._prepare_payload())["counts"]  # noqa: SLF001
    assert counts["by_sensor_type_state"] == {"virtual_power:unavailable": 1, "energy:unavailable": 1}
    assert counts["by_sensor_source_state"] == {"unavailable:unavailable": 1}

    hass.states.async_set("switch.desk", STATE_ON)
    await hass.async_block_till_done()
    counts = (await analytics._prepare_payload())["counts"]  # noqa: SLF001
    assert counts["by_sensor_source_state"] == {"available:available": 1}
    assert "unavailable" not in counts["by_sensor_state"]


async def test_health_excludes_inactive_entries_and_unloaded_sensors(hass: HomeAssistant) -> None:
    await run_powercalc_setup(hass, domain_config={CONF_CREATE_STANDBY_GROUP: False})
    entry = await create_mock_config_entry(
        hass,
        {
            **get_simple_fixed_config("switch.desk"),
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
        },
    )
    MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_RETRY).add_to_hass(hass)
    MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR).add_to_hass(hass)
    MockConfigEntry(domain=DOMAIN, source=SOURCE_IGNORE).add_to_hass(hass)
    MockConfigEntry(domain=DOMAIN, disabled_by=ConfigEntryDisabler.USER).add_to_hass(hass)
    MockConfigEntry(domain=DOMAIN, unique_id=ENTRY_GLOBAL_CONFIG_UNIQUE_ID).add_to_hass(hass)

    analytics = Analytics(hass)
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert payload["counts"]["by_config_entry_state"] == {"loaded": 1, "setup_retry": 1, "setup_error": 1}
    assert sum(payload["counts"]["by_sensor_state"].values()) == 2

    assert await hass.config_entries.async_unload(entry.entry_id)
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert not payload["counts"]["by_sensor_state"]
    assert not payload["counts"]["by_source_state"]
    assert not payload["counts"]["by_sensor_type_state"]
    assert not payload["counts"]["by_sensor_source_state"]
    assert payload["counts"]["by_config_entry_state"]["not_loaded"] == 1


async def test_only_open_powercalc_repairs_are_counted(hass: HomeAssistant, issue_registry: ir.IssueRegistry) -> None:
    await run_powercalc_setup(hass)
    for domain, issue_id in [(DOMAIN, "one"), (DOMAIN, "two"), (DOMAIN, "ignored"), ("test", "other")]:
        ir.async_create_issue(
            hass,
            domain,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="missing_entity",
            translation_placeholders={"entity_id": "sensor.private"},
        )
    issue_registry.async_ignore(DOMAIN, "ignored", True)
    analytics = Analytics(hass)
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert payload["counts"]["by_repair_type"] == {"missing_entity": 2}
    ir.async_delete_issue(hass, DOMAIN, "one")
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert payload["counts"]["by_repair_type"] == {"missing_entity": 1}


async def test_disabled_analytics_skips_downloads(hass: HomeAssistant) -> None:
    await run_powercalc_setup(hass)
    record_profile_download(hass, ProfileDownloadResult.FAILED)
    payload = await Analytics(hass)._prepare_payload()  # noqa: SLF001
    assert not payload["counts"]["by_profile_download"]


async def test_download_counts_only_acknowledged_on_success(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    await run_powercalc_setup(hass, domain_config={CONF_ENABLE_ANALYTICS: True})
    analytics = Analytics(hass)
    record_profile_download(hass, ProfileDownloadResult.FAILED)
    aioclient_mock.post(ENDPOINT_ANALYTICS, status=500)
    await analytics.send_analytics()
    assert aioclient_mock.mock_calls[-1][2]["counts"]["by_profile_download"] == {"failed": 1}

    async def accept_snapshot(*args: object, **kwargs: object) -> object:
        record_profile_download(hass, ProfileDownloadResult.SUCCESS)
        return SimpleNamespace(status=204)

    with patch.object(analytics.session, "post", side_effect=accept_snapshot) as post:
        await analytics.send_analytics()
    assert post.call_args.kwargs["json"]["counts"]["by_profile_download"] == {"failed": 1}
    payload = await analytics._prepare_payload()  # noqa: SLF001
    assert payload["counts"]["by_profile_download"] == {"success": 1}
