"""Integration tests for importing group history into the group sensors' own Recorder statistics."""

from asyncio import Event, Future
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import cast
from unittest.mock import AsyncMock, Mock

from freezegun import freeze_time
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder, migration, statistics
from homeassistant.components.recorder.models import StatisticData, StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.tasks import RecorderTask
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.const import (
    ATTR_FRIENDLY_NAME,
    CONF_NAME,
    EVENT_RECORDER_5MIN_STATISTICS_GENERATED,
    STATE_UNAVAILABLE,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult, FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, recorder as recorder_helper
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from custom_components.powercalc.config_flow import Step
from custom_components.powercalc.const import (
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_UTILITY_METERS,
    CONF_DISABLE_LIBRARY_DOWNLOAD,
    CONF_FORCE_CALCULATE_GROUP_ENERGY,
    CONF_GROUP_ENERGY_ENTITIES,
    CONF_GROUP_ENERGY_START_AT_ZERO,
    CONF_GROUP_ENERGY_UPDATE_INTERVAL,
    CONF_GROUP_HISTORY_BACKFILLED,
    CONF_GROUP_HISTORY_IMPORT_ID,
    CONF_GROUP_POWER_ENTITIES,
)
from custom_components.powercalc.flow_helper.flows import group
from custom_components.powercalc.flow_helper.flows.group import IMPORT_HISTORY
from custom_components.powercalc.sensors.group import history
from custom_components.powercalc.sensors.group.custom import GroupedSensor
from custom_components.powercalc.sensors.group.history import HistoryKind, create_history_store
from tests.common import run_powercalc_setup
from tests.config_flow.common import (
    handle_options_flow_update,
    initialize_options_flow,
    select_menu_item,
    submit_form_step,
)
from tests.ha_test import async_fire_time_changed, async_wait_recording_done, do_adhoc_statistics

ENERGY_TARGET = "sensor.history_test_energy"
POWER_TARGET = "sensor.history_test_power"
SOURCE = "sensor.current_meter"
POWER_SOURCE = "sensor.current_power"
KWH = UnitOfEnergy.KILO_WATT_HOUR
COMPILE_GRACE = history.STATISTICS_COMPILE_GRACE

type Rows = list[tuple[float | None, float | None]]


@pytest.fixture
def mock_recorder_before_hass(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if "recorder_mock" in request.fixturenames:
        request.getfixturevalue("recorder_db_url")
        # The plugin autospecs these annotations, which Python 3.14 evaluates at runtime.
        monkeypatch.setattr(migration, "Recorder", Recorder, raising=False)
        monkeypatch.setattr(recorder_helper, "Session", Session, raising=False)


@pytest.fixture(autouse=True)
def statistics_compiled_on_the_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests import complete hourly statistics themselves, so the cutoff needs no compile grace."""
    monkeypatch.setattr(history, "STATISTICS_COMPILE_GRACE", timedelta(0))


async def test_backfill_existing_group_keeps_live_readings_and_shifts_energy_once(
    hass: HomeAssistant, recorder_mock: Recorder, freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    freezer.move_to(cutover + timedelta(minutes=15))
    _set_meter(hass, SOURCE, 120)
    _set_power(hass, POWER_SOURCE, 40)
    entry = await _create_existing_group(hass)

    freezer.move_to(cutover + timedelta(minutes=21))
    _set_meter(hass, SOURCE, 124)
    _set_power(hass, POWER_SOURCE, 90)
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    freezer.move_to(cutover + timedelta(minutes=26))
    do_adhoc_statistics(hass, start=cutover + timedelta(minutes=20))
    await async_wait_recording_done(hass)

    recorded_end = cutover + timedelta(hours=1)
    freezer.move_to(recorded_end + timedelta(minutes=15))
    _import_energy(hass, SOURCE, recorded_end, [80, 120, 124], KWH)
    _import_power(hass, POWER_SOURCE, recorded_end, [20, 40, 500])
    _import_energy(hass, ENERGY_TARGET, recorded_end, [4], KWH)
    _import_power(hass, POWER_TARGET, recorded_end, [90])
    await async_wait_recording_done(hass)
    preview = await initialize_options_flow(hass, entry, Step.GROUP_HISTORY)
    assert preview["step_id"] == Step.GROUP_HISTORY_PREVIEW
    placeholders = preview["description_placeholders"]
    assert placeholders is not None
    assert placeholders["total"] == "120.000 kWh"
    assert placeholders["end"] == dt_util.as_local(cutover).strftime("%Y-%m-%d %H:%M")
    assert placeholders["sources"].splitlines() == [f"- `{SOURCE}`", f"- `{POWER_SOURCE}`"]

    with monkeypatch.context() as interrupted:
        interrupted.setattr(Store, "async_remove", AsyncMock())
        assert (await _submit_backfill(hass, preview))["type"] == FlowResultType.CREATE_ENTRY
        await _wait_for_import(hass)
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None
        assert await _stored_plan(hass, entry, HistoryKind.POWER) is not None
    existing = await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", recorded_end)
    assert existing == [(-40, 80), (0, 120), (4, 124)]
    assert (await _read_hours(hass, recorder_mock, POWER_TARGET, "mean", recorded_end)) == [
        (20, None),
        (40, None),
        (90, None),
    ]

    assert await hass.config_entries.async_reload(entry.entry_id)
    await _wait_for_import(hass)
    assert await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", recorded_end) == existing
    assert _value(hass, ENERGY_TARGET) == 4
    samples = await recorder_mock.async_add_executor_job(
        statistics.get_last_short_term_statistics, hass, 1, ENERGY_TARGET, True, {"state", "sum"}
    )
    assert samples[ENERGY_TARGET][0]["sum"] == pytest.approx(124)
    assert CONF_GROUP_HISTORY_IMPORT_ID not in entry.data
    assert entry.data[CONF_GROUP_HISTORY_BACKFILLED]
    menu = await hass.config_entries.options.async_init(entry.entry_id, data=None)
    assert Step.GROUP_HISTORY not in menu["menu_options"]

    _set_meter(hass, SOURCE, 125)
    await hass.async_block_till_done()
    assert _value(hass, ENERGY_TARGET) == 5
    await _compile_first_live_statistics(hass, freezer, recorded_end + timedelta(minutes=15))
    samples = await recorder_mock.async_add_executor_job(
        statistics.get_last_short_term_statistics, hass, 1, ENERGY_TARGET, True, {"state", "sum"}
    )
    assert samples[ENERGY_TARGET][0]["sum"] == pytest.approx(125)
    await handle_options_flow_update(
        hass,
        entry,
        Step.GROUP_CUSTOM,
        {CONF_GROUP_ENERGY_ENTITIES: [SOURCE], CONF_GROUP_POWER_ENTITIES: [POWER_SOURCE]},
    )
    assert entry.data[CONF_GROUP_HISTORY_BACKFILLED]
    assert Step.GROUP_HISTORY not in (await hass.config_entries.options.async_init(entry.entry_id))["menu_options"]


@pytest.mark.parametrize(
    "change, warning",
    [
        ("hourly", "already has hourly statistics in the import period"),
        ("short-term", "already had short-term statistics before the import"),
        ("cleared", "no longer has matching Recorder statistics"),
        ("renamed", "changed to sensor.renamed_energy"),
    ],
)
async def test_backfill_rechecks_the_target_before_updating_recorder(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    change: str,
    warning: str,
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    freezer.move_to(cutover + timedelta(minutes=15))
    _set_meter(hass, SOURCE, 2)
    _set_power(hass, POWER_SOURCE, 70)
    entry = await _create_existing_group(hass)
    recorded_end = cutover + timedelta(hours=1)
    freezer.move_to(recorded_end + timedelta(minutes=15))
    _import_energy(hass, SOURCE, cutover, [1, 2], KWH)
    _import_energy(hass, ENERGY_TARGET, recorded_end, [1], KWH)
    await async_wait_recording_done(hass)
    preview = await initialize_options_flow(hass, entry, Step.GROUP_HISTORY)
    assert preview["step_id"] == Step.GROUP_HISTORY_PREVIEW

    target = ENERGY_TARGET
    expected: Rows = [(1, 1)]
    if change == "hourly":
        _import_energy(hass, ENERGY_TARGET, cutover, [7], KWH)
        expected = [(7, 7), (1, 1)]
    elif change == "short-term":
        freezer.move_to(cutover - timedelta(minutes=9))
        _set_meter(hass, ENERGY_TARGET, 7)
        await async_wait_recording_done(hass)
        freezer.move_to(recorded_end + timedelta(minutes=15))
        do_adhoc_statistics(hass, start=cutover - timedelta(minutes=10))
    elif change == "cleared":
        recorder_mock.async_clear_statistics([ENERGY_TARGET])
        expected = []
    else:
        target = "sensor.renamed_energy"
        er.async_get(hass).async_update_entity(ENERGY_TARGET, new_entity_id=target)
    await async_wait_recording_done(hass)
    assert (await _submit_backfill(hass, preview))["type"] == FlowResultType.CREATE_ENTRY
    await _wait_for_import(hass)
    assert warning in caplog.text
    assert await _read_hours(hass, recorder_mock, target, "sum", recorded_end) == expected


async def test_backfill_waits_for_a_new_setup_if_the_group_unloads_during_the_write(
    hass: HomeAssistant, recorder_mock: Recorder, freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    freezer.move_to(cutover + timedelta(minutes=15))
    _set_meter(hass, SOURCE, 2)
    _set_power(hass, POWER_SOURCE, 70)
    entry = await _create_existing_group(hass)
    recorded_end = cutover + timedelta(hours=1)
    freezer.move_to(recorded_end + timedelta(minutes=15))
    _import_energy(hass, SOURCE, cutover, [1, 2], KWH)
    _import_energy(hass, ENERGY_TARGET, recorded_end, [1], KWH)
    await async_wait_recording_done(hass)
    preview = await initialize_options_flow(hass, entry, Step.GROUP_HISTORY)
    assert preview["step_id"] == Step.GROUP_HISTORY_PREVIEW

    pending: Future[history.ImportHistoryTask] = hass.loop.create_future()
    queue_task = recorder_mock.queue_task

    def delay_backfill(task: RecorderTask) -> None:
        if isinstance(task, history.ImportHistoryTask):
            pending.set_result(task)
        else:
            queue_task(task)

    with monkeypatch.context() as delayed:
        delayed.setattr(recorder_mock, "queue_task", delay_backfill)
        assert (await _submit_backfill(hass, preview))["type"] == FlowResultType.CREATE_ENTRY
        task = await pending
        assert await hass.config_entries.async_unload(entry.entry_id)

    queue_task(task)
    await _wait_for_import(hass)
    assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None
    expected = [(-1, 1), (0, 2), (1, 3)]
    assert await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", recorded_end) == expected

    assert await hass.config_entries.async_setup(entry.entry_id)
    await _wait_for_import(hass)
    assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is None
    assert await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", recorded_end) == expected


async def test_backfill_rolls_back_the_energy_shift_if_inserting_history_fails(
    hass: HomeAssistant, recorder_mock: Recorder, freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    freezer.move_to(cutover + timedelta(minutes=15))
    _set_meter(hass, SOURCE, 2)
    _set_power(hass, POWER_SOURCE, 70)
    entry = await _create_existing_group(hass)
    recorded_end = cutover + timedelta(hours=1)
    freezer.move_to(recorded_end + timedelta(minutes=15))
    _import_energy(hass, SOURCE, cutover, [1, 2], KWH)
    _import_energy(hass, ENERGY_TARGET, recorded_end, [1], KWH)
    await async_wait_recording_done(hass)
    preview = await initialize_options_flow(hass, entry, Step.GROUP_HISTORY)
    assert preview["step_id"] == Step.GROUP_HISTORY_PREVIEW

    def failed_insert(*_: object) -> None:
        raise OperationalError("INSERT", None, OSError("Database locked"))

    with monkeypatch.context() as locked:
        locked.setattr(history.Statistics, "from_stats", failed_insert)
        assert (await _submit_backfill(hass, preview))["type"] == FlowResultType.CREATE_ENTRY
        await _wait_for_import(hass)
        assert await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", recorded_end) == [(1, 1)]
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None

    freezer.tick(timedelta(seconds=31))
    async_fire_time_changed(hass, dt_util.utcnow())
    await _wait_for_import(hass)
    assert await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", recorded_end) == [(-1, 1), (0, 2), (1, 3)]


@pytest.mark.parametrize("change_during_save", [False, True], ids=["before-confirming", "while-saving"])
async def test_backfill_cannot_confirm_a_stale_options_preview(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
    change_during_save: bool,
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    freezer.move_to(cutover + timedelta(minutes=15))
    _set_meter(hass, SOURCE, 2)
    _set_power(hass, POWER_SOURCE, 70)
    entry = await _create_existing_group(hass)
    empty = await initialize_options_flow(hass, entry, Step.GROUP_HISTORY)
    assert empty["errors"] == {"base": "history_no_existing_statistics"}
    cancelled = await hass.config_entries.options.async_configure(empty["flow_id"], {IMPORT_HISTORY: False})
    assert cancelled["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_GROUP_HISTORY_BACKFILLED not in entry.data

    recorded_end = cutover + timedelta(hours=1)
    freezer.move_to(recorded_end + timedelta(minutes=15))
    _import_energy(hass, SOURCE, cutover, [1, 2], KWH)
    _import_energy(hass, ENERGY_TARGET, recorded_end, [1], KWH)
    await async_wait_recording_done(hass)
    preview = await initialize_options_flow(hass, entry, Step.GROUP_HISTORY)
    assert preview["step_id"] == Step.GROUP_HISTORY_PREVIEW

    def change_group() -> None:
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GROUP_ENERGY_UPDATE_INTERVAL: 180})

    async def save_then_change_group(hass: HomeAssistant, import_id: str, plan: history.HistoryPlan) -> None:
        await history.async_save_plan(hass, import_id, plan)
        assert await create_history_store(hass, import_id, HistoryKind.ENERGY).async_load() is not None
        change_group()

    monkeypatch.setattr(group, "uuid4", lambda: "stale")
    if change_during_save:
        monkeypatch.setattr(group, "async_save_plan", save_then_change_group)
    else:
        change_group()
        await hass.async_block_till_done()

    result = await _submit_backfill(hass, preview)
    assert result["errors"] == {"base": "history_group_changed"}
    assert CONF_GROUP_HISTORY_IMPORT_ID not in entry.data
    assert CONF_GROUP_HISTORY_BACKFILLED not in entry.data
    assert await create_history_store(hass, "stale", HistoryKind.ENERGY).async_load() is None


async def test_backfill_rechecks_eligibility_when_the_options_menu_is_stale(
    hass: HomeAssistant, recorder_mock: Recorder
) -> None:
    await _start_powercalc(hass)
    _set_meter(hass, SOURCE, 2)
    _set_power(hass, POWER_SOURCE, 70)
    entry = await _create_existing_group(hass)
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    assert Step.GROUP_HISTORY in menu["menu_options"]
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GROUP_HISTORY_BACKFILLED: True})

    result = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": Step.GROUP_HISTORY})
    assert result["errors"] == {"base": "history_group_changed"}


async def test_backfill_requires_registered_group_sensors(hass: HomeAssistant, recorder_mock: Recorder) -> None:
    await _start_powercalc(hass)
    _set_meter(hass, SOURCE, 2)
    _set_power(hass, POWER_SOURCE, 70)
    entry = await _create_existing_group(hass)
    registry = er.async_get(hass)
    registry.async_remove(ENERGY_TARGET)
    registry.async_remove(POWER_TARGET)

    result = await initialize_options_flow(hass, entry, Step.GROUP_HISTORY)
    assert result["errors"] == {"base": "history_no_existing_statistics"}


@pytest.mark.parametrize("db_failure", [False, True], ids=["foreign-statistics", "database-error"])
async def test_backfill_handles_unusable_statistics(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
    db_failure: bool,
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    freezer.move_to(cutover + timedelta(minutes=15))
    _set_meter(hass, SOURCE, 2)
    _set_power(hass, POWER_SOURCE, 70)
    entry = await _create_existing_group(hass)
    recorded_end = cutover + timedelta(hours=1)
    freezer.move_to(recorded_end + timedelta(minutes=15))
    _import_energy(hass, SOURCE, cutover, [1, 2], KWH)
    _import_energy(hass, ENERGY_TARGET, recorded_end, [1], KWH)
    await async_wait_recording_done(hass)

    metadata = await recorder_mock.async_add_executor_job(
        lambda: statistics.get_metadata(hass, statistic_ids={ENERGY_TARGET})
    )
    metadata_id, info = metadata[ENERGY_TARGET]
    metadata[ENERGY_TARGET] = (metadata_id, {**info, "source": "other_integration"})
    error = OperationalError("SELECT", None, OSError("Database is locked")) if db_failure else None

    with monkeypatch.context() as altered:
        altered.setattr(statistics, "get_metadata_with_session", Mock(return_value=metadata, side_effect=error))
        result = await initialize_options_flow(hass, entry, Step.GROUP_HISTORY)

    assert result["errors"] == {"base": "history_read_failed" if db_failure else "history_no_existing_statistics"}


async def _create_existing_group(hass: HomeAssistant) -> ConfigEntry:
    result = await _start_group_flow(hass, [SOURCE], [POWER_SOURCE], {IMPORT_HISTORY: False})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    return cast(ConfigFlowResult, result)["result"]


async def _submit_backfill(hass: HomeAssistant, preview: FlowResult) -> FlowResult:
    return await hass.config_entries.options.async_configure(preview["flow_id"], {IMPORT_HISTORY: True})


async def test_history_is_imported_into_the_group_energy_statistics(
    hass: HomeAssistant, recorder_mock: Recorder
) -> None:
    """Keep the imported total in Recorder without changing the new sensor's live state."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    other = "sensor.other_meter"

    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _import_energy(hass, other, cutover, [0, 2000, 3000], UnitOfEnergy.WATT_HOUR)
        _set_meter(hass, SOURCE, 2.5)
        _set_meter(hass, other, 3000, UnitOfEnergy.WATT_HOUR)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))

        entry = await _create_group(hass, energy=[SOURCE, other])
        await hass.async_block_till_done(wait_background_tasks=True)

        assert _value(hass, ENERGY_TARGET) == 0
        rows = await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover)
        assert rows[-1] == (-0.5, 5)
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
        assert sum(row.get("change") or 0 for row in changes[ENERGY_TARGET]) == 5
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _value(hass, ENERGY_TARGET) == 0
        assert await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover) == rows


