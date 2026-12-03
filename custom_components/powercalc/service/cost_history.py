"""Archive a cost sensor's Recorder history at a currency boundary."""

import asyncio
from concurrent.futures import Future
from dataclasses import dataclass
import logging
from uuid import uuid4

from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.recorder.tasks import RecorderTask
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import slugify
from sqlalchemy.exc import SQLAlchemyError

_LOGGER = logging.getLogger(__name__)


# RecorderTask, queue_task and both metadata managers are internal to Home Assistant.
# The same managers back entity renames. The Recorder integration tests exercise this path
# across supported Home Assistant versions to catch changes to these APIs.
@dataclass(slots=True)
class ArchiveCostHistoryTask(RecorderTask):
    entity_id: str
    archive_id: str
    done: Future[None]

    def run(self, instance: Recorder) -> None:
        # Use the same metadata managers as an HA entity rename. Both moves must commit
        # together so statistics compiled after the switch only see the new currency.
        try:
            with instance.get_session() as session, session.begin():
                statistics = instance.statistics_meta_manager
                if statistics.get(session, self.archive_id) or not instance.states_meta_manager.update_metadata(
                    session, self.entity_id, self.archive_id
                ):
                    raise HomeAssistantError(f"History archive already exists for {self.archive_id}")
                statistics.update_statistic_id(session, "recorder", self.entity_id, self.archive_id)
        except Exception as err:  # noqa: BLE001 - forward worker exceptions to the awaiting service
            self.done.set_exception(err)
        else:
            self.done.set_result(None)


async def async_archive_cost_history(hass: HomeAssistant, entity_id: str, currency: str) -> str:
    suffix = f"_archive_{slugify(currency)[:16]}_{uuid4().hex}"
    # An archive has no live sensor. Keep it outside the sensor namespace so HA
    # does not report it as a sensor with missing state in statistics diagnostics.
    archive_base = f"powercalc.{entity_id.split('.', 1)[1]}"
    archive_id = archive_base[: 255 - len(suffix)] + suffix
    done: Future[None] = Future()
    try:
        get_instance(hass).queue_task(ArchiveCostHistoryTask(entity_id, archive_id, done))
        await asyncio.shield(asyncio.wrap_future(done))
    except (AttributeError, TypeError) as err:
        raise HomeAssistantError(
            f"{entity_id}: This Home Assistant Recorder version cannot archive Powercalc cost history"
        ) from err
    except SQLAlchemyError as err:
        raise HomeAssistantError(f"{entity_id}: Recorder could not archive cost history") from err
    _LOGGER.info("Archived %s history in %s under %s", entity_id, currency, archive_id)
    return archive_id
