# Open Home Assistant follow-ups

Recheck these against the current checkout and supported versions on each review. When maintaining
this list, add deferred work with its source and revisit condition, and remove resolved items.

## Platform constants

[18 December 2026](https://contributors.home-assistant.io/blog/2026/12/18/platform-constants/) · Removal in HA 2028.2

- Check runtime imports in `strategy/linear.py`, `strategy/lut.py` and `sensors/cost.py` and matching test imports.
  The `TYPE_CHECKING` branch does not protect imports at runtime. Missing constants can prevent integration setup.
- Use the platform state attribute enums for state reads. Light, media player and sensor replacements are
  available from 2026.7 and fan percentage from 2026.10. Revisit when 2027.2 is stable and check the advertised
  minimum before dropping compatibility with earlier versions.

## In-place entity ID changes

[12 October 2026](https://contributors.home-assistant.io/blog/2026/10/12/new-entity-lifecycle-hooks/) · Fallback removed in HA 2027.11

- HA 2026.11 adds `async_entity_id_changed`. Custom classes with add or remove hooks retain remove-and-add
  behaviour until they opt in. Revisit when 2027.3 is stable or sooner for rename bugs.
- Check every class defining lifecycle hooks, including subclasses. Call the parent hook and migrate
  `DATA_ENTITIES` and `DATA_GROUP_ENTITIES` in `sensor.py`, standby and active power in `sensors/power.py`
  and group member history in `PreviousStateStore` in `sensors/group/custom.py`.
- Test live power, energy, group and utility meter renames, continued updates, preserved totals and cleanup.

## Conditional flow fields

[21 October 2026](https://contributors.home-assistant.io/blog/2026/10/21/form-fields-visible/) · Optional from HA 2026.11

- Revisit when 2027.3 is stable and the advertised minimum permits it. In `flow_helper/schema.py`, show
  `energy_filter_outlier_max_step` only when `energy_filter_outlier_enabled` is true.
- Check that `fill_schema_defaults` preserves visibility metadata and test disabling and re-enabling a
  previously configured filter. Home Assistant discards hidden values on submission.
