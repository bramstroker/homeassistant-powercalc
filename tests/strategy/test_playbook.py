import gzip
from pathlib import Path
from unittest.mock import patch

from homeassistant.const import (
    ATTR_ENTITY_ID,
    CONF_ENTITY_ID,
    CONF_NAME,
    EVENT_HOMEASSISTANT_STOP,
    STATE_IDLE,
    STATE_OFF,
    STATE_ON,
    STATE_PAUSED,
    STATE_PLAYING,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_registry import EntityRegistry
import pytest

from custom_components.powercalc import CONF_IGNORE_UNAVAILABLE_STATE
from custom_components.powercalc.const import (
    CONF_AUTOSTART,
    CONF_COMPOSITE,
    CONF_CUSTOM_MODEL_DIRECTORY,
    CONF_MULTIPLY_FACTOR,
    CONF_PLAYBOOK,
    CONF_PLAYBOOKS,
    CONF_REPEAT,
    CONF_SENSOR_TYPE,
    CONF_STANDBY_POWER,
    CONF_STATE_TRIGGER,
    DOMAIN,
    DUMMY_ENTITY_ID,
    SERVICE_ACTIVATE_PLAYBOOK,
    SERVICE_GET_ACTIVE_PLAYBOOK,
    SERVICE_STOP_PLAYBOOK,
    SensorType,
)
from custom_components.powercalc.errors import StrategyConfigurationError
from custom_components.powercalc.strategy import profile_data
from custom_components.powercalc.strategy.playbook import PlaybookStrategy
from tests.common import (
    assert_entity_state,
    async_advance_time,
    create_mock_config_entry,
    get_simple_fixed_config,
    get_test_profile_dir,
    run_powercalc_setup,
    set_states,
)

POWER_SENSOR_ID = "sensor.test_power"


async def test_completed_playbook_releases_stop_listener(hass: HomeAssistant) -> None:
    strategy = PlaybookStrategy(hass, {CONF_PLAYBOOKS: {"cycle": "test2.csv"}})
    before = hass.bus.async_listeners().get(EVENT_HOMEASSISTANT_STOP, 0)
    for _ in range(2):
        await strategy.activate_playbook("cycle")
        await async_advance_time(hass, 2.5)
        await async_advance_time(hass, 4.5)
        assert strategy.get_active_playbook() is None
        assert strategy.current_power == 40
        assert hass.bus.async_listeners().get(EVENT_HOMEASSISTANT_STOP, 0) == before


async def test_shutdown_prevents_late_playbook_activation(hass: HomeAssistant) -> None:
    strategy = PlaybookStrategy(hass, {CONF_PLAYBOOKS: {"cycle": "test2.csv"}})
    strategy.shutdown()
    await strategy.activate_playbook("cycle")
    assert strategy.get_active_playbook() is None


async def test_unload_composite_playbook(hass: HomeAssistant, entity_registry: EntityRegistry) -> None:
    await run_powercalc_setup(hass)
    await set_states(hass, [("switch.test", STATE_ON)])
    before = hass.bus.async_listeners().get(EVENT_HOMEASSISTANT_STOP, 0)
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "switch.test",
            CONF_NAME: "Test",
            CONF_COMPOSITE: [{CONF_PLAYBOOK: {CONF_PLAYBOOKS: {"cycle": "test2.csv"}, CONF_REPEAT: True}}],
        },
    )
    await elapse_and_assert_power(hass, 2.5, "20.00")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await elapse_and_assert_power(hass, 2.5, "20.00")
    entity_registry.async_update_entity(POWER_SENSOR_ID, new_entity_id="sensor.renamed_power")
    await hass.async_block_till_done()
    await async_advance_time(hass, 2.5)
    await async_advance_time(hass, 4.5)
    assert_entity_state(hass, "sensor.renamed_power", "40.00")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass.bus.async_listeners().get(EVENT_HOMEASSISTANT_STOP, 0) == before
    await async_advance_time(hass, 5)


async def test_activate_playbook_service(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_NAME: "Test",
            CONF_PLAYBOOK: {
                CONF_PLAYBOOKS: {
                    "playbook1": "test.csv",
                },
            },
        },
    )

    assert_entity_state(hass, "sensor.test_power", "0.00")

    await _activate_playbook(hass, "playbook1")

    await elapse_and_assert_power(hass, 1.5, "20.50")
    await elapse_and_assert_power(hass, 3, "40.00")
    await elapse_and_assert_power(hass, 4.5, "60.00")
    await elapse_and_assert_power(hass, 6.5, "20.20")


