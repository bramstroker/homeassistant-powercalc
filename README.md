<!-- ha-marketplace:exclude-start -->
![Version](https://img.shields.io/github/v/release/bramstroker/homeassistant-powercalc?style=for-the-badge)
![Downloads](https://img.shields.io/github/downloads/bramstroker/homeassistant-powercalc/total?style=for-the-badge)
![Contributors](https://img.shields.io/github/contributors/bramstroker/homeassistant-powercalc?style=for-the-badge)
![Marketplace installs](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fapi.powercalc.nl%2Fanalytics%2Fsummary%3Fsource%3Dreadme&query=%24.marketplace_installs&label=Marketplace%20installs&color=0075b8&style=for-the-badge)
[![Power profiles](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fapi.powercalc.nl%2Flibrary&query=%24.profile_count&label=Power%20profiles&color=0075b8&style=for-the-badge)](https://library.powercalc.nl)
[![Coverage Status](https://img.shields.io/coveralls/github/bramstroker/homeassistant-powercalc/badge.svg?branch=master&style=for-the-badge)](https://coveralls.io/github/bramstroker/homeassistant-powercalc?branch=master)
<!-- ha-marketplace:exclude-end -->

# <img src="https://docs.powercalc.nl/img/logo2_light.svg" alt="Powercalc" width="300">

## Track energy use without extra smart plugs

Powercalc creates **virtual power and energy sensors** for devices that don't report their own consumption. See how many watts your lights use when dimmed, track your fan's daily energy use in kWh, or estimate what your speakers cost on standby.

**[Find your device in the profile library](https://library.powercalc.nl)** · Browse 850+ power profiles, including Philips Hue lights, IKEA devices and Sonos speakers.

<!-- ha-marketplace:exclude-start -->
[![Open Powercalc in the Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=bramstroker&repository=homeassistant-powercalc&category=integration)
<!-- ha-marketplace:exclude-end -->

## Compare devices in the Energy Dashboard

Add Powercalc's energy sensors under **Settings → Energy → Individual devices** in Home Assistant. Compare devices by hour or group them by room to see where your electricity goes.

![Home Assistant Energy Dashboard showing hourly energy use by device](https://raw.githubusercontent.com/bramstroker/homeassistant-powercalc/master/docs/source/img/energy_dashboard_individual_devices.png)

## Set up your first sensor

1. **Choose a device.** Powercalc can discover supported models and suggest a profile. For other devices, you can enter a fixed wattage or configure a custom calculation.
2. **Check the estimate.** Powercalc uses information such as brightness, color or fan speed to estimate power as the device changes state.
3. **Track usage over time.** Add a cost sensor with your electricity tariff or a utility meter for daily, weekly or monthly totals.

[Quick start guide](https://docs.powercalc.nl/quick-start/) · [Full documentation](https://docs.powercalc.nl)

![Powercalc sensors in Home Assistant](https://raw.githubusercontent.com/bramstroker/homeassistant-powercalc/master/docs/source/img/preview.gif)

---

## Contribute a device profile

Help other users estimate their energy use by [sharing your measurements](https://docs.powercalc.nl/contributing/measure/) or contributing a new device profile.

See [CONTRIBUTING.md](CONTRIBUTING.md) to get started, and the [Code of Conduct](CODE_OF_CONDUCT.md) for how we work together.

---

## Licensing

The [Powercalc profile dataset](profile_library/LICENSE.md) is available under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The software remains
under the [MIT License](LICENSE).

## Support the project

If Powercalc helps you track your energy use, [star Powercalc on GitHub](https://github.com/bramstroker/homeassistant-powercalc) or [buy me a coffee](https://www.buymeacoffee.com/bramski).

---

## Powered by

[![JetBrains logo.](https://resources.jetbrains.com/storage/products/company/brand/logos/jetbrains.svg)](https://jb.gg/OpenSource)
