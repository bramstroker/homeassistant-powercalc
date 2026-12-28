"""Store confirmed history plans and manage their import and retry lifecycle."""

from asyncio import CancelledError, Task
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import logging

from homeassistant.components.recorder import is_entity_recorded
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_RECORDER_5MIN_STATISTICS_GENERATED
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from sqlalchemy.exc import SQLAlchemyError

from custom_components.powercalc.const import (
    CONF_GROUP_HISTORY_BACKFILLED,
    CONF_GROUP_HISTORY_IMPORT_ID,
    DOMAIN,
)

from .history_plan import HOUR, HistoryData, HistoryKind, HistoryPlan
from .history_recorder import (
    HistoryConflictError,
    async_align_live_energy,
    async_import_history,
    get_earliest_live_sample,
)

_LOGGER = logging.getLogger(__name__)

IMPORT_RETRY_DELAYS = [30, 60, 120, 300, 600]
# Recorder compiles live statistics every 5 minutes; poll less often after a day.
MAX_LIVE_STATISTICS_WAITS = 288
# Stop waiting for the first live sample after a week, so an unrecorded group does not keep the plan forever.
LIVE_STATISTICS_TIMEOUT = timedelta(days=7)


def create_history_store(hass: HomeAssistant, import_id: str, kind: HistoryKind) -> Store[HistoryData]:
    return Store(hass, 1, f"{DOMAIN}.group_history.{import_id}.{kind}", atomic_writes=True)


async def async_remove_history(hass: HomeAssistant, import_id: str) -> None:
    for kind in HistoryKind:
        await create_history_store(hass, import_id, kind).async_remove()


@callback
def is_recorder_loaded(hass: HomeAssistant) -> bool:
    return "recorder" in hass.config.components


async def async_save_plan(hass: HomeAssistant, import_id: str, plan: HistoryPlan) -> None:
    """Store each sensor's part of the plan, and confirm it can be read back."""
    confirmed_at = dt_util.utcnow().isoformat()
    parts: dict[HistoryKind, HistoryData] = {}
    if plan.energy_points:
        parts[HistoryKind.ENERGY] = {
            "cutoff": plan.cutoff.isoformat(),
            "confirmed_at": confirmed_at,
            "points": {hour.isoformat(): str(total) for hour, total in plan.energy_points.items()},
            "readings": {entity_id: str(reading) for entity_id, reading in plan.energy_readings.items()},
            "energy_sources": sorted(plan.energy_sources),
        }
    if plan.power_points:
        parts[HistoryKind.POWER] = {
            "cutoff": plan.cutoff.isoformat(),
            "confirmed_at": confirmed_at,
            "points": {hour.isoformat(): str(mean) for hour, mean in plan.power_points.items()},
            "readings": {},
        }
    try:
        for kind, data in parts.items():
            if target := plan.backfill_targets.get(kind):
                data["backfill_target"] = target
            await _async_store_plan(create_history_store(hass, import_id, kind), data)
    except (HomeAssistantError, OSError) as err:
        try:
            await async_remove_history(hass, import_id)
        except HomeAssistantError, OSError:
            _LOGGER.exception("Could not remove the incomplete group history plan %s", import_id)
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="history_save_failed") from err


async def _async_store_plan(store: Store[HistoryData], data: HistoryData) -> None:
    await store.async_save(data)
    # Store logs write errors instead of raising them.
    if await store.async_load() != data:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="history_save_failed")


