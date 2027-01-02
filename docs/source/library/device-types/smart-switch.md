# Smart switch

Used for smart plugs / smart switches which can toggle a connected device on or off.

## JSON

Below are different examples of how to configure a smart switch device in the library.
Depending on the capabilities of the smart switch, select the appropriate configuration.

## Smart switch without built-in powermeter

The profile will provide self-usage measurements for the smart switch itself, and will ask the user to provide the power consumption of the connected device.

```json
{
  "standby_power": 0.3,
  "standby_power_on": 0.7,
  "device_type": "smart_switch",
  "calculation_strategy": "fixed"
}
```

!!! note
    Required fields are omitted in this example for brevity. For the full list of required fields see the [model structure](../structure.md)

When this profile is discovered, the user will be asked to provide the power consumption of the connected device.
Assuming the user provides a value of 50W the following power values will be calculated:
- ON: 50.7W
- OFF: 0.3W

!!! note

    During the configuration flow the user also has the option to toggle `self_usage_included` on or off.
    When toggled on the power when ON will be 50W instead of 50.7W, in the example above.

## Smart switch with built-in powermeter

A built-in meter may include the switch's own consumption. Check its [metering scope](../structure.md#device-specs) for power and energy separately. By default, Powercalc estimates the switch's own consumption separately.

```json
{
  "standby_power": 0.3,
  "standby_power_on": 0.7,
  "device_type": "smart_switch",
  "device_specs": {
    "power_monitoring": true
  },
  "calculation_strategy": "fixed",
  "only_self_usage": true
}
```

Because of `only_self_usage` the sensors are named `{} Device Power` and `{} Device Energy` instead of `{} power` and `{} energy`,
so they don't conflict with the power entities the switch already provides. This naming is applied by Powercalc itself,
a profile must never set `power_sensor_naming` or `energy_sensor_naming`.

Following the example above, the following power values will be calculated:
- ON: 0.7W
- OFF: 0.3W

### Include measured appliance power

If the meter excludes the plug's own consumption, enable **Include measured appliance power** during setup.
For an existing plug, open its Powercalc options and choose **Plug and appliance totals**.
This option is off by default. It appears for single-relay `only_self_usage` profiles with `device_specs.power_monitoring`
set to `true` and a suitable power sensor on the same Home Assistant device.
Powercalc preselects the sensor if there is only one. If there are several, choose the one that measures the connected appliance.

For a plug named `plug_pow_pc`, Powercalc adds two sensors to the device.

| Sensor | Calculation |
| --- | --- |
| `sensor.plug_pow_pc_total_power` | With the appliance drawing 100 W, the total is 100.7 W. With the relay off and the meter reading 0 W, the total is 0.3 W. |
| `sensor.plug_pow_pc_total_energy` | Powercalc adds the plug's estimated energy to the appliance's measured energy, or integrates total power. At 100.7 W for one hour, this adds 0.1007 kWh. |

When you enable utility meters or cost sensors, they use **Total energy** and include both the plug and the appliance.
For example, the daily meter is `sensor.plug_pow_pc_total_energy_daily` and the cumulative cost is `sensor.plug_pow_pc_total_energy_cost`.

!!! warning "Existing dashboards and automations"
    Enabling **Include measured appliance power** on an existing plug hides its self-consumption utility meters and cost sensors.
    They stop updating and become unavailable. Update any dashboards and automations that use them to reference the new total-based sensors.
    Turning the option off restores the original meters and cost sensors with their existing entity IDs.

If the power reading already includes the plug, leave totals disabled. If only the energy
counter includes the plug, choose **Calculate from power** to avoid counting the plug twice.
For configurable meters, verify the current setting before enabling totals.

Under **Energy source**, Powercalc preselects the appliance's energy meter if there is only one suitable counter.
If there are several, choose the one that measures lifetime consumption. Avoid daily, monthly and returned energy counters.
If you're unsure, choose **Calculate from power**. You can change this choice later in the plug options.

Powercalc only offers counters with the `total_increasing` state class. A `total` sensor can decrease during normal operation,
which could look like a meter reset. If there are no suitable counters or the plug has multiple power sensors,
Powercalc calculates energy from **Total power**.

