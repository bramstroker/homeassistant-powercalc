"""Integration tests for importing group history into the group sensors' own Recorder statistics."""

from asyncio import Event
from datetime import datetime, timedelta
from typing import cast
from unittest.mock import AsyncMock

from freezegun import freeze_time
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder, migration, statistics
from homeassistant.components.recorder.models import StatisticData, StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.tasks import RecorderTask
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.const import (
    CONF_NAME,
    EVENT_RECORDER_5MIN_STATISTICS_GENERATED,
    STATE_UNAVAILABLE,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant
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
    CONF_GROUP_POWER_ENTITIES,
    CONF_GROUP_POWER_UPDATE_INTERVAL,
)
from custom_components.powercalc.flow_helper.flows.group import (
    ARCHIVED_POWER_STATISTIC,
    ARCHIVED_STATISTIC,
    HISTORY_MODE,
    IMPORT_HISTORY,
    SWITCH_TIME,
    GroupConfigFlow,
)
from custom_components.powercalc.sensors.group import history
from custom_components.powercalc.sensors.group.history import HistoryKind, HistoryMode, history_store
from tests.common import run_powercalc_setup
from tests.config_flow.common import select_menu_item, submit_form_step
from tests.ha_test import async_fire_time_changed, async_wait_recording_done, do_adhoc_statistics

ENERGY_TARGET = "sensor.history_test_energy"
POWER_TARGET = "sensor.history_test_power"
SOURCE = "sensor.current_meter"
POWER_SOURCE = "sensor.current_power"
KWH = UnitOfEnergy.KILO_WATT_HOUR

type Rows = list[tuple[float | None, float | None]]


@pytest.fixture
def mock_recorder_before_hass(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if "recorder_mock" in request.fixturenames:
        request.getfixturevalue("recorder_db_url")
        # The plugin autospecs these annotations, which Python 3.14 evaluates at runtime.
        monkeypatch.setattr(migration, "Recorder", Recorder, raising=False)
        monkeypatch.setattr(recorder_helper, "Session", Session, raising=False)


@pytest.mark.parametrize(
    "mode, total, live_value",
    [
        pytest.param("group", 5, 5.5, id="combine-group-members"),
        pytest.param("replacement", 2, 2.5, id="deleted-old-meter"),
        pytest.param("new_meter_first_hour", 3, 3.5, id="new-meter-first-hour-has-consumption"),
        pytest.param("old_baseline", 2, 2.5, id="ignore-baseline-from-before-switch"),
        pytest.param("recent_replacement", 3, 3, id="new-meter-without-hourly-history"),
    ],
)
async def test_history_is_imported_into_the_group_energy_statistics(
    hass: HomeAssistant, recorder_mock: Recorder, mode: str, total: int, live_value: float
) -> None:
    """Keep the imported total in both the group state and Recorder's cumulative statistics."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    other = "sensor.other_meter" if mode == "group" else "sensor.archived_meter"

    with freeze_time(cutover) as clock:
        if mode == "new_meter_first_hour":
            _import_energy(hass, SOURCE, cutover, [1, 2], KWH)
        elif mode == "old_baseline":
            _import_energy(hass, SOURCE, cutover, [0, None, 1, 2], KWH)
        elif mode != "recent_replacement":
            _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        if mode == "group":
            _import_energy(hass, other, cutover, [0, 2000, 3000], UnitOfEnergy.WATT_HOUR)
            _set_meter(hass, other, 3000, UnitOfEnergy.WATT_HOUR)
        else:
            if mode in {"new_meter_first_hour", "old_baseline"}:
                _import_energy(hass, other, cutover - timedelta(hours=2), [0, 1], KWH)
            else:
                _import_energy(hass, other, cutover, [0, 1, 3], KWH)
            assert hass.states.get(other) is None
        _set_meter(hass, SOURCE, 2.5)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))

        if mode == "group":
            entry = await _create_group(hass, energy=[SOURCE, other])
        else:
            hours_before_cutover = {
                "replacement": 1,
                "new_meter_first_hour": 2,
                "old_baseline": 2,
                "recent_replacement": 0,
            }
            switch = cutover - timedelta(hours=hours_before_cutover[mode])
            entry = await _create_group(hass, energy=[SOURCE], archived=other, switch=switch)
        await hass.async_block_till_done(wait_background_tasks=True)

        assert _value(hass, ENERGY_TARGET) == live_value
        rows = await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover)
        assert rows[-1] == (total, total)
        changes = await recorder_mock.async_add_executor_job(
            statistics.statistics_during_period,
            hass,
            cutover - timedelta(hours=4),
            cutover,
            {ENERGY_TARGET},
            "hour",
            {"energy": KWH},
            {"change"},
        )
        assert sum(row.get("change") or 0 for row in changes[ENERGY_TARGET]) == total
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _value(hass, ENERGY_TARGET) == live_value
        assert await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover) == rows


@pytest.mark.parametrize("delay_import", [False, True], ids=["on-create", "after-live-statistics"])
async def test_recorder_continues_the_imported_energy_series(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
    delay_import: bool,
) -> None:
    """Recorder's own first hour continues the imported sums without a jump."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    freezer.move_to(cutover)
    _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
    _set_meter(hass, SOURCE, 2.25)
    await async_wait_recording_done(hass)
    import_started, release_import = Event(), Event()
    import_history = history.async_import_history

    async def delayed_import(*args: object) -> None:
        import_started.set()
        await release_import.wait()
        await import_history(*args)

    freezer.move_to(cutover + timedelta(seconds=1))
    if delay_import:
        monkeypatch.setattr(history, "async_import_history", delayed_import)
    entry = await _create_group(hass, energy=[SOURCE])
    if delay_import:
        await import_started.wait()
    else:
        await hass.async_block_till_done(wait_background_tasks=True)
    for minutes, value in [(10, 2.5), (40, 3.5)]:
        freezer.move_to(cutover + timedelta(minutes=minutes))
        _set_meter(hass, SOURCE, value)
        await hass.async_block_till_done()
    assert _value(hass, ENERGY_TARGET) == 3.5

    freezer.move_to(cutover + timedelta(hours=1, minutes=1))
    for minutes in range(0, 60, 5):
        do_adhoc_statistics(hass, start=cutover + timedelta(minutes=minutes))
    await async_wait_recording_done(hass)
    if delay_import:
        release_import.set()
    else:
        hass.bus.async_fire(EVENT_RECORDER_5MIN_STATISTICS_GENERATED)
    await _wait_for_import(hass)

    rows = await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover + timedelta(hours=1))
    assert rows[-2:] == [(2, 2), (3.5, 3.5)]
    assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is None


