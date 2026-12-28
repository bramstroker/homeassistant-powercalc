# About Powercalc

**Powercalc** is a custom component for Home Assistant that estimates the power consumption of lights, fans, smart speakers and other devices without a built-in power meter, using virtual sensors. Light usage is calculated with different strategies based on brightness, hue/saturation and color temperature, while other devices use a generic calculation based on their relevant attributes.

On top of power and energy sensors, Powercalc also creates cost sensors to track spending, utility meters to break usage down by day, week or month, and group sensors to combine devices, rooms or your whole home into a single total.

Follow [Quick start](quick-start.md) to install Powercalc and create your first sensor.

## What would you like to track?

| Goal | Where to start |
| --- | --- |
| Estimate the power of a dimmable light | Check the [profile library](library/library.md) for measured values at different brightness levels. |
| Track an appliance with a known power draw | Use a [fixed strategy](strategies/fixed.md) with its on/off entity. |
| Account for a camera that has no Home Assistant entity | Enter its daily consumption or wattage in [Daily fixed energy](sensor-types/daily-energy.md). |
| Find out how much electricity is unaccounted for | Compare the main meter with [tracked and untracked power](sensor-types/group/tracked-untracked.md). |
| Follow the cost of a room or appliance | Set up a [cost sensor](sensor-types/cost-sensor.md) using your energy price. |

See the [automation examples](cookbook/automations.md) for ways to act on these readings and the [known limitations](troubleshooting/limitations.md) for help interpreting them.

:material-github: [Github project](https://github.com/bramstroker/homeassistant-powercalc)

:material-library: [Profile library](https://library.powercalc.nl)

:material-coffee: [Buy Me A Coffee](https://www.buymeacoffee.com/bramski)

![](img/logo2.svg){: style="height:250px;width:250px"}