@pytest.mark.parametrize("delay_import", [False, True], ids=["on-create", "after-live-statistics"])
@pytest.mark.parametrize("start_at_zero", [False, True])
async def test_recorder_continues_the_imported_energy_series(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
    delay_import: bool,
    start_at_zero: bool,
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
    entry = await _create_group(hass, energy=[SOURCE], options={CONF_GROUP_ENERGY_START_AT_ZERO: start_at_zero})
    if delay_import:
        await import_started.wait()
    else:
        await hass.async_block_till_done(wait_background_tasks=True)
    for minutes, value in [(10, 2.5), (40, 3.5)]:
        freezer.move_to(cutover + timedelta(minutes=minutes))
        _set_meter(hass, SOURCE, value)
        await hass.async_block_till_done()
    expected_state = 1.25 if start_at_zero else 3.5
    assert _value(hass, ENERGY_TARGET) == expected_state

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
    historic_state = -0.25 if start_at_zero else 2
    assert rows[-2:] == [(historic_state, 2), (expected_state, 3.5)]
    assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is None

    next_hour = cutover + timedelta(hours=1)
    freezer.move_to(next_hour + timedelta(minutes=2))
    _set_meter(hass, SOURCE, 4)
    await hass.async_block_till_done()
    await _compile_first_live_statistics(hass, freezer, next_hour)
    samples = await recorder_mock.async_add_executor_job(
        statistics.get_last_short_term_statistics, hass, 1, ENERGY_TARGET, True, {"state", "sum"}
    )
    assert samples[ENERGY_TARGET][0]["sum"] == pytest.approx(4)


async def test_history_alignment_keeps_consumption_before_a_live_meter_reset(
    hass: HomeAssistant, recorder_mock: Recorder, freezer: FrozenDateTimeFactory
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    freezer.move_to(cutover)
    _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
    _set_meter(hass, SOURCE, 2)
    await async_wait_recording_done(hass)
    freezer.move_to(cutover + timedelta(seconds=1))
    entry = await _create_group(hass, energy=[SOURCE])
    await hass.async_block_till_done(wait_background_tasks=True)
    import_id = entry.data[CONF_GROUP_HISTORY_IMPORT_ID]

    freezer.move_to(cutover + timedelta(minutes=2))
    _set_meter(hass, ENERGY_TARGET, 1)
    await async_wait_recording_done(hass)
    freezer.move_to(cutover + timedelta(minutes=5, seconds=1))
    do_adhoc_statistics(hass, start=cutover)
    await async_wait_recording_done(hass)

    freezer.move_to(cutover + timedelta(minutes=7))
    _set_meter(hass, ENERGY_TARGET, 0)
    freezer.move_to(cutover + timedelta(minutes=8))
    _set_meter(hass, ENERGY_TARGET, 0.5)
    await async_wait_recording_done(hass)
    freezer.move_to(cutover + timedelta(minutes=10, seconds=1))
    do_adhoc_statistics(hass, start=cutover + timedelta(minutes=5))
    await async_wait_recording_done(hass)
    hass.bus.async_fire(EVENT_RECORDER_5MIN_STATISTICS_GENERATED)
    await _wait_for_import(hass)

    samples = await recorder_mock.async_add_executor_job(
        statistics.get_last_short_term_statistics, hass, 1, ENERGY_TARGET, True, {"state", "sum"}
    )
    assert samples[ENERGY_TARGET][0]["sum"] == pytest.approx(3.5)
    assert CONF_GROUP_HISTORY_IMPORT_ID not in entry.data
    assert await create_history_store(hass, import_id, HistoryKind.ENERGY).async_load() is None
    # The imported history already covers the time before the group, so there is nothing left to backfill.
    assert entry.data[CONF_GROUP_HISTORY_BACKFILLED]
    menu = await hass.config_entries.options.async_init(entry.entry_id, data=None)
    assert Step.GROUP_HISTORY not in menu["menu_options"]


@pytest.mark.parametrize("start_at_zero", [False, True])
@pytest.mark.parametrize("recorded_readings", [False, True])
async def test_history_handles_a_member_missing_at_group_startup(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    caplog: pytest.LogCaptureFixture,
    start_at_zero: bool,
    recorded_readings: bool,
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    late = "sensor.late_energy"
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 2], KWH)
        _import_energy(hass, late, cutover, [0, 10], KWH, readings=recorded_readings)
        _set_meter(hass, SOURCE, 2.25)
        _set_meter(hass, late, 10)
        clock.move_to(cutover + timedelta(seconds=1))
        preview = await _start_group_flow(hass, [SOURCE, late], [], {CONF_GROUP_ENERGY_START_AT_ZERO: start_at_zero})
        hass.states.async_remove(late)
        result = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})
        entry = cast(ConfigFlowResult, result)["result"]
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _value(hass, ENERGY_TARGET) == (0 if start_at_zero else 2.25)
        imported = await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover)
        if start_at_zero:
            assert late in caplog.text
            assert imported[-1] == (-0.25, 12)
            await _compile_first_live_statistics(hass, clock, cutover)
        else:
            assert "Skipped the energy history import" in caplog.text
            assert not imported
        _set_meter(hass, late, 12)
        await hass.async_block_till_done()
        assert _value(hass, ENERGY_TARGET) == (0 if start_at_zero else 14.25)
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


