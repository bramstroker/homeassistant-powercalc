"""Plan group energy history and publish it as external Recorder statistics."""

from asyncio import CancelledError, shield, timeout
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import TypedDict

from homeassistant.components.recorder import get_instance, history, statistics
from homeassistant.components.recorder.models import StatisticData, StatisticMeanType, StatisticMetaData
from homeassistant.components.sensor import SensorStateClass
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.recorder import DATA_INSTANCE
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from custom_components.powercalc.const import DOMAIN
from custom_components.powercalc.unit import convert_to_decimal, parse_decimal

HOUR = timedelta(hours=1)
BEFORE_FIRST_READING = timedelta(microseconds=1)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class HistoryMode(StrEnum):
    GROUP = "group"
    REPLACEMENT = "replacement"


class ReadingData(TypedDict):
    timestamp: float
    value: str
    high_water: str
    last_reset: float | None


class HistoryData(TypedDict):
    unit: str
    members: list[str]
    hour: str
    total: str
    display_offset: str
    readings: dict[str, ReadingData]
    pending: dict[str, str]


@dataclass(frozen=True)
class MeterReading:
    timestamp: float
    value: Decimal
    high_water: Decimal
    last_reset: float | None

    @classmethod
    def load(cls, data: ReadingData) -> MeterReading:
        return cls(data["timestamp"], Decimal(data["value"]), Decimal(data["high_water"]), data["last_reset"])

    def as_dict(self) -> ReadingData:
        return {
            "timestamp": self.timestamp,
            "value": str(self.value),
            "high_water": str(self.high_water),
            "last_reset": self.last_reset,
        }


@dataclass
class HistoryPlan:
    cutoff: datetime
    unit: str
    points: dict[str, Decimal] = field(default_factory=dict)
    members: set[str] = field(default_factory=set)
    readings: dict[str, MeterReading] = field(default_factory=dict)
    gaps: set[str] = field(default_factory=set)

    @property
    def total(self) -> Decimal:
        return self.points[(self.cutoff - HOUR).isoformat()]


@dataclass(frozen=True)
class SourceHistory:
    reading: MeterReading | None
    has_points: bool
    has_gaps: bool


def history_store(hass: HomeAssistant, import_id: str) -> Store[HistoryData]:
    # Delayed saves build the checkpoint from live sensor state, so serialize it in the event loop.
    return Store(hass, 1, f"{DOMAIN}.group_history.{import_id}", atomic_writes=True)


def history_statistic_id(import_id: str) -> str:
    return f"{DOMAIN}:group_{import_id.replace('-', '')}"


async def async_save_history(store: Store[HistoryData], data: HistoryData) -> None:
    write = store.hass.async_create_task(store.async_save(data), "Save PowerCalc energy history checkpoint")
    try:
        await shield(write)
    except CancelledError:
        await write
        raise
    if await store.async_load() != data:
        raise HomeAssistantError("PowerCalc could not persist the energy history checkpoint")


@callback
def recorder_is_loaded(hass: HomeAssistant) -> bool:
    return DATA_INSTANCE in hass.data


async def async_list_energy_statistics(hass: HomeAssistant) -> dict[str, str]:
    items = await statistics.async_list_statistic_ids(hass, statistic_type="sum")
    return {
        item["statistic_id"]: item.get("name") or item["statistic_id"]
        for item in items
        if item.get("statistics_unit_of_measurement") in EnergyConverter.VALID_UNITS
    }


