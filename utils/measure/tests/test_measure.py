from collections.abc import Iterator
import csv
from io import StringIO
import json
import logging
from pathlib import Path
import sys
from typing import Any
from unittest.mock import MagicMock, patch

import inquirer
from inquirer import events
from inquirer.questions import Question
from inquirer.render import ConsoleRender
from measure.cli.const import (
    QUESTION_CHARGING_DEVICE_TYPE,
    QUESTION_COLOR_MODE,
    QUESTION_DISABLE_STREAMING,
    QUESTION_DURATION,
    QUESTION_GZIP,
    QUESTION_MODE,
    QUESTION_MODEL_ID,
    QUESTION_SELECTED_MEASURE_TYPE,
)
from measure.cli.environment import CliEnvironment
from measure.cli.main import Measure
from measure.const import MeasureType
from measure.controller.charging.const import ChargingDeviceType
from measure.controller.light.const import LutMode
from measure.powermeter.powermeter import PowerMeasurementResult, PowerMeter
from measure.profile.const import MODEL_JSON_VOLTAGE_RANGE, MODEL_JSON_VOLTAGE_RANGE_MAX, MODEL_JSON_VOLTAGE_RANGE_MIN
from measure.profile.model_json import mains_voltage_from_range
from measure.utils.sampling import (
    AverageMeasurementConvergence,
    AverageMeasurementSnapshot,
    MeasurementResult,
    PowerSampler,
)
import pytest
from readchar import key

from tests.conftest import MockConfigFactory


@pytest.fixture(autouse=True)
def _mock_input() -> Iterator[None]:
    with patch("builtins.input", return_value=""):
        yield


@pytest.fixture
def export_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("measure.cli.main.PROJECT_DIR", tmp_path)
    return tmp_path / "export"


@pytest.fixture
def mock_average_measurement() -> Iterator[MagicMock]:
    with patch.object(
        PowerSampler,
        "take_average_measurement",
        return_value=MeasurementResult(power=1.5, voltages=[]),
    ) as mock_take_measurement:
        yield mock_take_measurement


class EventGenerator:
    def __init__(self, *args: str) -> None:
        self.iterator: Iterator[str] = args.__iter__()

    def next(self) -> events.KeyPressed:
        return events.KeyPressed(next(self.iterator))


def event_factory(*args: str) -> EventGenerator:
    return EventGenerator(*args)


def test_wizard(export_dir: Path, mock_config_factory: MockConfigFactory) -> None:
    """Test the CLI wizard, can we actually select certain options"""
    mock_config = mock_config_factory(
        set_question_defaults=False,
    )
    measure = _create_measure_instance(
        mock_config,
        console_events=event_factory(
            # MEASURE_TYPE
            key.ENTER,
            # GENERATE_MODEL_JSON
            "y",
            # DUMMY_LOAD
            "n",
            # MEASURE_DEVICE
            "a",
            key.ENTER,
            # COLOR_MODE
            key.DOWN,
            key.DOWN,
            key.ENTER,
            # GZIP
            key.ENTER,
            # MULTIPLE_LIGHTS
            "n",
        ),
    )

    with patch("measure.cli.main.uuid4") as session_id:
        session_id.return_value.hex = "a" * 32
        measure.start()

    output = export_dir / f"session-{'a' * 32}"
    assert (output / "brightness.csv.gz").is_file()
    assert (output / "model.json").is_file()


def test_run_light(export_dir: Path, mock_config_factory: MockConfigFactory, caplog: pytest.LogCaptureFixture) -> None:
    """Simulate a full run of the light measure using brightness mode"""
    caplog.set_level(logging.INFO, logger="measure")
    mock_config = mock_config_factory()

    measure = _create_measure_instance(config=mock_config)
    measure.start()

    assert "Measurement output directory:" in caplog.text
    assert f"uv run powercalc-profile prepare {export_dir / 'LCT010'}" in caplog.text

    assert (export_dir / "LCT010/brightness.csv.gz").is_file()
    model_json = json.loads((export_dir / "LCT010/model.json").read_text())
    assert model_json[MODEL_JSON_VOLTAGE_RANGE] == {
        MODEL_JSON_VOLTAGE_RANGE_MIN: 233.0,
        MODEL_JSON_VOLTAGE_RANGE_MAX: 233.0,
    }
    assert model_json["mains_voltage"] == 230