async def test_group_can_import_a_member_groups_history_before_its_first_live_hour(
    hass: HomeAssistant, recorder_mock: Recorder
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        clock.move_to(cutover + timedelta(seconds=1))
        await _create_group(hass, energy=[SOURCE])
        await _wait_for_import(hass)

        _set_meter(hass, SOURCE, 2.4)
        await hass.async_block_till_done()
        assert _value(hass, ENERGY_TARGET) == 0.4
        entry = await _create_group(hass, energy=[ENERGY_TARGET], options={CONF_NAME: "Parent group"})
        await _wait_for_import(hass)
        await _compile_first_live_statistics(hass, clock, cutover)

        target = "sensor.parent_group_energy"
        samples = await recorder_mock.async_add_executor_job(
            statistics.get_last_short_term_statistics, hass, 1, target, True, {"state", "sum"}
        )
        assert samples[target][0]["sum"] == pytest.approx(2.4)
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is None


@pytest.mark.parametrize("existing", [[7], [7, 8, 9], [0, 1, 2]], ids=["other-hours", "same-hours", "same-sums"])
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


async def test_reused_entity_with_only_short_term_statistics_keeps_its_history(
    hass: HomeAssistant, recorder_mock: Recorder, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    freezer.move_to(cutover + timedelta(minutes=1))
    _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
    _set_meter(hass, SOURCE, 2)
    _set_meter(hass, ENERGY_TARGET, 7)
    await async_wait_recording_done(hass)
    freezer.move_to(cutover + timedelta(minutes=6))
    do_adhoc_statistics(hass, start=cutover)
    await async_wait_recording_done(hass)
    hass.states.async_remove(ENERGY_TARGET)
    previous = await recorder_mock.async_add_executor_job(
        statistics.get_last_short_term_statistics, hass, 1, ENERGY_TARGET, True, {"state", "sum"}
    )
    assert previous[ENERGY_TARGET][0]["state"] == 7

    entry = await _create_group(hass, energy=[SOURCE])
    await _wait_for_import(hass)
    assert "already had short-term statistics" in caplog.text
    assert not await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover)
    latest = await recorder_mock.async_add_executor_job(
        statistics.get_last_short_term_statistics, hass, 1, ENERGY_TARGET, True, {"state", "sum"}
    )
    assert latest == previous
    assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is None


@pytest.mark.parametrize("edited_after_import", [False, True])
async def test_import_finished_before_a_restart_is_not_repeated(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    edited_after_import: bool,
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
        if edited_after_import:
            _import_energy(hass, ENERGY_TARGET, cutover, [0, 1, 7], KWH)
            await async_wait_recording_done(hass)
        imported = await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover)
        assert imported[-1][1] == (7 if edited_after_import else 2)

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert ("Skipped the energy history import" in caplog.text) is edited_after_import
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

    def fail_once(task: history.ImportHistoryTask, instance: Recorder) -> None:
        if failure == "raises":
            raise HomeAssistantError("Recorder is busy")

    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))
        with monkeypatch.context() as unavailable:
            unavailable.setattr(history.ImportHistoryTask, "_write", fail_once)
            entry = await _create_group(hass, energy=[SOURCE])
            await hass.async_block_till_done(wait_background_tasks=True)
        assert f"retrying in 30 seconds: {message}" in caplog.text
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None

        # A retry may find Recorder still writing the import; the next one then confirms it.
        for delay in (31, 61):
            clock.tick(timedelta(seconds=delay))
            async_fire_time_changed(hass, dt_util.utcnow())
            await _wait_for_import(hass)
        assert (await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover))[-1] == (0, 2)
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

        result = await _start_group_flow(hass, [SOURCE], [POWER_SOURCE, unrecorded])
        assert result["step_id"] == Step.GROUP_HISTORY_PREVIEW
        placeholders = result["description_placeholders"]
        assert placeholders is not None
        assert placeholders["gaps"] == f"- `{SOURCE}`\n- `{unrecorded}`"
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
        result = await _start_group_flow(hass, [SOURCE], [], {CONF_CREATE_UTILITY_METERS: True})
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