async def test_stop_playbook_service(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_NAME: "Test",
            CONF_PLAYBOOK: {
                CONF_PLAYBOOKS: {
                    "playbook1": "test.csv",
                },
            },
        },
    )

    # Calling stop on a non running playbook should not raise an error.
    await _stop_playbook(hass)

    await _activate_playbook(hass, "playbook1")

    await elapse_and_assert_power(hass, 1.5, "20.50")

    await _stop_playbook(hass)

    await elapse_and_assert_power(hass, 3, "20.50")
    await elapse_and_assert_power(hass, 4.5, "20.50")


async def test_get_active_playbook_service(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_NAME: "Test",
            CONF_PLAYBOOK: {
                CONF_PLAYBOOKS: {
                    "playbook1": "test.csv",
                    "playbook2": "test2.csv",
                },
            },
        },
    )

    assert await _get_active_playbook(hass) is None

    await _activate_playbook(hass, "playbook1")

    assert await _get_active_playbook(hass) == "playbook1"

    await _activate_playbook(hass, "playbook2")

    assert await _get_active_playbook(hass) == "playbook2"

    await _stop_playbook(hass)

    assert await _get_active_playbook(hass) is None


@pytest.mark.parametrize("replacement", ["unknown", "missing", "invalid"])
async def test_failed_activation_keeps_playbook_running(hass: HomeAssistant, replacement: str) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_NAME: "Test",
            CONF_PLAYBOOK: {
                CONF_PLAYBOOKS: {
                    "playbook1": "test2.csv",
                    "missing": "missing.csv",
                    "invalid": "invalid.csv",
                },
            },
        },
    )
    await _activate_playbook(hass, "playbook1")
    await elapse_and_assert_power(hass, 2.5, "20.00")

    if replacement == "unknown":
        with pytest.raises(ServiceValidationError) as exc_info:
            await _activate_playbook(hass, replacement)
        assert exc_info.value.translation_domain == DOMAIN
        assert exc_info.value.translation_key == "unknown_playbook"
        assert exc_info.value.translation_placeholders == {"playbook_id": replacement, "entity_id": POWER_SENSOR_ID}
    else:
        with pytest.raises(StrategyConfigurationError):
            await _activate_playbook(hass, replacement)

    assert await _get_active_playbook(hass) == "playbook1"
    assert_entity_state(hass, POWER_SENSOR_ID, "20.00")
    await elapse_and_assert_power(hass, 4.5, "40.00")
    assert await _get_active_playbook(hass) is None


async def test_turn_off_stops_running_playbook(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "switch.test",
            CONF_STANDBY_POWER: 0.5,
            CONF_PLAYBOOK: {
                CONF_PLAYBOOKS: {
                    "playbook1": "test.csv",
                },
            },
        },
    )

    await set_states(hass, [("switch.test", STATE_ON)])
    await _activate_playbook(hass, "playbook1")

    await set_states(hass, [("switch.test", STATE_OFF)])
    await elapse_and_assert_power(hass, 3, "0.50")


async def test_services_raises_error_on_non_playbook_sensor(
    hass: HomeAssistant,
) -> None:
    await run_powercalc_setup(
        hass,
        get_simple_fixed_config("switch.test"),
    )
    await set_states(hass, [("switch.test", STATE_ON)])
    with pytest.raises(ServiceValidationError) as exc_info:
        await _activate_playbook(hass, "playbook1")
    assert exc_info.value.translation_key == "not_a_playbook_sensor"


async def test_stop_service_raises_error_on_non_playbook_sensor(
    hass: HomeAssistant,
) -> None:
    await run_powercalc_setup(
        hass,
        get_simple_fixed_config("switch.test"),
    )
    await set_states(hass, [("switch.test", STATE_ON)])
    with pytest.raises(ServiceValidationError):
        await _stop_playbook(hass)


async def test_get_active_playbook_raises_error_on_non_playbook_sensor(
    hass: HomeAssistant,
) -> None:
    await run_powercalc_setup(
        hass,
        get_simple_fixed_config("switch.test"),
    )
    await set_states(hass, [("switch.test", STATE_ON)])
    with pytest.raises(ServiceValidationError):
        await _get_active_playbook(hass)


