# Dynamically including entities

Use `include` to select group members and `filter` to narrow down the selection. You can combine `include` with an explicit `entities` list.

Powercalc updates the group when matching power or energy sensors are registered, renamed, moved or removed. It batches registry changes for one second. A group with no matches stays unavailable until a matching sensor appears. Explicit members stay in the group when a filter changes.

During YAML setup, Powercalc can also create sensors for [supported devices](https://library.powercalc.nl) that need no extra configuration. For a new device, add its Powercalc sensor or reload the YAML configuration to run profile discovery again. A template changing value on its own does not trigger a registry update.

To restrict the group to Powercalc sensors, see [Exclude non powercalc sensors](#exclude-non-powercalc-sensors).

## Include


!!! note

    Filters `area`, `floor`, `group`, `domain` and `label` can be used with multiple values.

    ```yaml
      area:
        - bathroom
        - kitchen
    ```

### Area

```yaml
powercalc:
  sensors:
    - create_group: Outdoor
      include:
        area: outdoor
```

This can also be mixed with the `entities` option, to add or override entities to the group. i.e.

```yaml
powercalc:
  sensors:
    - create_group: Outdoor
      include:
        area: outdoor
      entities:
        - entity_id: light.frontdoor
          fixed:
            power: 100
```

### Floor

```yaml
powercalc:
  sensors:
    - create_group: First Floor
      include:
        floor: first_floor
```

This will include all entities that are in areas assigned to the specified floor. Like area filtering, this can be combined with other options:

### Group

Includes entities from an existing Home Assistant [group](https://www.home-assistant.io/integrations/group/) or [light group](https://www.home-assistant.io/integrations/light.group/))

```yaml
powercalc:
  sensors:
    - create_group: Livingroom lights
      include:
        group: group.livingroom_lights
```

### Domain

```yaml
powercalc:
  sensors:
    - create_group: All lights
      include:
        domain: light
```

You might also filter by multiple domains:

```yaml
powercalc:
    sensors:
      - create_group: All lights
        include:
          domain:
            - light
            - switch
```

### Label

Filters entities by a [label](https://www.home-assistant.io/docs/organizing/labels/).
Supports both labels defined on the entity and labels defined on the device.

```yaml
powercalc:
  sensors:
    - create_group: All bluetooth proxy
      include:
        label: bluetooth_proxy
```

### Wildcard

Match certain entity id's by a wildcard pattern

`*` matches any character
`?` matches a single character

When you don't supply any of the above wildcard the filter checks for an exact match of the entity_id

```yaml
powercalc:
  sensors:
    - create_group: Office spots
      include:
        wildcard: light.office_spot_*
```

### Template

```yaml
powercalc:
  sensors:
    - create_group: All indoor lights
      include:
        template: {{expand('group.all_indoor_lights')|map(attribute='entity_id')|list}}
```

!!! warning

    The template option sometimes does not work correctly because of loading order of components in HA which powercalc cannot influence.
    So it's actually discouraged to use this and should only be used when you have no other options.

### All

Include all powercalc sensors and other power sensors of the HA installation in the group.
You can combine that with the filters mentioned below.

```yaml
powercalc:
  sensors:
    - create_group: General
      include:
        all:
```

## Filters

While the `include` options above are used to set the initial entity set for your group, you can also apply additional `filter` options to further narrow down this initial set.
These filters accept the same configuration as the include options described above, but they are applied after the initial entity set is determined by the `include` options.

For example to include all light entities from area outdoor.

```yaml
powercalc:
  sensors:
    - create_group: Outdoor lights
      include:
        area: outdoor
        filter:
          domain: light
```

To further narrow down based on a label:

```yaml
powercalc:
  sensors:
    - create_group: All spots
      include:
        domain: light
        filter:
          label: spotlight
```

### AND/OR/NOT

You can also chain nested filter using and / or / not construction:

```yaml
powercalc:
  sensors:
    - create_group: Outdoor lights
      include:
        area: outdoor
        filter:
          or:
            - domain: light
            - wildcard: switch.pond
            - and:
              - domain: binary_sensor
              - wildcard: "*swimming_pool*"
```

#### NOT

The `not` filter negates the result of the filter(s) it contains. This is useful when you want to exclude certain entities from your group.

```yaml
powercalc:
  sensors:
    - create_group: All lights except bathroom
      include:
        domain: light
        filter:
          not:
            - area: bathroom
```

You can also combine `not` with other filters:

```yaml
powercalc:
  sensors:
    - create_group: Complex filter example
      include:
        domain: light
        filter:
          and:
            - area: living_room
            - not:
                - wildcard: "*ignore*"
```

## Exclude non powercalc sensors

By default all the include options will include any power and/or energy sensor from your system, also power sensors provided by other integrations.
When you don't want that behaviour you can set `include_non_powercalc_sensors` to `false`.

```yaml
powercalc:
  sensors:
    - create_group: Outdoor lights
      include:
        area: outdoor
        include_non_powercalc_sensors: false
```

You can also set this option globally:

```yaml
powercalc:
  include_non_powercalc_sensors: false
```