@pytest.mark.parametrize("options", [{CONF_CREATE_ENERGY_SENSOR: False}, {CONF_FORCE_CALCULATE_GROUP_ENERGY: True}])
async def test_history_rejects_incompatible_group_options(
    hass: HomeAssistant, recorder_mock: Recorder, options: dict
) -> None:
    await _start_powercalc(hass)
    result = await _start_group_flow(hass, [SOURCE], [], options)
    assert result["step_id"] == Step.GROUP_CUSTOM
    assert result["errors"] == {"base": "history_unavailable"}


async def test_history_requires_cumulative_energy_members(hass: HomeAssistant, recorder_mock: Recorder) -> None:
    await _start_powercalc(hass)
    _set_meter(hass, SOURCE, 1, state_class=SensorStateClass.MEASUREMENT)
    result = await _start_group_flow(hass, [SOURCE], [])
    assert result["step_id"] == Step.GROUP_HISTORY
    assert result["errors"] == {"base": "history_not_cumulative"}


@pytest.mark.parametrize(
    "start_at_zero, unavailable_state, total",
    [pytest.param(True, None, 22, id="absent"), pytest.param(False, STATE_UNAVAILABLE, 2, id="unavailable")],
)
async def test_history_reports_unavailable_energy_members_as_gaps(
    hass: HomeAssistant, recorder_mock: Recorder, start_at_zero: bool, unavailable_state: str | None, total: int
) -> None:
    await _start_powercalc(hass)
    cutoff = _next_hour()
    disabled = "sensor.disabled_meter"
    with freeze_time(cutoff):
        _set_meter(hass, SOURCE, 2)
        _import_energy(hass, SOURCE, cutoff, [0, 2], KWH)
        _import_energy(hass, disabled, cutoff, [0, 20], KWH)
        if unavailable_state is not None:
            hass.states.async_set(disabled, unavailable_state)
        result = await _start_group_flow(hass, [SOURCE, disabled], [], {CONF_GROUP_ENERGY_START_AT_ZERO: start_at_zero})
        assert result["step_id"] == Step.GROUP_HISTORY_PREVIEW
        assert result["description_placeholders"]["gaps"] == f"- `{disabled}`"
        assert result["description_placeholders"]["total"] == f"{total:.3f} kWh"

        assert (await submit_form_step(hass, result, {IMPORT_HISTORY: True}))["type"] == FlowResultType.CREATE_ENTRY
        await _wait_for_import(hass)
        recorded = await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutoff)
        assert recorded[-1][1] == total