@pytest.mark.parametrize("error", [KeyboardInterrupt(), RuntimeError("Meter disconnected")])
def test_interrupted_light_prints_recovery(
    export_dir: Path,
    mock_config_factory: MockConfigFactory,
    caplog: pytest.LogCaptureFixture,
    error: BaseException,
) -> None:
    caplog.set_level(logging.INFO, logger="measure")
    measure = _create_measure_instance(config=mock_config_factory())

    def interrupt() -> None:
        assert "Measurement output directory:" in caplog.text
        raise error

    with patch("measure.cli.main.MeasurementExecution.run", side_effect=interrupt), pytest.raises(type(error)):
        measure.start()

    assert f"Any saved output is kept in {export_dir / 'LCT010'}" in caplog.text
    assert "RESUME=true MODEL_ID=LCT010 uv run --extra cli python -m measure.measure" in caplog.text
    assert "same device and settings" in caplog.text
    assert "Files exported to" not in caplog.text
    assert "powercalc-profile prepare" not in caplog.text


@pytest.mark.usefixtures("export_dir")
def test_failed_average_does_not_print_light_recovery_instructions(
    mock_config_factory: MockConfigFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    measure = _create_measure_instance(
        config=mock_config_factory(
            question_defaults={QUESTION_SELECTED_MEASURE_TYPE: MeasureType.AVERAGE, QUESTION_DURATION: 30},
        ),
    )

    with (
        patch("measure.cli.main.MeasurementExecution.run", side_effect=RuntimeError("Meter disconnected")),
        pytest.raises(RuntimeError, match="Meter disconnected"),
    ):
        measure.start()

    assert "Measurement stopped." in caplog.text
    assert "To resume" not in caplog.text
    assert "RESUME=true" not in caplog.text
    assert "Files exported to" not in caplog.text
    assert "powercalc-profile prepare" not in caplog.text


def test_take_measurement_tracks_voltage_range(mock_config_factory: MockConfigFactory) -> None:
    mock_config = mock_config_factory(config_values={"sample_count": 3})
    power_meter = SequencePowerMeter(
        [
            PowerMeasurementResult(power=1.0, updated=1.0, voltage=231.2),
            PowerMeasurementResult(power=2.0, updated=2.0, voltage=229.9),
            PowerMeasurementResult(power=3.0, updated=3.0, voltage=230.4),
        ],
    )
    sampler = PowerSampler(
        power_meter,
        mock_config,
        include_voltage=lambda: True,
    )

    result = sampler.take_measurement()
    assert result.power == 2.0
    assert result.voltages == [231.2, 229.9, 230.4]


@pytest.mark.parametrize(
    "voltage_range, expected",
    [
        ({"min": 110, "max": 125}, 120),
        ({"min": 220, "max": 240}, 230),
        ({"min": 230, "max": 120}, None),
    ],
)
def test_mains_voltage_from_range(voltage_range: dict[str, int], expected: int | None) -> None:
    assert mains_voltage_from_range(voltage_range) == expected


@pytest.mark.parametrize(
    "absolute_threshold, relative_threshold, snapshots, expected",
    [
        pytest.param(0.1, 0.01, [(0, 10.0), (19, 10.0)], False, id="before-min"),
        pytest.param(0.1, 0.01, [(5, 10.0), (20, 10.09)], True, id="abs-stable"),
        pytest.param(0.01, 0.01, [(5, 100.0), (20, 100.5)], True, id="rel-stable"),
        pytest.param(0.1, 0.01, [(5, 10.0), (20, 11.0)], False, id="unstable"),
    ],
)
def test_average_convergence(
    absolute_threshold: float,
    relative_threshold: float,
    snapshots: list[tuple[float, float]],
    expected: bool,
) -> None:
    convergence = AverageMeasurementConvergence(
        min_duration=20,
        window_duration=15,
        absolute_threshold=absolute_threshold,
        relative_threshold=relative_threshold,
    )
    average_snapshots = [AverageMeasurementSnapshot(elapsed=elapsed, average=average) for elapsed, average in snapshots]

    assert PowerSampler.has_average_converged(average_snapshots, convergence) is expected


def test_run_smart_speaker(
    export_dir: Path, mock_config_factory: MockConfigFactory, mock_average_measurement: MagicMock
) -> None:
    """Simulate a full run of the speaker measure"""
    mock_config = mock_config_factory(
        question_defaults={
            QUESTION_SELECTED_MEASURE_TYPE: MeasureType.SPEAKER,
            QUESTION_DISABLE_STREAMING: False,
        },
    )

    with (
        patch("measure.runner.speaker.SLEEP_PRE_MEASURE", 0),
        patch("measure.runner.speaker.SLEEP_MUTE", 0),
    ):
        measure = _create_measure_instance(config=mock_config)
        measure.start()

    assert (export_dir / "LCT010/model.json").is_file()


def test_run_charging(
    export_dir: Path, mock_config_factory: MockConfigFactory, mock_average_measurement: MagicMock
) -> None:
    """Simulate a full run of the charging measure"""
    mock_config = mock_config_factory(
        question_defaults={
            QUESTION_SELECTED_MEASURE_TYPE: MeasureType.CHARGING,
            QUESTION_CHARGING_DEVICE_TYPE: ChargingDeviceType.VACUUM_ROBOT,
        },
    )

    measure = _create_measure_instance(config=mock_config)
    measure.start()

    assert (export_dir / "LCT010/model.json").is_file()


def test_run_fan(export_dir: Path, mock_config_factory: MockConfigFactory, mock_average_measurement: MagicMock) -> None:
    """Simulate a full run of the fan measure"""
    mock_config = mock_config_factory(
        question_defaults={
            QUESTION_SELECTED_MEASURE_TYPE: MeasureType.FAN,
        },
    )

    measure = _create_measure_instance(config=mock_config)
    measure.start()

    assert (export_dir / "LCT010/model.json").is_file()


def test_run_recorder(export_dir: Path, mock_config_factory: MockConfigFactory) -> None:
    """Simulate a full run of the recorder measure"""
    mock_config = mock_config_factory(
        question_defaults={
            QUESTION_SELECTED_MEASURE_TYPE: MeasureType.RECORDER,
        },
    )

    def side_effect(_: object) -> MeasurementResult:
        if side_effect.counter >= 5:
            raise KeyboardInterrupt
        side_effect.counter += 1
        return MeasurementResult(power=1.5, voltages=[])

    side_effect.counter = 0

    # Mock take_measurement to call the side_effect function after 5 iterations
    with patch.object(PowerSampler, "take_measurement", side_effect=side_effect):
        measure = _create_measure_instance(config=mock_config)
        measure.start()

    csv_filepath = export_dir / "generic/record.csv"
    with csv_filepath.open(newline="") as csv_file:
        reader = csv.reader(csv_file)
        lines = list(reader)

    assert len(lines) == 5


def test_run_average(
    export_dir: Path,
    mock_config_factory: MockConfigFactory,
    caplog: pytest.LogCaptureFixture,
    mock_average_measurement: MagicMock,
) -> None:
    """Simulate a full run of the average measure"""
    caplog.set_level(logging.INFO)
    mock_config = mock_config_factory(
        question_defaults={
            QUESTION_SELECTED_MEASURE_TYPE: MeasureType.AVERAGE,
            QUESTION_DURATION: 30,
        },
    )

    measure = _create_measure_instance(config=mock_config)
    measure.start()

    mock_average_measurement.assert_called_once()
    assert mock_average_measurement.call_args.args[0] == 30

    assert not (export_dir / "generic").exists()
    assert "Exporting to" not in caplog.text
    assert "Files exported to" not in caplog.text


def _create_measure_instance(config: CliEnvironment, console_events: EventGenerator | None = None) -> Measure:
    """Create instance of the Measure class"""

    sys.stdin = StringIO()
    sys.stdout = StringIO()

    render = ConsoleRender(
        event_generator=console_events,
    )

    return Measure(config, render)


class SequencePowerMeter(PowerMeter):
    def __init__(self, measurements: list[PowerMeasurementResult]) -> None:
        self.measurements = measurements
        self.index = 0

    def get_power(self, include_voltage: bool = False) -> PowerMeasurementResult:
        measurement = self.measurements[self.index]
        self.index += 1
        if include_voltage:
            return measurement
        return PowerMeasurementResult(power=measurement.power, updated=measurement.updated)

    def has_voltage_support(self) -> bool:
        return True


def test_ask_questions_with_no_predefined_answers(mock_config_factory: MockConfigFactory) -> None:
    """Test asking questions when no answers are predefined in config"""
    mock_config = mock_config_factory()
    measure = _create_measure_instance(config=mock_config)

    questions = [
        inquirer.Text(QUESTION_MODEL_ID, message="Specify the model identifier"),
        inquirer.Confirm(QUESTION_GZIP, message="Do you want to gzip?"),
    ]

    with patch("inquirer.prompt", return_value={QUESTION_MODEL_ID: "LCT010", QUESTION_GZIP: True}):
        answers = measure.ask_questions(questions)

    assert answers[QUESTION_MODEL_ID] == "LCT010"
    assert answers[QUESTION_GZIP] is True


def test_ask_questions_with_all_predefined_answers(mock_config_factory: MockConfigFactory) -> None:
    """Test asking questions when all answers are predefined in config"""
    mock_config = mock_config_factory(
        config_values={
            QUESTION_MODEL_ID: "LCT010",
            QUESTION_GZIP: "true",
        },
    )
    measure = _create_measure_instance(config=mock_config)

    questions = [
        inquirer.Text(QUESTION_MODEL_ID, message="Specify the model identifier"),
        inquirer.Confirm(QUESTION_GZIP, message="Do you want to gzip?"),
    ]

    answers = measure.ask_questions(questions)

    assert answers[QUESTION_MODEL_ID] == "LCT010"
    assert answers[QUESTION_GZIP] is True


def test_ask_questions_with_partial_predefined_answers(mock_config_factory: MockConfigFactory) -> None:
    """Test asking questions when only some answers are predefined in config"""
    mock_config = mock_config_factory(
        config_values={
            QUESTION_MODEL_ID: "LCT010",
        },
    )
    measure = _create_measure_instance(config=mock_config)

    questions = [
        inquirer.Text(QUESTION_MODEL_ID, message="Specify the model identifier"),
        inquirer.Confirm(QUESTION_GZIP, message="Do you want to gzip?"),
    ]

    with patch("inquirer.prompt", return_value={QUESTION_GZIP: True}):
        answers = measure.ask_questions(questions)

    assert answers[QUESTION_MODEL_ID] == "LCT010"
    assert answers[QUESTION_GZIP] is True


def test_ask_questions_with_list_type(mock_config_factory: MockConfigFactory) -> None:
    """Test asking questions that include a List question type"""
    mock_config = mock_config_factory()
    measure = _create_measure_instance(config=mock_config)

    questions = [
        inquirer.Text(QUESTION_MODEL_ID, message="Specify the model identifier"),
        inquirer.List(QUESTION_COLOR_MODE, message="Select the color mode", choices=["brightness", "hs"]),
    ]

    with patch("inquirer.prompt", return_value={QUESTION_MODEL_ID: "LCT010", QUESTION_COLOR_MODE: "brightness"}):
        answers = measure.ask_questions(questions)

    assert answers[QUESTION_MODEL_ID] == "LCT010"
    assert answers[QUESTION_COLOR_MODE] == "brightness"


def test_ask_questions_with_mode_converts_to_lut_mode_set(mock_config_factory: MockConfigFactory) -> None:
    """Test that a mode answer is converted to a set containing a LutMode"""
    mock_config = mock_config_factory(set_question_defaults=False)
    measure = _create_measure_instance(config=mock_config)

    questions = [
        inquirer.Text(QUESTION_MODE, message="Select mode"),
    ]

    with patch("inquirer.prompt", return_value={QUESTION_MODE: "hs"}):
        answers = measure.ask_questions(questions)

    assert answers[QUESTION_MODE] == {LutMode.HS}


@pytest.mark.parametrize("mode", [LutMode.HS, LutMode.BRIGHTNESS, LutMode.COLOR_TEMP])
def test_environment_mode_is_normalized_before_prompt_callbacks(
    mock_config_factory: MockConfigFactory, mode: LutMode
) -> None:
    environment = mock_config_factory(config_values={QUESTION_MODE: mode.value}, set_question_defaults=False)
    measure = _create_measure_instance(config=environment)
    mode_question = inquirer.List(QUESTION_MODE, choices=[mode])
    model_question = inquirer.Text(QUESTION_MODEL_ID, default=lambda answers: next(iter(answers[QUESTION_MODE])).value)
    questions = [mode_question, model_question]

    def prompt(remaining: list[Question], *, answers: dict[str, Any], render: ConsoleRender) -> dict[str, Any]:
        assert remaining == [model_question]
        assert answers[QUESTION_MODE] == {mode}
        model_question.answers = answers
        return answers | {QUESTION_MODEL_ID: model_question.default}

    with patch("inquirer.prompt", side_effect=prompt):
        answers = measure.ask_questions(questions)

    assert answers == {QUESTION_MODE: {mode}, QUESTION_MODEL_ID: mode.value}
    assert questions == [mode_question, model_question]
