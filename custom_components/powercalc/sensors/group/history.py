"""Plan group history from Recorder statistics and import it into the group sensors' own statistics."""

from asyncio import CancelledError, Future, Task, shield, timeout
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
import logging
from math import isclose
from typing import Any, Literal, NotRequired, TypedDict, override

from homeassistant.components.recorder import Recorder, get_instance, is_entity_recorded, statistics
from homeassistant.components.recorder.db_schema import Statistics, StatisticsShortTerm
from homeassistant.components.recorder.models import StatisticData, StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.tasks import RecorderTask, SynchronizeTask
from homeassistant.components.sensor import SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_RECORDER_5MIN_STATISTICS_GENERATED, UnitOfEnergy, UnitOfPower
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.recorder import session_scope
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from custom_components.powercalc.const import (
    CONF_GROUP_HISTORY_BACKFILLED,
    CONF_GROUP_HISTORY_IMPORT_ID,
    DOMAIN,
    UNAVAILABLE_STATES,
)
from custom_components.powercalc.unit import convert_to_decimal, parse_decimal

_LOGGER = logging.getLogger(__name__)

HOUR = timedelta(hours=1)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
STATISTICS_TABLES: list[type[Statistics | StatisticsShortTerm]] = [Statistics, StatisticsShortTerm]
PLAN_ENERGY_UNIT = UnitOfEnergy.KILO_WATT_HOUR
PLAN_POWER_UNIT = UnitOfPower.WATT
RECORDER_TIMEOUT = 60
type StatisticType = Literal["change", "last_reset", "max", "mean", "min", "state", "sum"]
IMPORT_RETRY_DELAYS = [30, 60, 120, 300, 600]
# Recorder compiles the statistics of the previous hour shortly after the hour starts.
STATISTICS_COMPILE_GRACE = timedelta(minutes=10)
# Recorder compiles live statistics every 5 minutes; poll less often after a day.
MAX_LIVE_STATISTICS_WAITS = 288
# Stop waiting for the first live sample after a week, so an unrecorded group does not keep the plan forever.
LIVE_STATISTICS_TIMEOUT = timedelta(days=7)


class HistoryKind(StrEnum):
    ENERGY = "energy"
    POWER = "power"


type SourceQuery = tuple[str, datetime, str, HistoryKind]
type SourceRows = list[statistics.StatisticsRow]


class HistoryData(TypedDict):
    """A stored plan for one group sensor; energy points are cumulative kWh, power points mean W."""

    cutoff: str
    points: dict[str, str]
    readings: dict[str, str]
    energy_sources: NotRequired[list[str]]
    confirmed_at: NotRequired[str]
    live_sum_offset: NotRequired[str]
    write_started: NotRequired[bool]
    backfill_target: NotRequired[str]


class HistoryConflictError(HomeAssistantError):
    """The group sensor already has statistics for the planned period."""


class HistoryPlanError(HomeAssistantError):
    """The selection cannot produce a history; error_key names the config flow error to show."""

    def __init__(self, message: str, error_key: str = "history_no_data") -> None:
        super().__init__(message)
        self.error_key = error_key


@dataclass
class HistoryPlan:
    cutoff: datetime
    energy_points: dict[datetime, Decimal] = field(default_factory=dict)
    energy_readings: dict[str, Decimal] = field(default_factory=dict)
    energy_sources: set[str] = field(default_factory=set)
    power_points: dict[datetime, Decimal] = field(default_factory=dict)
    sources: set[str] = field(default_factory=set)
    gaps: set[str] = field(default_factory=set)
    backfill_targets: dict[HistoryKind, str] = field(default_factory=dict)

    @property
    def first_hour(self) -> datetime:
        return min([*self.energy_points, *self.power_points])

    @property
    def energy_total(self) -> Decimal | None:
        if not self.energy_points:
            return None
        return self.energy_points[max(self.energy_points)]


@dataclass(frozen=True)
class StatisticsImport:
    metadata: StatisticMetaData
    rows: list[StatisticData]


@dataclass(frozen=True)
class SourceHistory:
    reading: Decimal | None
    hours: int


def create_history_store(hass: HomeAssistant, import_id: str, kind: HistoryKind) -> Store[HistoryData]:
    return Store(hass, 1, f"{DOMAIN}.group_history.{import_id}.{kind}", atomic_writes=True)


async def async_remove_history(hass: HomeAssistant, import_id: str) -> None:
    for kind in HistoryKind:
        await create_history_store(hass, import_id, kind).async_remove()


@callback
def is_recorder_loaded(hass: HomeAssistant) -> bool:
    return "recorder" in hass.config.components


def get_history_cutoff() -> datetime:
    """Return the end of the last hour that Recorder has compiled statistics for."""
    return (dt_util.utcnow() - STATISTICS_COMPILE_GRACE).replace(minute=0, second=0, microsecond=0)