async def test_live_energy_adjustment_retries_unconfirmed_write_without_double_counting(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    queue_task = recorder_mock.queue_task

    def queue_duplicate_adjustment(task: RecorderTask) -> None:
        queue_task(task)
        if isinstance(task, history.AlignLiveEnergyStatisticsTask):
            queue_task(task)

    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))
        entry = await _create_group(hass, energy=[SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)

        with monkeypatch.context() as interrupted:
            interrupted.setattr(statistics, "adjust_statistics", lambda *_: False)
            await _compile_first_live_statistics(hass, clock, cutover)
        assert "Recorder could not confirm the live energy adjustment" in caplog.text
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None

        with monkeypatch.context() as duplicates:
            duplicates.setattr(recorder_mock, "queue_task", queue_duplicate_adjustment)
            clock.tick(timedelta(seconds=31))
            async_fire_time_changed(hass, dt_util.utcnow())
            await _wait_for_import(hass)
        rows = await recorder_mock.async_add_executor_job(
            statistics.get_last_short_term_statistics, hass, 1, ENERGY_TARGET, True, {"state", "sum"}
        )
        assert rows[ENERGY_TARGET][0]["sum"] == pytest.approx(2)
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is None


async def test_power_history_sums_member_means_and_replaced_meters(
    hass: HomeAssistant, recorder_mock: Recorder
) -> None:
    """The group power sensor gets the summed hourly means; a replaced meter covers the hours before the switch."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    archived = "sensor.archived_power"
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _import_energy(hass, "sensor.archived_meter", cutover, [0, 1, 1.5], KWH)
        _import_power(hass, archived, cutover, [50, 60, None])
        _import_power(hass, POWER_SOURCE, cutover, [None, 0.2, 0.3], UnitOfPower.KILO_WATT)
        _set_meter(hass, SOURCE, 2)
        _set_power(hass, POWER_SOURCE, 300)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))

        entry = await _create_group(
            hass,
            energy=[SOURCE],
            power=[POWER_SOURCE],
            archived="sensor.archived_meter",
            archived_power=archived,
            switch=cutover - timedelta(hours=1),
        )
        await hass.async_block_till_done(wait_background_tasks=True)

        assert await _read_hours(hass, recorder_mock, POWER_TARGET, "mean", cutover) == [
            (50, None),
            (60, None),
            (300, None),
        ]
        assert await _stored_plan(hass, entry, HistoryKind.POWER) is None


@pytest.mark.parametrize("existing", [[7], [7, 8, 9]], ids=["other-hours", "same-hours"])
async def test_existing_group_statistics_are_left_untouched(
    hass: HomeAssistant, recorder_mock: Recorder, caplog: pytest.LogCaptureFixture, existing: list[float]
) -> None:
    """A reused entity ID keeps its own history instead of getting a second, overlapping one."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _import_energy(hass, ENERGY_TARGET, cutover, existing, KWH)
        _set_meter(hass, SOURCE, 2)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))

        entry = await _create_group(hass, energy=[SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)

        assert "Skipped the energy history import" in caplog.text
        # Starting at the imported total would book it as one jump in the existing statistics.
        assert _value(hass, ENERGY_TARGET) == 0
        rows = await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover)
        assert rows == [(value, value) for value in existing]
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is None


