"""Plan group history from Recorder statistics and import it into the group sensors' own statistics."""

from asyncio import CancelledError, Task, timeout
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
import logging
from math import isclose
from typing import Any, Literal, TypedDict, override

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

from custom_components.powercalc.const import DOMAIN
from custom_components.powercalc.unit import convert_to_decimal, parse_decimal

_LOGGER = logging.getLogger(__name__)

HOUR = timedelta(hours=1)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
PLAN_ENERGY_UNIT = UnitOfEnergy.KILO_WATT_HOUR
PLAN_POWER_UNIT = UnitOfPower.WATT
RECORDER_TIMEOUT = 60
type StatisticType = Literal["change", "last_reset", "max", "mean", "min", "state", "sum"]
IMPORT_RETRY_DELAYS = [30, 60, 120, 300, 600]
# Recorder compiles live statistics every 5 minutes; stop waiting for them after a day.
MAX_LIVE_STATISTICS_WAITS = 288


class HistoryMode(StrEnum):
    GROUP = "group"
    REPLACEMENT = "replacement"


class HistoryKind(StrEnum):
    ENERGY = "energy"
    POWER = "power"


class HistoryData(TypedDict):
    """A stored plan for one group sensor; energy points are cumulative kWh, power points mean W."""

    cutoff: str
    points: dict[str, str]
    readings: dict[str, str]


class HistoryConflictError(HomeAssistantError):
    """The group sensor already has statistics for the planned period."""


class HistoryPlanError(HomeAssistantError):
    """The selection cannot produce a history; error_key names the config flow error to show."""

    def __init__(self, message: str, error_key: str = "history_no_data") -> None:
        super().__init__(message)
        self.error_key = error_key


@dataclass
class HistorySources:
    members: set[str]
    archived: str | None = None


@dataclass
class HistoryPlan:
    cutoff: datetime
    energy_points: dict[datetime, Decimal] = field(default_factory=dict)
    energy_readings: dict[str, Decimal] = field(default_factory=dict)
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
class Period:
    start: datetime
    end: datetime


@dataclass(frozen=True)
class StatisticsImport:
    metadata: StatisticMetaData
    rows: list[StatisticData]


@dataclass(frozen=True)
class SourceHistory:
    reading: Decimal | None
    has_points: bool
    has_gaps: bool


def history_store(hass: HomeAssistant, import_id: str, kind: HistoryKind) -> Store[HistoryData]:
    return Store(hass, 1, f"{DOMAIN}.group_history.{import_id}.{kind}", atomic_writes=True)


async def async_remove_history(hass: HomeAssistant, import_id: str) -> None:
    for kind in HistoryKind:
        await history_store(hass, import_id, kind).async_remove()


@callback
def is_recorder_loaded(hass: HomeAssistant) -> bool:
    return "recorder" in hass.config.components


async def async_list_statistics(hass: HomeAssistant, kind: HistoryKind) -> dict[str, str]:
    """List the Recorder statistics, including those of removed entities, that can feed a history."""
    if kind == HistoryKind.ENERGY:
        items = await statistics.async_list_statistic_ids(hass, statistic_type="sum")
        valid_units = EnergyConverter.VALID_UNITS
    else:
        items = await statistics.async_list_statistic_ids(hass, statistic_type="mean")
        valid_units = PowerConverter.VALID_UNITS
    return {
        item["statistic_id"]: item.get("name") or item["statistic_id"]
        for item in items
        if item.get("statistics_unit_of_measurement") in valid_units
    }


def get_history_cutoff() -> datetime:
    return dt_util.utcnow().replace(minute=0, second=0, microsecond=0)


