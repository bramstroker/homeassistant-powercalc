from asyncio import timeout
from collections import Counter
from collections.abc import Hashable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import chain
import logging
from typing import Any, TypedDict
import uuid

import aiohttp
from homeassistant.config_entries import SOURCE_IGNORE, SOURCE_INTEGRATION_DISCOVERY, ConfigEntry
from homeassistant.const import __version__ as HA_VERSION  # noqa: N812
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_integration

from custom_components.powercalc.analytics.health import collect_health_counts
from custom_components.powercalc.analytics.missing_profiles import collect_missing_profiles
from custom_components.powercalc.common import SourceEntity
from custom_components.powercalc.const import (
    API_URL,
    CONF_DISABLE_LIBRARY_DOWNLOAD,
    CONF_ENABLE_ANALYTICS,
    DATA_ANALYTICS,
    DATA_CONFIG_TYPES,
    DATA_ENTITY_TYPES,
    DATA_GROUP_SIZES,
    DATA_GROUP_TYPES,
    DATA_HAS_GROUP_INCLUDE,
    DATA_MEASURE_APP_COORDINATOR,
    DATA_POWER_PROFILE_SOURCES,
    DATA_POWER_PROFILES,
    DATA_PROFILE_DOWNLOADS,
    DATA_SENSOR_TYPES,
    DATA_SOURCE_DOMAINS,
    DATA_SOURCE_INTEGRATIONS,
    DATA_STRATEGIES,
    DOMAIN,
    DOMAIN_CONFIG,
    ENTRY_GLOBAL_CONFIG_UNIQUE_ID,
    CalculationStrategy,
    EntityType,
    GroupType,
    PowerProfileSource,
    SensorType,
)
from custom_components.powercalc.device_binding import get_config_entry_ids
from custom_components.powercalc.discovery import get_discovery_manager
from custom_components.powercalc.power_profile.library import ProfileLibrary
from custom_components.powercalc.power_profile.power_profile import PowerProfile
from custom_components.powercalc.sensors.group.config_entry_utils import get_entries_excluding_global_config

ENDPOINT_ANALYTICS = f"{API_URL}/analytics"
ANALYTICS_INTERVAL = timedelta(days=1)
STORAGE_KEY = "powercalc.analytics"
STORAGE_VERSION = 1

_LOGGER = logging.getLogger(__name__)


def get_source_integration(hass: HomeAssistant, source: SourceEntity, power_sensor_id: str | None) -> str:
    """Identify a source by its entity platform or the sole owner of a device-only source."""
    entity = source.entity_entry
    if source.is_dummy and power_sensor_id:
        entity = entity_registry.async_get(hass).async_get(power_sensor_id)
    if entity:
        return entity.platform
    if not source.device_entry:
        return "unknown"

    owners = get_config_entry_ids(source.device_entry)
    owner = hass.config_entries.async_get_entry(next(iter(owners))) if len(owners) == 1 else None
    return owner.domain if owner else "unknown"


class RuntimeAnalyticsData(TypedDict, total=False):
    sensor_types: Counter[SensorType]
    config_types: Counter[str]
    strategies: Counter[CalculationStrategy]
    power_profiles: list[PowerProfile]
    source_domains: Counter[str]
    source_integrations: Counter[str]
    group_types: Counter[GroupType]
    group_sizes: list[int]
    power_profile_sources: Counter[PowerProfileSource]
    entity_types: Counter[EntityType]
    uses_include: bool
    _by_entry: dict[str, list[tuple[str, Hashable]]]


@dataclass
class AnalyticsData:
    """Analytics data."""

    install_id: str | None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AnalyticsData:
        """Initialize analytics data from a dict."""
        return cls(
            data["install_id"],
        )


def collect_analytics(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None = None,
) -> AnalyticsCollector:
    """Return analytics collector instance"""
    analytics_data: RuntimeAnalyticsData = hass.data[DOMAIN][DATA_ANALYTICS]
    return AnalyticsCollector(analytics_data, config_entry)