async def test_import_finished_before_a_restart_is_not_repeated(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """If Home Assistant stops between importing and removing the plan, the next start just removes it."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))

        with monkeypatch.context() as interrupted:
            interrupted.setattr(Store, "async_remove", AsyncMock())
            entry = await _create_group(hass, energy=[SOURCE])
            await hass.async_block_till_done(wait_background_tasks=True)
            await _compile_first_live_statistics(hass, clock, cutover)
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None
        imported = await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover)

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert "Skipped" not in caplog.text
        assert await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover) == imported
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is None


@pytest.mark.parametrize(
    "failure, message",
    [
        pytest.param("raises", "Recorder is busy", id="import-raises"),
        pytest.param("ignored", "Recorder could not confirm the history import", id="import-not-confirmed"),
    ],
)
async def test_history_import_is_retried_until_recorder_accepts_it(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
    message: str,
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    import_statistics = statistics.async_import_statistics

    def fail_once(hass: HomeAssistant, metadata: StatisticMetaData, rows: list[StatisticData]) -> None:
        monkeypatch.setattr(statistics, "async_import_statistics", import_statistics)
        if failure == "raises":
            raise HomeAssistantError("Recorder is busy")

    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        await async_wait_recording_done(hass)
        monkeypatch.setattr(statistics, "async_import_statistics", fail_once)
        clock.move_to(cutover + timedelta(seconds=1))

        entry = await _create_group(hass, energy=[SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)
        assert f"retrying in 30 seconds: {message}" in caplog.text
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None

        # A retry may find Recorder still writing the import; the next one then confirms it.
        for delay in (31, 61):
            clock.tick(timedelta(seconds=delay))
            async_fire_time_changed(hass, dt_util.utcnow())
            await _wait_for_import(hass)
        assert (await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover))[-1] == (2, 2)
        await _compile_first_live_statistics(hass, clock, cutover)
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is None


@pytest.mark.parametrize("while_importing", [False, True], ids=["retry-pending", "import-running"])
async def test_unloading_stops_the_import(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch, while_importing: bool
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    started, resume = Event(), Event()
    attempts = 0

    async def blocked_import(*_: object) -> None:
        nonlocal attempts
        attempts += 1
        if not while_importing:
            raise HomeAssistantError("Recorder is busy")
        started.set()
        await resume.wait()

    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        await async_wait_recording_done(hass)
        monkeypatch.setattr("custom_components.powercalc.sensors.group.history.async_import_history", blocked_import)
        clock.move_to(cutover + timedelta(seconds=1))

        entry = await _create_group(hass, energy=[SOURCE])
        if while_importing:
            await started.wait()
        else:
            await hass.async_block_till_done(wait_background_tasks=True)
        assert await hass.config_entries.async_unload(entry.entry_id)

        clock.tick(timedelta(minutes=1))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)
        assert attempts == 1
        # The plan stays until the import succeeds, so a later setup can still import it.
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None


async def test_members_without_energy_history_still_get_power_history(
    hass: HomeAssistant, recorder_mock: Recorder
) -> None:
    """Without energy history the energy sensor starts normally; unrecorded members are reported as gaps."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    unrecorded = "sensor.unrecorded_power"
    with freeze_time(cutover) as clock:
        _import_power(hass, POWER_SOURCE, cutover, [100, 200])
        _set_meter(hass, SOURCE, 2)
        _set_power(hass, POWER_SOURCE, 200)
        hass.states.async_set(unrecorded, "5", {"device_class": SensorDeviceClass.POWER, "unit_of_measurement": "W"})
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))

        result = await _start_group_flow(hass, [SOURCE], [POWER_SOURCE, unrecorded], HistoryMode.GROUP)
        assert result["step_id"] == Step.GROUP_HISTORY_PREVIEW
        placeholders = result["description_placeholders"]
        assert placeholders is not None
        assert placeholders["gaps"] == f"{SOURCE}, {unrecorded}"
        result = await submit_form_step(hass, result, {IMPORT_HISTORY: True})
        await hass.async_block_till_done(wait_background_tasks=True)

        assert _value(hass, ENERGY_TARGET) == 0
        assert await _read_hours(hass, recorder_mock, POWER_TARGET, "mean", cutover) == [(100, None), (200, None)]


