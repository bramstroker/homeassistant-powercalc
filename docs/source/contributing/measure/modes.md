# Other measure modes

The measure tool can also help with non-light profiles or one-off readings. All these modes are available in both the [Home Assistant app](home-assistant-app.md) and the [CLI](setup.md), and use the same power meter setup.

## Smart speaker

Use `Smart speaker` for media players where power consumption changes with playback and volume level.

=== "Home Assistant app"

    Select the `media_player` entity when creating the measurement session.

=== "CLI"

    ```env
    MEDIA_CONTROLLER=hass
    ```

    The Home Assistant connection is configured once in your `.env`; see [Home Assistant configuration](setup.md#home-assistant-configuration). The wizard asks for the `media_player` entity.

The runner measures volume levels from `10` through `100` in steps of `10`, then measures the muted or off state. By default it streams pink noise from a Powercalc-hosted URL during each volume measurement.

Some devices, such as Amazon Alexa devices, do not support direct streaming through this service call. In that case, choose the wizard option to disable automatic streaming and start a stable audio source manually.

The generated model uses a `linear` strategy with calibration points and a condition that enables calculation while the entity is playing.

!!! warning

    The smart speaker mode raises the volume up to 100 percent. Keep the speaker in a safe location and protect your hearing before starting.

## Fan

Use `Fan` for Home Assistant fan entities that support percentage control.

=== "Home Assistant app"

    Select the `fan` entity when creating the measurement session.

=== "CLI"

    ```env
    FAN_CONTROLLER=hass
    ```

    The wizard asks for the `fan` entity.

The runner measures percentage values from `5` through `100` in steps of `5`. It waits after each percentage change, then takes an average measurement. It also measures standby after turning the fan off.

The generated model uses a `linear` strategy with percentage calibration points.

## Charging device

Use `Charging device` for devices where charging power can be mapped to battery level. The Home Assistant app currently offers this for `vacuum_robot`. The CLI also supports `lawn_mower_robot`.

=== "Home Assistant app"

    Select the `vacuum` entity when creating the measurement session.

=== "CLI"

    ```env
    CHARGING_CONTROLLER=hass
    ```

    The wizard asks for the `vacuum` or `lawn_mower` entity.

Start with the device as close to empty as possible. The runner waits for charging to start, records power readings while the battery level rises, and then measures trickle charging at 100 percent.

The battery level can come from either:

- An attribute on the main entity, usually `battery_level`.
- A separate sensor entity.

The generated model uses a `linear` strategy with battery-level calibration points and enables calculation while the entity is docked.

## Average

Use `Average` when you need a single average power reading for a device state.

The wizard asks for a duration in seconds. After you press enter, the tool reads the power meter for that duration and prints the average result. This mode does not create a full profile by itself, but it is useful when you manually build a `fixed` profile or need a reliable value for a specific state.

Examples:

- Printer idle power.
- Camera day mode or night mode.
- Set-top box standby power.
- Network device idle power.

## Recorder

Use recording to capture an open-ended power time series. In the Home Assistant app, choose a device type and **Record device states** to create complex-profile source data, or choose **Free measurement** and **Record a Playbook cycle** for a Playbook CSV:

- **A Playbook CSV** writes the existing headerless `elapsed time,power` format used by the [Playbook strategy](../../strategies/playbook.md).
- **Data for a complex power profile (experimental)** records power together with the state and attributes of selected Home Assistant entities. Vacuum recordings filter attributes as described below. Generic devices can produce fixed profiles from one state or scalar attribute. The vacuum recipe can produce activity-based composite profiles with battery charging calibration when repeated episodes provide sufficient evidence.

The CLI always creates a Playbook CSV and stops when you press `CTRL+C`. The app stops the recorder from the running-session screen.

This is useful for:

- Recording program-based devices such as washing machines, dishwashers, and similar appliances.
- Capturing one full appliance cycle as a playbook CSV.
- Comparing different programs before configuring multiple playbooks.
- Checking whether a measurement duration is long enough.

### Complex-profile recordings

Choose the device type, such as camera, printer, or heating, then **Record device states**. Select the primary entity the Powercalc profile will use. The analyser considers the primary entity's state and scalar attributes.
Robot vacuums use **Record vacuum and dock activity**, which selects their dedicated recipe automatically.
The primary entity list follows the domains Powercalc supports for the selected profile type: a camera profile
uses a `camera` entity, while a set-top box uses a `media_player` entity.
Optionally add secondary entities whose states explain power changes, such as a camera's day/night sensor or a
printer's operation-state sensor. The picker shows entities on the primary entity's device or its immediate parent
or children. These need an unambiguous portable reference;
installation-specific entity IDs are never written into the generated profile.

Record every relevant state in two separate runs, using **Record more** after the first run. Earlier recordings
train the model; the latest recording validates it without changing the fitted powers. Every learned value needs
at least five samples in training and five in the latest run. A single recording is retained with guidance to
record more. Older saved generic configurations still use their first selected entity as the primary entity.

Choose **Robot vacuum** and **Record vacuum and dock activity** for guided entity selection and dock activity analysis. See [Recording a vacuum and dock](#recording-a-vacuum-and-dock) below for setup and analysis requirements.

Complex recordings use JSON Lines (`.jsonl`). The first record describes the recording and selected entities; every following sample contains a power reading and entity map. This lets the recorder stream samples safely without holding the complete recording in memory:

```json
{"record_type":"metadata","format_version":1,"recipe":"vacuum_robot","primary_entity_id":"vacuum.robot","entities":[{"entity_id":"vacuum.robot","domain":"vacuum","role":"primary"},{"entity_id":"sensor.robot_battery","domain":"sensor","role":"battery"}]}
{"record_type":"sample","elapsed_seconds":0.0,"power":4.2,"entities":{"vacuum.robot":{"state":"cleaning","attributes":{"battery_level":42}},"sensor.robot_battery":{"state":"42","attributes":{"unit_of_measurement":"%"}}}}
```

Stopping the recording starts analysis automatically. The result includes `analyser.json`. Generic profiles require
at least 90% validation coverage and enough improvement over a constant-power baseline. Each learned state's
mean absolute error must also stay within the larger of 20% of its measured mean power or 0.5 W. Vacuum analysis
uses independent recordings or whole episodes and checks error and coverage for every activity. A `model.json`
is added only when the applicable checks pass. Otherwise, the recording completes with an explanation of what
additional evidence is needed.

Generic analysis fits one categorical input at a time, with 2–20 distinct values. A primary state or attribute
produces a fixed profile; a secondary entity state produces a `stop_at_first` composite. It does not yet combine
multiple signals or fit continuous curves. Device type selects the profile category, not a different fitting recipe.

Because this includes entity attributes, inspect the file for installation-specific or sensitive values before sharing it.
While recording, the measurement screen shows the latest state of every tracked entity beneath the live power chart. Recorded attributes remain in the JSON Lines file rather than the live view.

For a Playbook recording, move the resulting CSV into the Home Assistant playbook directory and configure it as described in the [Playbook strategy documentation](../../strategies/playbook.md).

### Recording a vacuum and dock

Choose **Robot vacuum** and **Record vacuum and dock activity**. Select the vacuum and its battery percentage
sensor. The battery sensor must belong to the same Home Assistant device; the app selects it automatically when
exactly one usable sensor is available. The app preselects the other enabled entities with live states on that device. You can
remove entities or add dock entities belonging to another device. Camera and image entities are not selected
automatically. Changing the selected vacuum resets these defaults; reopening a saved configuration preserves your
selections.

Measure the entire dock at the wall outlet. Start with a low battery and record charging through completion,
idle, cleaning, mop washing, auto-emptying, and drying where supported. One complete cycle can be enough to generate
a profile. Additional cycles allow the analyser to check repeatability.

Keep recording after the battery reaches 100% until the robot and dock settle into standby.
Use this combined reading for [vacuum standby power](../../library/device-types/index.md#vacuum-robot).
Record the empty dock separately while the robot is away.

The selected entity list is fixed for the run. `record.jsonl` includes entity roles, integration, translation keys,
device classes, units, and device associations when available. Its device inventory also lists disabled entities
without recording their states or enabling them. Enable any useful missing entities in Home Assistant before
starting a new recording.

Vacuum recordings keep bounded scalar attributes, omitting nested payloads, long strings, URL values, and common
network, location, and credential attributes. The metadata describes this filtering policy. Recordings still contain
entity IDs and other device data: review them before sharing. If an optional entity disappears, its state is recorded
as `unavailable`, with a warning, while power readings continue. Missing required vacuum or battery entities cause
that sample to be skipped.

Automatic analysis is experimental. The vacuum recipe can generate a small `stop_at_first` composite profile: measured dock
activities use a fixed power, their time-weighted average, and charging uses a battery-level calibration curve.
The average keeps the energy of cycling loads, such as a drying heater that switches on and off.

Record washing, drying, auto-emptying, charging, sleep/standby, and operation away from the dock where supported.
Capture one continuous charge from a low battery through to full with mop drying switched off. Charging needs
at least 20 battery percentage points of coverage and enough readings to fit and check the curve across that range.
Let every activity finish, for example until drying ends. Charging that overlaps drying is classified as drying,
so it cannot supply an isolated charging curve. You can add one charge with drying off to an existing session
using **Record more**; the other activities do not need to be repeated just to supply that charge.

The analyser uses recognised runtime status sensors or active activity flags, not settings such as an
**auto drying enabled** switch. A dock action switch that is on while the dock works, such as Roborock's
**Mop drying** switch, is an activity signal; the analyser prefers it over deprecated sensors reporting the same
activity.

Selected entities become portable profile placeholders when PowerCalc resolves them to exactly that entity: a unique
translation key or battery device class on the vacuum's device. Entities on a related device qualify when the
vacuum's device has no match and the key is unique across related devices. Related devices are immediate parent or child
devices and Roborock docks, the devices that PowerCalc searches for profile entities. The recording stores these devices and
their entities, so recordings made before this was supported cannot use dock entities. For older recordings,
matching `battery_level` attributes can supply charging data.
Unrecognised modes or unreliable overlaps cause a request for more data; the analyser does not infer an additive
charging-plus-drying model or insert an unmeasured zero-power fallback.

To add runs to a session, choose **Record more** on its result page. The app keeps earlier runs as
`record-1.jsonl`, `record-2.jsonl`, and so on, and analyses all runs together, using the entities and settings of
the first run. Start a new session after updating the app, as the analysis uses the metadata of the session's first
recording.

With suitable repeated recordings, the analyser fits the model on the earlier runs and validates it on the latest,
when that run covers at least 10% of every activity's recorded time and its charging range is covered by training.
Otherwise it uses alternate whole episodes where possible. For activities without suitable repeated cycles, it
holds out separate portions of the same cycle. Charging is split within battery ranges so both fitting and checking
cover the curve. This is reported as `held_out_blocks`, with a note that repeatability across cycles has not been
tested for those activities. The analyser's Python API also accepts several compatible recording paths.

Every activity must estimate at least 90% of its validation samples. Charging is validated per sample: its mean
error must be within 20% of its average power, or within 0.5 W. Fixed-power activities are validated on energy: their
predicted average power must be within 20% of the measured average, or within 0.5 W. Inspect `analyser.json` for per-activity coverage, typical and transition errors, and measured versus
predicted energy. Energy is integrated only across adjacent covered validation samples, without bridging gaps or
activity boundaries. Generated profiles still need contributor testing before submission.
