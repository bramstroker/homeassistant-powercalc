# Virtual power sensor (manual)

To manually add virtual power sensors for your devices you can use the GUI or add some configuration to `configuration.yaml`.

Powercalc offers various calculation strategies that can be used to establish a new virtual power sensor. Each method is suitable for specific use cases. To learn about all options please see [strategies](../strategies/index.md).

## GUI

You can create new virtual power sensors with the GUI.

Just click the button to directly add a powercalc sensor:

[![config_flow_start](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=powercalc)

When this is not working.

- Go to `Settings` -> `Devices & Services`
- Click `Add integration`
- Search and click `Powercalc`

Select `Virtual power (manual)` and follow the instructions.

After you have walked through the wizard the new powercalc sensor must be created and appear in the list.
When you click on it you can see the entities which are created.
Some options can be changed afterwards, just click `Configure`

### Using one switch for two appliances

If one switch always turns on a lamp and a fan together, create two virtual power sensors with the same source. Give them different names, such as **Ceiling lamp** and **Ceiling fan**, and enter each appliance's own wattage. You can then include the lamp in a lighting group and the fan in a ventilation group.

The UI checks the source and name together when you create or reconfigure a sensor. Capitalization and spaces at the beginning or end do not distinguish names. Existing entries keep their IDs. If the appliances can operate independently, use separate sources so the estimates reflect which appliance is running.

!!! important

    If a template supplies the power reading without a source entity, enter a name for the sensor.

## YAML

To create a power sensor with YAML you'll have to add a new entry under `powercalc->sensors` line in `configuration.yaml`.

Most basic example:

```yaml
powercalc:
  sensors:
    - entity_id: light.my_light
      fixed:
        power: 20
```

For all the possible options see the strategy sections as linked above, [sensor configuration](../configuration/sensor-configuration.md) and the rest of the Powercalc documentation.

YAML sensors do not appear as configuration entries on the Powercalc integration page. If the source has no unique ID, [set a permanent `unique_id`](../configuration/sensor-configuration.md#unique-ids-for-yaml-sensors) to manage entity settings under **Settings → Devices & services → Entities**.

!!! important

    Restart Home Assistant after adding Powercalc for the first time. For later YAML changes, run [`powercalc.reload`](../actions/reload.md).

### Splitting up configuration

Alternatively you could move all powercalc configuration and sensors to a separate YAML file to prevent getting one massive `configuration.yaml` and keep things maintainable.
To do so add the following line to `configuration.yaml`:

```yaml
powercalc: !include includes/powercalc.yaml
```

Now in `powercalc.yaml` add all the global configuration and sensors. You need to omit `powercalc:` in this case.

```yaml
sensors:
  - entity_id: light.my_light
    fixed:
      power: 20
  - entity_id: light.my_light2
    fixed:
      power: 40
```

A third way would be to use the [packages](https://www.home-assistant.io/docs/configuration/packages/) system which Home Assistant provides.