async def async_plan_history(
    hass: HomeAssistant,
    members: set[str],
    unit: str,
    archived: str | None = None,
    switch: datetime | None = None,
) -> HistoryPlan:
    """Read each member in turn so multi-year histories need bounded source memory."""
    cutoff = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    if not members or (archived and (len(members) != 1 or archived in members or not switch or switch > cutoff)):
        raise HomeAssistantError("Invalid history sources or switch time")
    source_ids = members | ({archived} if archived else set())
    instance = get_instance(hass)
    async with timeout(60):
        await instance.async_block_till_done()
        metadata = await statistics.async_list_statistic_ids(hass, source_ids)
    units = {
        item["statistic_id"]: item["statistics_unit_of_measurement"]
        for item in metadata
        if item.get("has_sum") and item.get("statistics_unit_of_measurement") in EnergyConverter.VALID_UNITS
    }
    entity_filter = instance.entity_filter
    for entity_id in members:
        if entity_filter and not entity_filter(entity_id):
            raise HomeAssistantError(f"{entity_id} is excluded from Recorder")
        state = hass.states.get(entity_id)
        if state is None or state.attributes.get("state_class") not in (
            SensorStateClass.TOTAL,
            SensorStateClass.TOTAL_INCREASING,
        ):
            raise HomeAssistantError(f"{entity_id} does not expose a cumulative energy state")

    return await instance.async_add_executor_job(
        _read_hourly_history, hass, cutoff, members, units, unit, archived, switch
    )


def _read_hourly_history(
    hass: HomeAssistant,
    cutoff: datetime,
    members: set[str],
    units: dict[str, str],
    unit: str,
    archived: str | None,
    switch: datetime | None,
) -> HistoryPlan:
    plan = HistoryPlan(cutoff, unit, members=members)
    changes: defaultdict[datetime, Decimal] = defaultdict(Decimal)
    sources = members | ({archived} if archived else set())
    for source in sorted(sources):
        source_unit = units.get(source)
        end = switch if source == archived and switch else cutoff
        start = switch if archived and source in members and switch else EPOCH
        rows = []
        if source_unit:
            rows = statistics.statistics_during_period(
                hass,
                max(EPOCH, start - HOUR),
                end,
                {source},
                "hour",
                {"energy": source_unit},
                {"sum", "state", "last_reset"},
            ).get(source, [])
        source_history = _add_source_history(changes, rows, start, end, source_unit, unit)
        checkpoint = source_history.reading
        if checkpoint and source in members and checkpoint.timestamp == cutoff.timestamp():
            # The imported hour ends just before the first eligible raw reading.
            plan.readings[source] = replace(checkpoint, timestamp=(cutoff - BEFORE_FIRST_READING).timestamp())
        if source_history.has_gaps or (source in members and source not in plan.readings):
            plan.gaps.add(source)
        if source == archived and not source_history.has_points:
            raise HomeAssistantError(f"No usable history in the selected period for {source}")

    if not changes:
        raise HomeAssistantError("No usable energy statistics")
    changes[cutoff - HOUR] += Decimal(0)
    total = Decimal(0)
    for timestamp, change in sorted(changes.items()):
        total += change
        plan.points[timestamp.isoformat()] = total
    return plan


def _add_source_history(
    changes: defaultdict[datetime, Decimal],
    rows: Iterable[statistics.StatisticsRow],
    start: datetime,
    end: datetime,
    source_unit: str | None,
    unit: str,
) -> SourceHistory:
    previous_sum = None
    previous_end = None
    checkpoint = None
    has_points = False
    has_gaps = False
    for row in rows:
        at = dt_util.utc_from_timestamp(row["start"])
        value = _convert_finite(row.get("state"), source_unit, unit)
        total = _convert_finite(row.get("sum"), source_unit, unit)
        if total is None or at >= end:
            continue
        if at >= start:
            if previous_end and at > previous_end:
                has_gaps = True
            if previous_end is None and start != EPOCH and at >= start:
                has_gaps = True
            changes[at] += total - previous_sum if previous_sum is not None else Decimal(0)
            has_points = True
            checkpoint = (
                MeterReading((at + HOUR).timestamp(), value, value, row.get("last_reset"))
                if value is not None
                else None
            )
        previous_sum = total
        previous_end = at + HOUR
    return SourceHistory(checkpoint, has_points, has_gaps or previous_end != end)


def _convert_finite(value: object, source_unit: str | None, unit: str) -> Decimal | None:
    number = parse_decimal(value)
    if number is None or not number.is_finite() or source_unit not in EnergyConverter.VALID_UNITS:
        return None
    return convert_to_decimal(number, source_unit, unit)


