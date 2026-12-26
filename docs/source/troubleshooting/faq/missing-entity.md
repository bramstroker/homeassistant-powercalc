# How do I fix a missing entity warning?

Open **Settings → System → Repairs** in Home Assistant. The warning shows the missing entity ID, the affected Powercalc configuration and the fields that use it.

For example, if the Kitchen group still lists `sensor.old_plug_power` under `group_power_entities` after you replace a plug, the group can keep reporting a total that leaves out the new plug.

1. Find the replacement entity in **Settings → Devices & services → Entities**.
2. Edit the affected Powercalc sensor or group. Select the replacement or remove the reference if you no longer need it. For YAML, edit the indicated field and [reload Powercalc](../../actions/reload.md).
3. Check that the warning has cleared. If you restore the original entity ID, Powercalc clears the warning automatically.

Powercalc checks explicit entity IDs after Home Assistant starts and when you reload the configuration. It also watches for entities being added, renamed or removed. An entity that still exists with state `unknown` or `unavailable` does not trigger a missing entity warning.

Powercalc can identify literal references such as `states('sensor.plug_power')` in templates. It cannot reliably identify IDs assembled from variables at runtime.