@pytest.mark.parametrize("has_history", [False, True])
async def test_history_can_be_skipped_after_utility_meter_options(
    hass: HomeAssistant, recorder_mock: Recorder, has_history: bool
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover):
        _set_meter(hass, SOURCE, 2)
        if has_history:
            _import_energy(hass, SOURCE, cutover, [0, 2], KWH)
        result = await _start_group_flow(hass, [SOURCE], [], HistoryMode.GROUP, {CONF_CREATE_UTILITY_METERS: True})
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
    result = await _start_group_flow(hass, members, [], mode, options)
    assert result["step_id"] == Step.GROUP_CUSTOM
    assert result["errors"] == {"base": error}


@pytest.mark.parametrize(
    "problem, error",
    [
        ("partial-hour", "history_switch_time"),
        ("future", "history_switch_time"),
        ("no-archived-history", "history_no_data"),
        ("measurement", "history_not_cumulative"),
        ("two-power", "history_no_data"),
        ("no-archived-power", "history_no_data"),
    ],
)
async def test_history_rejects_unusable_replacements(
    hass: HomeAssistant, recorder_mock: Recorder, problem: str, error: str
) -> None:
    """Each problem gets its own message, so the user knows what to change."""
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
        _import_energy(hass, archived, cutover, [0, 2], KWH)
        _import_power(hass, "sensor.archived_power", cutover, [10, 20])
        switch = cutover - timedelta(hours=1)
        if problem == "partial-hour":
            switch += timedelta(minutes=30)
        elif problem == "future":
            switch = cutover + timedelta(hours=1)
        elif problem == "no-archived-history":
            switch = cutover - timedelta(hours=2)
        power = []
        if problem == "two-power":
            power = [POWER_SOURCE, "sensor.second_power"]
        elif problem == "no-archived-power":
            power = [POWER_SOURCE]
            _import_power(hass, "sensor.late_power", cutover, [10])
        for entity_id in power:
            _set_power(hass, entity_id, 1)
        user_input = {ARCHIVED_STATISTIC: archived, SWITCH_TIME: switch.isoformat()}
        if problem == "two-power":
            user_input[ARCHIVED_POWER_STATISTIC] = "sensor.archived_power"
        elif problem == "no-archived-power":
            # Its only hour is after the switch, so it adds nothing before it.
            user_input[ARCHIVED_POWER_STATISTIC] = "sensor.late_power"
        result = await _start_group_flow(hass, [SOURCE], power, HistoryMode.REPLACEMENT)
        result = await submit_form_step(hass, result, user_input)
        assert result["step_id"] == Step.GROUP_HISTORY
        assert result["errors"] == {"base": error}


def test_history_rejects_malformed_switch_time() -> None:
    with pytest.raises(HomeAssistantError, match="Invalid switch time"):
        GroupConfigFlow._get_history_period({ARCHIVED_STATISTIC: SOURCE, SWITCH_TIME: "invalid"})  # noqa: SLF001


