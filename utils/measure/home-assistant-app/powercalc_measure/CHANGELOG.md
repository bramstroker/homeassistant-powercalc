# Changelog

## Unreleased

## 0.15.0 - 2027-01-01

- #5215 Use the Home Assistant Marketplace in installation docs @bramstroker
- #5216 Update Measure to Python 3.15 and align CI runtimes @bramstroker
- #5425 Speed up the Powercalc and measure test suites @bramstroker
- #5457 License Powercalc profile data under CC BY 4.0 @bramstroker
- #5474 Reduce duplication in Powercalc and its measurement tools @bramstroker

### 🚀 Features

- #5199 Offer all relays of a multi-channel device @Maxik933
- #5237 Show the session name while a measurement session is open @kirill-morozov-n
- #5390 Standardize robot vacuum standby power with the robot docked @bramstroker

### 🐛 Bug Fixes

- #5195 Offer the session name for every measurement type @Maxik933
- #5203 Address SonarCloud findings across PowerCalc and Measure @bramstroker
- #5316 Keep light color temperature commands inside the advertised range @Maxik933

## 0.14.3 - 2026-11-18

### 🐛 Bug Fixes

- #5126 Normalize CSV line endings in measurement profile exports @bramstroker
- #5152 Infer vacuum charging from docked state and battery level @bramstroker
- #5177 fix(measure): accept smart switch readings as run evidence @Maxik933

## 0.14.2 - 2026-11-06

- #5113 Addition of a KNX connection for Gen3/Gen4 and Matter certification for Shelly Gen3 devices @Maxik933

### 🐛 Bug Fixes

- #5087 Apply power meter changes to the current measurement session @bramstroker
- #5088 Show skipped recording samples and Home Assistant read recovery @bramstroker
- #5089 Clarify recorder idle-state validation failures @bramstroker
- #5095 Support plotting inherited power profile configurations @bramstroker
- #5105 Separate session power meter settings from global defaults @bramstroker

## 0.14.1 - 2026-10-25

### 🐛 Bug Fixes

- #5013 fix(measure): hold out a block when the episode split leaves too little training data @Maxik933
- #5028 Use fresh unchanged power reports and correct vacuum analysis advice @bramstroker

## 0.14.0 - 2026-10-20

### 🚀 Features

- #5015 Add labels to recordings in the measure app @bramstroker

### 🐛 Bug Fixes

- #5022 Handle missing entity name flags in Measure registry responses @bramstroker

## 0.13.1 - 2026-10-19

### 🐛 Bug Fixes

- #5004 Model vacuum post-charge settling separately from standby @bramstroker

## 0.13.0 - 2026-10-11

### 🚀 Features

- #4955 Support multi-outlet Shelly meters in the Measure app @bramstroker

### 🐛 Bug Fixes

- #4954 Improve vacuum charging validation and Mova activity modelling @bramstroker
- #4966 Show backend errors when recording more measurements @bramstroker
- #4967 Show dates for measurement recording files @bramstroker

## 0.12.0 - 2026-10-03

### 🚀 Features

- #4921 Improve measure app entity pickers and vacuum entity filtering @bramstroker

### 🐛 Bug Fixes

- #4920 Improve Measure app log timestamps and health-check filtering @bramstroker

## 0.11.0 - 2026-10-02

### 🚀 Features

- #4884 Extend recorder complex profiles to more device types @bramstroker
- #4885 Choose device type before measurement method @bramstroker
- #4888 Add automated smart switch measurement @bramstroker
- #4896 Measure fixed self consumption for device profiles @bramstroker

### 🐛 Bug Fixes

- #4892 Fix speaker measurements when turn-off is unsupported @bramstroker
- #4914 Allow vacuum profile analysis from a single cycle @bramstroker

## 0.10.0 - 2026-09-27

- #4881 Centralize vacuum entity rules and expand integration mappings @bramstroker

### 🚀 Features

- #4880 Automatically select vacuum recording entities @bramstroker
- #4882 Support portable Valetudo dock entity references @bramstroker

## 0.9.0 - 2026-09-26

- #4875 Improve analyser validation and simplify domain models @bramstroker

### 🚀 Features

- #4867 Add developer setting to accept 0 W readings @bramstroker
- #4874 Analyse vacuum dock activities in the measure recorder @bramstroker

### 🐛 Bug Fixes

- #4860 Call media_player.volume_mute for the muted speaker baseline @LaurensBot

## 0.8.0 - 2026-09-26

### 🚀 Features

- #4826 Autofill device connectivity in PowerCalc Measure @bramstroker
- #4827 Allow changing the setup when remeasuring standby @bramstroker
- #4839 Exclude transient effect commands from Measure recordings @bramstroker
- #4858 Store profile LUTs as plain CSV and compress on installation @bramstroker

### 🐛 Bug Fixes

- #4818 Clarify measurement description and setup guidance @bramstroker
- #4824 Warn when standby estimate metadata changes @bramstroker
- #4828 Make standby calibration recoverable and tighten setup validation @bramstroker
- #4850 Clarify vacuum measurement results and profile preparation @bramstroker

## 0.7.1 - 2026-09-20

- #4751 Tapo smart support @TheLexus
- #4760 Rename profile EAN field to GTIN @bramstroker
- #4790 Improve vacuum recording entity capture @bramstroker
- #4796 Simplify measurement package layout and app routes @bramstroker
- #4801 Extend measurement backend behavior coverage @bramstroker

### 🐛 Bug Fixes

- #4780 Wait for Home Assistant entities after restart @bramstroker
- #4781 Retry transient Shelly rate limits @bramstroker
- #4806 Recover unavailable light standby measurements @bramstroker
- #4813 Keep standby failures from discarding a finished session @bramstroker

