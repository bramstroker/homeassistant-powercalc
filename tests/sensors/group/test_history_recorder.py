"""Integration tests for group history on the standard Recorder API."""

from asyncio import CancelledError, Event
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from unittest.mock import AsyncMock

from freezegun import freeze_time
from homeassistant.components.recorder import Recorder, migration, statistics
from homeassistant.components.recorder.models import StatisticData, StatisticMeanType, StatisticMetaData
from homeassistant.components.sensor import DATA_COMPONENT, SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.const import ATTR_ENTITY_ID, CONF_NAME, STATE_UNAVAILABLE, UnitOfEnergy
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResult, FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import recorder as recorder_helper
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
import pytest
from sqlalchemy.orm import Session

from custom_components.powercalc.config_flow import Step
from custom_components.powercalc.const import (
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_UTILITY_METERS,
    CONF_FORCE_CALCULATE_GROUP_ENERGY,
    CONF_GROUP_ENERGY_ENTITIES,
    CONF_GROUP_ENERGY_UPDATE_INTERVAL,
    CONF_GROUP_HISTORY_IMPORT_ID,
    DOMAIN,
    SERVICE_CALIBRATE_ENERGY,
)
from custom_components.powercalc.flow_helper.flows.group import (
    ARCHIVED_STATISTIC,
    HISTORY_MODE,
    IMPORT_HISTORY,
    SWITCH_TIME,
    GroupConfigFlow,
)
from custom_components.powercalc.sensors.group import custom as custom_group
from custom_components.powercalc.sensors.group.custom import CHECKPOINT_SAVE_DELAY
from custom_components.powercalc.sensors.group.history import (
    HistoryData,
    HistoryMode,
    async_save_history,
    history_store,
)
from tests.common import run_powercalc_setup
from tests.config_flow.common import select_menu_item, submit_form_step
from tests.ha_test import USING_OFFICIAL_PLUGIN, async_fire_time_changed, async_wait_recording_done

TARGET = "sensor.history_test_energy"
SOURCE = "sensor.current_meter"
KWH = UnitOfEnergy.KILO_WATT_HOUR


