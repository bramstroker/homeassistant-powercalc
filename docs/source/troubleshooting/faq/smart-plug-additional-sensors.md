# Why does Powercalc create extra sensors for my smart plug?

Some smart plugs measure the appliance plugged into them but leave out the power they use themselves.
Powercalc estimates the plug's own consumption with the `_device_power` and `_device_energy` sensors.

To see the combined consumption, enable [Include measured appliance power](../../library/device-types/smart-switch.md#include-measured-appliance-power).
Use **Total energy** in the Energy dashboard and leave out the two individual energy sensors to avoid double counting.

To skip discovery of self-consumption profiles, use [exclude_self_usage](../../library/discovery.md#excluding-self-usage).