@pytest.mark.parametrize("kind", list(HistoryKind))
async def test_history_read_timeout_allows_the_user_to_continue_without_importing(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch, kind: HistoryKind
) -> None:
    await _start_powercalc(hass)
    _set_meter(hass, SOURCE, 2)
    _set_power(hass, POWER_SOURCE, 50)
    cutoff = history.get_history_cutoff()
    _import_energy(hass, SOURCE, cutoff, [0, 2], KWH)
    _import_power(hass, POWER_SOURCE, cutoff, [30, 50])
    execute = recorder_mock.async_add_executor_job
    in_flight = hass.loop.create_future()
    queries = 0

    def blocked_query[Result](function: Callable[..., Result], *args: object) -> Future[Result]:
        nonlocal queries
        if function.__name__ == "_read_rows" and cast(history.SourceQuery, args[1])[-1] == kind:
            queries += 1
            return in_flight
        return execute(function, *args)

    monkeypatch.setattr(history, "RECORDER_TIMEOUT", 0.1)
    monkeypatch.setattr(recorder_mock, "async_add_executor_job", blocked_query)

    result = await _start_group_flow(hass, [SOURCE], [POWER_SOURCE])
    assert result["step_id"] == Step.GROUP_HISTORY
    assert result["errors"] == {"base": "history_read_timeout"}
    result = await submit_form_step(hass, result, {IMPORT_HISTORY: True})
    assert result["errors"] == {"base": "history_read_timeout"}
    assert queries == 1
    assert not in_flight.done()
    in_flight.set_result([])
    result = await submit_form_step(hass, result, {IMPORT_HISTORY: False})
    assert result["type"] == FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    "minutes_past_the_hour, hours_back",
    [(5, 1), (15, 0)],
    ids=["before-recorder-compiled", "after-recorder-compiled"],
)
def test_history_cutoff_excludes_the_hour_recorder_has_not_compiled(
    monkeypatch: pytest.MonkeyPatch, minutes_past_the_hour: int, hours_back: int
) -> None:
    monkeypatch.setattr(history, "STATISTICS_COMPILE_GRACE", COMPILE_GRACE)
    hour = datetime(2026, 12, 4, 10, tzinfo=dt_util.UTC)
    with freeze_time(hour + timedelta(minutes=minutes_past_the_hour)):
        assert history.get_history_cutoff() == hour - timedelta(hours=hours_back)


async def test_large_history_total_is_shown_in_full(hass: HomeAssistant, recorder_mock: Recorder) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover):
        _import_energy(hass, SOURCE, cutover, [0, 1234567.8], KWH)
        _set_meter(hass, SOURCE, 1234567.8)
        result = await _start_group_flow(hass, [SOURCE], [])
        assert result["description_placeholders"]["total"] == "1234567.800 kWh"


async def test_history_preview_reports_gaps(hass: HomeAssistant, recorder_mock: Recorder) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover):
        _import_energy(hass, SOURCE, cutover, [0, None, 2, 3, 4], KWH)
        _import_power(hass, POWER_SOURCE, cutover, [5, None, 7])
        _set_meter(hass, SOURCE, 4)
        _set_power(hass, POWER_SOURCE, 7)
        for entity_id in (SOURCE, POWER_SOURCE):
            state = hass.states.get(entity_id)
            assert state is not None
            hass.states.async_set(entity_id, state.state, {**state.attributes, ATTR_FRIENDLY_NAME: "Kitchen *meter*"})
        result = await _start_group_flow(hass, [SOURCE], [POWER_SOURCE])
        assert result["step_id"] == Step.GROUP_HISTORY_PREVIEW
        placeholders = result["description_placeholders"]
        assert placeholders is not None
        expected = [rf"- Kitchen \*meter\* (`{entity_id}`)" for entity_id in (SOURCE, POWER_SOURCE)]
        assert placeholders["sources"].splitlines() == expected
        assert placeholders["gaps"].splitlines() == expected


async def test_power_only_history_has_no_energy_total(hass: HomeAssistant, recorder_mock: Recorder) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover):
        _import_power(hass, POWER_SOURCE, cutover, [5, 5])
        _set_power(hass, POWER_SOURCE, 5)
        result = await _start_group_flow(hass, [], [POWER_SOURCE])
        assert result["step_id"] == Step.GROUP_HISTORY_PREVIEW
        placeholders = result["description_placeholders"]
        assert placeholders is not None
        assert placeholders["total"] == "—"


async def test_history_preview_refreshes_completed_hours_before_import(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _import_power(hass, POWER_SOURCE, cutover, [15, 20, 25])
        _set_meter(hass, SOURCE, 2)
        _set_power(hass, POWER_SOURCE, 25)
        clock.tick(timedelta(seconds=1))

        preview = await _start_group_flow(hass, [SOURCE], [POWER_SOURCE])
        assert preview["description_placeholders"]["total"] == "2.000 kWh"

        clock.tick(timedelta(hours=3))
        new_cutover = cutover + timedelta(hours=3)
        _import_energy(hass, SOURCE, new_cutover, [3, 4, 5], KWH)
        _import_power(hass, POWER_SOURCE, new_cutover, [30, 35, 40])
        _set_meter(hass, SOURCE, 5)
        _set_power(hass, POWER_SOURCE, 40)
        await async_wait_recording_done(hass)

        with monkeypatch.context() as unavailable:
            unavailable.setattr(
                statistics,
                "async_list_statistic_ids",
                AsyncMock(side_effect=OperationalError("SELECT", None, OSError("Database disconnected"))),
            )
            preview = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})
            assert preview["errors"] == {"base": "history_read_failed"}
            assert hass.states.get(ENERGY_TARGET) is None

        preview = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})
        assert preview["step_id"] == Step.GROUP_HISTORY_PREVIEW
        assert preview["errors"] == {"base": "history_preview_updated"}
        assert preview["description_placeholders"]["total"] == "5.000 kWh"
        assert hass.states.get(ENERGY_TARGET) is None

        result = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})
        assert result["type"] == FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done(wait_background_tasks=True)

        energy = await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", new_cutover)
        assert energy == [(value - 5, value) for value in (0, 1, 2, 3, 4, 5)]
        power = await _read_hours(hass, recorder_mock, POWER_TARGET, "mean", new_cutover)
        assert power == [(value, None) for value in (15, 20, 25, 30, 35, 40)]
        assert _value(hass, ENERGY_TARGET) == 0


