from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path

import pytest

from tools import space_budget_calibrate as calibrate


def _report(
    generated_at: str,
    *,
    tracked: int,
    warnings: list[str] | None = None,
    violations: list[str] | None = None,
    errors: list[dict] | None = None,
) -> dict:
    return {
        "schema": calibrate.REPORT_SCHEMA,
        "generated_at": generated_at,
        "mode": "baseline",
        "profile": "ci",
        "metrics": {
            "head_tracked_bytes": tracked,
            "tracked_files": 10,
            "max_file_bytes": None,
        },
        "warnings": warnings or [],
        "violations": violations or [],
        "measurement_errors": errors or [],
    }


def test_calibration_summarizes_metrics_and_findings():
    reports = [
        (
            Path("day1.json"),
            _report(
                "2026-11-30T14:00:00+00:00",
                tracked=100,
                warnings=["workspace_total_bytes=1 > warn 0"],
                errors=[{"code": "read_error"}],
            ),
        ),
        (
            Path("day2.json"),
            _report(
                "2026-12-01T14:00:00+00:00",
                tracked=200,
                warnings=["binary file requires exception: x.bin"],
                violations=["trend head_tracked_bytes=+100 > fail 50 (100->200)"],
                errors=[{"code": "read_error"}, {"code": "stat_error"}],
            ),
        ),
    ]
    result = calibrate.build_calibration(
        reports, now=datetime.fromisoformat("2026-12-02T00:00:00+00:00"),
    )
    assert result["sample_count"] == 2
    assert result["date_range"] == {
        "start": "2026-11-30T14:00:00+00:00",
        "end": "2026-12-01T14:00:00+00:00",
    }
    assert result["metrics"]["head_tracked_bytes"] == {
        "count": 2,
        "min": 100,
        "median": 150,
        "p95": 200,
        "max": 200,
        "latest": 200,
    }
    assert result["findings"]["warnings"]["by_category"] == {
        "binary": 1,
        "threshold": 1,
    }
    assert result["findings"]["violations"]["by_category"] == {"threshold": 1}
    assert result["findings"]["measurement_errors"]["by_code"] == {
        "read_error": 2,
        "stat_error": 1,
    }


def test_calibration_rejects_invalid_report(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"schema": "wrong"}), encoding="utf-8")
    with pytest.raises(calibrate.CalibrationError):
        calibrate._load_report(path)


def test_cli_writes_report_and_excludes_itself(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "day1.json").write_text(
        json.dumps(_report("2026-11-30T14:00:00+00:00", tracked=100)),
        encoding="utf-8",
    )
    output = source / "calibration.json"
    assert calibrate.main(["--input", str(source), "--output", str(output)]) == 0
    first = json.loads(output.read_text(encoding="utf-8"))
    assert first["schema"] == calibrate.CALIBRATION_SCHEMA
    assert first["sample_count"] == 1

    assert calibrate.main(["--input", str(source), "--output", str(output)]) == 0
    second = json.loads(output.read_text(encoding="utf-8"))
    assert second["sample_count"] == 1


def test_cli_missing_input_returns_measurement_error(tmp_path):
    output = tmp_path / "calibration.json"
    assert calibrate.main([
        "--input", str(tmp_path / "missing"), "--output", str(output),
    ]) == 2
    assert not output.exists()
