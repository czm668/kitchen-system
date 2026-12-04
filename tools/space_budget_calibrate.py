# -*- coding: utf-8 -*-
"""Summarize daily space-budget reports without changing thresholds."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
import statistics
import sys
from typing import Any

CALIBRATION_SCHEMA = "space-budget-calibration-v1"
REPORT_SCHEMA = "space-budget-report-v1"


class CalibrationError(RuntimeError):
    pass


def _load_report(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CalibrationError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != REPORT_SCHEMA:
        raise CalibrationError(f"unsupported report schema in {path}")
    metrics = data.get("metrics")
    if not isinstance(metrics, dict):
        raise CalibrationError(f"report metrics must be an object: {path}")
    for name, value in metrics.items():
        if value is not None and (
            not isinstance(value, (int, float)) or isinstance(value, bool)
        ):
            raise CalibrationError(f"invalid metric {name} in {path}")
    for field in ("warnings", "violations", "measurement_errors"):
        if not isinstance(data.get(field), list):
            raise CalibrationError(f"report {field} must be a list: {path}")
    try:
        datetime.fromisoformat(data["generated_at"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, ValueError) as exc:
        raise CalibrationError(f"invalid generated_at in {path}") from exc
    return data


def _collect_files(inputs: list[str], output: Path) -> list[Path]:
    files: set[Path] = set()
    for raw in inputs:
        path = Path(raw)
        if path.is_dir():
            files.update(item for item in path.rglob("*.json") if item.is_file())
        elif path.is_file():
            files.add(path)
        else:
            raise CalibrationError(f"input does not exist: {path}")
    output_absolute = output.resolve()
    selected = sorted(
        (path for path in files if path.resolve() != output_absolute),
        key=lambda item: item.as_posix().casefold(),
    )
    if not selected:
        raise CalibrationError("no input reports found")
    return selected


def _finding_category(message: str) -> str:
    if message.startswith("binary file requires exception:"):
        return "binary"
    if message.startswith("reproduction clone requires relocation or removal:"):
        return "clone"
    if message.startswith("expired exception:"):
        return "exception"
    if message.startswith("trend ") or " > warn " in message or " > fail " in message:
        return "threshold"
    return "other"


def _p95(values: list[int | float]) -> int | float:
    ordered = sorted(values)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[index]


def _metric_summary(values: list[int | float]) -> dict[str, int | float]:
    return {
        "count": len(values),
        "min": min(values),
        "median": statistics.median(values),
        "p95": _p95(values),
        "max": max(values),
        "latest": values[-1],
    }


def build_calibration(
    reports: list[tuple[Path, dict[str, Any]]],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    if not reports:
        raise CalibrationError("at least one report is required")
    ordered = sorted(
        reports,
        key=lambda item: datetime.fromisoformat(
            item[1]["generated_at"].replace("Z", "+00:00")
        ),
    )
    metric_values: dict[str, list[int | float]] = {}
    warning_categories: Counter[str] = Counter()
    violation_categories: Counter[str] = Counter()
    error_codes: Counter[str] = Counter()
    file_summaries: list[dict[str, Any]] = []

    for path, report in ordered:
        for name, value in report["metrics"].items():
            if value is not None:
                metric_values.setdefault(name, []).append(value)
        for message in report["warnings"]:
            warning_categories[_finding_category(str(message))] += 1
        for message in report["violations"]:
            violation_categories[_finding_category(str(message))] += 1
        for error in report["measurement_errors"]:
            code = error.get("code", "unknown") if isinstance(error, dict) else "unknown"
            error_codes[str(code)] += 1
        file_summaries.append({
            "path": str(path),
            "generated_at": report["generated_at"],
            "mode": report.get("mode"),
            "profile": report.get("profile"),
            "warnings": len(report["warnings"]),
            "violations": len(report["violations"]),
            "measurement_errors": len(report["measurement_errors"]),
        })

    generated_at = now or datetime.now().astimezone()
    return {
        "schema": CALIBRATION_SCHEMA,
        "generated_at": generated_at.isoformat(),
        "sample_count": len(ordered),
        "date_range": {
            "start": ordered[0][1]["generated_at"],
            "end": ordered[-1][1]["generated_at"],
        },
        "metrics": {
            name: _metric_summary(values)
            for name, values in sorted(metric_values.items())
        },
        "findings": {
            "warnings": {
                "total": sum(warning_categories.values()),
                "by_category": dict(sorted(warning_categories.items())),
            },
            "violations": {
                "total": sum(violation_categories.values()),
                "by_category": dict(sorted(violation_categories.items())),
            },
            "measurement_errors": {
                "total": sum(error_codes.values()),
                "by_code": dict(sorted(error_codes.items())),
            },
        },
        "files": file_summaries,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize daily space-budget reports")
    parser.add_argument("--input", nargs="+", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    output = args.output.resolve()
    try:
        files = _collect_files(args.input, output)
        reports = [(path, _load_report(path)) for path in files]
        result = build_calibration(reports)
    except CalibrationError as exc:
        print(f"space_budget_calibrate: error: {exc}", file=sys.stderr)
        return 2
    payload = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(payload, encoding="utf-8")
    print(
        f"space_budget_calibrate: samples={result['sample_count']} "
        f"warnings={result['findings']['warnings']['total']} "
        f"violations={result['findings']['violations']['total']} "
        f"errors={result['findings']['measurement_errors']['total']} -> {output}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