def _is_valid_plan(data: HistoryData) -> bool:
    """Check that a stored plan can be parsed, so a damaged file is discarded instead of failing every retry."""
    try:
        datetime.fromisoformat(data["cutoff"])
        datetime.fromisoformat(data["confirmed_at"])
        for hour in data["points"]:
            datetime.fromisoformat(hour)
        numbers = [*data["points"].values(), *data["readings"].values()]
        if "live_sum_offset" in data:
            numbers.append(data["live_sum_offset"])
        return bool(data["points"]) and all(Decimal(number).is_finite() for number in numbers)
    except AttributeError, InvalidOperation, KeyError, TypeError, ValueError:
        return False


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
        self._statistic_id = statistic_id
        self._unit = unit
        self._get_live_sum_offset = get_live_sum_offset
        self._start_task()

    @callback
    def _start_task(self) -> None:
        self._task = self._hass.async_create_background_task(
            self._async_import(), f"Import PowerCalc {self._kind} history for {self._statistic_id}"
        )

    async def async_stop(self) -> None:
        if self._cancel_pending:
            self._cancel_pending()
            self._cancel_pending = None
        if self._task and not self._task.done():
            self._task.cancel()
            with suppress(CancelledError):
                await self._task

    async def _async_import(self) -> None:
        try:
            await self._async_apply_history()
        except (HomeAssistantError, OSError, RuntimeError, SQLAlchemyError) as err:
            self._schedule_retry(err)
        except Exception:
            # Retrying cannot fix an unexpected error. The plan stays, so the next start tries again.
            _LOGGER.exception(
                "Stopped the %s history import for %s after an unexpected error", self._kind, self._statistic_id
            )

    async def _async_apply_history(self) -> None:
        data = await self._store.async_load()
        if data is None:
            await self._async_clear_finished_import()
            return
        if not _is_valid_plan(data):
            _LOGGER.error(
                "Discarded the %s history plan for %s because it could not be read", self._kind, self._statistic_id
            )
            await self._store.async_remove()
            await self._async_clear_finished_import()
            return
        if not is_recorder_loaded(self._hass):
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="recorder_not_loaded")
        try:
            if not await self._async_import_plan(data):
                return
        except HistoryConflictError as err:
            _LOGGER.warning("Skipped the %s history import: %s", self._kind, err)
        await self._store.async_remove()
        await self._async_clear_finished_import()

    async def _async_import_plan(self, data: HistoryData) -> bool:
        """Save the starting readings before the first write and resume unfinished imports."""
        target = data.get("backfill_target")
        if target and target != self._statistic_id:
            raise HistoryConflictError(f"The backfill target {target} changed to {self._statistic_id}")
        if not self._history_imported:
            retry = bool(data.get("write_started"))
            if not retry:
                data = data.copy()
                if self._get_live_sum_offset is not None:
                    data["live_sum_offset"] = str(self._get_live_sum_offset(data))
                data["write_started"] = True
                await _async_store_plan(self._store, data)
            await async_import_history(self._hass, self._statistic_id, self._kind, data, self._unit, retry)
            self._history_imported = True
        if target or self._kind == HistoryKind.POWER:
            return True
        return await self._async_finish_energy_import(data)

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

    async def _async_finish_energy_import(self, data: HistoryData) -> bool:
        """Complete the import once Recorder can join the live sums to the historical ones."""
        if await async_align_live_energy(self._hass, self._statistic_id, data, Decimal(data["live_sum_offset"])):
            return True
        if not is_entity_recorded(self._hass, self._statistic_id):
            _LOGGER.warning(
                "Recorder excludes %s, so its live energy statistics cannot continue the history", self._statistic_id
            )
            return True
        if dt_util.utcnow() - get_earliest_live_sample(data) > LIVE_STATISTICS_TIMEOUT:
            _LOGGER.warning(
                "Recorder compiled no live statistics for %s within %s, so they cannot continue the history",
                self._statistic_id,
                LIVE_STATISTICS_TIMEOUT,
            )
            return True
        if self._live_statistics_waits < MAX_LIVE_STATISTICS_WAITS:
            self._live_statistics_waits += 1
            self._cancel_pending = self._hass.bus.async_listen_once(
                EVENT_RECORDER_5MIN_STATISTICS_GENERATED, self._resume
            )
        else:
            self._cancel_pending = async_call_later(self._hass, HOUR.total_seconds(), self._resume)
        return False

    @callback
    def _schedule_retry(self, err: Exception) -> None:
        delay = IMPORT_RETRY_DELAYS[min(self._attempts, len(IMPORT_RETRY_DELAYS) - 1)]
        self._attempts += 1
        _LOGGER.warning(
            "Could not import the %s history for %s, retrying in %s seconds: %s",
            self._kind,
            self._statistic_id,
            delay,
            str(err) or type(err).__name__,
        )
        self._cancel_pending = async_call_later(self._hass, delay, self._resume)

    @callback
    def _resume(self, _: object) -> None:
        self._cancel_pending = None
        self._start_task()