async def test_failed_plan_save_can_be_retried_and_removal_deletes_the_plan(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover):
        _import_energy(hass, SOURCE, cutover, [0, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        preview = await _start_group_flow(hass, [SOURCE], [])
        assert preview["step_id"] == Step.GROUP_HISTORY_PREVIEW
        with monkeypatch.context() as failed_storage:
            failed_storage.setattr(Store, "async_save", AsyncMock())
            preview = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})
        assert preview["errors"] == {"base": "history_save_failed"}

        failing_import = AsyncMock(side_effect=HomeAssistantError("Recorder is busy"))
        monkeypatch.setattr("custom_components.powercalc.sensors.group.history.async_import_history", failing_import)
        result = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})
        entry = cast(ConfigFlowResult, result)["result"]
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _value(hass, ENERGY_TARGET) == 0
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None

        await hass.config_entries.async_remove(entry.entry_id)
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is None


@pytest.mark.parametrize(
    "lookup_error, reload_before_retry",
    [
        pytest.param(TimeoutError(), False, id="recorder-timeout"),
        pytest.param(OperationalError("SELECT", None, OSError("Database disconnected")), False, id="database-error"),
        pytest.param(None, False, id="storage-error"),
        pytest.param(None, True, id="reload-after-storage-error"),
    ],
)
async def test_live_energy_tracks_members_while_history_lookup_retries(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    monkeypatch: pytest.MonkeyPatch,
    lookup_error: Exception | None,
    reload_before_retry: bool,
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    unrecorded = "sensor.no_earlier_statistics"
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        _set_meter(hass, unrecorded, 0)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))

        load = Store.async_load
        history_reads = 0

        async def fail_to_load_plan(store: Store) -> object:
            nonlocal history_reads
            if store.key.startswith("powercalc.group_history."):
                history_reads += 1
                # The flow verifies the plan before the energy sensor loads it.
                if history_reads == 2:
                    raise HomeAssistantError("Could not read the history plan")
            return await load(store)

        with monkeypatch.context() as unavailable:
            if lookup_error is None:
                unavailable.setattr(Store, "async_load", fail_to_load_plan)
            else:
                unavailable.setattr(history, "_async_get_statistic_unit", AsyncMock(side_effect=lookup_error))
            entry = await _create_group(hass, energy=[SOURCE, unrecorded])
            await hass.async_block_till_done(wait_background_tasks=True)

        assert _value(hass, ENERGY_TARGET) == 0
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None

        _set_meter(hass, SOURCE, 2.5)
        _set_meter(hass, unrecorded, 0.5)
        await hass.async_block_till_done()
        if reload_before_retry:
            assert await hass.config_entries.async_reload(entry.entry_id)
        clock.tick(timedelta(seconds=31))
        async_fire_time_changed(hass, dt_util.utcnow())
        await _wait_for_import(hass)

        assert _value(hass, ENERGY_TARGET) == 1
        assert (await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover))[-1] == (0, 2)
        await _compile_first_live_statistics(hass, clock, cutover)
        samples = await recorder_mock.async_add_executor_job(
            statistics.get_last_short_term_statistics, hass, 1, ENERGY_TARGET, True, {"state", "sum"}
        )
        assert samples[ENERGY_TARGET][0]["sum"] == pytest.approx(3)


@pytest.mark.parametrize(
    "lookup_error, message",
    [
        pytest.param(TimeoutError(), "retrying in 600 seconds", id="keeps-timing-out"),
        pytest.param(RuntimeError("Recorder executor stopped"), "retrying in 600 seconds", id="executor-stopped"),
    ],
)
async def test_incomplete_history_import_retains_the_plan_and_live_tracking(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    lookup_error: Exception,
    message: str,
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))
        monkeypatch.setattr(history, "_async_get_statistic_unit", AsyncMock(side_effect=lookup_error))

        entry = await _create_group(hass, energy=[SOURCE])
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _value(hass, ENERGY_TARGET) == 0
        for delay in [*history.IMPORT_RETRY_DELAYS, history.IMPORT_RETRY_DELAYS[-1]]:
            clock.tick(timedelta(seconds=delay + 1))
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done(wait_background_tasks=True)

        assert message in caplog.text
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None
        _set_meter(hass, SOURCE, 2.5)
        await hass.async_block_till_done()
        assert _value(hass, ENERGY_TARGET) == 0.5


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
        assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None
        assert _value(hass, POWER_TARGET) == 70
        assert await _stored_plan(hass, entry, HistoryKind.POWER) is not None
        _set_meter(hass, SOURCE, 2.5)
        await hass.async_block_till_done()
        assert _value(hass, ENERGY_TARGET) == 0.5

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _value(hass, ENERGY_TARGET) == 0.5
        assert (await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover))[-1][1] == 2
        assert (await _read_hours(hass, recorder_mock, POWER_TARGET, "mean", cutover))[-1][0] == 70
        assert CONF_GROUP_HISTORY_IMPORT_ID in entry.data
        await _compile_first_live_statistics(hass, cast(FrozenDateTimeFactory, clock), cutover)
        assert CONF_GROUP_HISTORY_IMPORT_ID not in entry.data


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
        assert _value(hass, ENERGY_TARGET) == 0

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
        assert rows[ENERGY_TARGET][0]["start"] == cutover.timestamp()
        assert rows[ENERGY_TARGET][0]["sum"] == 0


async def test_member_without_a_reading_at_the_cutoff_continues_from_its_last_reading(
    hass: HomeAssistant, recorder_mock: Recorder
) -> None:
    """Include the first recorded hour and continue from the last recorded reading."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover - timedelta(hours=1), [0.5, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2.5)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))

        result = await _start_group_flow(hass, [SOURCE], [])
        placeholders = result["description_placeholders"]
        assert placeholders is not None
        assert placeholders["gaps"] == f"- `{SOURCE}`"
        await submit_form_step(hass, result, {IMPORT_HISTORY: True})
        await hass.async_block_till_done(wait_background_tasks=True)

        assert _value(hass, ENERGY_TARGET) == 0
        rows = await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover)
        assert rows[-1] == (-0.5, 2)
        await _compile_first_live_statistics(hass, clock, cutover)
        samples = await recorder_mock.async_add_executor_job(
            statistics.get_last_short_term_statistics, hass, 1, ENERGY_TARGET, True, {"state", "sum"}
        )
        assert samples[ENERGY_TARGET][0]["sum"] == pytest.approx(2.5)


async def test_power_history_keeps_hours_with_missing_members_and_reports_them_as_gaps(
    hass: HomeAssistant, recorder_mock: Recorder
) -> None:
    """Each hour sums the members that recorded it, so a late or stopped member does not shorten the history."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    late = "sensor.late_power"
    stopped = "sensor.stopped_power"
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _import_power(hass, POWER_SOURCE, cutover, [100, 200, 300])
        _import_power(hass, late, cutover, [0.005], UnitOfPower.KILO_WATT)
        _import_power(hass, stopped, cutover - timedelta(hours=2), [10])
        _set_meter(hass, SOURCE, 2)
        for entity_id, value in [(POWER_SOURCE, 300), (late, 5), (stopped, 0)]:
            _set_power(hass, entity_id, value)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))

        preview = await _start_group_flow(hass, [SOURCE], [POWER_SOURCE, late, stopped])
        placeholders = preview["description_placeholders"]
        assert placeholders is not None
        assert placeholders["gaps"].splitlines() == [f"- `{late}`", f"- `{stopped}`"]
        await submit_form_step(hass, preview, {IMPORT_HISTORY: True})
        await hass.async_block_till_done(wait_background_tasks=True)

        assert await _read_hours(hass, recorder_mock, POWER_TARGET, "mean", cutover) == [
            (110, None),
            (200, None),
            (305, None),
        ]