@dataclass
class LiveHistory:
    unit: str
    total: Decimal
    readings: dict[str, MeterReading]
    hour: datetime
    pending: dict[str, Decimal]
    display_offset: Decimal

    def close_hours(self, at: datetime) -> None:
        """Seal each completed UTC hour at its closing cumulative total."""
        boundary = at.replace(minute=0, second=0, microsecond=0)
        while self.hour < boundary:
            self.pending[self.hour.isoformat()] = self.total
            self.hour += HOUR

    def apply_state(self, state: State) -> None:
        """Advance once from a valid reading, retaining the high-water mark through small dips."""
        timestamp = state.last_updated.timestamp()
        previous = self.readings.get(state.entity_id)
        if state.last_updated < self.hour or (previous and timestamp <= previous.timestamp):
            return
        state_class = state.attributes.get("state_class")
        if state_class not in (SensorStateClass.TOTAL, SensorStateClass.TOTAL_INCREASING):
            return
        value = _convert_finite(state, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT), self.unit)
        if value is None or value < 0:
            return
        self.close_hours(state.last_updated)

        reset = state.attributes.get("last_reset")
        last_reset = dt_util.parse_datetime(reset) if isinstance(reset, str) else reset
        reset_timestamp = last_reset.timestamp() if isinstance(last_reset, datetime) else None
        high_water = value
        if previous:
            is_reset = reset_timestamp is not None and reset_timestamp != previous.last_reset
            if state_class == SensorStateClass.TOTAL_INCREASING:
                is_reset = value < previous.value * Decimal("0.9")
            if is_reset:
                self.total += value
            else:
                high_water = max(previous.high_water, value)
                self.total += high_water - previous.high_water

        self.readings[state.entity_id] = MeterReading(timestamp, value, high_water, reset_timestamp)


async def async_save_plan(hass: HomeAssistant, import_id: str, plan: HistoryPlan) -> None:
    await async_save_history(
        history_store(hass, import_id),
        {
            "unit": plan.unit,
            "members": sorted(plan.members),
            "hour": plan.cutoff.isoformat(),
            "total": str(plan.total),
            "display_offset": "0",
            "readings": {entity_id: reading.as_dict() for entity_id, reading in plan.readings.items()},
            "pending": {start: str(total) for start, total in plan.points.items()},
        },
    )


async def async_export_statistics(
    hass: HomeAssistant, statistic_id: str, name: str | None, unit: str, pending: dict[str, str]
) -> None:
    """Write absolute totals so the same completed hours can be retried safely."""
    instance = get_instance(hass)
    metadata: StatisticMetaData = {
        "statistic_id": statistic_id,
        "unit_class": EnergyConverter.UNIT_CLASS,
        "unit_of_measurement": unit,
        "source": DOMAIN,
        "name": name,
        "has_sum": True,
        "mean_type": StatisticMeanType.NONE,
    }
    expected = {datetime.fromisoformat(start).timestamp(): float(total) for start, total in sorted(pending.items())}
    points: list[StatisticData] = [
        {"start": dt_util.utc_from_timestamp(start), "state": total, "sum": total} for start, total in expected.items()
    ]
    async with timeout(60):
        statistics.async_add_external_statistics(hass, metadata, points)
        await instance.async_block_till_done()
        rows = await instance.async_add_executor_job(
            statistics.statistics_during_period,
            hass,
            points[0]["start"],
            points[-1]["start"] + HOUR,
            {statistic_id},
            "hour",
            {"energy": unit},
            {"sum"},
        )
    confirmed = {row["start"]: row.get("sum") for row in rows.get(statistic_id, [])}
    if any(confirmed.get(start) != total for start, total in expected.items()):
        raise HomeAssistantError("Recorder could not confirm the energy statistics export")


async def async_read_missed_states(
    hass: HomeAssistant, members: set[str], start: datetime, end: datetime
) -> list[State]:
    """Read retained meter states after the last published checkpoint."""
    instance = get_instance(hass)
    await instance.async_block_till_done()
    results = await instance.async_add_executor_job(
        lambda: history.get_significant_states(
            hass, start, end, sorted(members), include_start_time_state=False, significant_changes_only=False
        )
    )
    return sorted(
        (state for states in results.values() for state in states if isinstance(state, State)),
        key=lambda state: state.last_updated,
    )