async def async_plan_history(
    hass: HomeAssistant,
    energy_members: set[str],
    power_members: set[str],
    *,
    start_at_zero: bool,
    cutoff: datetime | None = None,
) -> HistoryPlan:
    """Combine the hourly history of each source, reading one source at a time to bound memory."""
    cutoff = cutoff if cutoff is not None else get_history_cutoff()
    unavailable_members = set()
    for entity_id in sorted(energy_members):
        state = hass.states.get(entity_id)
        if state is None or state.state in UNAVAILABLE_STATES:
            unavailable_members.add(entity_id)
            continue
        if state.attributes.get("state_class") not in (
            SensorStateClass.TOTAL,
            SensorStateClass.TOTAL_INCREASING,
        ):
            raise HistoryPlanError(f"{entity_id} does not expose a cumulative energy state", "history_not_cumulative")

    source_ids = energy_members | power_members
    if not start_at_zero:
        # A late first reading would otherwise include the full meter value on top of imported history.
        energy_members = energy_members - unavailable_members
    plan = HistoryPlan(cutoff, sources=source_ids, gaps=unavailable_members)
    instance = get_instance(hass)
    try:
        async with timeout(RECORDER_TIMEOUT):
            metadata = await statistics.async_list_statistic_ids(hass, energy_members | power_members)
        energy_units = _get_statistic_units(metadata, energy_members, EnergyConverter.VALID_UNITS, _has_sum)
        power_units = _get_statistic_units(metadata, power_members, PowerConverter.VALID_UNITS, _has_arithmetic_mean)
        await _async_read_energy_history(instance, plan, energy_members, energy_units)
        await _async_read_power_history(instance, plan, power_members, power_units)
    except SQLAlchemyError as err:
        raise HomeAssistantError(f"Recorder could not read group history: {err}") from err
    if not plan.energy_points and not plan.power_points:
        raise HistoryPlanError("No usable statistics")
    return plan


async def async_plan_backfill(
    hass: HomeAssistant,
    created_at: datetime,
    targets: dict[HistoryKind, str],
    energy_members: set[str],
    power_members: set[str],
) -> HistoryPlan:
    """Find the complete hours before the group started recording, and plan their history."""
    instance = get_instance(hass)
    try:
        async with timeout(RECORDER_TIMEOUT):
            starts = await instance.async_add_executor_job(_read_target_starts, instance, targets)
    except SQLAlchemyError as err:
        raise HomeAssistantError(f"Recorder could not read the existing group statistics: {err}") from err
    if not starts:
        raise HistoryPlanError("The group has no recorded statistics to backfill", "history_no_existing_statistics")

    candidates = [get_history_cutoff(), *starts.values()]
    if created_at > EPOCH:
        candidates.append(created_at)
    cutoff = min(candidates).replace(minute=0, second=0, microsecond=0)
    target_ids = set(targets.values())
    plan = await async_plan_history(
        hass,
        energy_members - target_ids if HistoryKind.ENERGY in starts else set(),
        power_members - target_ids if HistoryKind.POWER in starts else set(),
        start_at_zero=True,
        cutoff=cutoff,
    )
    plan.backfill_targets = {kind: targets[kind] for kind in starts}
    return plan


def _read_target_starts(instance: Recorder, targets: dict[HistoryKind, str]) -> dict[HistoryKind, datetime]:
    starts: dict[HistoryKind, datetime] = {}
    if not targets:
        return starts
    with session_scope(hass=instance.hass, read_only=True) as session:
        metadata = statistics.get_metadata_with_session(instance, session, statistic_ids=set(targets.values()))
        for kind, statistic_id in targets.items():
            if statistic_id not in metadata:
                continue
            metadata_id, info = metadata[statistic_id]
            if not _is_compatible_target(kind, info):
                continue
            for table in STATISTICS_TABLES:
                first = session.scalar(
                    select(table.start_ts).where(table.metadata_id == metadata_id).order_by(table.start_ts).limit(1)
                )
                if first is not None:
                    start = dt_util.utc_from_timestamp(first)
                    starts[kind] = min(starts.get(kind, start), start)
    return starts


def _is_compatible_target(kind: HistoryKind, info: StatisticMetaData) -> bool:
    unit = info["unit_of_measurement"]
    if info["source"] != "recorder":
        return False
    if kind == HistoryKind.ENERGY:
        return bool(info["has_sum"] and unit in EnergyConverter.VALID_UNITS)
    return info["mean_type"] == StatisticMeanType.ARITHMETIC and unit in PowerConverter.VALID_UNITS


def _has_sum(item: dict[str, Any]) -> bool:
    return bool(item.get("has_sum"))


def _has_arithmetic_mean(item: dict[str, Any]) -> bool:
    return item.get("mean_type") == StatisticMeanType.ARITHMETIC