@pytest.fixture
def mock_recorder_before_hass(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if USING_OFFICIAL_PLUGIN and "recorder_mock" in request.fixturenames:
        request.getfixturevalue("recorder_db_url")
        # The plugin autospecs these annotations, which Python 3.14 evaluates at runtime.
        monkeypatch.setattr(migration, "Recorder", Recorder, raising=False)
        monkeypatch.setattr(recorder_helper, "Session", Session, raising=False)


@pytest.mark.parametrize(
    "mode, preview_total",
    [
        pytest.param("group", 5, id="combine-group-members"),
        pytest.param("replacement", 2, id="deleted-old-meter"),
        pytest.param("recent_replacement", 3, id="new-meter-without-hourly-history"),
    ],
)
async def test_history_group_live_updates_and_hourly_statistics(
    hass: HomeAssistant, recorder_mock: Recorder, mode: str, preview_total: int
) -> None:
    """The sensor and the external statistics each continue from the imported history."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    other = "sensor.other_meter" if mode == "group" else "sensor.archived_meter"

    with freeze_time(cutover) as clock:
        if mode != "recent_replacement":
            _import_source(hass, SOURCE, cutover, [0, 1, 2], KWH)
        if mode == "group":
            _import_source(hass, other, cutover, [0, 2000, 3000], UnitOfEnergy.WATT_HOUR)
            _set_meter(hass, other, 3000, UnitOfEnergy.WATT_HOUR)
        else:
            _import_source(hass, other, cutover, [0, 1, 3], KWH)
            assert hass.states.get(other) is None
        _set_meter(hass, SOURCE, 2.5)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))

        if mode == "group":
            await _create_group(hass, [SOURCE, other])
        else:
            switch = cutover if mode == "recent_replacement" else cutover - timedelta(hours=1)
            await _create_group(hass, [SOURCE], other, switch)
        await hass.async_block_till_done(wait_background_tasks=True)

        opening_delta = 0 if mode == "recent_replacement" else 0.5
        assert _group_value(hass) == preview_total + opening_delta
        statistic_id = _statistic_id(hass)
        assert statistic_id.startswith("powercalc:")
        assert (await _read_hours(hass, recorder_mock, statistic_id, cutover))[-1] == (
            preview_total,
            1 if mode == "replacement" else 2,
        )
        assert not await _read_hours(hass, recorder_mock, statistic_id, cutover, start=cutover)

        clock.move_to(cutover + timedelta(minutes=3))
        _set_meter(hass, SOURCE, 3.5)
        await hass.async_block_till_done()
        assert _group_value(hass) == preview_total + opening_delta + 1

        # A reading at the boundary belongs to the new hour.
        boundary = cutover + timedelta(hours=1)
        clock.move_to(boundary)
        _set_meter(hass, SOURCE, 4)
        await hass.async_block_till_done()
        assert _group_value(hass) == preview_total + opening_delta + 1.5

        clock.move_to(boundary + timedelta(seconds=10))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)
        assert await _read_hours(hass, recorder_mock, statistic_id, boundary, start=cutover) == [
            (preview_total + opening_delta + 1, opening_delta + 1)
        ]


@pytest.mark.parametrize("written", [False, True], ids=["before-recorder-write", "after-recorder-write"])
async def test_history_retries_when_write_is_not_confirmed(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch, written: bool
) -> None:
    """An unconfirmed export leaves the live group usable and can be repeated."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    import_statistics = statistics.async_add_external_statistics

    def interrupt_once(hass: HomeAssistant, metadata: StatisticMetaData, rows: list[StatisticData]) -> None:
        monkeypatch.setattr(statistics, "async_add_external_statistics", import_statistics)
        if written:
            import_statistics(hass, metadata, rows)
            raise HomeAssistantError("Simulated interruption")

    monkeypatch.setattr(statistics, "async_add_external_statistics", interrupt_once)
    with freeze_time(cutover) as clock:
        _import_source(hass, SOURCE, cutover, [0, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))
        entry = await _create_group(hass, [SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)
        await async_wait_recording_done(hass)

        assert _group_value(hass) == 2
        state = hass.states.get(TARGET)
        assert state is not None
        assert state.attributes["history_status"] == "pending"
        statistic_id = _statistic_id(hass)
        assert bool(await _read_hours(hass, recorder_mock, statistic_id, cutover)) == written

        clock.move_to(cutover + timedelta(minutes=5, seconds=10))
        if written:
            assert await hass.config_entries.async_reload(entry.entry_id)
        else:
            async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _statistic_id(hass) == statistic_id
        assert await _read_hours(hass, recorder_mock, statistic_id, cutover) == [(0, 0), (2, 2)]
        state = hass.states.get(TARGET)
        assert state is not None
        assert state.attributes["history_status"] == "ready"


async def test_history_replays_meter_readings_across_hours(hass: HomeAssistant, recorder_mock: Recorder) -> None:
    """Reloads preserve high-water marks and assign retained changes to the right hour."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_source(hass, SOURCE, cutover, [0, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        await async_wait_recording_done(hass)
        entry = await _create_group(hass, [SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)
        statistic_id = _statistic_id(hass)
        assert await hass.config_entries.async_unload(entry.entry_id)

        for minutes, value in [(8, 3), (10, 2.8), (20, 3), (30, 0.25), (61, 1)]:
            clock.move_to(cutover + timedelta(minutes=minutes))
            _set_meter(hass, SOURCE, value)
            await async_wait_recording_done(hass)

        clock.move_to(cutover + timedelta(hours=2, seconds=10))
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _group_value(hass) == 4
        assert _statistic_id(hass) == statistic_id
        assert await _read_hours(hass, recorder_mock, statistic_id, dt_util.utcnow(), start=cutover) == [
            (3.25, 1.25),
            (4, 0.75),
        ]


@pytest.mark.parametrize("has_history", [False, True])
async def test_history_can_be_skipped_after_utility_meter_options(
    hass: HomeAssistant, recorder_mock: Recorder, has_history: bool
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover):
        _set_meter(hass, SOURCE, 2)
        if has_history:
            _import_source(hass, SOURCE, cutover, [0, 2], KWH)
        result = await _start_group_flow(hass, [SOURCE], HistoryMode.GROUP, {CONF_CREATE_UTILITY_METERS: True})
        assert result["step_id"] == Step.UTILITY_METER_OPTIONS
        result = await submit_form_step(hass, result, {})
        if has_history:
            assert result["step_id"] == Step.GROUP_HISTORY_PREVIEW
        else:
            assert result["step_id"] == Step.GROUP_HISTORY
            assert result["errors"] == {"base": "history_no_data"}
        result = await submit_form_step(hass, result, {IMPORT_HISTORY: False})
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert CONF_GROUP_HISTORY_IMPORT_ID not in result["data"]


@pytest.mark.parametrize(
    "members,mode,options,error",
    [
        ([SOURCE], HistoryMode.GROUP, {CONF_CREATE_ENERGY_SENSOR: False}, "history_unavailable"),
        ([SOURCE], HistoryMode.GROUP, {CONF_FORCE_CALCULATE_GROUP_ENERGY: True}, "history_unavailable"),
        ([SOURCE, "sensor.second_meter"], HistoryMode.REPLACEMENT, {}, "history_no_data"),
    ],
)
async def test_history_rejects_incompatible_group_options(
    hass: HomeAssistant, recorder_mock: Recorder, members: list[str], mode: HistoryMode, options: dict, error: str
) -> None:
    await _start_powercalc(hass)
    result = await _start_group_flow(hass, members, mode, options)
    assert result["step_id"] == Step.GROUP_CUSTOM
    assert result["errors"] == {"base": error}


@pytest.mark.parametrize("problem", ["partial-hour", "future", "no-archived-history", "excluded", "measurement"])
async def test_history_rejects_unusable_replacements(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    archived = "sensor.archived_meter"
    with freeze_time(cutover):
        _set_meter(
            hass,
            SOURCE,
            1,
            state_class=SensorStateClass.MEASUREMENT if problem == "measurement" else SensorStateClass.TOTAL,
        )
        _import_source(hass, archived, cutover, [0, 2], KWH)
        switch = cutover - timedelta(hours=1)
        if problem == "partial-hour":
            switch += timedelta(minutes=30)
        elif problem == "future":
            switch = cutover + timedelta(hours=1)
        elif problem == "no-archived-history":
            switch = cutover - timedelta(hours=2)
        elif problem == "excluded":
            monkeypatch.setattr(recorder_mock, "entity_filter", lambda entity_id: entity_id != SOURCE)
        result = await _start_group_flow(hass, [SOURCE], HistoryMode.REPLACEMENT)
        result = await submit_form_step(hass, result, {ARCHIVED_STATISTIC: archived, SWITCH_TIME: switch.isoformat()})
        assert result["step_id"] == Step.GROUP_HISTORY
        assert result["errors"] == {"base": "history_no_data"}


def test_history_rejects_malformed_switch_time() -> None:
    with pytest.raises(HomeAssistantError, match="Invalid switch time"):
        GroupConfigFlow._get_history_period({ARCHIVED_STATISTIC: SOURCE, SWITCH_TIME: "invalid"})  # noqa: SLF001


async def test_history_preview_reports_gaps(hass: HomeAssistant, recorder_mock: Recorder) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    archived = "sensor.archived_meter"
    with freeze_time(cutover):
        _import_source(hass, archived, cutover, [0, None, 2, 3, 4], KWH)
        _import_source(hass, SOURCE, cutover, [1], KWH)
        _set_meter(hass, SOURCE, 1)
        result = await _start_group_flow(hass, [SOURCE], HistoryMode.REPLACEMENT)
        result = await submit_form_step(
            hass, result, {ARCHIVED_STATISTIC: archived, SWITCH_TIME: (cutover - timedelta(hours=2)).isoformat()}
        )
        assert result["step_id"] == Step.GROUP_HISTORY_PREVIEW
        assert result["description_placeholders"]["gaps"] == f"{archived}, {SOURCE}"


async def test_history_checkpoint_failure_can_be_retried(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover):
        _import_source(hass, SOURCE, cutover, [0, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        preview = await _start_group_flow(hass, [SOURCE], HistoryMode.GROUP)
        assert preview["step_id"] == Step.GROUP_HISTORY_PREVIEW
        with monkeypatch.context() as failed_storage:
            failed_storage.setattr(Store, "async_save", AsyncMock())
            preview = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})
        assert preview["errors"] == {"base": "history_unavailable"}
        result = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})
        entry = cast(ConfigFlowResult, result)["result"]
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _group_value(hass) == 2

        store = history_store(hass, entry.data[CONF_GROUP_HISTORY_IMPORT_ID])
        assert await store.async_load() is not None
        await hass.config_entries.async_remove(entry.entry_id)
        assert await store.async_load() is None


async def test_history_calibration_changes_display_and_survives_reload(
    hass: HomeAssistant, recorder_mock: Recorder
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_source(hass, SOURCE, cutover, [0, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        entry = await _create_group(hass, [SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)
        await hass.services.async_call(
            DOMAIN, SERVICE_CALIBRATE_ENERGY, {ATTR_ENTITY_ID: TARGET, "value": "10"}, blocking=True
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _group_value(hass) == 10
        for minute, value, state_class in [
            (1, 100, SensorStateClass.MEASUREMENT),
            (2, -1, SensorStateClass.TOTAL),
            (3, float("nan"), SensorStateClass.TOTAL),
            (4, 3, SensorStateClass.TOTAL),
        ]:
            clock.move_to(cutover + timedelta(minutes=minute))
            _set_meter(hass, SOURCE, value, state_class=state_class)
            await hass.async_block_till_done(wait_background_tasks=True)
        boundary = cutover + timedelta(hours=1)
        clock.move_to(boundary + timedelta(seconds=10))
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _group_value(hass) == 11
        assert await _read_hours(hass, recorder_mock, _statistic_id(hass), boundary, start=cutover) == [(3, 1)]


async def test_history_handles_unavailable_checkpoint(
    hass: HomeAssistant, recorder_mock: Recorder, caplog: pytest.LogCaptureFixture
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover):
        _import_source(hass, SOURCE, cutover, [0, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        entry = await _create_group(hass, [SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await history_store(hass, entry.data[CONF_GROUP_HISTORY_IMPORT_ID]).async_remove()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert "The energy history checkpoint or Recorder is unavailable" in caplog.text
        sensor = hass.data[DATA_COMPONENT].get_entity(TARGET)
        assert isinstance(sensor, custom_group.HistoricalGroupedEnergySensor)
        await sensor.async_calibrate("10")
        assert (state := hass.states.get(TARGET)) is not None
        assert state.state == STATE_UNAVAILABLE


@pytest.mark.parametrize("change_members", [False, True], ids=["purged-recording", "new-members"])
async def test_history_recovers_with_new_baseline(
    hass: HomeAssistant, recorder_mock: Recorder, change_members: bool
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_source(hass, SOURCE, cutover, [0, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        entry = await _create_group(hass, [SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)
        assert await hass.config_entries.async_unload(entry.entry_id)
        member = SOURCE
        if change_members:
            member = "sensor.replacement_meter"
            hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GROUP_ENERGY_ENTITIES: [member]})
            clock.move_to(cutover + timedelta(hours=1))
        else:
            clock.move_to(cutover + timedelta(days=recorder_mock.keep_days, hours=2))
        _set_meter(hass, member, 100)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _group_value(hass) == 2
        clock.tick(timedelta(minutes=1))
        _set_meter(hass, member, 101)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _group_value(hass) == 3


@pytest.mark.parametrize("unload_during_replay", [False, True])
async def test_history_reload_handles_new_readings_and_unload_during_catch_up(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch, unload_during_replay: bool
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_source(hass, SOURCE, cutover, [0, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        entry = await _create_group(hass, [SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)
        started, resume = Event(), Event()

        async def hold_replay(*_: object) -> list[State]:
            started.set()
            await resume.wait()
            return []

        with monkeypatch.context() as replay:
            replay.setattr(custom_group, "async_read_missed_states", hold_replay)
            assert await hass.config_entries.async_reload(entry.entry_id)
            await started.wait()
            clock.move_to(cutover + timedelta(seconds=1))
            _set_meter(hass, SOURCE, 3)
            await hass.async_block_till_done()
            clock.move_to(cutover + timedelta(seconds=2))
            hass.states.async_remove(SOURCE)
            await hass.async_block_till_done()
            if unload_during_replay:
                assert await hass.config_entries.async_unload(entry.entry_id)
        clock.move_to(cutover + timedelta(seconds=3))
        _set_meter(hass, SOURCE, 4)
        if unload_during_replay:
            assert await hass.config_entries.async_setup(entry.entry_id)
        else:
            resume.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _group_value(hass) == 4


async def test_history_checkpoint_is_saved_once_per_delay(
    hass: HomeAssistant, recorder_mock: Recorder, hass_storage: dict[str, Any]
) -> None:
    """Frequent member updates show at once, but only reach disk once per delay and on unload."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_source(hass, SOURCE, cutover, [0, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        entry = await _create_group(hass, [SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=CHECKPOINT_SAVE_DELAY + 1))
        await hass.async_block_till_done(wait_background_tasks=True)
        storage_key = f"{DOMAIN}.group_history.{entry.data[CONF_GROUP_HISTORY_IMPORT_ID]}"

        for seconds, value in [(10, 3), (20, 4)]:
            clock.move_to(cutover + timedelta(seconds=seconds))
            _set_meter(hass, SOURCE, value)
            await hass.async_block_till_done()
            assert _group_value(hass) == value
        assert _saved_total(hass_storage, storage_key) == 2

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=CHECKPOINT_SAVE_DELAY + 1))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _saved_total(hass_storage, storage_key) == 4

        clock.move_to(cutover + timedelta(seconds=30))
        _set_meter(hass, SOURCE, 5)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert _saved_total(hass_storage, storage_key) == 5