async def async_plan_history(
    hass: HomeAssistant,
    energy: HistorySources,
    power: HistorySources,
    switch: datetime | None = None,
) -> HistoryPlan:
    """Combine the hourly history of each source, reading one source at a time to bound memory."""
    cutoff = get_history_cutoff()
    replacement = bool(energy.archived or power.archived)
    if replacement and (switch is None or switch > cutoff):
        raise HistoryPlanError("Invalid switch time", "history_switch_time")
    for sources in (energy, power):
        if sources.archived and (len(sources.members) != 1 or sources.archived in sources.members):
            raise HistoryPlanError("A meter replacement needs exactly one current meter")
    for entity_id in energy.members:
        state = hass.states.get(entity_id)
        if state is None or state.attributes.get("state_class") not in (
            SensorStateClass.TOTAL,
            SensorStateClass.TOTAL_INCREASING,
        ):
            raise HistoryPlanError(f"{entity_id} does not expose a cumulative energy state", "history_not_cumulative")

    energy_ids = energy.members | ({energy.archived} if energy.archived else set())
    power_ids = power.members | ({power.archived} if power.archived else set())
    async with timeout(RECORDER_TIMEOUT):
        metadata = await statistics.async_list_statistic_ids(hass, energy_ids | power_ids)
    energy_units = _statistic_units(metadata, energy_ids, EnergyConverter.VALID_UNITS, _has_sum)
    power_units = _statistic_units(metadata, power_ids, PowerConverter.VALID_UNITS, _has_arithmetic_mean)

    plan = HistoryPlan(cutoff, sources=energy_ids | power_ids)
    instance = get_instance(hass)
    await instance.async_add_executor_job(_read_energy_history, hass, plan, energy, energy_units, switch)
    await instance.async_add_executor_job(_read_power_history, hass, plan, power, power_units, switch)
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


def _source_period(source: str, sources: HistorySources, switch: datetime | None, cutoff: datetime) -> Period:
    """The archived meter covers the time before the switch, the current meter the time after."""
    if not sources.archived or switch is None:
        return Period(EPOCH, cutoff)
    if source == sources.archived:
        return Period(EPOCH, switch)
    return Period(switch, cutoff)


def _read_rows(
    hass: HomeAssistant, source: str, period: Period, units: dict[str, str], types: set[StatisticType]
) -> list[statistics.StatisticsRow]:
    unit = units.get(source)
    if unit is None:
        return []
    unit_class = EnergyConverter.UNIT_CLASS if unit in EnergyConverter.VALID_UNITS else PowerConverter.UNIT_CLASS
    rows = statistics.statistics_during_period(
        hass, period.start, period.end, {source}, "hour", {unit_class: unit}, types
    )
    return rows.get(source, [])


def _read_energy_history(
    hass: HomeAssistant, plan: HistoryPlan, sources: HistorySources, units: dict[str, str], switch: datetime | None
) -> None:
    if not sources.members:
        return
    changes: defaultdict[datetime, Decimal] = defaultdict(Decimal)
    for source in sorted(sources.members | ({sources.archived} if sources.archived else set())):
        period = _source_period(source, sources, switch, plan.cutoff)
        # Older rows tell us whether the replacement meter started recording at the switch.
        rows = _read_rows(hass, source, Period(EPOCH, period.end), units, {"sum", "state"})
        history = _add_energy_changes(changes, rows, period, units.get(source))
        if source in sources.members and history.reading is not None:
            plan.energy_readings[source] = history.reading
        if history.has_gaps or (source in sources.members and history.reading is None):
            plan.gaps.add(source)
        if source == sources.archived and not history.has_points:
            raise HistoryPlanError(f"No usable history in the selected period for {source}")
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
    period: Period,
    source_unit: str | None,
) -> SourceHistory:
    """Add each hour's change in sum; the reading is the meter state at the end of the last recorded hour."""
    start, end = period.start, period.end
    previous_sum = None
    previous_end = None
    reading = None
    has_points = False
    has_gaps = False
    for row in rows:
        hour = dt_util.utc_from_timestamp(row["start"])
        total = _convert(row.get("sum"), source_unit, PLAN_ENERGY_UNIT)
        if total is None or hour >= end:
            continue
        if hour >= start:
            if previous_sum is None:
                # Recorder starts a meter's sum at zero, so the first sum is the usage in its first hour.
                # A meter that starts after the switch has missed usage we cannot recover.
                change = total if hour == start or start == EPOCH else Decimal(0)
                has_gaps = start != EPOCH and hour > start
            elif previous_end is not None and previous_end < start:
                # An older baseline would include consumption from before the meter switch.
                change = Decimal(0)
                has_gaps = True
            else:
                change = total - previous_sum
                if previous_end is not None and hour > previous_end:
                    has_gaps = True
            changes[hour] += change
            has_points = True
            # The live sensor measures from this reading, so the plan total and baseline stay in step.
            reading = _convert(row.get("state"), source_unit, PLAN_ENERGY_UNIT)
        previous_sum = total
        previous_end = hour + HOUR
    return SourceHistory(reading, has_points, has_gaps or previous_end != end)