def _get_statistic_units(
    metadata: list[dict[str, Any]],
    statistic_ids: set[str],
    valid_units: Iterable[str | None],
    is_usable: Callable[[dict[str, Any]], bool],
) -> dict[str, str]:
    units: dict[str, str] = {}
    for item in metadata:
        unit = item.get("statistics_unit_of_measurement")
        if item["statistic_id"] in statistic_ids and isinstance(unit, str) and unit in valid_units and is_usable(item):
            units[item["statistic_id"]] = unit
    return units


async def _async_read_source(
    instance: Recorder, source: str, cutoff: datetime, unit: str | None, kind: HistoryKind
) -> SourceRows:
    if unit is None:
        return []
    queries: dict[SourceQuery, Future[SourceRows]] = instance.hass.data.setdefault(
        f"{DOMAIN}.group_history_queries", {}
    )
    key = (source, cutoff, unit, kind)
    if (pending := queries.get(key)) is None:
        # A timed-out caller cannot stop an executing query. Reuse it if the preview is retried.
        pending = queries[key] = instance.async_add_executor_job(_read_rows, instance.hass, key)

        def forget_query(done: Future[SourceRows]) -> None:
            queries.pop(key)
            if not done.cancelled():
                done.exception()

        pending.add_done_callback(forget_query)
    async with timeout(RECORDER_TIMEOUT):
        return await shield(pending)


def _read_rows(hass: HomeAssistant, query: SourceQuery) -> SourceRows:
    source, cutoff, unit, kind = query
    is_energy = kind == HistoryKind.ENERGY
    unit_class = EnergyConverter.UNIT_CLASS if is_energy else PowerConverter.UNIT_CLASS
    types: set[StatisticType] = {"sum", "state"} if is_energy else {"mean"}
    rows = statistics.statistics_during_period(hass, EPOCH, cutoff, {source}, "hour", {unit_class: unit}, types)
    return rows.get(source, [])


async def _async_read_energy_history(
    instance: Recorder, plan: HistoryPlan, members: set[str], units: dict[str, str]
) -> None:
    changes: defaultdict[datetime, Decimal] = defaultdict(Decimal)
    recorded_hours: dict[str, int] = {}
    for source in sorted(members):
        unit = units.get(source)
        rows = await _async_read_source(instance, source, plan.cutoff, unit, HistoryKind.ENERGY)
        history = await instance.hass.async_add_executor_job(_add_energy_changes, changes, rows, unit)
        recorded_hours[source] = history.hours
        if history.hours:
            plan.energy_sources.add(source)
        if history.reading is not None:
            plan.energy_readings[source] = history.reading
        else:
            plan.gaps.add(source)
    if not changes:
        return
    _report_gaps(plan, recorded_hours, min(changes))
    changes[plan.cutoff - HOUR] += Decimal(0)
    total = Decimal(0)
    for hour, change in sorted(changes.items()):
        total += change
        plan.energy_points[hour] = total


def _add_energy_changes(
    changes: defaultdict[datetime, Decimal],
    rows: Iterable[statistics.StatisticsRow],
    source_unit: str | None,
) -> SourceHistory:
    """Add each hour's change in sum and keep the last meter reading for the live group."""
    previous_sum = Decimal(0)
    hours = 0
    reading = None
    for row in rows:
        hour = dt_util.utc_from_timestamp(row["start"])
        total = _convert(row.get("sum"), source_unit, PLAN_ENERGY_UNIT)
        if total is None:
            continue
        hours += 1
        changes[hour] += total - previous_sum
        reading = _convert(row.get("state"), source_unit, PLAN_ENERGY_UNIT)
        previous_sum = total
    return SourceHistory(reading, hours)


async def _async_read_power_history(
    instance: Recorder, plan: HistoryPlan, members: set[str], units: dict[str, str]
) -> None:
    """Sum the hourly means of the members that recorded each hour, and report members missing any hour as gaps."""
    totals: defaultdict[datetime, Decimal] = defaultdict(Decimal)
    recorded_hours: dict[str, int] = {}
    for source in sorted(members):
        unit = units.get(source)
        rows = await _async_read_source(instance, source, plan.cutoff, unit, HistoryKind.POWER)
        hours = await instance.hass.async_add_executor_job(_add_power_means, totals, rows, unit)
        if hours == 0:
            plan.gaps.add(source)
        else:
            recorded_hours[source] = hours
    if not totals:
        return

    plan.power_points.update(totals)
    _report_gaps(plan, recorded_hours, min(totals))


def _report_gaps(plan: HistoryPlan, recorded_hours: dict[str, int], first_hour: datetime) -> None:
    """Compare each member with the full time span for its kind of statistic."""
    expected_hours = (plan.cutoff - first_hour) // HOUR
    for source, hours in recorded_hours.items():
        if hours != expected_hours:
            plan.gaps.add(source)


