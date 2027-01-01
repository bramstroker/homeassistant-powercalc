# How do I fix a missing entity warning?

Open **Settings → System → Repairs** in Home Assistant. The warning shows the missing entity ID and the affected Powercalc configuration.

## Hide a warning

If you're waiting for a device to come back or a migration to finish, open the warning and select **Ignore**. This hides only that warning and leaves your Powercalc configuration and sensor history unchanged.

To find it again, open the three-dot menu in **Repairs** and select **Show ignored repairs**. Open the warning and select **Unignore** to show it again, or **Replace source** to fix it directly.

If the original entity returns, Powercalc clears the warning automatically. If it goes missing again, you'll see a new warning.

## Replace a missing entity

Powercalc follows source entity ID changes in the Home Assistant entity registry. If you replace a device or change an MQTT entity's `unique_id`, Home Assistant may register a new entity instead.

If the repair offers **Replace source**, select it, choose the replacement and submit the form. Powercalc keeps the existing sensors and their history. For example, you can replace `switch.old_plug` with `switch.new_plug` without recreating the virtual power sensor. Virtual power sensors require a source in the same domain. Real power configurations require a power sensor.

If **Replace source** is unavailable, check the fields listed in the warning manually. This applies to YAML, device-bound virtual power profiles, groups and templates.

1. Find the replacement entity in **Settings → Devices & services → Entities**.
2. Edit the affected Powercalc sensor or group. Select the replacement or remove the reference if you no longer need it. For YAML, edit the indicated field and [reload Powercalc](../../actions/reload.md).
3. Check that the warning has cleared.

## When does Powercalc report a missing entity?

Powercalc checks explicit entity IDs after Home Assistant starts and when you reload the configuration. It also watches for entities being added, renamed or removed. An entity that still exists with state `unknown` or `unavailable` does not trigger a missing entity warning.

Powercalc can identify literal references such as `states('sensor.plug_power')` in templates. It cannot reliably identify IDs assembled from variables at runtime.
