"""Plan group history from Recorder statistics and import it into the group sensors' own statistics."""

from asyncio import CancelledError, Task, timeout
from collections import defaultdict
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
import logging
from math import isclose
from typing import Any, Literal, NotRequired, TypedDict, override

from homeassistant.components.recorder import Recorder, get_instance, statistics
from homeassistant.components.recorder.models import StatisticData, StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.tasks import RecorderTask, SynchronizeTask
from homeassistant.components.sensor import SensorStateClass
from homeassistant.const import EVENT_RECORDER_5MIN_STATISTICS_GENERATED, UnitOfEnergy, UnitOfPower
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter
from sqlalchemy.exc import SQLAlchemyError

from custom_components.powercalc.const import DOMAIN, UNAVAILABLE_STATES
from custom_components.powercalc.unit import convert_to_decimal, parse_decimal

_LOGGER = logging.getLogger(__name__)

HOUR = timedelta(hours=1)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
PLAN_ENERGY_UNIT = UnitOfEnergy.KILO_WATT_HOUR
PLAN_POWER_UNIT = UnitOfPower.WATT
RECORDER_TIMEOUT = 60
type StatisticType = Literal["change", "last_reset", "max", "mean", "min", "state", "sum"]
IMPORT_RETRY_DELAYS = [30, 60, 120, 300, 600]
# Recorder compiles the statistics of the previous hour shortly after the hour starts.
STATISTICS_COMPILE_GRACE = timedelta(minutes=10)
# Recorder compiles live statistics every 5 minutes; poll less often after a day.
MAX_LIVE_STATISTICS_WAITS = 288


class HistoryKind(StrEnum):
    ENERGY = "energy"
    POWER = "power"


class HistoryData(TypedDict):
    """A stored plan for one group sensor; energy points are cumulative kWh, power points mean W."""

    cutoff: str
    points: dict[str, str]
    readings: dict[str, str]
    energy_sources: NotRequired[list[str]]
    confirmed_at: NotRequired[str]
    live_sum_offset: NotRequired[str]
    write_started: NotRequired[bool]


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
    has_statistics: bool
    has_gaps: bool


def history_store(hass: HomeAssistant, import_id: str, kind: HistoryKind) -> Store[HistoryData]:
    return Store(hass, 1, f"{DOMAIN}.group_history.{import_id}.{kind}", atomic_writes=True)


async def async_remove_history(hass: HomeAssistant, import_id: str) -> None:
    for kind in HistoryKind:
        await history_store(hass, import_id, kind).async_remove()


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
) -> HistoryPlan:
    """Combine the hourly history of each source, reading one source at a time to bound memory."""
    cutoff = get_history_cutoff()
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
            energy_units = _statistic_units(metadata, energy_members, EnergyConverter.VALID_UNITS, _has_sum)
            power_units = _statistic_units(metadata, power_members, PowerConverter.VALID_UNITS, _has_arithmetic_mean)
            await instance.async_add_executor_job(_read_energy_history, hass, plan, energy_members, energy_units)
            await instance.async_add_executor_job(_read_power_history, hass, plan, power_members, power_units)
    except SQLAlchemyError as err:
        raise HomeAssistantError(f"Recorder could not read group history: {err}") from err
    if not plan.energy_points and not plan.power_points:
        raise HistoryPlanError("No usable statistics")
    return plan


def _has_sum(item: dict[str, Any]) -> bool:
    return bool(item.get("has_sum"))


def _has_arithmetic_mean(item: dict[str, Any]) -> bool:
    return item.get("mean_type") == StatisticMeanType.ARITHMETIC