@pytest.mark.parametrize("has_metadata", [False, True], ids=["missing-metadata", "no-live-sample"])
async def test_energy_alignment_keeps_the_plan_when_live_statistics_are_delayed(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
    has_metadata: bool,
) -> None:
    """Wait less frequently if Recorder still hasn't compiled live statistics."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    monkeypatch.setattr(history, "MAX_LIVE_STATISTICS_WAITS", 1)
    freezer.move_to(cutover)
    _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
    _set_meter(hass, SOURCE, 2)
    await async_wait_recording_done(hass)
    freezer.move_to(cutover + timedelta(seconds=1))
    entry = await _create_group(hass, energy=[SOURCE])
    await _wait_for_import(hass)

    with monkeypatch.context() as incomplete:
        if not has_metadata:
            incomplete.setattr(statistics, "get_metadata_with_session", Mock(return_value={}))
        hass.bus.async_fire(EVENT_RECORDER_5MIN_STATISTICS_GENERATED)
        await _wait_for_import(hass)

    await _compile_first_live_statistics(hass, freezer, cutover)
    assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=1))
    await _wait_for_import(hass)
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
    result = await _start_group_flow(hass, [SOURCE], [])
    assert result["errors"] == {"base": "history_read_failed"}
    assert "Could not read the group history: Database is locked" in caplog.text


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_partly_saved_plan_is_removed_when_storage_allows_it(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch, cleanup_fails: bool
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
        preview = await _start_group_flow(hass, [SOURCE], [POWER_SOURCE])
        with monkeypatch.context() as storage:
            storage.setattr(Store, "async_save", save_only_energy)
            if cleanup_fails:
                storage.setattr(Store, "async_remove", AsyncMock(side_effect=PermissionError))
            preview = await submit_form_step(hass, preview, {IMPORT_HISTORY: True})

    assert preview["errors"] == {"base": "history_save_failed"}
    plan = await create_history_store(hass, "partial", HistoryKind.ENERGY).async_load()
    assert (plan is not None) == cleanup_fails


async def _start_group_flow(
    hass: HomeAssistant, energy: list[str], power: list[str], options: dict | None = None
) -> FlowResult:
    await async_wait_recording_done(hass)
    result = await select_menu_item(hass, Step.MENU_GROUP, Step.GROUP_CUSTOM)
    members: dict[str, list[str]] = {CONF_GROUP_ENERGY_ENTITIES: energy}
    if power:
        members[CONF_GROUP_POWER_ENTITIES] = power
    return await submit_form_step(
        hass,
        result,
        {CONF_NAME: "History test", **members, IMPORT_HISTORY: True, **(options or {})},
    )


async def _start_powercalc(hass: HomeAssistant) -> None:
    await hass.async_start()
    await run_powercalc_setup(hass, domain_config={CONF_DISABLE_LIBRARY_DOWNLOAD: True})
    await async_wait_recording_done(hass)


async def _create_group(
    hass: HomeAssistant,
    *,
    energy: list[str],
    power: list[str] | None = None,
    options: dict | None = None,
) -> ConfigEntry:
    result = await _start_group_flow(hass, energy, power or [], options)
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
    import_id = entry.data.get(CONF_GROUP_HISTORY_IMPORT_ID)
    if import_id is None:
        return None
    return await create_history_store(hass, import_id, kind).async_load()


def _next_hour() -> datetime:
    return dt_util.utcnow().replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def _import_energy(
    hass: HomeAssistant,
    source: str,
    cutoff: datetime,
    values: list[float | None],
    unit: UnitOfEnergy,
    *,
    readings: bool = True,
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
            rows.append({"start": start, "state": value if readings else None, "sum": value})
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


@pytest.mark.parametrize("reason", ["excluded", "timed-out"])
async def test_energy_import_stops_waiting_when_recorder_compiles_no_live_statistics(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    reason: str,
) -> None:
    """The imported history stays, but the plan and marker are cleared instead of being retried forever."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    freezer.move_to(cutover)
    _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
    _set_meter(hass, SOURCE, 2)
    await async_wait_recording_done(hass)
    freezer.move_to(cutover + timedelta(seconds=1))
    entry = await _create_group(hass, energy=[SOURCE])
    await _wait_for_import(hass)
    assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None

    if reason == "excluded":
        monkeypatch.setattr(recorder_mock, "entity_filter", lambda entity_id: entity_id != ENERGY_TARGET)
        message = f"Recorder excludes {ENERGY_TARGET}"
    else:
        freezer.move_to(cutover + history.LIVE_STATISTICS_TIMEOUT + timedelta(minutes=1))
        message = f"Recorder compiled no live statistics for {ENERGY_TARGET}"
    hass.bus.async_fire(EVENT_RECORDER_5MIN_STATISTICS_GENERATED)
    await _wait_for_import(hass)

    assert message in caplog.text
    assert CONF_GROUP_HISTORY_IMPORT_ID not in entry.data
    assert (await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover))[-1][1] == 2


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param({"cutoff": "yesterday"}, id="bad-cutoff"),
        pytest.param({"confirmed_at": "soon"}, id="bad-confirmation"),
        pytest.param({"points": {}}, id="no-points"),
        pytest.param({"points": {"an hour": "1"}}, id="bad-hour"),
        pytest.param({"readings": {SOURCE: "a lot"}}, id="bad-reading"),
        pytest.param({"readings": {SOURCE: "NaN"}}, id="infinite-reading"),
        pytest.param({"live_sum_offset": "?"}, id="bad-offset"),
        pytest.param({"readings": None}, id="missing-readings"),
    ],
)
async def test_damaged_plan_is_discarded_instead_of_retried(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    damage: dict[str, object],
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))
        with monkeypatch.context() as busy:
            busy.setattr(history, "async_import_history", AsyncMock(side_effect=HomeAssistantError("Recorder is busy")))
            entry = await _create_group(hass, energy=[SOURCE])
            await hass.async_block_till_done(wait_background_tasks=True)

        store = create_history_store(hass, entry.data[CONF_GROUP_HISTORY_IMPORT_ID], HistoryKind.ENERGY)
        plan = await store.async_load()
        assert plan is not None
        await store.async_save({**plan, **damage})
        # A new setup reads the stored file, as it would after a restart.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await _wait_for_import(hass)

        assert "Discarded the energy history plan" in caplog.text
        assert await store.async_load() is None
        assert CONF_GROUP_HISTORY_IMPORT_ID not in entry.data
        assert not await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover)


