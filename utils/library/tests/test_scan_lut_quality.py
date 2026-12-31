from __future__ import annotations

import csv
import gzip
import json
from pathlib import Path
import sys

import pytest

from utils.library.scan_lut_quality import (
    LutQualityIssue,
    LutQualityResult,
    analyze_color_temp_lut,
    analyze_lut,
    filter_results_by_severity,
    find_lut_files,
    fix_lut_issues,
    format_text_report,
    main,
    read_lut,
    scan_library,
    score_profile_directory,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def test_smooth_lut_scores_cleanly(tmp_path: Path) -> None:
    lut_path = tmp_path / "color_temp.csv"
    write_lut(
        lut_path,
        [
            (1, 150, 1.0),
            (1, 160, 1.2),
            (1, 170, 1.4),
            (1, 180, 1.6),
            (100, 150, 5.0),
            (100, 160, 5.2),
            (100, 170, 5.4),
            (100, 180, 5.6),
        ],
    )

    result = analyze_color_temp_lut(lut_path, root=tmp_path)

    assert result.path == "color_temp.csv"
    assert result.score == pytest.approx(100.0)
    assert result.issues == []


def test_innr_rb_287_c_color_temp_scans_cleanly() -> None:
    lut_path = FIXTURES_DIR / "innr_rb_287_c" / "color_temp.csv"

    result = analyze_color_temp_lut(lut_path, root=lut_path.parent)

    assert result.path == "color_temp.csv"
    assert result.issues == []


def test_ikea_led2408g10_color_temp_scans_cleanly() -> None:
    lut_path = FIXTURES_DIR / "ikea_led2408g10" / "color_temp.csv"

    result = analyze_color_temp_lut(lut_path, root=lut_path.parent)

    assert result.path == "color_temp.csv"
    assert result.issues == []


def test_emos_zqw516r_color_temp_reports_outlier_on_first_curve_point() -> None:
    """The first point of the 153 mired curve draws 7.9 W where its neighbors draw around 2 W."""
    lut_path = FIXTURES_DIR / "emos_zqw516r" / "color_temp.csv"

    result = analyze_color_temp_lut(lut_path, root=lut_path.parent)

    assert result.path == "color_temp.csv"
    assert len(result.issues) == 1
    assert result.issues[0].line == 2
    assert result.issues[0].bri == 1
    assert result.issues[0].mired == 153
    assert result.issues[0].severity == "error"


def test_last_curve_point_outlier_is_reported_with_line_number(tmp_path: Path) -> None:
    """A broken final measurement must be blamed on itself, not on the point before it."""
    lut_path = tmp_path / "color_temp.csv"
    write_lut(
        lut_path,
        [
            (221, 243, 9.45),
            (226, 243, 9.66),
            (231, 243, 9.86),
            (236, 243, 10.05),
            (241, 243, 10.33),
            (255, 243, 4.0),
        ],
    )

    result = analyze_color_temp_lut(lut_path, root=tmp_path)

    assert len(result.issues) == 1
    assert result.issues[0].bri == 255
    assert result.issues[0].line == 7
    assert "line 7 (brightness 255, mired 243)" in result.issues[0].message


def test_uneven_brightness_steps_are_weighted_by_brightness(tmp_path: Path) -> None:
    """A straight line stays clean even when the brightness steps are not evenly spaced."""
    lut_path = tmp_path / "color_temp.csv"
    write_lut(
        lut_path,
        [
            (1, 200, 1.0),
            (2, 200, 1.1),
            (3, 200, 1.2),
            (100, 200, 10.9),
            (200, 200, 20.9),
        ],
    )

    result = analyze_color_temp_lut(lut_path, root=tmp_path)

    assert result.issues == []


def test_spiky_lut_reports_outlier(tmp_path: Path) -> None:
    lut_path = tmp_path / "color_temp.csv"
    write_lut(
        lut_path,
        [
            (64, 200, 2.0),
            (96, 200, 2.5),
            (128, 200, 8.5),
            (160, 200, 3.5),
            (192, 200, 4.0),
        ],
    )

    result = analyze_color_temp_lut(lut_path, root=tmp_path)

    assert result.score < 80
    assert len(result.issues) == 1
    assert result.issues[0].bri == 128
    assert result.issues[0].mired == 200
    assert result.issues[0].severity == "error"


def test_brightness_lut_reports_outlier(tmp_path: Path) -> None:
    lut_path = write_brightness_outlier(tmp_path)

    result = analyze_lut(lut_path, root=tmp_path)

    assert result.score < 80
    assert len(result.issues) == 1
    assert result.issues[0].mode == "brightness"
    assert result.issues[0].bri == 50
    assert result.issues[0].mired is None


def test_brightness_lut_filters_single_outlier_without_neighbor_cascade(tmp_path: Path) -> None:
    lut_path = tmp_path / "brightness.csv"
    write_lut(
        lut_path,
        [
            (203, None, 7.8),
            (204, None, 7.9),
            (205, None, 7.8),
            (206, None, 7.9),
            (207, None, 8.0),
            (208, None, 0.4),
            (209, None, 8.1),
            (210, None, 8.2),
            (211, None, 8.1),
            (212, None, 8.3),
        ],
    )

    result = analyze_lut(lut_path, root=tmp_path)

    assert [issue.bri for issue in result.issues] == [208]
    assert result.issues[0].expected_watt == pytest.approx(8.05)


def test_brightness_lut_reports_two_low_points_in_alternating_psb30_case(tmp_path: Path) -> None:
    lut_path = tmp_path / "brightness.csv.gz"
    write_lut(
        lut_path,
        [
            (202, None, 7.9),
            (203, None, 7.8),
            (204, None, 7.9),
            (205, None, 7.8),
            (206, None, 7.9),
            (207, None, 4.15),
            (208, None, 8.05),
            (209, None, 4.3),
            (210, None, 8.2),
            (211, None, 8.1),
            (212, None, 8.3),
            (213, None, 8.2),
        ],
        gzipped=True,
    )

    result = analyze_lut(lut_path, root=tmp_path)

    assert sorted(issue.bri for issue in result.issues) == [207, 209]


def test_fix_lut_issues_removes_outlier_point(tmp_path: Path) -> None:
    lut_path = write_brightness_outlier(tmp_path)
    result = analyze_lut(lut_path, root=tmp_path)

    fix_result = fix_lut_issues(lut_path, result.issues, fix_mode="remove")

    assert fix_result.fixed_points == 1
    assert [(point.bri, point.watt) for point in read_lut(lut_path, "brightness")] == [
        (1, 1.0),
        (25, 2.0),
        (75, 4.0),
        (100, 5.0),
    ]
    assert analyze_lut(lut_path, root=tmp_path).issues == []


def test_fix_lut_issues_sets_outlier_to_expected_watt(tmp_path: Path) -> None:
    lut_path = write_brightness_outlier(tmp_path)
    result = analyze_lut(lut_path, root=tmp_path)

    fix_result = fix_lut_issues(lut_path, result.issues, fix_mode="expected")

    assert fix_result.fixed_points == 1
    assert [(point.bri, point.watt) for point in read_lut(lut_path, "brightness")] == [
        (1, 1.0),
        (25, 2.0),
        (50, 3.0),
        (75, 4.0),
        (100, 5.0),
    ]
    assert analyze_lut(lut_path, root=tmp_path).issues == []


@pytest.mark.parametrize("target", ["brightness.csv", "."])
def test_cli_reports_rescanned_lut_after_fix(
    tmp_path: Path, target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_brightness_outlier(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["scan_lut_quality", str(tmp_path / target), "--fix", "expected", "--format", "json"]
    )

    main()

    output = capsys.readouterr()
    assert "Fixed 1 LUT point" in output.err
    [result] = json.loads(output.out)
    assert result["path"] == "brightness.csv"
    assert result["issues"] == []


def test_scan_library_finds_supported_gzipped_luts(tmp_path: Path) -> None:
    color_temp_path = tmp_path / "manufacturer" / "model" / "color_temp.csv.gz"
    brightness_path = tmp_path / "manufacturer" / "model" / "brightness.csv.gz"
    color_temp_path.parent.mkdir(parents=True)
    write_lut(
        color_temp_path,
        [
            (255, 150, 6.0),
            (255, 160, 6.1),
            (255, 170, 6.2),
        ],
        gzipped=True,
    )
    write_lut(
        brightness_path,
        [
            (1, None, 1.0),
            (128, None, 3.0),
            (255, None, 5.0),
        ],
        gzipped=True,
    )

    assert find_lut_files(tmp_path) == [brightness_path, color_temp_path]
    assert find_lut_files(tmp_path, mode="brightness") == [brightness_path]
    assert find_lut_files(tmp_path, mode="color_temp") == [color_temp_path]

    results = scan_library(tmp_path)

    assert [result.path for result in results] == [
        "manufacturer/model/brightness.csv.gz",
        "manufacturer/model/color_temp.csv.gz",
    ]

    brightness_results = scan_library(tmp_path, mode="brightness")

    assert [result.path for result in brightness_results] == ["manufacturer/model/brightness.csv.gz"]


def test_scan_library_skips_manually_verified_models(tmp_path: Path) -> None:
    verified_paths = [
        tmp_path / "lifx" / "LHB30E27UC10P" / "brightness.csv.gz",
        tmp_path / "lifx" / "LHLA19E26IRUS" / "infrared_100" / "color_temp.csv.gz",
    ]
    scanned_path = tmp_path / "lifx" / "Other Model" / "brightness.csv.gz"
    scanned_path.parent.mkdir(parents=True)
    for verified_path in verified_paths:
        verified_path.parent.mkdir(parents=True)
        write_lut(
            verified_path,
            [
                (1, 150, 1.0),
                (128, 150, 3.0),
                (255, 150, 5.0),
            ]
            if verified_path.name.startswith("color_temp")
            else [
                (1, None, 1.0),
                (128, None, 3.0),
                (255, None, 5.0),
            ],
            gzipped=True,
        )
    write_lut(
        scanned_path,
        [
            (1, None, 1.0),
            (128, None, 3.0),
            (255, None, 5.0),
        ],
        gzipped=True,
    )

    assert find_lut_files(tmp_path, mode="brightness") == [scanned_path]
    assert [result.path for result in scan_library(tmp_path, mode="brightness")] == [
        "lifx/Other Model/brightness.csv.gz",
    ]


def test_text_report_hides_clean_results_by_default(tmp_path: Path) -> None:
    lut_path = tmp_path / "color_temp.csv"
    write_lut(
        lut_path,
        [
            (1, 150, 1.0),
            (1, 160, 1.1),
            (1, 170, 1.2),
        ],
    )

    result = analyze_color_temp_lut(lut_path, root=tmp_path)

    assert format_text_report([result], show_ok=False, min_score=80.0) == "No LUT quality issues found."


def test_filter_results_by_severity_reports_only_errors() -> None:
    result = LutQualityResult(
        path="brightness.csv",
        score=40.0,
        rows=3,
        brightness_curves=1,
        max_deviation=2.0,
        mean_deviation=1.0,
        issues=[
            LutQualityIssue(
                severity="warning",
                mode="brightness",
                bri=10,
                mired=None,
                watt=1.0,
                expected_watt=1.8,
                deviation=0.8,
                threshold=0.75,
                message="brightness 10: warning",
            ),
            LutQualityIssue(
                severity="error",
                mode="brightness",
                bri=20,
                mired=None,
                watt=4.0,
                expected_watt=2.0,
                deviation=2.0,
                threshold=0.75,
                message="brightness 20: error",
            ),
        ],
    )

    filtered_results = filter_results_by_severity([result], "error")
    report = format_text_report(filtered_results, show_ok=False, min_score=0.0)

    assert [issue.severity for issue in filtered_results[0].issues] == ["error"]
    assert "brightness 20: error" in report
    assert "brightness 10: warning" not in report
    assert "issues=1" in report


def test_error_severity_filter_hides_warning_only_results() -> None:
    result = LutQualityResult(
        path="brightness.csv",
        score=40.0,
        rows=3,
        brightness_curves=1,
        max_deviation=0.8,
        mean_deviation=0.5,
        issues=[
            LutQualityIssue(
                severity="warning",
                mode="brightness",
                bri=10,
                mired=None,
                watt=1.0,
                expected_watt=1.8,
                deviation=0.8,
                threshold=0.75,
                message="brightness 10: warning",
            ),
        ],
    )

    filtered_results = filter_results_by_severity([result], "error")

    assert format_text_report(filtered_results, show_ok=False, min_score=0.0) == "No LUT quality issues found."


def test_score_profile_directory_reports_brightness_only_profile(tmp_path: Path) -> None:
    write_lut(tmp_path / "brightness.csv.gz", smooth_brightness_rows(), gzipped=True)

    quality = score_profile_directory(tmp_path)

    assert list(quality) == ["score", "brightness"]
    assert quality["score"] == quality["brightness"] > 90.0


def test_score_profile_directory_takes_worst_score_over_color_modes(tmp_path: Path) -> None:
    write_lut(tmp_path / "brightness.csv.gz", smooth_brightness_rows(), gzipped=True)
    write_lut(tmp_path / "color_temp.csv.gz", rough_color_temp_rows(), gzipped=True)

    quality = score_profile_directory(tmp_path)

    assert quality["color_temp"] < quality["brightness"]
    assert quality["score"] == quality["color_temp"]


def test_score_profile_directory_includes_sub_profiles(tmp_path: Path) -> None:
    write_lut(tmp_path / "brightness.csv.gz", smooth_brightness_rows(), gzipped=True)
    sub_profile_dir = tmp_path / "downlight"
    sub_profile_dir.mkdir()
    write_lut(sub_profile_dir / "brightness.csv.gz", rough_brightness_rows(), gzipped=True)

    sub_profile_quality = score_profile_directory(sub_profile_dir)
    quality = score_profile_directory(tmp_path)

    # The rough sub profile drags the score of the whole profile down to its own.
    assert quality["score"] == sub_profile_quality["score"]


def test_score_profile_directory_without_lut_files_returns_nothing(tmp_path: Path) -> None:
    (tmp_path / "model.json").write_text("{}")

    assert score_profile_directory(tmp_path) == {}


def test_score_profile_directory_scores_manually_verified_models(tmp_path: Path) -> None:
    """The skip list only silences CI; the published score must still cover those profiles."""
    model_directory = tmp_path / "signify" / "LCT012"
    model_directory.mkdir(parents=True)
    write_lut(model_directory / "brightness.csv.gz", rough_brightness_rows(), gzipped=True)

    assert find_lut_files(tmp_path) == []
    assert score_profile_directory(model_directory)["score"] < 100.0


def write_brightness_outlier(tmp_path: Path) -> Path:
    lut_path = tmp_path / "brightness.csv"
    rows = [(1, None, 1.0), (25, None, 2.0), (50, None, 8.0), (75, None, 4.0), (100, None, 5.0)]
    write_lut(lut_path, rows)
    return lut_path


def smooth_brightness_rows() -> list[tuple[int, int | None, float]]:
    return [(bri, None, float(bri)) for bri in range(1, 21)]


def rough_brightness_rows() -> list[tuple[int, int | None, float]]:
    rows = smooth_brightness_rows()
    rows[10] = (11, None, 25.0)
    return rows


def rough_color_temp_rows() -> list[tuple[int, int | None, float]]:
    rows = [(bri, mired, float(bri)) for mired in (150, 300) for bri in range(1, 21)]
    rows[10] = (11, 150, 25.0)
    return rows


def write_lut(path: Path, rows: list[tuple[int, int | None, float]], *, gzipped: bool = False) -> None:
    open_file = gzip.open if gzipped else Path.open
    with open_file(path, "wt", newline="") as lut_file:
        writer = csv.writer(lut_file)
        if path.name.startswith("brightness"):
            writer.writerow(["bri", "watt"])
            writer.writerows((bri, watt) for bri, _, watt in rows)
            return

        writer.writerow(["bri", "mired", "watt"])
        writer.writerows((bri, mired, watt) for bri, mired, watt in rows)
