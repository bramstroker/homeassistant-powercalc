"""Find possible gaps in the profile library for opt-in analytics."""

from collections import Counter
from dataclasses import dataclass, field
import logging
import re

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.powercalc.const import DOMAIN, MANUFACTURER_WLED
from custom_components.powercalc.device_binding import get_related_device_ids, resolve_device_discovery_source
from custom_components.powercalc.discovery import DiscoveryManager
from custom_components.powercalc.power_profile.error import LibraryError
from custom_components.powercalc.power_profile.library import ProfileLibrary
from custom_components.powercalc.power_profile.power_profile import SUPPORTED_DOMAINS

_LOGGER = logging.getLogger(__name__)
MAX_MODELS = 50
CANDIDATE_DOMAINS = SUPPORTED_DOMAINS - {"sensor", "binary_sensor"}
EXCLUDED_PLATFORMS = {DOMAIN, "switch_as_x", "wled", "music_assistant", "esphome", "tado"}
PRODUCT_LABEL = re.compile(r"[a-z0-9][a-z0-9 .&()+_/-]{0,63}")
IDENTIFIER = re.compile(r"[a-f0-9]{12}|(?:[a-f0-9]{2}-){5}[a-f0-9]{2}|(?:\d{1,3}\.){3}\d{1,3}|\d{9}")


def _product_key(device: dr.DeviceEntry, manufacturer: str, model: str) -> str | None:
    """Reject likely device identifiers in integration-supplied product fields."""
    parts = [" ".join(value.lower().split()) for value in (manufacturer, model)]
    for part in parts:
        if (
            part in {"unknown", "unknown model", "none", "n/a"}
            or not PRODUCT_LABEL.fullmatch(part)
            or IDENTIFIER.search(part)
        ):
            return None
        if device.serial_number and device.serial_number.lower() in part:
            return None
    return ":".join(parts)


@dataclass
class CandidateDevices:
    devices: dict[str, dr.DeviceEntry] = field(default_factory=dict)
    batteries: set[str] = field(default_factory=set)


def _candidate_devices(hass: HomeAssistant, library: ProfileLibrary) -> CandidateDevices:
    excluded = EXCLUDED_PLATFORMS | library.discovery_low_priority_domains
    candidates = CandidateDevices()
    registry = dr.async_get(hass)
    for entity in er.async_get(hass).entities.values():
        if not entity.device_id or entity.disabled_by:
            continue
        battery = (entity.device_class or entity.original_device_class) == "battery"
        if not battery and (
            entity.entity_category
            or entity.domain not in CANDIDATE_DOMAINS
            or entity.platform in excluded
            or (entity.platform == "mqtt" and "segment" in entity.entity_id)
        ):
            continue
        device = registry.async_get(entity.device_id)
        if not device or device.disabled_by:
            continue
        source = resolve_device_discovery_source(hass, device)
        if isinstance(source, dr.DeviceEntry) and not source.disabled_by and not source.entry_type:
            if battery:
                candidates.batteries.add(source.id)
            else:
                candidates.devices[source.id] = source
    return candidates


def _related_devices(hass: HomeAssistant, device_id: str) -> set[str]:
    """Follow shared identifiers across integrations, even when only one entry links two others."""
    pending = {device_id}
    related: set[str] = set()
    while pending:
        current = pending.pop()
        related.add(current)
        pending.update(get_related_device_ids(hass, current) - related)
    return related


async def _missing_key(library: ProfileLibrary, devices: list[dr.DeviceEntry]) -> str | None:
    """An existing match on any representation takes precedence over an unmatched model."""
    keys: set[str] = set()
    for device in devices:
        info = DiscoveryManager.get_model_information_from_device(device)
        if not info:
            continue
        if info.manufacturer.lower() == MANUFACTURER_WLED.lower() or await library.find_models(info):
            return None
        if key := _product_key(device, info.manufacturer, info.model_id or info.model):
            keys.add(key)
    return min(keys, default=None)


async def collect_missing_profiles(hass: HomeAssistant) -> dict[str, int]:
    """Count each physical device once, including devices with multiple control entities."""
    try:
        library = await ProfileLibrary.factory(hass)
    except LibraryError as err:
        _LOGGER.debug("Skipping missing profile analytics because the library is unavailable: %s", err)
        return {}

    candidates = _candidate_devices(hass, library)
    counts: Counter[str] = Counter()
    while candidates.devices:
        related = _related_devices(hass, next(iter(candidates.devices)))
        group = [candidates.devices.pop(key) for key in related if key in candidates.devices]
        if candidates.batteries.isdisjoint(related) and (key := await _missing_key(library, group)):
            counts[key] += 1
    ranked = sorted(counts, key=lambda key: (-counts[key], key))
    return {key: counts[key] for key in ranked[:MAX_MODELS]}
