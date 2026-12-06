# Custom group

Create a group with a custom name and add individual power and energy sensors to it.

## Create group with GUI

You can create a new group with the GUI using this button.

[![config_flow_start](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=powercalc)

When this is not working.

- Go to `Settings` -> `Devices & Services`
- Click `Add integration`
- Search and click `Powercalc`

Select `Group` -> `Custom` and follow the instructions.

!!! tip

    After you have created a group you can directly assign a virtual power sensor to it when creating the power sensor by selecting the group in the `Group` field.
    You can also create group directly from the power sensor creation page, by filling in a custom group name in the `Group` field.

!!! warning

    Currently sensors registering negative energy values are not supported in groups.

### Energy history

With Recorder enabled, **Import energy history** combines the hourly statistics
of the selected members when you create a Custom group that sums energy sensors.

The preview shows the sources, the import period, the resulting total and any
gaps PowerCalc detected. Unavailable energy members are listed as gaps.
With **Start at zero** disabled, the import covers the energy members that
are available when you review the preview.

PowerCalc imports the history into the long-term statistics of the group's own
sensors: hourly energy into the energy sensor and, when the group has power
members, the summed hourly mean power into the power sensor. Each hour of
power history sums the members that have statistics for that hour. A power
member that started recording later, stopped recording or skipped hours is
left out of those hours and listed as a gap in the preview. When no energy
member has statistics, the preview shows no total and only the power history
is imported.
The group sensors start tracking their members immediately. PowerCalc imports
the history in the background and retries while Recorder is busy. Once
Recorder compiles a five-minute sample for the new group, PowerCalc aligns
the live energy statistics with the imported total. The Energy dashboard
and other consumers of long-term statistics can then use the full series.
If Recorder excludes the group's energy sensor, or compiles no statistics for
it within a week, PowerCalc keeps the imported history but stops waiting to
align the live statistics.

Imported meter readings continue the group sensor's live readings, so a group
that starts at zero shows negative readings for the imported period. The
Energy dashboard uses the cumulative sums, which are not affected.

If the group sensor's entity ID already has statistics from before you
confirmed the plan, PowerCalc keeps those statistics and skips the import.

If a member has a historical reading and goes offline before the group
starts, its consumption between the last historical reading and its first
live reading can form a gap. With **Start at zero** disabled, PowerCalc
skips the energy import in this case to avoid counting the member's initial
meter reading as additional consumption.

#### Backfill an existing group

Open the options for an existing Standard group and select **Backfill group
history**. PowerCalc uses the current members to reconstruct complete hours
before the group was created or first recorded statistics, whichever came
first. Review the sources if the group's membership has changed.

The group needs its own Recorder statistics for the type of history you are
importing. You can confirm a backfill once per group, and groups that imported
history when they were created don't offer it. The same sensors stay
in the Energy dashboard, and their live readings stay as they are. PowerCalc
adds the historical energy to the stored cumulative sums while preserving the
amount already attributed to each recorded hour. It skips a sensor if it
finds overlapping statistics before writing.

## Create group with YAML

You can combine the `entities` option and `create_group` to group individual power sensors into a group.

```yaml
powercalc:
  sensors:
    - create_group: All hallway lights
      entities:
        - entity_id: light.hallway
        - entity_id: light.living_room
          linear:
            min_power: 0.5
            max_power: 8
```

This will create the following entities:

- sensor.hallway_power
- sensor.hallway_energy
- sensor.living_room_power
- sensor.living_room_energy
- sensor.all_hallway_lights_power (group sensor)
- sensor.all_hallway_lights_energy (group sensor)

### Nesting groups

You can also nest groups, this makes it possible to add an entity to multiple groups.

```yaml
powercalc:
  sensors:
    - create_group: All lights
      entities:
        - entity_id: light.a
        - entity_id: light.b
        - create_group: Upstairs lights
          entities:
            - entity_id: light.c
            - create_group: Bedroom Bob lights
              entities:
                - entity_id: light.d
```

Each group will have power sensors created for the following lights:

- All lights: `light.a`, `light.b`, `light.c`, `light.d`
- Upstairs lights: `light.c`, `light.d`
- Bedroom Bob lights: `light.d`

!!! warning

    a maximum nesting level of 5 groups is allowed!

## Hide individual sensors

To hide individual power sensors, and only have the group sensor available in HA GUI you can use the `hide_members` option.
When you used the GUI to create the group sensor you can use the `Hide members` toggle.

## Adding non powercalc sensors

Sometimes you want to add some power and energy sensors to your group which already exist in your HA installation.
For example some Zwave/Zigbee plug with built-in power monitoring.

In YAML you can use the `power_sensor_id` and `energy_sensor_id` options for that.
Let's assume your smart plug provides `sensor.heater_power` and `sensor.heater_kwh`. We want to add these to the group `Living Room`.

You can use the following configuration:

```yaml
powercalc:
  sensors:
    - create_group: Living Room
      entities:
        - power_sensor_id: sensor.heater_power
          energy_sensor_id: sensor.heater_kwh
        - entity_id: light.hallway #Powercalc sensor
```

!!! note

    When you don't supply `energy_sensor_id`, but only `power_sensor_id` powercalc tries to find a related energy sensor on the same device.
    When it cannot find one Powercalc will create an energy sensor.

If you use the GUI to create the groups you can use `Additional power entities` and `Additional energy entities` options.

![group_additional_entities](../../img/group_additional_entities.png)

Also see [Real power sensor](../real-power-sensor.md)

## Automatically include entities

Powercalc has some options to automatically include entities in your group matching certain criteria.
This can be useful to you don't have to manually specify each and every sensor.

See [include entities](include-entities.md) for more information.

## Force creating Riemann sum sensor

By default the group energy sensor created by Powercalc is a simple sum of the energy sensors of the individual entities.
When you have `create_energy_sensor: false` for the individual entities, the group energy sensor will not be created.
`force_calculate_group_energy` can be used to force the creation of a Riemann sum sensor for the group. This will take the group power sensor as the source and integrate it over time.

For example:

```yaml
powercalc:
  sensors:
    - create_group: all lights
      create_energy_sensor: true
      force_calculate_group_energy: true
      entities:
        - create_group: living lights
          create_energy_sensor: false
          entities:
            - entity_id: light.tv_lamp
            - entity_id: light.reading_light
            - ...
```

This way you can still create an energy sensor even when the individual entities don't have one.
When you are not interested in the individual energy sensors of each light this could be a good solution.

!!! important

    Beware that if your group also consists of [daily energy](../daily-energy.md) sensors the Riemann sum sensor will not be accurate, as it's could be missing the data of this sensor, because it does not always have a power sensor.
    So you only must use this option when the group power sensor contains all the power data from individual entities.

## Action get_group_entities

Powercalc provides an action [`Powercalc: get group entities`](../../actions/get-group-entities.md) to get all entity_id's of group members.

## Action debug_group

Powercalc also provides an action [`Powercalc: debug group`](../../actions/debug-group.md) to inspect the current group total and the current value of each member in the group unit.