def _statistic_units(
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


def _read_rows(
    hass: HomeAssistant, source: str, cutoff: datetime, units: dict[str, str], types: set[StatisticType]
) -> list[statistics.StatisticsRow]:
    unit = units.get(source)
    if unit is None:
        return []
    unit_class = EnergyConverter.UNIT_CLASS if unit in EnergyConverter.VALID_UNITS else PowerConverter.UNIT_CLASS
    rows = statistics.statistics_during_period(hass, EPOCH, cutoff, {source}, "hour", {unit_class: unit}, types)
    return rows.get(source, [])


def _read_energy_history(hass: HomeAssistant, plan: HistoryPlan, members: set[str], units: dict[str, str]) -> None:
    changes: defaultdict[datetime, Decimal] = defaultdict(Decimal)
    for source in sorted(members):
        rows = _read_rows(hass, source, plan.cutoff, units, {"sum", "state"})
        history = _add_energy_changes(changes, rows, plan.cutoff, units.get(source))
        if history.has_statistics:
            plan.energy_sources.add(source)
        if history.reading is not None:
            plan.energy_readings[source] = history.reading
        if history.has_gaps or history.reading is None:
            plan.gaps.add(source)
    if not changes:
        return
    changes[plan.cutoff - HOUR] += Decimal(0)
    total = Decimal(0)
    for hour, change in sorted(changes.items()):
        total += change
        plan.energy_points[hour] = total


def _add_energy_changes(
    changes: defaultdict[datetime, Decimal],
    rows: Iterable[statistics.StatisticsRow],
    cutoff: datetime,
    source_unit: str | None,
) -> SourceHistory:
    """Add each hour's change in sum and keep the last meter reading for the live group."""
    previous_sum = Decimal(0)
    previous_end = None
    reading = None
    has_gaps = False
    for row in rows:
        hour = dt_util.utc_from_timestamp(row["start"])
        total = _convert(row.get("sum"), source_unit, PLAN_ENERGY_UNIT)
        if total is None:
            continue
        if previous_end is not None and hour > previous_end:
            has_gaps = True
        changes[hour] += total - previous_sum
        reading = _convert(row.get("state"), source_unit, PLAN_ENERGY_UNIT)
        previous_sum = total
        previous_end = hour + HOUR
    return SourceHistory(reading, previous_end is not None, has_gaps or previous_end != cutoff)


def _read_power_history(hass: HomeAssistant, plan: HistoryPlan, members: set[str], units: dict[str, str]) -> None:
    """Sum hourly means where every member with statistics contributed a value."""
    totals: defaultdict[datetime, Decimal] = defaultdict(Decimal)
    counts: defaultdict[datetime, int] = defaultdict(int)
    recorded_members = 0
    for source in sorted(members):
        rows = _read_rows(hass, source, plan.cutoff, units, {"mean"})
        hours = set()
        for row in rows:
            hour = dt_util.utc_from_timestamp(row["start"])
            mean = _convert(row.get("mean"), units.get(source), PLAN_POWER_UNIT)
            if mean is None:
                continue
            totals[hour] += mean
            counts[hour] += 1
            hours.add(hour)
        if not hours:
            plan.gaps.add(source)
            continue
        recorded_members += 1
        expected = (plan.cutoff - min(hours)) // HOUR
        if len(hours) != expected:
            plan.gaps.add(source)
    plan.power_points.update({hour: total for hour, total in totals.items() if counts[hour] == recorded_members})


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
            await _async_store_plan(history_store(hass, import_id, kind), data)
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


@dataclass(frozen=True)
class ExistingStatistics:
    planned: StatisticsImport
    unit: str
    is_imported: bool


async def async_import_history(
    hass: HomeAssistant, statistic_id: str, kind: HistoryKind, data: HistoryData, existing: ExistingStatistics
) -> None:
    """Write and verify the planned hours after checking the target for conflicts."""
    if existing.is_imported:
        return

    cutoff = datetime.fromisoformat(data["cutoff"])
    instance = get_instance(hass)
    planned, unit = existing.planned, existing.unit
    statistics.async_import_statistics(hass, planned.metadata, planned.rows)
    async with timeout(RECORDER_TIMEOUT):
        await _async_wait_for_recorder(instance)
        imported = await instance.async_add_executor_job(_read_statistic, hass, statistic_id, cutoff, unit, kind)
    if not _is_imported(imported, planned, kind):
        raise HomeAssistantError(f"Recorder could not confirm the history import for {statistic_id}")


async def _async_read_existing(
    hass: HomeAssistant, statistic_id: str, kind: HistoryKind, unit: str, data: HistoryData
) -> ExistingStatistics:
    """Compare the sensor's statistics before the cutoff with the plan."""
    cutoff = datetime.fromisoformat(data["cutoff"])
    instance = get_instance(hass)
    async with timeout(RECORDER_TIMEOUT):
        await _async_wait_for_recorder(instance)
        unit = await _async_get_statistic_unit(hass, statistic_id, unit)
        if await instance.async_add_executor_job(_has_previous_short_term_statistics, hass, statistic_id, data):
            raise HistoryConflictError(f"{statistic_id} already had short-term statistics when the plan was confirmed")
        existing = await instance.async_add_executor_job(_read_statistic, hass, statistic_id, cutoff, unit, kind)
    planned = _build_import(statistic_id, kind, unit, data)
    if not existing:
        return ExistingStatistics(planned, unit, is_imported=False)
    if (data.get("write_started") or "confirmed_at" not in data) and _is_imported(existing, planned, kind):
        return ExistingStatistics(planned, unit, is_imported=True)
    raise HistoryConflictError(f"{statistic_id} already has statistics before {cutoff.isoformat()}")


def _earliest_live_sample(data: HistoryData) -> datetime:
    confirmed_at = datetime.fromisoformat(data.get("confirmed_at", data["cutoff"]))
    return confirmed_at.replace(minute=confirmed_at.minute // 5 * 5, second=0, microsecond=0)


def _has_previous_short_term_statistics(hass: HomeAssistant, statistic_id: str, data: HistoryData) -> bool:
    """Detect an earlier sensor that has recorded samples but no hourly statistics yet."""
    confirmed_at = _earliest_live_sample(data)
    return bool(statistics.statistics_during_period(hass, EPOCH, confirmed_at, {statistic_id}, "5minute", {}, set()))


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
    earliest_live_sample = _earliest_live_sample(data)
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
    """Compare the desired cumulative sum with Recorder's sum in its stored unit."""
    snapshot = statistics.get_last_short_term_statistics(hass, 1, statistic_id, False, {"state", "sum"})
    rows = snapshot.get(statistic_id, [])
    if not rows or rows[0]["start"] < earliest_live_sample.timestamp():
        return None
    state, total = rows[0].get("state"), rows[0].get("sum")
    if state is None or total is None:
        return None
    _, metadata = statistics.get_metadata(hass, statistic_ids={statistic_id})[statistic_id]
    offset = convert_to_decimal(sum_offset, PLAN_ENERGY_UNIT, metadata["unit_of_measurement"])
    assert offset is not None
    return state + float(offset) - total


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
    if len(stored_values) != len(planned.rows):
        return False
    for row in planned.rows:
        planned_value = row.get(field)
        stored_value = stored_values.get(row["start"].timestamp())
        if planned_value is None or stored_value is None or not isclose(stored_value, planned_value, abs_tol=1e-9):
            return False
    return True


def _build_import(statistic_id: str, kind: HistoryKind, unit: str, data: HistoryData) -> StatisticsImport:
    points = {datetime.fromisoformat(hour): Decimal(value) for hour, value in data["points"].items()}
    if kind == HistoryKind.ENERGY:
        return _build_energy_import(statistic_id, unit, points, Decimal(data["live_sum_offset"]))
    return _build_power_import(statistic_id, unit, points)


def _build_energy_import(
    statistic_id: str, unit: str, points: dict[datetime, Decimal], sum_offset: Decimal
) -> StatisticsImport:
    """Keep the cumulative sum and express historical readings in the live sensor's scale."""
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


class HistoryImporter:
    """Import one group sensor's planned history once, retrying while Recorder is busy."""

    def __init__(self, hass: HomeAssistant, import_id: str, kind: HistoryKind) -> None:
        self._hass = hass
        self._kind = kind
        self._store = history_store(hass, import_id, kind)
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
        except (HomeAssistantError, OSError, SQLAlchemyError) as err:
            self._schedule_retry(statistic_id, unit, err)
        except Exception:
            _LOGGER.exception("Unexpected error while importing the %s history for %s", self._kind, statistic_id)

    async def _async_apply_history(self, statistic_id: str, unit: str) -> None:
        if not is_recorder_loaded(self._hass):
            return
        data = await self._store.async_load()
        if data is None:
            return
        try:
            if self._get_live_sum_offset is not None and "live_sum_offset" not in data:
                data = data.copy()
                data["live_sum_offset"] = str(self._get_live_sum_offset(data))
                await _async_store_plan(self._store, data)
            if not self._history_imported:
                existing = await _async_read_existing(self._hass, statistic_id, self._kind, unit, data)
                if not data.get("write_started"):
                    data = data.copy()
                    data["write_started"] = True
                    await _async_store_plan(self._store, data)
                await async_import_history(self._hass, statistic_id, self._kind, data, existing)
                self._history_imported = True
            if self._kind == HistoryKind.ENERGY and not await self._async_finish_energy_import(
                statistic_id, unit, data
            ):
                return
        except HistoryConflictError as err:
            _LOGGER.warning("Skipped the %s history import: %s", self._kind, err)
        await self._store.async_remove()

    async def _async_finish_energy_import(self, statistic_id: str, unit: str, data: HistoryData) -> bool:
        """Complete the import once Recorder can join the live sums to the historical ones."""
        if await _async_align_live_energy(self._hass, statistic_id, data, Decimal(data["live_sum_offset"])):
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