async def test_backfill_reports_unexpected_recorder_errors_without_waiting_for_the_timeout(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    freezer.move_to(cutover + timedelta(minutes=15))
    _set_meter(hass, SOURCE, 2)
    _set_power(hass, POWER_SOURCE, 70)
    entry = await _create_existing_group(hass)
    recorded_end = cutover + timedelta(hours=1)
    freezer.move_to(recorded_end + timedelta(minutes=15))
    _import_energy(hass, SOURCE, cutover, [1, 2], KWH)
    _import_energy(hass, ENERGY_TARGET, recorded_end, [1], KWH)
    await async_wait_recording_done(hass)
    preview = await initialize_options_flow(hass, entry, Step.GROUP_HISTORY)

    monkeypatch.setattr(history, "RECORDER_TIMEOUT", 3600)
    monkeypatch.setattr(history.ImportHistoryTask, "_write", Mock(side_effect=ZeroDivisionError("unexpected")))
    assert (await _submit_backfill(hass, preview))["type"] == FlowResultType.CREATE_ENTRY
    await _wait_for_import(hass)

    assert "Stopped the energy history import" in caplog.text
    assert "ZeroDivisionError: unexpected" in caplog.text
    assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None


async def test_removed_group_does_not_start_the_import_after_setup_finishes(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reload while the members are still being resolved must not leave the old sensor importing."""
    await _start_powercalc(hass)
    cutover = _next_hour()
    resolving, resume = Event(), Event()
    init_domain_group = GroupedSensor.init_domain_group

    async def slow_init_domain_group(sensor: GroupedSensor) -> None:
        resolving.set()
        await resume.wait()
        await init_domain_group(sensor)

    import_history = AsyncMock()
    monkeypatch.setattr(history, "async_import_history", import_history)
    with freeze_time(cutover) as clock:
        _import_energy(hass, SOURCE, cutover, [0, 1, 2], KWH)
        _set_meter(hass, SOURCE, 2)
        await async_wait_recording_done(hass)
        clock.move_to(cutover + timedelta(seconds=1))
        with monkeypatch.context() as slow:
            slow.setattr(GroupedSensor, "init_domain_group", slow_init_domain_group)
            entry = await _create_group(hass, energy=[SOURCE])
            await resolving.wait()
            assert await hass.config_entries.async_unload(entry.entry_id)
        resume.set()
        await hass.async_block_till_done(wait_background_tasks=True)

    import_history.assert_not_awaited()
    assert await _stored_plan(hass, entry, HistoryKind.ENERGY) is not None


async def test_history_reports_an_energy_member_that_started_later(
    hass: HomeAssistant, recorder_mock: Recorder, freezer: FrozenDateTimeFactory
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    freezer.move_to(cutover + timedelta(minutes=11))
    late = "sensor.late_energy"
    _set_meter(hass, SOURCE, 4)
    _set_meter(hass, late, 2)
    _import_energy(hass, SOURCE, cutover, [0, 1, 2, 3, 4], KWH)
    _import_energy(hass, late, cutover, [0, 1, 2], KWH)
    result = await _start_group_flow(hass, [SOURCE, late], [])
    assert result["description_placeholders"]["gaps"] == f"- `{late}`"


async def test_history_preserves_hourly_statistics_during_compile_grace(
    hass: HomeAssistant, recorder_mock: Recorder, freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_powercalc(hass)
    monkeypatch.setattr(history, "STATISTICS_COMPILE_GRACE", COMPILE_GRACE)
    cutover = _next_hour()
    freezer.move_to(cutover + timedelta(minutes=4))
    _set_meter(hass, SOURCE, 4)
    _import_energy(hass, SOURCE, cutover, [0, 1, 2, 3, 4], KWH)
    _import_energy(hass, ENERGY_TARGET, cutover, [100], KWH)
    await async_wait_recording_done(hass)
    await _create_group(hass, energy=[SOURCE])
    await _wait_for_import(hass)
    assert await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover) == [(100, 100)]


@pytest.mark.parametrize("concurrent_power", [False, True], ids=["energy", "incompatible-power"])
async def test_history_preserves_a_concurrent_recorder_import(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
    concurrent_power: bool,
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    freezer.move_to(cutover + timedelta(minutes=11))
    _set_meter(hass, SOURCE, 4)
    _import_energy(hass, SOURCE, cutover, [0, 1, 2, 3, 4], KWH)
    save = Store.async_save

    async def import_during_save(store: Store, data: object) -> None:
        if isinstance(data, dict) and data.get("write_started"):
            if concurrent_power:
                _import_power(hass, ENERGY_TARGET, cutover, [100])
            else:
                _import_energy(hass, ENERGY_TARGET, cutover, [100], KWH)
            await async_wait_recording_done(hass)
        await save(store, data)

    monkeypatch.setattr(Store, "async_save", import_during_save)
    await _create_group(hass, energy=[SOURCE])
    await _wait_for_import(hass)
    if concurrent_power:
        assert await _read_hours(hass, recorder_mock, ENERGY_TARGET, "mean", cutover) == [(100, None)]
    else:
        assert await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover) == [(100, 100)]


async def test_history_retries_when_recorder_unit_changes_before_insert(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _start_powercalc(hass)
    cutover = _next_hour()
    freezer.move_to(cutover + timedelta(minutes=59, seconds=50))
    _set_meter(hass, SOURCE, 4)
    _import_energy(hass, SOURCE, cutover, [0, 4], KWH)

    async def lookup_before_live_hour(*_: object) -> str:
        # The first live hour is committed in Wh after the lookup but before the insert.
        freezer.move_to(cutover + timedelta(hours=1, seconds=10))
        _import_energy(hass, ENERGY_TARGET, cutover + timedelta(hours=1), [1000], UnitOfEnergy.WATT_HOUR)
        await async_wait_recording_done(hass)
        return KWH

    with monkeypatch.context() as stale:
        stale.setattr(history, "_async_get_statistic_unit", lookup_before_live_hour)
        await _create_group(hass, energy=[SOURCE])
        await _wait_for_import(hass)
    assert "Recorder changed the unit" in caplog.text
    assert await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover) == []
    freezer.tick(timedelta(seconds=31))
    async_fire_time_changed(hass, dt_util.utcnow())
    await _wait_for_import(hass)
    assert await _read_hours(hass, recorder_mock, ENERGY_TARGET, "sum", cutover + timedelta(hours=1)) == [
        (-4, 0),
        (0, 4),
        (1, 1),
    ]


async def test_parent_continues_history_after_backfill_with_nonzero_initial_reading(
    hass: HomeAssistant, recorder_mock: Recorder, freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_powercalc(hass)
    monkeypatch.setattr(history, "STATISTICS_COMPILE_GRACE", COMPILE_GRACE)
    cutover = _next_hour()
    freezer.move_to(cutover + timedelta(minutes=11))
    _set_meter(hass, SOURCE, 120)
    _import_energy(hass, SOURCE, cutover, [0, 80, 120], KWH)
    result = await _start_group_flow(
        hass, [SOURCE], [], {IMPORT_HISTORY: False, CONF_GROUP_ENERGY_START_AT_ZERO: False}
    )
    entry = cast(ConfigFlowResult, result)["result"]
    assert _value(hass, ENERGY_TARGET) == 120
    await _wait_for_import(hass)
    await _compile_first_live_statistics(hass, freezer, cutover + timedelta(minutes=10))
    preview = await initialize_options_flow(hass, entry, Step.GROUP_HISTORY)
    assert preview["step_id"] == Step.GROUP_HISTORY_PREVIEW
    await _submit_backfill(hass, preview)
    await _wait_for_import(hass)
    assert _value(hass, ENERGY_TARGET) == 120
    freezer.move_to(cutover + timedelta(minutes=16))
    await _create_group(hass, energy=[ENERGY_TARGET], options={CONF_NAME: "Parent group"})
    await _wait_for_import(hass)
    await _compile_first_live_statistics(hass, freezer, cutover + timedelta(minutes=15))
    target = "sensor.parent_group_energy"
    samples = await recorder_mock.async_add_executor_job(
        statistics.get_last_short_term_statistics, hass, 1, target, True, {"state", "sum"}
    )
    assert samples[target][0]["sum"] == pytest.approx(120)