class AnalyticsCollector:
    def __init__(
        self,
        data: RuntimeAnalyticsData,
        config_entry: ConfigEntry | None,
    ) -> None:
        self._data = data
        self._entry_metrics: list[tuple[str, Hashable]] | None = None
        if config_entry:
            entries = data.setdefault("_by_entry", {})
            entry_id = config_entry.entry_id
            if entry_id not in entries:
                entries[entry_id] = []
                config_entry.async_on_unload(partial(self._remove_entry, entry_id))
            self._entry_metrics = entries[entry_id]

    def _remove_entry(self, entry_id: str) -> None:
        """Undo this entry's contributions before a reload or permanent removal."""
        for key, value in self._data["_by_entry"].pop(entry_id):
            metric = self._data.get(key)
            if isinstance(metric, Counter):
                metric[value] -= 1
                if not metric[value]:
                    del metric[value]
            elif isinstance(metric, list):
                metric.remove(value)

    def inc(self, key: str, value: Hashable) -> None:
        """Increment counter"""
        if self._entry_metrics is not None:
            self._entry_metrics.append((key, value))

        counter: Counter[Hashable] = self._data.setdefault(key, Counter())  # type:ignore
        counter[value] += 1

    def add(self, key: str, value: Hashable | None) -> None:
        """Add value to listing"""
        if value is None:
            return
        if self._entry_metrics is not None:
            self._entry_metrics.append((key, value))

        lst: list[Any] = self._data.setdefault(key, [])  # type:ignore
        lst.append(value)

    def set_flag(self, key: str) -> None:
        """Set a boolean flag to True"""
        self._data[key] = True  # type:ignore