async def test_repeat(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_NAME: "Test",
            CONF_PLAYBOOK: {
                CONF_PLAYBOOKS: {
                    "playbook": "test2.csv",
                },
                CONF_REPEAT: True,
            },
        },
    )

    await _activate_playbook(hass, "playbook")

    assert_entity_state(hass, "sensor.test_power", "0.00")

    await elapse_and_assert_power(hass, 2, "20.00")
    await elapse_and_assert_power(hass, 4, "40.00")
    await elapse_and_assert_power(hass, 6, "20.00")
    await elapse_and_assert_power(hass, 8, "40.00")
    await elapse_and_assert_power(hass, 10, "20.00")

    await _stop_playbook(hass)

    await elapse_and_assert_power(hass, 12, "20.00")
    await elapse_and_assert_power(hass, 14, "20.00")


async def test_autostart(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_NAME: "Test",
            CONF_PLAYBOOK: {
                CONF_PLAYBOOKS: {
                    "playbook": "test2.csv",
                },
                CONF_AUTOSTART: "playbook",
            },
        },
    )

    await elapse_and_assert_power(hass, 2, "20.00")
    await elapse_and_assert_power(hass, 4, "40.00")


async def test_exception_when_providing_unknown_playbook(hass: HomeAssistant) -> None:
    strategy = PlaybookStrategy(hass, {CONF_PLAYBOOKS: {"program1": "test.csv"}})
    with pytest.raises(StrategyConfigurationError):
        await strategy.activate_playbook("program2")


async def test_exception_when_providing_unknown_playbook_file(
    hass: HomeAssistant,
) -> None:
    strategy = PlaybookStrategy(hass, {CONF_PLAYBOOKS: {"program1": "unknown.csv"}})
    with pytest.raises(StrategyConfigurationError):
        await strategy.activate_playbook("program1")


async def test_exception_on_invalid_csv(
    hass: HomeAssistant,
) -> None:
    strategy = PlaybookStrategy(hass, {CONF_PLAYBOOKS: {"program1": "invalid.csv"}})
    with pytest.raises(StrategyConfigurationError):
        await strategy.activate_playbook("program1")


@pytest.mark.parametrize(
    "contents",
    ["", "bad,1", "2,bad", "-1,1", "1e300,1", "NaN,1", "1,20\n2,Infinity"],
)
async def test_invalid_steps_do_not_replace_running_playbook(
    hass: HomeAssistant, tmp_path: Path, contents: str
) -> None:
    (tmp_path / "running.csv").write_text("2,20\n4,40\n")
    (tmp_path / "replacement.csv").write_text(contents)
    strategy = PlaybookStrategy(
        hass,
        {CONF_PLAYBOOKS: {"running": "running.csv", "replacement": "replacement.csv"}},
        str(tmp_path),
    )
    await strategy.activate_playbook("running")
    await async_advance_time(hass, 2.5)
    assert strategy.current_power == 20

    with pytest.raises(StrategyConfigurationError, match=r"replacement\.csv"):
        await strategy.activate_playbook("replacement")

    assert strategy.current_power == 20
    await async_advance_time(hass, 4.5)
    assert strategy.current_power == 40


async def test_lazy_load_playbook(hass: HomeAssistant) -> None:
    strategy = PlaybookStrategy(hass, {CONF_PLAYBOOKS: {"program1": "test.csv"}})
    await strategy.activate_playbook("program1")
    await strategy.activate_playbook("program1")


@pytest.mark.parametrize("compressed", [False, True])
async def test_oversized_playbook_is_rejected(hass: HomeAssistant, tmp_path: Path, compressed: bool) -> None:
    path = tmp_path / ("test.csv.gz" if compressed else "test.csv")
    data = b"0,1\n" * 100
    path.write_bytes(gzip.compress(data) if compressed else data)
    strategy = PlaybookStrategy(hass, {CONF_PLAYBOOKS: {"program1": "test.csv"}}, str(tmp_path))

    with patch.object(profile_data, "MAX_UNCOMPRESSED_SIZE", 64):
        with pytest.raises(StrategyConfigurationError, match="uncompressed size limit"):
            await strategy.activate_playbook("program1")
        assert strategy.get_active_playbook() is None

        # A failed load must not leave partial data in the playbook cache.
        valid_data = b"0,2\n60,2\n"
        path.write_bytes(gzip.compress(valid_data) if compressed else valid_data)
        await strategy.activate_playbook("program1")
        await async_advance_time(hass, 1)
        assert await strategy.calculate(State("sensor.test", STATE_ON)) == 2
        await strategy.stop_playbook()