def _read_power_history(
    hass: HomeAssistant, plan: HistoryPlan, sources: HistorySources, units: dict[str, str], switch: datetime | None
) -> None:
    """Sum the hourly mean power of the members, keeping only hours that every recorded source has.

    A source without any power statistics is reported as a gap rather than blocking all hours.
    """
    if not sources.members:
        return
    archived = {sources.archived} if sources.archived else set()
    all_sources = sorted(sources.members | archived)
    periods = {source: _source_period(source, sources, switch, plan.cutoff) for source in all_sources}
    totals: defaultdict[datetime, Decimal] = defaultdict(Decimal)
    counts: defaultdict[datetime, int] = defaultdict(int)
    recorded_periods: list[Period] = []
    for source in all_sources:
        period = periods[source]
        rows = _read_rows(hass, source, period, units, {"mean"})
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
            if source in archived:
                raise HistoryPlanError(f"No usable history in the selected period for {source}")
            plan.gaps.add(source)
            continue
        recorded_periods.append(period)
        first_expected_hour = min(hours) if period.start == EPOCH else period.start
        expected = (period.end - first_expected_hour) // HOUR
        if len(hours) != expected:
            plan.gaps.add(source)
    plan.power_points.update(_filter_complete_hours(totals, counts, recorded_periods))


def _filter_complete_hours(
    totals: dict[datetime, Decimal], counts: dict[datetime, int], periods: list[Period]
) -> dict[datetime, Decimal]:
    """Keep the hours in which every source whose period covers the hour has a value."""
    complete: dict[datetime, Decimal] = {}
    for hour, total in totals.items():
        expected_sources = 0
        for period in periods:
            if period.start <= hour < period.end:
                expected_sources += 1
        if counts[hour] == expected_sources:
            complete[hour] = total
    return complete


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
        }
    if plan.power_points:
        parts[HistoryKind.POWER] = {
            "cutoff": plan.cutoff.isoformat(),
            "points": {hour.isoformat(): str(mean) for hour, mean in plan.power_points.items()},
            "readings": {},
        }
    try:
        for kind, data in parts.items():
            store = history_store(hass, import_id, kind)
            await store.async_save(data)
            # Store logs write errors instead of raising them.
            if await store.async_load() != data:
                raise HomeAssistantError(f"PowerCalc could not save the {kind} history plan")
    except HomeAssistantError:
        await async_remove_history(hass, import_id)
        raise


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
        unit = await _async_get_statistic_unit(hass, statistic_id, unit)
        existing = await instance.async_add_executor_job(_read_statistic, hass, statistic_id, cutoff, unit, kind)
    planned = _build_import(statistic_id, kind, unit, data)
    if not existing:
        return ExistingStatistics(planned, unit, is_imported=False)
    if _is_imported(existing, planned, kind):
        return ExistingStatistics(planned, unit, is_imported=True)
    raise HistoryConflictError(f"{statistic_id} already has statistics before {cutoff.isoformat()}")


async def _async_wait_for_recorder(instance: Recorder) -> None:
    """Wait for Recorder to commit writes, even when the last write has already left the queue."""
    committed = instance.hass.loop.create_future()
    instance.queue_task(SynchronizeTask(committed))
    await committed


async def _async_align_live_energy(hass: HomeAssistant, statistic_id: str, cutoff: datetime) -> bool:
    """Make Recorder's live energy sums continue the imported total once it has compiled a sample."""
    instance = get_instance(hass)
    async with timeout(RECORDER_TIMEOUT):
        offset = await instance.async_add_executor_job(_read_live_energy_offset, hass, statistic_id, cutoff)
        if offset is None:
            return False
        if isclose(offset, 0, abs_tol=1e-9):
            return True
        instance.queue_task(AlignLiveEnergyStatisticsTask(statistic_id, cutoff))
        await _async_wait_for_recorder(instance)
        remaining_offset = await instance.async_add_executor_job(_read_live_energy_offset, hass, statistic_id, cutoff)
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