async def test_history_preview_reports_gaps(hass: HomeAssistant, recorder_mock: Recorder) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    archived = "sensor.archived_meter"
    archived_power = "sensor.archived_power"
    switch = cutover - timedelta(hours=2)
    with freeze_time(cutover):
        _import_energy(hass, archived, cutover, [0, None, 2, 3, 4], KWH)
        _import_energy(hass, SOURCE, cutover, [1], KWH)
        _import_power(hass, archived_power, switch, [5, 5])
        _import_power(hass, POWER_SOURCE, cutover, [None, 5])
        _set_meter(hass, SOURCE, 1)
        _set_power(hass, POWER_SOURCE, 5)
        result = await _start_group_flow(hass, [SOURCE], [POWER_SOURCE], HistoryMode.REPLACEMENT)
        result = await submit_form_step(
            hass,
            result,
            {ARCHIVED_STATISTIC: archived, ARCHIVED_POWER_STATISTIC: archived_power, SWITCH_TIME: switch.isoformat()},
        )
        assert result["step_id"] == Step.GROUP_HISTORY_PREVIEW
        placeholders = result["description_placeholders"]
        assert placeholders is not None
        assert placeholders["gaps"] == f"{archived}, {SOURCE}, {POWER_SOURCE}"


async def test_power_only_history_has_no_energy_total(hass: HomeAssistant, recorder_mock: Recorder) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover):
        _import_power(hass, POWER_SOURCE, cutover, [5, 5])
        _set_power(hass, POWER_SOURCE, 5)
        result = await _start_group_flow(hass, [], [POWER_SOURCE], HistoryMode.GROUP)
        assert result["step_id"] == Step.GROUP_HISTORY_PREVIEW
        placeholders = result["description_placeholders"]
        assert placeholders is not None
        assert placeholders["total"] == "—"


async def test_history_preview_refreshes_completed_hours_before_import(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    switch = cutover - timedelta(hours=3)
    archived_energy = "sensor.archived_meter"
    archived_power = "sensor.archived_power"
    with freeze_time(cutover) as clock:
        _import_energy(hass, archived_energy, switch, [0, 2], KWH)
        _import_power(hass, archived_power, switch, [10, 12])
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _import_power(hass, POWER_SOURCE, cutover, [15, 20, 25])
        _set_meter(hass, SOURCE, 2)
        _set_power(hass, POWER_SOURCE, 25)
        clock.tick(timedelta(seconds=1))

        result = await _start_group_flow(hass, [SOURCE], [POWER_SOURCE], HistoryMode.REPLACEMENT)
        preview = await submit_form_step(
            hass,
            result,
            {
                ARCHIVED_STATISTIC: archived_energy,
                ARCHIVED_POWER_STATISTIC: archived_power,
                SWITCH_TIME: switch.isoformat(),
            },
        )
        assert preview["description_placeholders"]["total"] == "4 kWh"

        clock.tick(timedelta(hours=3))
        new_cutover = cutover + timedelta(hours=3)
        _import_energy(hass, SOURCE, new_cutover, [3, 4, 5], KWH)
        _import_power(hass, POWER_SOURCE, new_cutover, [30, 35, 40])
        _set_meter(hass, SOURCE, 5)
        _set_power(hass, POWER_SOURCE, 40)
        await async_wait_recording_done(hass)

        with monkeypatch.context() as unavailable:
            unavailable.setattr(
                "custom_components.powercalc.flow_helper.flows.group.async_plan_history",
                AsyncMock(side_effect=TimeoutError),
            )
            preview = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})
            assert preview["errors"] == {"base": "history_no_data"}
            assert hass.states.get(ENERGY_TARGET) is None

        preview = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})
        assert preview["step_id"] == Step.GROUP_HISTORY_PREVIEW
        assert preview["description_placeholders"]["total"] == "7 kWh"
        assert hass.states.get(ENERGY_TARGET) is None

        result = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})
        assert result["type"] == FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done(wait_background_tasks=True)

        energy = await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", new_cutover)
        assert energy == [(value, value) for value in (0, 2, 2, 3, 4, 5, 6, 7)]
        power = await _read_hours(hass, recorder_mock, POWER_TARGET, "mean", new_cutover)
        assert power == [(value, None) for value in (10, 12, 15, 20, 25, 30, 35, 40)]
        assert _value(hass, ENERGY_TARGET) == 7


async def test_failed_plan_save_can_be_retried_and_removal_deletes_the_plan(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover):
        _import_energy(hass, SOURCE, cutover, [0, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        preview = await _start_group_flow(hass, [SOURCE], [], HistoryMode.GROUP)
        assert preview["step_id"] == Step.GROUP_HISTORY_PREVIEW
        with monkeypatch.context() as failed_storage:
            failed_storage.setattr(Store, "async_save", AsyncMock())
            preview = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})
        assert preview["errors"] == {"base": "history_unavailable"}

        failing_import = AsyncMock(side_effect=HomeAssistantError("Recorder is busy"))
        monkeypatch.setattr("custom_components.powercalc.sensors.group.history.async_import_history", failing_import)
        result = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})
        entry = cast(ConfigFlowResult, result)["result"]
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _value(hass, ENERGY_TARGET) == 2
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None

        await hass.config_entries.async_remove(entry.entry_id)
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is None