def _add_power_means(totals: defaultdict[datetime, Decimal], rows: SourceRows, unit: str | None) -> int:
    """Add each hour's mean to the totals and return how many hours had one."""
    hours = 0
    for row in rows:
        mean = _convert(row.get("mean"), unit, PLAN_POWER_UNIT)
        if mean is None:
            continue
        totals[dt_util.utc_from_timestamp(row["start"])] += mean
        hours += 1
    return hours


def _convert(value: object, source_unit: str | None, unit: str) -> Decimal | None:
    number = parse_decimal(value)
    if number is None or not number.is_finite() or source_unit is None:
        return None
    return convert_to_decimal(number, source_unit, unit)


async def async_save_plan(hass: HomeAssistant, import_id: str, plan: HistoryPlan) -> None:
    """Store each sensor's part of the plan, and confirm it can be read back."""
    parts: dict[HistoryKind, HistoryData] = {}
    if plan.energy_points:
        parts[HistoryKind.ENERGY] = {
            "cutoff": plan.cutoff.isoformat(),
            "points": {hour.isoformat(): str(total) for hour, total in plan.energy_points.items()},
            "readings": {entity_id: str(reading) for entity_id, reading in plan.energy_readings.items()},
            "energy_sources": sorted(plan.energy_sources),
        }
    if plan.power_points:
        parts[HistoryKind.POWER] = {
            "cutoff": plan.cutoff.isoformat(),
            "points": {hour.isoformat(): str(mean) for hour, mean in plan.power_points.items()},
            "readings": {},
        }
    confirmed_at = dt_util.utcnow().isoformat()
    try:
        for kind, data in parts.items():
            data["confirmed_at"] = confirmed_at
            if target := plan.backfill_targets.get(kind):
                data["backfill_target"] = target
            await _async_store_plan(create_history_store(hass, import_id, kind), data)
    except (HomeAssistantError, OSError) as err:
        try:
            await async_remove_history(hass, import_id)
        except HomeAssistantError, OSError:
            _LOGGER.exception("Could not remove the incomplete group history plan %s", import_id)
        raise HomeAssistantError("PowerCalc could not save the group history plan") from err


async def _async_store_plan(store: Store[HistoryData], data: HistoryData) -> None:
    await store.async_save(data)
    # Store logs write errors instead of raising them.
    if await store.async_load() != data:
        raise HomeAssistantError("PowerCalc could not save the group history plan")


async def async_import_history(
    hass: HomeAssistant, statistic_id: str, kind: HistoryKind, data: HistoryData, unit: str, allow_existing: bool
) -> None:
    """Insert a new group's history on the Recorder thread and verify the committed rows."""
    cutoff = datetime.fromisoformat(data["cutoff"])
    instance = get_instance(hass)
    async with timeout(RECORDER_TIMEOUT):
        unit = await _async_get_statistic_unit(hass, statistic_id, unit)
        planned = _build_import(statistic_id, kind, unit, data)
        result = hass.loop.create_future()
        instance.queue_task(ImportHistoryTask(statistic_id, kind, data, result, planned, allow_existing))
        await result
        imported = await instance.async_add_executor_job(_read_statistic, hass, statistic_id, cutoff, unit, kind)
    if not _is_imported(imported, planned, kind):
        raise HomeAssistantError(f"Recorder could not confirm the history import for {statistic_id}")


