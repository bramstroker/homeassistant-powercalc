"""Build a group history preview from the members' hourly Recorder statistics."""

from asyncio import Future, shield, timeout
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal, NotRequired, TypedDict

from homeassistant.components.recorder import Recorder, get_instance, statistics
from homeassistant.components.recorder.db_schema import Statistics, StatisticsShortTerm
from homeassistant.components.recorder.models import StatisticMeanType, StatisticMetaData
from homeassistant.components.sensor import SensorStateClass
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.recorder import session_scope
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from custom_components.powercalc.const import DOMAIN, UNAVAILABLE_STATES
from custom_components.powercalc.unit import convert_to_decimal, parse_decimal

HOUR = timedelta(hours=1)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
STATISTICS_TABLES: list[type[Statistics | StatisticsShortTerm]] = [Statistics, StatisticsShortTerm]
PLAN_ENERGY_UNIT = UnitOfEnergy.KILO_WATT_HOUR
PLAN_POWER_UNIT = UnitOfPower.WATT
RECORDER_TIMEOUT = 60
type StatisticType = Literal["change", "last_reset", "max", "mean", "min", "state", "sum"]
# Recorder compiles the statistics of the previous hour shortly after the hour starts.
STATISTICS_COMPILE_GRACE = timedelta(minutes=10)


class HistoryKind(StrEnum):
    ENERGY = "energy"
    POWER = "power"


type SourceRows = list[statistics.StatisticsRow]


@dataclass(frozen=True)
class StatisticsQuery:
    statistic_id: str
    cutoff: datetime
    unit: str
    kind: HistoryKind


class HistoryData(TypedDict):
    """A stored plan for one group sensor; energy points are cumulative kWh, power points mean W."""

    cutoff: str
    points: dict[str, str]
    readings: dict[str, str]
    energy_sources: NotRequired[list[str]]
    confirmed_at: str
    live_sum_offset: NotRequired[str]
    write_started: NotRequired[bool]
    backfill_target: NotRequired[str]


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
class SourceHistory:
    reading: Decimal | None
    hours: int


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
        energy_units = _get_statistic_units(metadata, HistoryKind.ENERGY)
        power_units = _get_statistic_units(metadata, HistoryKind.POWER)
        await _async_read_energy_history(instance, plan, energy_members, energy_units)
        await _async_read_power_history(instance, plan, power_members, power_units)
    except SQLAlchemyError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="history_read_failed",
            translation_placeholders={"reason": str(err)},
        ) from err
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
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="statistics_read_failed",
            translation_placeholders={"reason": str(err)},
        ) from err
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
            if not is_compatible_target(kind, info):
                continue
            for table in STATISTICS_TABLES:
                first = session.scalar(
                    select(table.start_ts).where(table.metadata_id == metadata_id).order_by(table.start_ts).limit(1)
                )
                if first is not None:
                    start = dt_util.utc_from_timestamp(first)
                    starts[kind] = min(starts.get(kind, start), start)
    return starts


def is_compatible_target(kind: HistoryKind, info: StatisticMetaData) -> bool:
    unit = info["unit_of_measurement"]
    if info["source"] != "recorder":
        return False
    if kind == HistoryKind.ENERGY:
        return bool(info["has_sum"] and unit in EnergyConverter.VALID_UNITS)
    return info["mean_type"] == StatisticMeanType.ARITHMETIC and unit in PowerConverter.VALID_UNITS


def _get_statistic_units(metadata: list[dict[str, Any]], kind: HistoryKind) -> dict[str, str]:
    units: dict[str, str] = {}
    for item in metadata:
        unit = item.get("statistics_unit_of_measurement")
        if kind == HistoryKind.ENERGY:
            usable = item.get("has_sum") and unit in EnergyConverter.VALID_UNITS
        else:
            usable = item.get("mean_type") == StatisticMeanType.ARITHMETIC and unit in PowerConverter.VALID_UNITS
        if usable and isinstance(unit, str):
            units[item["statistic_id"]] = unit
    return units


async def _async_read_source(
    instance: Recorder, source: str, cutoff: datetime, unit: str | None, kind: HistoryKind
) -> SourceRows:
    if unit is None:
        return []
    queries: dict[StatisticsQuery, Future[SourceRows]] = instance.hass.data.setdefault(
        f"{DOMAIN}.group_history_queries", {}
    )
    key = StatisticsQuery(source, cutoff, unit, kind)
    if (pending := queries.get(key)) is None:
        # A timed-out caller cannot stop an executing query. Reuse it if the preview is retried.
        pending = queries[key] = instance.async_add_executor_job(read_hourly_statistics, instance.hass, key)

        def forget_query(done: Future[SourceRows]) -> None:
            queries.pop(key)
            if not done.cancelled():
                done.exception()

        pending.add_done_callback(forget_query)
    async with timeout(RECORDER_TIMEOUT):
        return await shield(pending)


def read_hourly_statistics(hass: HomeAssistant, query: StatisticsQuery) -> SourceRows:
    is_energy = query.kind == HistoryKind.ENERGY
    unit_class = EnergyConverter.UNIT_CLASS if is_energy else PowerConverter.UNIT_CLASS
    types: set[StatisticType] = {"sum", "state"} if is_energy else {"mean"}
    rows = statistics.statistics_during_period(
        hass, EPOCH, query.cutoff, {query.statistic_id}, "hour", {unit_class: query.unit}, types
    )
    return rows.get(query.statistic_id, [])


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
