from typing import ClassVar, cast

from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.typing import ConfigType

from custom_components.powercalc.const import SensorKind
from custom_components.powercalc.device_binding import bind_entity_to_registry_metadata
from custom_components.powercalc.device_naming import DeviceName


class BaseEntity(Entity):
    device_name: DeviceName | None = None
    sensor_kind: ClassVar[SensorKind] = SensorKind.OTHER

    @property
    def source_entity(self) -> str | None:
        """Return the primary source entity ID when this sensor has one."""
        return None

    def enable_device_naming(self) -> None:
        """Use a translated relative name after legacy names and IDs have been consumed."""
        # Without a registry entry HA cannot prefix a relative name with the device.
        if self.device_name is None or not self.unique_id:
            return
        self._attr_has_entity_name = True
        self._attr_translation_key = self.device_name.translation_key
        self._attr_translation_placeholders = self.device_name.placeholders or {}
        del self._attr_name

    async def async_added_to_hass(self) -> None:
        """Bind configured registry metadata."""
        await super().async_added_to_hass()

        # Remove previous_device_id and the listener refresh below once
        # MIN_HA_VERSION reaches 2026.11.0. Earlier versions subscribe using
        # the old registry entry when a YAML entity is bound to a device.
        previous_device_id = self.registry_entry.device_id if self.registry_entry else None
        bind_entity_to_registry_metadata(
            self.hass,
            self.entity_id,
            cast(DeviceEntry | None, getattr(self, "_powercalc_device_entry", None)),
            cast(ConfigType | None, getattr(self, "_sensor_config", None)),
        )
        if self.has_entity_name and self.registry_entry and self.registry_entry.device_id != previous_device_id:
            self._async_subscribe_device_updates()


def enable_device_naming(entities: list[Entity]) -> None:
    for entity in entities:
        if isinstance(entity, BaseEntity):
            entity.enable_device_naming()