The initial total includes readings available at setup. A meter that first reports later contributes only increases after its first reading.
When you switch counters, Powercalc keeps the total and uses the selected counter's first reading as its new starting point, even if you used that counter before.
Resetting **Total energy** leaves the individual readings untouched. If a meter is offline during the reset, its first reading when it comes back becomes the new starting point.

Powercalc ignores counter drops of up to 10%. A larger drop may indicate a reset. Powercalc counts from zero once the counter rises again and is still more than 10% below its pre-drop value.
This prevents a brief zero reading from doubling the total.

When you enable totals, Powercalc hides **Device power** and **Device energy**. They keep recording the plug's own consumption.
You can make them visible again in Home Assistant. Turning off totals restores the sensors that Powercalc hid for this option.
The appliance meters keep their existing visibility settings.

You can disable either or both of the plug's own consumption sensors. Powercalc then integrates **Total power** and applies your energy outlier filter settings.
If the plug's own power sensor is disabled, Powercalc uses the profile's on and off values. Plugs without a relay entity use the on value.
Powercalc follows sensor renames and keeps the accumulated total when you disable or re-enable the plug's own sensors.

Disabling the appliance energy meter also switches Powercalc to integrating **Total power**.
When you re-enable the sensors, Powercalc keeps integrating until it has a fresh meter reading. That reading becomes the starting point for future increases, so a delayed reading cannot add the same consumption twice.
If the meter is only temporarily unavailable, Powercalc keeps its last reading and counts the increase when the meter comes back.

Keep **Total power** enabled whenever Powercalc uses it to calculate **Total energy**. You can hide **Total power** in Home Assistant if you only want to see the energy sensor.

Use **Total energy** alone for this plug in the Energy dashboard. Adding the individual energy sensors as well would count consumption twice.
Powercalc skips the totals when selecting group members automatically. You can still add them explicitly to a [custom group](../../sensor-types/group/custom.md).

Changing the selected meter or turning off the option leaves the original sensors and their history intact.

## Smart switch with multiple relays

Some smart switches have multiple relays, each controlling a different device.
To integrate this you can utilize the [multi_switch](../../strategies/multi-switch.md) calculation strategy.

Examples of this type of smart switch are:

- TP-Link Kasa HS300
- Shelly 2.5

```json
{
  "calculation_strategy": "multi_switch",
  "device_specs": {"power_monitoring": true},
  "discovery_by": "device",
  "standby_power": 0.25,
  "multi_switch_config": {
    "power": 0.8
  },
  "only_self_usage": true
}
```

This configuration will set the self usage of the switch to 0.25W, for each relay which is activated 0.8W will be added.
So assuming switch with 4 relays, and 2 are activated the following power values will be calculated:
2 * 0.8 + 0.25 = 1.85W

## Measure

Select **Smart switch** in the [Measure app](../../contributing/measure/index.md). The automated runner measures the switch's own power use, not an appliance connected to its output. **Disconnect every load from every relay output** and disable automations that could switch a relay during the run. The ready screen asks you to confirm this before PowerCalc operates any relay.

Connect a precise external power meter upstream of the switch. Its resolution must be good enough to distinguish the switch's small off and on power draws. Do not assume the built-in meter can isolate the switch's own consumption. When the external meter cannot resolve these low readings, a calibrated resistive dummy load may be connected **in parallel with the switch**, upstream of the relay outputs. Never connect the dummy load to a switched output. Follow the [low-power measurement guide](../../contributing/measure/low-power-measurements.md).

Select one relay for a fixed profile, or all relays on the same Home Assistant device for a `multi_switch` profile. State whether the switch has built-in power monitoring; this sets `device_specs.power_monitoring`. PowerCalc repeats the off and on measurements, checks their consistency, saves the individual readings, and restores the original relay states when it finishes or is cancelled.

For multiple relays, PowerCalc measures an all-off baseline, each relay on separately, and all relays on. The relays must have sufficiently similar self-consumption increments for the shared `multi_switch_config.power` value. Multi-relay profiles use `only_self_usage: true` whether or not the device has built-in power monitoring. Model the appliances connected to its outputs separately. For a single relay without built-in power monitoring, the fixed profile can ask the user for the connected appliance's power as described above.