def _get_earliest_live_sample(data: HistoryData) -> datetime:
    confirmed_at = datetime.fromisoformat(data.get("confirmed_at", data["cutoff"]))
    return confirmed_at.replace(minute=confirmed_at.minute // 5 * 5, second=0, microsecond=0)


async def _async_wait_for_recorder(instance: Recorder) -> None:
    """Wait for Recorder to commit writes, even when the last write has already left the queue."""
    committed = instance.hass.loop.create_future()
    instance.queue_task(SynchronizeTask(committed))
    await committed


async def _async_align_live_energy(
    hass: HomeAssistant, statistic_id: str, data: HistoryData, sum_offset: Decimal
) -> bool:
    """Make Recorder's live energy sums continue the imported total once it has compiled a sample."""
    instance = get_instance(hass)
    earliest_live_sample = _get_earliest_live_sample(data)
    async with timeout(RECORDER_TIMEOUT):
        offset = await instance.async_add_executor_job(
            _read_live_energy_offset, hass, statistic_id, earliest_live_sample, sum_offset
        )
        if offset is None:
            return False
        if isclose(offset, 0, abs_tol=1e-9):
            return True
        instance.queue_task(AlignLiveEnergyStatisticsTask(statistic_id, earliest_live_sample, sum_offset))
        await _async_wait_for_recorder(instance)
        remaining_offset = await instance.async_add_executor_job(
            _read_live_energy_offset, hass, statistic_id, earliest_live_sample, sum_offset
        )
    if remaining_offset is None or not isclose(remaining_offset, 0, abs_tol=1e-9):
        raise HomeAssistantError(f"Recorder could not confirm the live energy adjustment for {statistic_id}")
    return True


async def _async_get_statistic_unit(hass: HomeAssistant, statistic_id: str, default: str) -> str:
    """Keep the existing Recorder unit when live statistics have already been compiled."""
    items = await statistics.async_list_statistic_ids(hass, {statistic_id})
    metadata = next(iter(items), {})
    unit = metadata.get("statistics_unit_of_measurement")
    converter = EnergyConverter if default in EnergyConverter.VALID_UNITS else PowerConverter
    return unit if isinstance(unit, str) and unit in converter.VALID_UNITS else default


def _read_live_energy_offset(
    hass: HomeAssistant, statistic_id: str, earliest_live_sample: datetime, sum_offset: Decimal
) -> float | None:
    """Anchor the correction to the first live sample before later calibrations or resets."""
    with session_scope(hass=hass, read_only=True) as session:
        metadata = statistics.get_metadata_with_session(get_instance(hass), session, statistic_ids={statistic_id})
        if statistic_id not in metadata:
            return None
        metadata_id, info = metadata[statistic_id]
        sample = session.execute(
            select(StatisticsShortTerm.state, StatisticsShortTerm.sum)
            .where(
                StatisticsShortTerm.metadata_id == metadata_id,
                StatisticsShortTerm.start_ts >= earliest_live_sample.timestamp(),
                StatisticsShortTerm.state.is_not(None),
                StatisticsShortTerm.sum.is_not(None),
            )
            .order_by(StatisticsShortTerm.start_ts)
            .limit(1)
        ).first()
    if sample is None:
        return None
    # Short-term rows are stored in the statistic's own unit.
    unit = info["unit_of_measurement"]
    assert unit is not None
    offset = convert_to_decimal(sum_offset, PLAN_ENERGY_UNIT, unit)
    assert offset is not None
    return float(sample.state) + float(offset) - float(sample.sum)


@dataclass(slots=True)
class AlignLiveEnergyStatisticsTask(RecorderTask):
    """Recalculate the correction on Recorder's write thread so queued retries are safe."""

    statistic_id: str
    earliest_live_sample: datetime
    sum_offset: Decimal

    @override
    def run(self, instance: Recorder) -> None:
        offset = _read_live_energy_offset(instance.hass, self.statistic_id, self.earliest_live_sample, self.sum_offset)
        if offset is None or isclose(offset, 0, abs_tol=1e-9):
            return
        _, metadata = statistics.get_metadata(instance.hass, statistic_ids={self.statistic_id})[self.statistic_id]
        unit = metadata["unit_of_measurement"]
        assert unit is not None
        statistics.adjust_statistics(instance, self.statistic_id, self.earliest_live_sample, offset, unit)


def _is_imported(stored: list[statistics.StatisticsRow], planned: StatisticsImport, kind: HistoryKind) -> bool:
    """Whether the stored hours are exactly the planned ones."""
    field: Literal["mean", "sum"] = "sum" if kind == HistoryKind.ENERGY else "mean"
    stored_values = {row["start"]: row.get(field) for row in stored}
    return _has_imported_values(stored_values, planned, field)


def _has_imported_values(
    stored_values: Mapping[float, float | None], planned: StatisticsImport, field: Literal["mean", "sum"]
) -> bool:
    if len(stored_values) != len(planned.rows):
        return False
    for row in planned.rows:
        planned_value = row.get(field)
        stored_value = stored_values.get(row["start"].timestamp())
        if planned_value is None or stored_value is None or not isclose(stored_value, planned_value, abs_tol=1e-9):
            return False
    return True


def _is_valid_plan(data: HistoryData) -> bool:
    """Check that a stored plan can be parsed, so a damaged file is discarded instead of failing every retry."""
    try:
        datetime.fromisoformat(data["cutoff"])
        if "confirmed_at" in data:
            datetime.fromisoformat(data["confirmed_at"])
        for hour in data["points"]:
            datetime.fromisoformat(hour)
        numbers = [*data["points"].values(), *data["readings"].values()]
        if "live_sum_offset" in data:
            numbers.append(data["live_sum_offset"])
        return bool(data["points"]) and all(Decimal(number).is_finite() for number in numbers)
    except AttributeError, InvalidOperation, KeyError, TypeError, ValueError:
        return False


def _build_import(statistic_id: str, kind: HistoryKind, unit: str, data: HistoryData) -> StatisticsImport:
    points = {datetime.fromisoformat(hour): Decimal(value) for hour, value in data["points"].items()}
    if kind == HistoryKind.ENERGY:
        return _build_energy_import(statistic_id, unit, points, Decimal(data["live_sum_offset"]))
    return _build_power_import(statistic_id, unit, points)


def _build_energy_import(
    statistic_id: str, unit: str, points: dict[datetime, Decimal], sum_offset: Decimal
) -> StatisticsImport:
    """Keep the cumulative sum and express historical readings in the live sensor's scale.

    Readings before a group that starts at zero are negative, but they stay continuous with its live readings,
    which a parent group importing this group's history relies on.
    """
    metadata: StatisticMetaData = {
        "statistic_id": statistic_id,
        "source": "recorder",
        "name": None,
        "unit_class": EnergyConverter.UNIT_CLASS,
        "unit_of_measurement": unit,
        "has_sum": True,
        "mean_type": StatisticMeanType.NONE,
    }
    rows: list[StatisticData] = []
    for hour, value in sorted(points.items()):
        state = convert_to_decimal(value - sum_offset, PLAN_ENERGY_UNIT, unit)
        total = convert_to_decimal(value, PLAN_ENERGY_UNIT, unit)
        assert state is not None
        assert total is not None
        rows.append({"start": hour, "state": float(state), "sum": float(total)})
    return StatisticsImport(metadata, rows)


def _build_power_import(statistic_id: str, unit: str, points: dict[datetime, Decimal]) -> StatisticsImport:
    metadata: StatisticMetaData = {
        "statistic_id": statistic_id,
        "source": "recorder",
        "name": None,
        "unit_class": PowerConverter.UNIT_CLASS,
        "unit_of_measurement": unit,
        "has_sum": False,
        "mean_type": StatisticMeanType.ARITHMETIC,
    }
    rows: list[StatisticData] = []
    for hour, value in sorted(points.items()):
        mean = convert_to_decimal(value, PLAN_POWER_UNIT, unit)
        assert mean is not None
        rows.append({"start": hour, "mean": float(mean)})
    return StatisticsImport(metadata, rows)


def _read_statistic(
    hass: HomeAssistant, statistic_id: str, cutoff: datetime, unit: str, kind: HistoryKind
) -> list[statistics.StatisticsRow]:
    """Read the hours a sensor already has before the cutoff."""
    is_energy = kind == HistoryKind.ENERGY
    unit_class = EnergyConverter.UNIT_CLASS if is_energy else PowerConverter.UNIT_CLASS
    types: set[StatisticType] = {"sum"} if is_energy else {"mean"}
    rows = statistics.statistics_during_period(hass, EPOCH, cutoff, {statistic_id}, "hour", {unit_class: unit}, types)
    return rows.get(statistic_id, [])


def _read_initial_energy(session: Session, metadata_id: int, cutoff: float, unit: str) -> Decimal:
    """Recover the group's initial reading before shifting its existing cumulative sums."""
    first_start = None
    initial = Decimal(0)
    # Prefer the five-minute reading when both series start at the same time.
    for table in reversed(STATISTICS_TABLES):
        sample = session.execute(
            select(table.start_ts, table.state, table.sum)
            .where(
                table.metadata_id == metadata_id,
                table.start_ts >= cutoff,
                table.state.is_not(None),
                table.sum.is_not(None),
            )
            .order_by(table.start_ts)
            .limit(1)
        ).first()
        if sample is not None and (first_start is None or sample.start_ts < first_start):
            first_start = sample.start_ts
            reading = convert_to_decimal(sample.state - sample.sum, unit, PLAN_ENERGY_UNIT)
            assert reading is not None
            initial = reading
    return initial


@dataclass(slots=True)
class ImportHistoryTask(RecorderTask):
    """Check for conflicts and insert history in a single Recorder transaction."""

    statistic_id: str
    kind: HistoryKind
    data: HistoryData
    result: Future[None]
    planned: StatisticsImport | None = None
    allow_existing: bool = True

    @override
    def run(self, instance: Recorder) -> None:
        error = None
        try:
            self._write(instance)
        except Exception as err:  # noqa: BLE001 - the importer waits on the result, so it must hear about every failure
            error = err
        instance.hass.loop.call_soon_threadsafe(self._finish, error)

    def _finish(self, error: Exception | None) -> None:
        if self.result.done():
            return
        if error is None:
            self.result.set_result(None)
        else:
            self.result.set_exception(error)

    def _write(self, instance: Recorder) -> None:
        with session_scope(session=instance.get_session()) as session:
            metadata = statistics.get_metadata_with_session(instance, session, statistic_ids={self.statistic_id})
            planned = self.planned
            if self.statistic_id not in metadata:
                if planned is None:
                    raise HistoryConflictError(f"{self.statistic_id} no longer has matching Recorder statistics")
                _, metadata_id = instance.statistics_meta_manager.update_or_add(session, planned.metadata, metadata)
            else:
                metadata_id, info = metadata[self.statistic_id]
                if not _is_compatible_target(self.kind, info):
                    raise HistoryConflictError(f"{self.statistic_id} no longer has matching Recorder statistics")
                unit = info["unit_of_measurement"]
                assert unit is not None
                if planned is None:
                    planned = self._plan_backfill(session, metadata_id, unit)
                elif unit != planned.metadata["unit_of_measurement"]:
                    raise HomeAssistantError(f"Recorder changed the unit of {self.statistic_id} during import")
                if self._is_already_imported(session, metadata_id, planned):
                    return
                if self.kind == HistoryKind.ENERGY and self.data.get("backfill_target"):
                    self._shift_live_sums(session, metadata_id, planned)

            # Recorder's regular import updates overlapping rows. Only allow inserts here.
            session.add_all(Statistics.from_stats(metadata_id, row) for row in planned.rows)

    def _plan_backfill(self, session: Session, metadata_id: int, unit: str) -> StatisticsImport:
        points = {datetime.fromisoformat(hour): Decimal(value) for hour, value in self.data["points"].items()}
        if self.kind == HistoryKind.POWER:
            return _build_power_import(self.statistic_id, unit, points)
        cutoff = datetime.fromisoformat(self.data["cutoff"]).timestamp()
        initial = _read_initial_energy(session, metadata_id, cutoff, unit)
        return _build_energy_import(self.statistic_id, unit, points, points[max(points)] - initial)

    def _is_already_imported(self, session: Session, metadata_id: int, planned: StatisticsImport) -> bool:
        if self.data.get("backfill_target"):
            live_start = datetime.fromisoformat(self.data["cutoff"])
        else:
            # Even during the compile grace period the previous hour belongs to an earlier sensor.
            live_start = _get_earliest_live_sample(self.data)
        earlier_sample = session.scalar(
            select(StatisticsShortTerm.id)
            .where(
                StatisticsShortTerm.metadata_id == metadata_id, StatisticsShortTerm.start_ts < live_start.timestamp()
            )
            .limit(1)
        )
        if earlier_sample is not None:
            raise HistoryConflictError(f"{self.statistic_id} already had short-term statistics before the import")

        hourly_start = live_start.replace(minute=0).timestamp()
        value_column = Statistics.sum if self.kind == HistoryKind.ENERGY else Statistics.mean
        stored = session.execute(
            select(Statistics.start_ts, value_column).where(
                Statistics.metadata_id == metadata_id, Statistics.start_ts < hourly_start
            )
        ).all()
        if not stored:
            return False
        field: Literal["sum", "mean"] = "sum" if self.kind == HistoryKind.ENERGY else "mean"
        if self.allow_existing and _has_imported_values(
            {start: value for start, value in stored if start is not None}, planned, field
        ):
            return True
        raise HistoryConflictError(f"{self.statistic_id} already has hourly statistics in the import period")

    def _shift_live_sums(self, session: Session, metadata_id: int, planned: StatisticsImport) -> None:
        cutoff = datetime.fromisoformat(self.data["cutoff"]).timestamp()
        adjustment = planned.rows[-1]["sum"]
        assert adjustment is not None
        for table in STATISTICS_TABLES:
            session.execute(
                update(table)
                .where(table.metadata_id == metadata_id, table.start_ts >= cutoff)
                .values(sum=table.sum + adjustment)
            )


class HistoryImporter:
    """Import one group sensor's planned history once, retrying while Recorder is busy."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, import_id: str, kind: HistoryKind) -> None:
        self._hass = hass
        self._entry = entry
        self._import_id = import_id
        self._kind = kind
        self._store = create_history_store(hass, import_id, kind)
        self._task: Task[None] | None = None
        self._cancel_pending: CALLBACK_TYPE | None = None
        self._attempts = 0
        self._live_statistics_waits = 0
        self._history_imported = False
        self._get_live_sum_offset: Callable[[HistoryData], Decimal] | None = None

    @callback
    def start(
        self,
        statistic_id: str,
        unit: str,
        *,
        get_live_sum_offset: Callable[[HistoryData], Decimal] | None = None,
    ) -> None:
        self._get_live_sum_offset = get_live_sum_offset
        self._start_task(statistic_id, unit)

    @callback
    def _start_task(self, statistic_id: str, unit: str) -> None:
        self._task = self._hass.async_create_background_task(
            self._async_import(statistic_id, unit), f"Import PowerCalc {self._kind} history for {statistic_id}"
        )

    async def async_stop(self) -> None:
        if self._cancel_pending:
            self._cancel_pending()
            self._cancel_pending = None
        if self._task and not self._task.done():
            self._task.cancel()
            with suppress(CancelledError):
                await self._task

    async def _async_import(self, statistic_id: str, unit: str) -> None:
        try:
            await self._async_apply_history(statistic_id, unit)
        except (HomeAssistantError, OSError, RuntimeError, SQLAlchemyError) as err:
            self._schedule_retry(statistic_id, unit, err)
        except Exception:
            # Retrying cannot fix an unexpected error. The plan stays, so the next start tries again.
            _LOGGER.exception(
                "Stopped the %s history import for %s after an unexpected error", self._kind, statistic_id
            )

    async def _async_apply_history(self, statistic_id: str, unit: str) -> None:
        data = await self._store.async_load()
        if data is None:
            await self._async_clear_finished_import()
            return
        if not _is_valid_plan(data):
            _LOGGER.error("Discarded the %s history plan for %s because it could not be read", self._kind, statistic_id)
            await self._store.async_remove()
            await self._async_clear_finished_import()
            return
        if not is_recorder_loaded(self._hass):
            raise HomeAssistantError("Recorder is not loaded")
        try:
            if target := data.get("backfill_target"):
                await self._async_backfill(statistic_id, target, data)
            else:
                if not await self._async_apply_new_group_history(statistic_id, unit, data):
                    return
        except HistoryConflictError as err:
            _LOGGER.warning("Skipped the %s history import: %s", self._kind, err)
        await self._store.async_remove()
        await self._async_clear_finished_import()

    async def _async_backfill(self, statistic_id: str, target: str, data: HistoryData) -> None:
        if statistic_id != target:
            raise HistoryConflictError(f"The backfill target {target} changed to {statistic_id}")
        instance = get_instance(self._hass)
        result = self._hass.loop.create_future()
        instance.queue_task(ImportHistoryTask(statistic_id, self._kind, data, result))
        async with timeout(RECORDER_TIMEOUT):
            await result

    async def _async_apply_new_group_history(self, statistic_id: str, unit: str, data: HistoryData) -> bool:
        """Import history for a new group and align Recorder's first live samples."""
        if self._get_live_sum_offset is not None and "live_sum_offset" not in data:
            data = data.copy()
            data["live_sum_offset"] = str(self._get_live_sum_offset(data))
            await _async_store_plan(self._store, data)
        if not self._history_imported:
            allow_existing = bool(data.get("write_started") or "confirmed_at" not in data)
            if not data.get("write_started"):
                data = data.copy()
                data["write_started"] = True
                await _async_store_plan(self._store, data)
            await async_import_history(self._hass, statistic_id, self._kind, data, unit, allow_existing)
            self._history_imported = True
        return self._kind != HistoryKind.ENERGY or await self._async_finish_energy_import(statistic_id, unit, data)

    async def _async_clear_finished_import(self) -> None:
        """Clear the config entry marker only after both parts of the plan are gone."""
        for kind in HistoryKind:
            if await create_history_store(self._hass, self._import_id, kind).async_load() is not None:
                return
        if self._entry.data.get(CONF_GROUP_HISTORY_IMPORT_ID) == self._import_id:
            data = dict(self._entry.data)
            del data[CONF_GROUP_HISTORY_IMPORT_ID]
            # The group now has history before its first live hour, so a backfill would find nothing to add.
            data[CONF_GROUP_HISTORY_BACKFILLED] = True
            self._hass.config_entries.async_update_entry(self._entry, data=data)

    async def _async_finish_energy_import(self, statistic_id: str, unit: str, data: HistoryData) -> bool:
        """Complete the import once Recorder can join the live sums to the historical ones."""
        if await _async_align_live_energy(self._hass, statistic_id, data, Decimal(data["live_sum_offset"])):
            return True
        if not is_entity_recorded(self._hass, statistic_id):
            _LOGGER.warning(
                "Recorder excludes %s, so its live energy statistics cannot continue the history", statistic_id
            )
            return True
        if dt_util.utcnow() - _get_earliest_live_sample(data) > LIVE_STATISTICS_TIMEOUT:
            _LOGGER.warning(
                "Recorder compiled no live statistics for %s within %s, so they cannot continue the history",
                statistic_id,
                LIVE_STATISTICS_TIMEOUT,
            )
            return True
        if self._live_statistics_waits < MAX_LIVE_STATISTICS_WAITS:
            self._live_statistics_waits += 1
            self._wait_for_live_statistics(statistic_id, unit)
        else:
            self._schedule_resume(statistic_id, unit, HOUR.total_seconds())
        return False

    @callback
    def _wait_for_live_statistics(self, statistic_id: str, unit: str) -> None:
        @callback
        def _resume(_: object) -> None:
            self._cancel_pending = None
            self._start_task(statistic_id, unit)

        self._cancel_pending = self._hass.bus.async_listen_once(EVENT_RECORDER_5MIN_STATISTICS_GENERATED, _resume)

    @callback
    def _schedule_retry(self, statistic_id: str, unit: str, err: Exception) -> None:
        delay = IMPORT_RETRY_DELAYS[min(self._attempts, len(IMPORT_RETRY_DELAYS) - 1)]
        self._attempts += 1
        _LOGGER.warning(
            "Could not import the %s history for %s, retrying in %s seconds: %s",
            self._kind,
            statistic_id,
            delay,
            str(err) or type(err).__name__,
        )
        self._schedule_resume(statistic_id, unit, delay)

    @callback
    def _schedule_resume(self, statistic_id: str, unit: str, delay: float) -> None:
        @callback
        def _retry(_: datetime) -> None:
            self._cancel_pending = None
            self._start_task(statistic_id, unit)

        self._cancel_pending = async_call_later(self._hass, delay, _retry)