async def test_energy_starts_after_recorder_recovers(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))

        with monkeypatch.context() as unavailable:
            unavailable.setattr(history, "_async_get_statistic_unit", AsyncMock(side_effect=TimeoutError))
            entry = await _create_group(hass, energy=[SOURCE])
            await hass.async_block_till_done(wait_background_tasks=True)

        assert hass.states.get(ENERGY_TARGET).state == STATE_UNAVAILABLE
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None

        _set_meter(hass, SOURCE, 2.5)
        clock.tick(timedelta(seconds=31))
        async_fire_time_changed(hass, dt_util.utcnow())
        await _wait_for_import(hass)

        assert _value(hass, ENERGY_TARGET) == 2.5
        assert (await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover))[-1] == (2, 2)


async def test_pending_history_does_not_block_live_energy_without_recorder(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        _import_power(hass, POWER_SOURCE, cutover, [50, 60, 70])
        _set_power(hass, POWER_SOURCE, 70)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))

        with monkeypatch.context() as disabled:
            disabled.setattr(history, "is_recorder_loaded", lambda _: False)
            entry = await _create_group(hass, energy=[SOURCE], power=[POWER_SOURCE])
            await hass.async_block_till_done(wait_background_tasks=True)

        assert _value(hass, ENERGY_TARGET) == 0
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is None
        assert _value(hass, POWER_TARGET) == 70
        assert await _stored_plan(hass, entry, HistoryKind.POWER) is not None
        _set_meter(hass, SOURCE, 2.5)
        await hass.async_block_till_done()
        assert _value(hass, ENERGY_TARGET) == 0.5

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _value(hass, ENERGY_TARGET) == 0.5
        assert await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover) == []
        power = await _read_hours(hass, recorder_mock, POWER_TARGET, "mean", cutover)
        assert power == [(50, None), (60, None), (70, None)]


async def test_conflict_after_lookup_timeout_does_not_add_energy(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover - timedelta(minutes=5)) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _import_energy(hass, ENERGY_TARGET, cutover, [0, 0, 0], KWH)
        _set_meter(hass, ENERGY_TARGET, 0)
        _set_meter(hass, SOURCE, 2)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))
        do_adhoc_statistics(hass, start=cutover - timedelta(minutes=5))
        await async_wait_recording_done(hass)
        hass.states.async_remove(ENERGY_TARGET)

        with monkeypatch.context() as unavailable:
            unavailable.setattr(history, "_async_get_statistic_unit", AsyncMock(side_effect=TimeoutError))
            entry = await _create_group(hass, energy=[SOURCE])
            await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get(ENERGY_TARGET).state == STATE_UNAVAILABLE

        clock.tick(timedelta(seconds=31))
        async_fire_time_changed(hass, dt_util.utcnow())
        await _wait_for_import(hass)
        assert "Skipped the energy history import" in caplog.text
        assert _value(hass, ENERGY_TARGET) == 0
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is None

        await _compile_first_live_statistics(hass, clock, cutover)
        rows = await recorder_mock.async_add_executor_job(
            statistics.get_last_short_term_statistics, hass, 1, ENERGY_TARGET, True, {"state", "sum"}
        )
        assert rows[ENERGY_TARGET][0]["sum"] == 0


async def test_member_without_a_reading_at_the_cutoff_continues_from_its_last_reading(
    hass: HomeAssistant, recorder_mock: Recorder
) -> None:
    """A member whose last hour was not compiled is measured from its last recorded reading.

    Its first hour also counts, as it does for a replacement meter.
    """
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover - timedelta(hours=1), [0.5, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2.5)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))

        result = await _start_group_flow(hass, [SOURCE], [], HistoryMode.GROUP)
        placeholders = result["description_placeholders"]
        assert placeholders is not None
        assert placeholders["gaps"] == SOURCE
        await submit_form_step(hass, result, {IMPORT_HISTORY: True})
        await hass.async_block_till_done(wait_background_tasks=True)

        assert _value(hass, ENERGY_TARGET) == 2.5
        rows = await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover)
        assert rows[-1] == (2, 2)


