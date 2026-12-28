"""Write group history and align cumulative energy statistics on Recorder's thread."""

from asyncio import Future, timeout
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from math import isclose
from typing import Literal, override

from homeassistant.components.recorder import Recorder, get_instance, statistics
from homeassistant.components.recorder.db_schema import Statistics, StatisticsShortTerm
from homeassistant.components.recorder.models import StatisticData, StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.tasks import RecorderTask, SynchronizeTask
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.recorder import session_scope
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from custom_components.powercalc.const import DOMAIN
from custom_components.powercalc.unit import convert_to_decimal

from .history_plan import (
    PLAN_ENERGY_UNIT,
    PLAN_POWER_UNIT,
    RECORDER_TIMEOUT,
    STATISTICS_TABLES,
    HistoryData,
    HistoryKind,
    StatisticsQuery,
    is_compatible_target,
    read_hourly_statistics,
)


class HistoryConflictError(HomeAssistantError):
    """The group sensor already has statistics for the planned period."""


@dataclass(frozen=True)
class StatisticsImport:
    metadata: StatisticMetaData
    rows: list[StatisticData]


async def async_import_history(
    hass: HomeAssistant, statistic_id: str, kind: HistoryKind, data: HistoryData, unit: str, allow_existing: bool
) -> None:
    """Insert history and verify the committed rows in Recorder's own unit."""
    instance = get_instance(hass)
    result: Future[StatisticsImport] = hass.loop.create_future()
    instance.queue_task(ImportHistoryTask(statistic_id, kind, data, result, unit, allow_existing))
    async with timeout(RECORDER_TIMEOUT):
        planned = await result
        cutoff = datetime.fromisoformat(data["cutoff"])
        stored_unit = planned.metadata["unit_of_measurement"]
        assert stored_unit is not None
        query = StatisticsQuery(statistic_id, cutoff, stored_unit, kind)
        imported = await instance.async_add_executor_job(read_hourly_statistics, hass, query)
    if not _is_imported(imported, planned, kind):
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="history_import_unconfirmed",
            translation_placeholders={"statistic_id": statistic_id},
        )


def get_earliest_live_sample(data: HistoryData) -> datetime:
    confirmed_at = datetime.fromisoformat(data["confirmed_at"])
    return confirmed_at.replace(minute=confirmed_at.minute // 5 * 5, second=0, microsecond=0)


async def _async_wait_for_recorder(instance: Recorder) -> None:
    """Wait for Recorder to commit writes, even when the last write has already left the queue."""
    committed = instance.hass.loop.create_future()
    instance.queue_task(SynchronizeTask(committed))
    await committed


async def async_align_live_energy(
    hass: HomeAssistant, statistic_id: str, data: HistoryData, sum_offset: Decimal
) -> bool:
    """Make Recorder's live energy sums continue the imported total once it has compiled a sample."""
    instance = get_instance(hass)
    earliest_live_sample = get_earliest_live_sample(data)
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
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="energy_adjustment_unconfirmed",
            translation_placeholders={"statistic_id": statistic_id},
        )
    return True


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
    result: Future[StatisticsImport]
    unit: str
    allow_existing: bool

    @override
    def run(self, instance: Recorder) -> None:
        try:
            planned = self._write(instance)
        except Exception as err:  # noqa: BLE001 - always notify the waiting importer
            instance.hass.loop.call_soon_threadsafe(self._finish, err)
        else:
            instance.hass.loop.call_soon_threadsafe(self._finish, planned)

    def _finish(self, result: StatisticsImport | Exception) -> None:
        if self.result.done():
            return
        if isinstance(result, Exception):
            self.result.set_exception(result)
        else:
            self.result.set_result(result)

    def _write(self, instance: Recorder) -> StatisticsImport:
        with session_scope(session=instance.get_session()) as session:
            metadata = statistics.get_metadata_with_session(instance, session, statistic_ids={self.statistic_id})
            target = metadata.get(self.statistic_id)
            if target is None:
                if self.data.get("backfill_target"):
                    raise HistoryConflictError(f"{self.statistic_id} no longer has matching Recorder statistics")
                planned = self._build_import(self.unit)
                _, metadata_id = instance.statistics_meta_manager.update_or_add(session, planned.metadata, metadata)
            else:
                metadata_id, info = target
                if not is_compatible_target(self.kind, info):
                    raise HistoryConflictError(f"{self.statistic_id} no longer has matching Recorder statistics")
                unit = info["unit_of_measurement"]
                assert unit is not None
                initial = None
                if self.kind == HistoryKind.ENERGY and self.data.get("backfill_target"):
                    cutoff = datetime.fromisoformat(self.data["cutoff"]).timestamp()
                    initial = _read_initial_energy(session, metadata_id, cutoff, unit)
                planned = self._build_import(unit, initial)
                if self._is_already_imported(session, metadata_id, planned):
                    return planned
                if initial is not None:
                    self._shift_live_sums(session, metadata_id, planned)

            # Recorder's regular import updates overlapping rows. Only allow inserts here.
            session.add_all(Statistics.from_stats(metadata_id, row) for row in planned.rows)
        return planned

    def _build_import(self, unit: str, initial: Decimal | None = None) -> StatisticsImport:
        points = {datetime.fromisoformat(hour): Decimal(value) for hour, value in self.data["points"].items()}
        if self.kind == HistoryKind.POWER:
            return _build_power_import(self.statistic_id, unit, points)
        offset = points[max(points)] - initial if initial is not None else Decimal(self.data["live_sum_offset"])
        return _build_energy_import(self.statistic_id, unit, points, offset)

    def _is_already_imported(self, session: Session, metadata_id: int, planned: StatisticsImport) -> bool:
        if self.data.get("backfill_target"):
            live_start = datetime.fromisoformat(self.data["cutoff"])
        else:
            # Even during the compile grace period the previous hour belongs to an earlier sensor.
            live_start = get_earliest_live_sample(self.data)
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