async def test_load_csv_from_subdirectory(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_NAME: "Test",
            CONF_PLAYBOOK: {
                CONF_PLAYBOOKS: {
                    "playbook1": "subdir/test.csv",
                },
            },
        },
    )

    await _activate_playbook(hass, "playbook1")

    await elapse_and_assert_power(hass, 2, "20.00")


async def test_multiply_factor(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_NAME: "Test",
            CONF_PLAYBOOK: {
                CONF_PLAYBOOKS: {
                    "playbook": "test2.csv",
                },
            },
            CONF_MULTIPLY_FACTOR: 3,
        },
    )

    await _activate_playbook(hass, "playbook")

    await elapse_and_assert_power(hass, 2, "60.00")


async def test_source_entity_trigger(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "switch.test",
            CONF_NAME: "Test",
            CONF_PLAYBOOK: {
                CONF_PLAYBOOKS: {
                    "on": "test2.csv",
                },
                CONF_STATE_TRIGGER: {
                    STATE_ON: "on",
                },
            },
        },
    )

    await set_states(hass, [("switch.test", STATE_ON)])
    assert_entity_state(hass, POWER_SENSOR_ID, "0.00")
    await elapse_and_assert_power(hass, 2, "20.00")

    await set_states(hass, [("switch.test", STATE_OFF)])
    await async_advance_time(hass, 60, block=False)

    await set_states(hass, [("switch.test", STATE_ON)])
    assert_entity_state(hass, POWER_SENSOR_ID, "0.00")
    await elapse_and_assert_power(hass, 2, "20.00")


async def test_state_trigger(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "media_player.sonos",
            CONF_NAME: "Test",
            CONF_PLAYBOOK: {
                CONF_PLAYBOOKS: {
                    "off": "states_mapping/off.csv",
                    "idle": "states_mapping/idle.csv",
                    "paused": "states_mapping/paused.csv",
                },
                CONF_STATE_TRIGGER: {
                    STATE_OFF: "off",
                    STATE_IDLE: "idle",
                    STATE_PAUSED: "paused",
                },
            },
        },
    )

    await set_states(hass, [("media_player.sonos", STATE_PAUSED)])
    await elapse_and_assert_power(hass, 2, "2.00")

    await set_states(hass, [("media_player.sonos", STATE_IDLE)])
    await elapse_and_assert_power(hass, 2, "5.00")

    await set_states(hass, [("media_player.sonos", STATE_OFF)])
    await elapse_and_assert_power(hass, 1, "0.10")

    await set_states(hass, [("media_player.sonos", STATE_IDLE)])
    await elapse_and_assert_power(hass, 2, "5.00")

    await set_states(hass, [("media_player.sonos", STATE_OFF)])
    await elapse_and_assert_power(hass, 1, "0.10")

    await set_states(hass, [("media_player.sonos", STATE_PLAYING)])
    assert_entity_state(hass, POWER_SENSOR_ID, "0.00")


async def test_playbook_strategy_from_library_profile(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "vacuum.test",
            CONF_CUSTOM_MODEL_DIRECTORY: get_test_profile_dir("playbook"),
            CONF_IGNORE_UNAVAILABLE_STATE: True,
        },
    )

    await elapse_and_assert_power(hass, 3, "20.00")


async def elapse_and_assert_power(
    hass: HomeAssistant,
    seconds: float,
    expected_power: str,
) -> None:
    await async_advance_time(hass, seconds, block=False)

    assert_entity_state(hass, POWER_SENSOR_ID, expected_power)


async def _activate_playbook(hass: HomeAssistant, playbook_id: str) -> None:
    await hass.services.async_call(
        DOMAIN,
        SERVICE_ACTIVATE_PLAYBOOK,
        {ATTR_ENTITY_ID: POWER_SENSOR_ID, "playbook_id": playbook_id},
        blocking=True,
    )


async def _stop_playbook(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        DOMAIN,
        SERVICE_STOP_PLAYBOOK,
        {ATTR_ENTITY_ID: POWER_SENSOR_ID},
        blocking=True,
    )


async def _get_active_playbook(hass: HomeAssistant) -> str | None:
    result = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_ACTIVE_PLAYBOOK,
        {ATTR_ENTITY_ID: POWER_SENSOR_ID},
        blocking=True,
        return_response=True,
    )

    return result[POWER_SENSOR_ID].get("id")
