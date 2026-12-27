# Device types

Here you can find information about how to setup specific device types for the library.

## :material-air-conditioner: [Air conditioner](air-conditioner.md)

## :material-air-purifier: [Air purifier](air-purifier.md)

## :material-camera: [Camera](camera.md)

## :material-blinds-horizontal: [Cover](cover.md)

## :material-access-point: [Generic IoT](generic-iot.md)

## :material-air-humidifier: [Humidifier](humidifier.md)

## :material-lightbulb: [Light](light.md)

## :material-meter-electric: [Power meter](power-meter.md)

Smart power meter. Powercalc profiles can be used to define the self usage of the IoT device itself.

## :material-printer: [Printer](printer.md)

## :material-set-top-box: [Set-top box](set-top-box.md)

Set-top boxes and streaming media players represented by a Home Assistant `media_player` entity.

## :material-arrow-up-down-bold: [Smart dimmer](smart-dimmer.md)

Smart dimmers are devices that can control the brightness of a light. They are often used in combination with LED lights.

## :material-electric-switch: [Smart switch](smart-switch.md)

Used for smart plugs / smart switches which can toggle a connected device on or off.

## :material-speaker: [Smart Speaker](smart-speaker.md)

## :material-ip-network: [Network](network.md)

## :material-robot-vacuum: Vacuum robot

For a `vacuum_robot` profile, `standby_power` is the steady power in watts measured at the wall with the fully charged robot resting on its dock.
Wait for charging, emptying, washing and drying to finish and for the power reading to settle.
If you only measured the empty dock or a charging curve, omit `standby_power`. A battery reading of 100% can still include charging.

Model the empty dock as a separate branch of the [composite strategy](../../strategies/composite.md) while the robot is away.
For example, the Roborock Qrevo S Pro draws 0.3 W with the robot away and 2 W at rest on the dock. Its `standby_power` is 2 W.
A top-level `calculation_enabled_condition` that only enables calculation when docked would apply that 2 W while the robot is away.

See [Recording a vacuum and dock](../../contributing/measure/modes.md#recording-a-vacuum-and-dock) for measurement guidance.

## :material-water-boiler: [Water heater](water-heater.md)