## 0.7.0 - 2026-09-13

- #4724 Clean up measure frontend components @bramstroker
- #4725 Rename Use profile step to Submit profile @bramstroker
- #4726 Use repeatable inputs for profile aliases and barcodes @bramstroker
- #4729 Improve measurement setup, recovery, and profile preparation @bramstroker
- #4736 Restrict standalone measurement API access @bramstroker
- #4741 Retry the initial turn-on in set_light_to_maximum_brightness @philscottydev

### 🚀 Features

- #4668 Add recorder profile analyser @bramstroker
- #4711 Explain grouping for larger light measurements @bramstroker
- #4721 Improve measurement setup and profile preparation @bramstroker
- #4727 Add light mode and refine measurement session cards @bramstroker
- #4730 Add controlled entity to the Measure session status sensor @bramstroker

### 🐛 Bug Fixes

- #4702 Clarify repeat measurement action @bramstroker
- #4710 Improve light discovery guidance and preflight stabilization @bramstroker
- #4728 Preserve progress across resumed measurements @bramstroker

## 0.6.0 - 2026-09-02

### 🚀 Features

- #4667 Add entity state capture to recorder. 1st prep for complex profile creation @bramstroker

## 0.5.0 - 2026-08-29

- #4556 Add support for the OWON OWH98xx series power meters @MartinJM

### 🚀 Features

- #4614 Improve power profile contribution consistency @bramstroker

### 🐛 Bug Fixes

- #4592 Fix error with lights not having effect list @bramstroker

## 0.4.1 - 2026-08-21

### 🐛 Bug Fixes

- #4563 Fix connectivity issues broken pipe in measure app @bramstroker

## 0.4.0 - 2026-08-21

- #4441 Reduce test suite duplication with shared helpers @bramstroker
- #4473 Document conventional commits @bramstroker
- #4528 Change min_voltage and max_voltage to voltage_range in library @bramstroker

### 🚀 Features

- #4435 Improve UI of view log button @bramstroker
- #4507 Measure multiple lights directly in measure app @bramstroker
- #4508 Add probe for lower power measurements @bramstroker
- #4513 Add session overview to measure app @bramstroker
- #4518 Add playwright tests @bramstroker
- #4519 Add eslint @bramstroker
- #4521 Add measure status sensor to HA @bramstroker

### 🐛 Bug Fixes

- #4449 Fix sonarcloud issues @bramstroker
- #4451 Anable more ruff rules @bramstroker
- #4549 Potential fix for broken connection after 10000 seconds @bramstroker
- #4552 Fix MODE from .env being split into characters when a dummy load is configured @philscottydev

### 🧰 Maintenance

- #4474 ci: harden repository quality gates @bramstroker
- #4479 chore: refresh lockfiles and enable Renovate lock maintenance @bramstroker

## 0.3.0 - 2026-07-31

- #4428 Cleanup typing @bramstroker

### 🚀 Features

- #4430 Add support for Shelly password authentication @bramstroker
- #4432 Add integration of controlled entity to PR body @bramstroker

### 🐛 Bug Fixes

- #4384 Fix sonarcloud issues @bramstroker
- #4392 Handle repeated zero readings in the measure app @bramstroker
- #4393 Copy github code was not always working @bramstroker

## 0.2.1 - 2026-07-25

### 🐛 Bug Fixes

- #4376 Fix cache issues causing app to serve old stale UI @bramstroker

## 0.2.0 - 2026-07-25

### 🚀 Features

- #4347 Guide users from measurement results to profile contributions @bramstroker
- #4369 Implement automatic github PR generation @bramstroker
- #4372 Add support to use direct TpLink Kasa connection @bramstroker

## 0.1.2 - 2026-07-18

### 🐛 Bug Fixes

- #4343 Tolerate malformed Home Assistant entity registry entries @bramstroker

## 0.1.1 - 2026-07-18

- #4341 Auto-discover charging battery source @bramstroker

## 0.1.0 - 2026-07-18

- #4322 Unify power reading validation @bramstroker
- #4323 Pass explicit session execution context @bramstroker
- #4324 Separate app and CLI runtime dependencies @bramstroker
- #4328 Enforce strict typing across the Measure package @bramstroker
- #4329 Load Measure entity selectors from one snapshot @bramstroker
- #4330 Isolate Measure session logs @bramstroker
- #4331 Probe power meters once during preflight @bramstroker
- #4332 Remove unused power meter extension hook @bramstroker
- #4334 Remove the legacy OCR launcher @bramstroker
- #4336 Speed up Measure CI image builds @bramstroker

### 🚀 Features

- #4315 Get rid of release-drafter and implement own drafter @bramstroker

### 🐛 Bug Fixes

- #4316 Stop controlled devices after measurements @bramstroker
- #4317 Support Kasa power meters on Python 3.14 @bramstroker
- #4318 Reject unstable dummy load calibrations @bramstroker
- #4319 Restrict Home Assistant app adapters @bramstroker
- #4320 Normalize generated profile metadata @bramstroker
- #4321 Validate charging battery sources before measurement @bramstroker
- #4325 Prevent Measure release draft update races @bramstroker
- #4326 Show dummy-load calibration lookup failures @bramstroker
- #4327 Bound recorder plot and diagnostics memory @bramstroker
- #4333 Report the Measure app runtime version @bramstroker
- #4335 Block Measure releases with stale notes @bramstroker
- #4337 Warn before loud speaker measurements @bramstroker

## 0.0.1 - 2026-07-17

- Initial version of the new measure tool with Home Assistant app support.