def _read_live_energy_offset(hass: HomeAssistant, statistic_id: str, cutoff: datetime) -> float | None:
    """Read the difference between the group's cumulative state and Recorder's sum."""
    rows = statistics.get_last_short_term_statistics(hass, 1, statistic_id, False, {"state", "sum"}).get(
        statistic_id, []
    )
    if not rows or rows[0]["start"] < cutoff.timestamp():
        return None
    state, total = rows[0].get("state"), rows[0].get("sum")
    return state - total if state is not None and total is not None else None


@dataclass(slots=True)
class AlignLiveEnergyStatisticsTask(RecorderTask):
    """Recalculate the correction on Recorder's write thread so queued retries are safe."""

    statistic_id: str
    cutoff: datetime

    @override
    def run(self, instance: Recorder) -> None:
        offset = _read_live_energy_offset(instance.hass, self.statistic_id, self.cutoff)
        if offset is None or isclose(offset, 0, abs_tol=1e-9):
            return
        _, metadata = statistics.get_metadata(instance.hass, statistic_ids={self.statistic_id})[self.statistic_id]
        unit = metadata["unit_of_measurement"]
        assert unit is not None
        statistics.adjust_statistics(instance, self.statistic_id, self.cutoff, offset, unit)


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
        return _build_energy_import(statistic_id, unit, points)
    return _build_power_import(statistic_id, unit, points)


def _build_energy_import(statistic_id: str, unit: str, points: dict[datetime, Decimal]) -> StatisticsImport:
    """Store the cumulative consumption as both state and sum for each hour."""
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
        state = convert_to_decimal(value, PLAN_ENERGY_UNIT, unit)
        assert state is not None
        rows.append({"start": hour, "state": float(state), "sum": float(state)})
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
        self._on_checked: Callable[[HistoryData | None], Awaitable[None]] | None = None

    @callback
    def start(
        self,
        statistic_id: str,
        unit: str,
        *,
        on_checked: Callable[[HistoryData | None], Awaitable[None]] | None = None,
    ) -> None:
        self._on_checked = on_checked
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
        data = await self._store.async_load()
        if data is None:
            await self._async_finish_check(None)
            return
        if not is_recorder_loaded(self._hass):
            if self._on_checked is not None:
                # A later import could no longer seed the live meter once it starts without history.
                _LOGGER.warning("Skipped the history import for %s because Recorder is not loaded", statistic_id)
                await self._store.async_remove()
                await self._async_finish_check(None)
            return
        try:
            if not self._history_imported:
                existing = await _async_read_existing(self._hass, statistic_id, self._kind, unit, data)
                await self._async_finish_check(data)
                await async_import_history(self._hass, statistic_id, self._kind, data, existing)
                self._history_imported = True
            if self._kind == HistoryKind.ENERGY and not await _async_align_live_energy(
                self._hass, statistic_id, datetime.fromisoformat(data["cutoff"])
            ):
                if self._live_statistics_waits < MAX_LIVE_STATISTICS_WAITS:
                    self._live_statistics_waits += 1
                    self._wait_for_live_statistics(statistic_id, unit)
                    return
                _LOGGER.warning(
                    "Recorder compiled no live statistics for %s, so its imported history was not aligned",
                    statistic_id,
                )
        except HistoryConflictError as err:
            _LOGGER.warning("Skipped the %s history import: %s", self._kind, err)
            await self._async_finish_check(None)
        except (HomeAssistantError, TimeoutError) as err:
            self._schedule_retry(statistic_id, unit, err)
            return
        await self._store.async_remove()

    async def _async_finish_check(self, data: HistoryData | None) -> None:
        if self._on_checked is not None:
            on_checked = self._on_checked
            self._on_checked = None
            await on_checked(data)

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

        @callback
        def _retry(_: datetime) -> None:
            self._cancel_pending = None
            self._start_task(statistic_id, unit)

        self._cancel_pending = async_call_later(self._hass, delay, _retry)