async def test_power_history_only_keeps_hours_every_recorded_member_has(
    hass: HomeAssistant, recorder_mock: Recorder
) -> None:
    """An hour with only some members would understate the group's power."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    late = "sensor.late_power"
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _import_power(hass, POWER_SOURCE, cutover, [100, 200, 300])
        _import_power(hass, late, cutover, [5])
        _set_meter(hass, SOURCE, 2)
        _set_power(hass, POWER_SOURCE, 300)
        _set_power(hass, late, 5)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))

        await _create_group(hass, energy=[SOURCE], power=[POWER_SOURCE, late])
        await hass.async_block_till_done(wait_background_tasks=True)

        assert await _read_hours(hass, recorder_mock, POWER_TARGET, "mean", cutover) == [(305, None)]


async def test_energy_alignment_stops_waiting_without_live_statistics(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A group sensor that Recorder never compiles must not keep the importer waiting forever."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    monkeypatch.setattr(history, "MAX_LIVE_STATISTICS_WAITS", 1)
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))
        entry = await _create_group(hass, energy=[SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None

        hass.bus.async_fire(EVENT_RECORDER_5MIN_STATISTICS_GENERATED)
        await _wait_for_import(hass)

        assert "Recorder compiled no live statistics" in caplog.text
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is None


async def test_unexpected_planning_errors_are_logged(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _start_powercalc(hass)
    monkeypatch.setattr(
        "custom_components.powercalc.flow_helper.flows.group.async_plan_history",
        AsyncMock(side_effect=HomeAssistantError("Database is locked")),
    )
    _set_meter(hass, SOURCE, 2)
    result = await _start_group_flow(hass, [SOURCE], [], HistoryMode.GROUP)
    assert result["errors"] == {"base": "history_no_data"}
    assert "Could not read the group history: Database is locked" in caplog.text


async def test_partly_saved_plan_is_removed(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When one part of the plan cannot be saved, the parts already written are removed too."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    monkeypatch.setattr("custom_components.powercalc.flow_helper.flows.group.uuid4", lambda: "partial")
    save = Store.async_save

    async def save_only_energy(store: Store, data: object) -> None:
        if not store.key.endswith(HistoryKind.POWER):
            await save(store, data)

    with freeze_time(cutover):
        _import_energy(hass, SOURCE, cutover, [0, 2], KWH)
        _import_power(hass, POWER_SOURCE, cutover, [5, 5])
        _set_meter(hass, SOURCE, 2)
        _set_power(hass, POWER_SOURCE, 5)
        preview = await _start_group_flow(hass, [SOURCE], [POWER_SOURCE], HistoryMode.GROUP)
        monkeypatch.setattr(Store, "async_save", save_only_energy)
        preview = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})

    assert preview["errors"] == {"base": "history_unavailable"}
    assert await history_store(hass, "partial", HistoryKind.ENERGY).async_load() is None


async def _start_group_flow(
    hass: HomeAssistant, energy: list[str], power: list[str], mode: HistoryMode, options: dict | None = None
) -> FlowResult:
    await async_wait_recording_done(hass)
    result = await select_menu_item(hass, Step.MENU_GROUP, Step.GROUP_CUSTOM)
    members: dict[str, list[str]] = {CONF_GROUP_ENERGY_ENTITIES: energy}
    if power:
        members[CONF_GROUP_POWER_ENTITIES] = power
    return await submit_form_step(
        hass,
        result,
        {CONF_NAME: "History test", **members, HISTORY_MODE: mode, **(options or {})},
    )


async def _start_powercalc(hass: HomeAssistant) -> None:
    await hass.async_start()
    await run_powercalc_setup(hass, {}, {CONF_GROUP_ENERGY_UPDATE_INTERVAL: 0, CONF_GROUP_POWER_UPDATE_INTERVAL: 0})
    await async_wait_recording_done(hass)


async def _create_group(
    hass: HomeAssistant,
    *,
    energy: list[str],
    power: list[str] | None = None,
    archived: str | None = None,
    archived_power: str | None = None,
    switch: datetime | None = None,
) -> ConfigEntry:
    mode = HistoryMode.REPLACEMENT if archived else HistoryMode.GROUP
    result = await _start_group_flow(hass, energy, power or [], mode)
    if archived:
        assert switch is not None
        assert result["step_id"] == Step.GROUP_HISTORY
        user_input = {ARCHIVED_STATISTIC: archived, SWITCH_TIME: switch.isoformat()}
        if archived_power:
            user_input[ARCHIVED_POWER_STATISTIC] = archived_power
        result = await submit_form_step(hass, result, user_input)
    assert result["step_id"] == Step.GROUP_HISTORY_PREVIEW
    result = await submit_form_step(hass, result, {IMPORT_HISTORY: True})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    return cast(ConfigFlowResult, result)["result"]


async def _wait_for_import(hass: HomeAssistant) -> None:
    """The import waits on Recorder and then on storage, so let both settle."""
    for _ in range(3):
        await hass.async_block_till_done(wait_background_tasks=True)
        await async_wait_recording_done(hass)


async def _compile_first_live_statistics(
    hass: HomeAssistant,
    clock: FrozenDateTimeFactory,
    cutover: datetime,
) -> None:
    clock.move_to(cutover + timedelta(minutes=5, seconds=1))
    do_adhoc_statistics(hass, start=cutover)
    await async_wait_recording_done(hass)
    hass.bus.async_fire(EVENT_RECORDER_5MIN_STATISTICS_GENERATED)
    await _wait_for_import(hass)


async def _stored_plan(hass: HomeAssistant, entry: ConfigEntry, kind: HistoryKind) -> object:
    return await history_store(hass, entry.data[CONF_GROUP_HISTORY_IMPORT_ID], kind).async_load()


def _next_hour() -> datetime:
    return dt_util.utcnow().replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def _import_energy(
    hass: HomeAssistant, source: str, cutoff: datetime, values: list[float | None], unit: UnitOfEnergy
) -> None:
    """Import hourly meter totals for the hours before the cutoff; None leaves an hour without a sum."""
    metadata: StatisticMetaData = {
        "statistic_id": source,
        "unit_class": "energy",
        "unit_of_measurement": unit,
        "source": "recorder",
        "name": None,
        "has_sum": True,
        "mean_type": StatisticMeanType.NONE,
    }
    rows: list[StatisticData] = []
    for index, value in enumerate(values):
        start = cutoff - timedelta(hours=len(values) - index)
        if value is None:
            rows.append({"start": start, "state": 0})
        else:
            rows.append({"start": start, "state": value, "sum": value})
    statistics.async_import_statistics(hass, metadata, rows)


def _import_power(
    hass: HomeAssistant, source: str, cutoff: datetime, means: list[float | None], unit: str = UnitOfPower.WATT
) -> None:
    """Import hourly mean power for the hours before the cutoff, including empty samples."""
    metadata: StatisticMetaData = {
        "statistic_id": source,
        "unit_class": "power",
        "unit_of_measurement": unit,
        "source": "recorder",
        "name": None,
        "has_sum": False,
        "mean_type": StatisticMeanType.ARITHMETIC,
    }
    rows: list[StatisticData] = []
    for index, mean in enumerate(means):
        start = cutoff - timedelta(hours=len(means) - index)
        if mean is not None:
            rows.append({"start": start, "mean": mean, "min": mean, "max": mean})
        else:
            rows.append({"start": start})
    statistics.async_import_statistics(hass, metadata, rows)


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
        {"device_class": SensorDeviceClass.ENERGY, "state_class": state_class, "unit_of_measurement": unit},
    )


def _set_power(hass: HomeAssistant, entity_id: str, value: float) -> None:
    hass.states.async_set(
        entity_id,
        str(value),
        {
            "device_class": SensorDeviceClass.POWER,
            "state_class": SensorStateClass.MEASUREMENT,
            "unit_of_measurement": UnitOfPower.WATT,
        },
    )


def _value(hass: HomeAssistant, entity_id: str) -> float:
    state = hass.states.get(entity_id)
    assert state is not None
    return float(state.state)


async def _read_hours(
    hass: HomeAssistant, recorder_mock: Recorder, statistic_id: str, field: str, end: datetime
) -> Rows:
    """Read (state, sum) for energy or (mean, None) for power, for every stored hour before `end`."""
    types = {"state", "sum"} if field == "sum" else {"mean"}
    rows = await recorder_mock.async_add_executor_job(
        statistics.statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        end,
        {statistic_id},
        "hour",
        None,
        types,
    )
    if field == "sum":
        return [(row.get("state"), row.get("sum")) for row in rows.get(statistic_id, [])]
    return [(row.get("mean"), None) for row in rows.get(statistic_id, [])]