class Analytics:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.session = async_get_clientsession(hass)
        self._store = Store[dict[str, Any]](hass, STORAGE_VERSION, STORAGE_KEY)
        self._data: AnalyticsData = AnalyticsData(install_id=None)

    async def load(self) -> None:
        stored = await self._store.async_load()
        if stored:
            self._data = AnalyticsData.from_dict(stored)

    @property
    def install_id(self) -> str | None:
        return self._data.install_id

    async def _prepare_payload(self) -> dict[str, Any]:
        powercalc_integration = await async_get_integration(self.hass, DOMAIN)
        runtime_data: RuntimeAnalyticsData = self.hass.data[DOMAIN][DATA_ANALYTICS]
        power_profiles: list[PowerProfile] = runtime_data.get(DATA_POWER_PROFILES, [])
        non_custom_profiles = [profile for profile in power_profiles if not profile.is_custom_profile]
        group_sizes: list[int] = runtime_data.get(DATA_GROUP_SIZES, [])
        entries = get_entries_excluding_global_config(self.hass)
        entry_sources = Counter(entry.source for entry in entries)
        discovery_counts = {
            f"by_discovery_{phase}": stats.as_analytics_counts()
            for phase, stats in get_discovery_manager(self.hass).last_scan.items()
        }
        global_config_entry = self.hass.config_entries.async_entry_for_domain_unique_id(
            DOMAIN,
            ENTRY_GLOBAL_CONFIG_UNIQUE_ID,
        )
        measure_app_coordinator = self.hass.data[DOMAIN].get(DATA_MEASURE_APP_COORDINATOR)
        payload: dict[str, Any] = {
            "install_id": self.install_id,
            "powercalc_version": powercalc_integration.version,
            "ha_version": HA_VERSION,
            "language": self.hass.config.language,
            "config_entry_count": len(entries),
            "custom_profile_count": await self._get_custom_profile_count(),
            "has_global_gui_config": global_config_entry is not None,
            "has_group_include": runtime_data.get(DATA_HAS_GROUP_INCLUDE, False),
            "has_measure_app": measure_app_coordinator is not None and measure_app_coordinator.data is not None,
            "group_sizes": Counter(group_sizes),
            "counts": {
                "by_config_type": runtime_data.setdefault(DATA_CONFIG_TYPES, Counter()),
                "by_device_type": Counter(profile.device_type for profile in power_profiles),
                "by_sensor_type": runtime_data.setdefault(DATA_SENSOR_TYPES, Counter()),
                "by_manufacturer": Counter(profile.manufacturer for profile in non_custom_profiles),
                "by_model": Counter(f"{profile.manufacturer}:{profile.model}" for profile in non_custom_profiles),
                "by_strategy": runtime_data.setdefault(DATA_STRATEGIES, Counter()),
                "by_source_domain": runtime_data.setdefault(DATA_SOURCE_DOMAINS, Counter()),
                "by_source_integration": runtime_data.get(DATA_SOURCE_INTEGRATIONS, Counter()),
                "by_discovery_decision": {
                    "accepted": entry_sources[SOURCE_INTEGRATION_DISCOVERY],
                    "ignored": entry_sources[SOURCE_IGNORE],
                },
                **discovery_counts,
                **collect_health_counts(self.hass, entries),
                "by_group_type": runtime_data.setdefault(DATA_GROUP_TYPES, Counter()),
                "by_entity_type": runtime_data.setdefault(DATA_ENTITY_TYPES, Counter()),
                "by_power_profile_source": runtime_data.setdefault(DATA_POWER_PROFILE_SOURCES, Counter()),
            },
        }
        config = self.hass.data[DOMAIN][DOMAIN_CONFIG]
        if config.get(CONF_ENABLE_ANALYTICS) and not config.get(CONF_DISABLE_LIBRARY_DOWNLOAD):
            payload["counts"]["by_missing_model"] = await collect_missing_profiles(self.hass)
        if install_date := await self._get_install_date():
            payload["install_date"] = install_date
        return payload

    async def _get_install_date(self) -> str | None:
        """
        Get the install date based on the earliest created_at date of config entries and entities.
        """
        cutoff = datetime(2000, 1, 1, tzinfo=UTC)
        dates = chain(
            (e.created_at for e in self.hass.config_entries.async_entries(DOMAIN) if e.created_at > cutoff),
            (
                e.created_at
                for e in entity_registry.async_get(self.hass).entities.values()
                if e.platform == DOMAIN and e.created_at > cutoff
            ),
        )

        try:
            install_date = min(dates)
            return install_date.isoformat(timespec="seconds").replace("+00:00", "Z")
        except ValueError:
            return None

    async def _get_custom_profile_count(self) -> int:
        loader = ProfileLibrary.create_loader(self.hass, True)
        await loader.initialize()
        total = 0
        for manufacturer in await loader.get_manufacturer_listing(None):
            total += len(await loader.get_model_listing(manufacturer[0], None))
        return total

    async def send_analytics(self, _: datetime | None = None) -> None:
        """Send analytics."""
        global_config = self.hass.data.get(DOMAIN, {}).get(DOMAIN_CONFIG, {})
        if not global_config.get(CONF_ENABLE_ANALYTICS, False):
            _LOGGER.debug("Analytics is disabled in global configuration")
            return

        if self._data.install_id is None:
            self._data.install_id = str(uuid.uuid4())
            await self._store.async_save(asdict(self._data))

        payload = await self._prepare_payload()

        try:
            async with timeout(30):
                response = await self.session.post(ENDPOINT_ANALYTICS, json=payload)
                if 200 <= response.status < 300:
                    # Preserve downloads that finished while the request was in flight.
                    if downloads := payload.get("counts", {}).get("by_profile_download"):
                        self.hass.data[DOMAIN][DATA_PROFILE_DOWNLOADS] -= downloads
                    _LOGGER.info("Submitted Powercalc analytics")
                else:
                    _LOGGER.warning(
                        "Sending analytics failed with statuscode %s from %s",
                        response.status,
                        ENDPOINT_ANALYTICS,
                    )
        except TimeoutError:
            _LOGGER.error("Timeout sending analytics to %s", ENDPOINT_ANALYTICS)
        except aiohttp.ClientError as err:
            _LOGGER.error(
                "Error sending analytics to %s: %r",
                ENDPOINT_ANALYTICS,
                err,
            )