async def test_history_unload_reports_failed_checkpoint(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover):
        _import_source(hass, SOURCE, cutover, [0, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        entry = await _create_group(hass, [SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)
        monkeypatch.setattr(custom_group, "async_save_history", AsyncMock(side_effect=HomeAssistantError("disk full")))
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert "Could not save the energy checkpoint" in caplog.text


async def test_history_retries_replay_after_recorder_timeout(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A busy Recorder at startup delays the sensor instead of leaving it unavailable."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_source(hass, SOURCE, cutover, [0, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        entry = await _create_group(hass, [SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)
        read_missed_states = custom_group.async_read_missed_states
        failures = 2

        async def time_out(hass: HomeAssistant, members: set[str], start: datetime, end: datetime) -> list[State]:
            nonlocal failures
            if failures:
                failures -= 1
                raise TimeoutError
            return await read_missed_states(hass, members, start, end)

        monkeypatch.setattr(custom_group, "async_read_missed_states", time_out)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _group_state(hass) == STATE_UNAVAILABLE
        assert "retrying in 30 seconds: TimeoutError" in caplog.text

        clock.tick(timedelta(seconds=31))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)
        assert "retrying in 60 seconds" in caplog.text
        assert _group_state(hass) == STATE_UNAVAILABLE

        clock.tick(timedelta(seconds=61))
        _set_meter(hass, SOURCE, 3)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _group_value(hass) == 3


async def test_history_unload_cancels_pending_replay_retry(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_source(hass, SOURCE, cutover, [0, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        entry = await _create_group(hass, [SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)
        replay = AsyncMock(side_effect=HomeAssistantError("Recorder is busy"))
        monkeypatch.setattr(custom_group, "async_read_missed_states", replay)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert await hass.config_entries.async_unload(entry.entry_id)

        clock.tick(timedelta(minutes=1))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)
        assert replay.await_count == 1


async def test_cancelled_checkpoint_waits_for_storage_write(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = history_store(hass, "energy_checkpoint")
    started, resume = Event(), Event()
    save = store.async_save

    async def hold_save(data: HistoryData) -> None:
        started.set()
        await resume.wait()
        await save(data)

    monkeypatch.setattr(store, "async_save", hold_save)
    data: HistoryData = {
        "unit": KWH,
        "members": [],
        "hour": _next_hour().isoformat(),
        "total": "0",
        "display_offset": "0",
        "readings": {},
        "pending": {},
    }
    checkpoint = hass.async_create_task(async_save_history(store, data))
    await started.wait()
    checkpoint.cancel()
    resume.set()
    with pytest.raises(CancelledError):
        await checkpoint
    assert await store.async_load() == data


async def _start_group_flow(
    hass: HomeAssistant, members: list[str], mode: HistoryMode, options: dict | None = None
) -> FlowResult:
    await async_wait_recording_done(hass)
    result = await select_menu_item(hass, Step.MENU_GROUP, Step.GROUP_CUSTOM)
    return await submit_form_step(
        hass,
        result,
        {CONF_NAME: "History test", CONF_GROUP_ENERGY_ENTITIES: members, HISTORY_MODE: mode, **(options or {})},
    )


async def _start_powercalc(hass: HomeAssistant) -> None:
    await hass.async_start()
    await run_powercalc_setup(hass, {}, {CONF_GROUP_ENERGY_UPDATE_INTERVAL: 0})
    await async_wait_recording_done(hass)


async def _create_group(
    hass: HomeAssistant, members: list[str], archived: str | None = None, switch: datetime | None = None
) -> ConfigEntry:
    result = await _start_group_flow(hass, members, HistoryMode.REPLACEMENT if archived else HistoryMode.GROUP)
    if archived:
        assert switch is not None
        assert result["step_id"] == Step.GROUP_HISTORY
        result = await submit_form_step(hass, result, {ARCHIVED_STATISTIC: archived, SWITCH_TIME: switch.isoformat()})
    assert result["step_id"] == Step.GROUP_HISTORY_PREVIEW
    result = await submit_form_step(hass, result, {IMPORT_HISTORY: True})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    return cast(ConfigFlowResult, result)["result"]


def _next_hour() -> datetime:
    return dt_util.utcnow().replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def _import_source(
    hass: HomeAssistant, source: str, cutoff: datetime, values: list[int | None], unit: UnitOfEnergy
) -> None:
    metadata: StatisticMetaData = {
        "statistic_id": source,
        "unit_class": "energy",
        "unit_of_measurement": unit,
        "source": "recorder",
        "name": None,
        "has_sum": True,
        "mean_type": StatisticMeanType.NONE,
    }
    statistics.async_import_statistics(
        hass,
        metadata,
        [
            {
                "start": cutoff - timedelta(hours=len(values) - index),
                **({"state": value, "sum": value} if value is not None else {"state": 0}),
            }
            for index, value in enumerate(values)
        ],
    )


def _set_meter(
    hass: HomeAssistant,
    entity_id: str,
    value: float,
    unit: UnitOfEnergy = KWH,
    *,
    state_class: SensorStateClass = SensorStateClass.TOTAL_INCREASING,
) -> None:
    hass.states.async_set(
        entity_id,
        str(value),
        {
            "device_class": SensorDeviceClass.ENERGY,
            "state_class": state_class,
            "unit_of_measurement": unit,
        },
    )


def _group_state(hass: HomeAssistant) -> str:
    state = hass.states.get(TARGET)
    assert state is not None
    return state.state


def _group_value(hass: HomeAssistant) -> float:
    state = hass.states.get(TARGET)
    assert state is not None
    return float(state.state)


def _saved_total(hass_storage: dict[str, Any], storage_key: str) -> Decimal:
    return Decimal(hass_storage[storage_key]["data"]["total"])


def _statistic_id(hass: HomeAssistant) -> str:
    state = hass.states.get(TARGET)
    assert state is not None
    return state.attributes["energy_statistic_id"]


async def _read_hours(
    hass: HomeAssistant, recorder_mock: Recorder, statistic_id: str, end: datetime, *, start: datetime | None = None
) -> list[tuple[float | None, float | None]]:
    rows = await recorder_mock.async_add_executor_job(
        statistics.statistics_during_period,
        hass,
        start or end - timedelta(hours=3),
        end,
        {statistic_id},
        "hour",
        None,
        {"sum", "change"},
    )
    return [(row.get("sum"), row.get("change")) for row in rows.get(statistic_id, [])]
