# -*- coding: utf-8 -*-
"""Read-only repository and workspace space-budget measurement."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
CONFIG_SCHEMA = "space-budget-config-v1"
EXCEPTIONS_SCHEMA = "space-budget-exceptions-v1"
ASSETS_SCHEMA = "space-budget-assets-v1"
BASELINE_SCHEMA = "space-budget-baseline-v1"
REPORT_SCHEMA = "space-budget-report-v1"
TREND_METRICS = ("head_tracked_bytes", "tracked_files", "max_file_bytes")
HARD_GATE_METRICS = (
    "head_tracked_bytes", "tracked_files", "max_file_bytes", "commit_added_bytes",
)
REPARSE_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class MeasurementError(RuntimeError):
    pass


def _load_json(path: Path, schema: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MeasurementError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != schema:
        raise MeasurementError(f"unsupported schema in {path}")
    return data


def _parse_date(value: str, label: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise MeasurementError(f"invalid {label}: {value!r}") from exc


def _now(value: str | None, timezone_name: str) -> datetime:
    if value:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=ZoneInfo(timezone_name))
        return parsed.astimezone(ZoneInfo(timezone_name))
    return datetime.now(ZoneInfo(timezone_name))


def _is_reparse_point(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & REPARSE_ATTRIBUTE)


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(path))


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _git(repo: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=repo, input=input_bytes, capture_output=True,
            check=False, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MeasurementError(f"git {' '.join(args)} failed: {exc}") from exc
    if proc.returncode != 0:
        message = proc.stderr.decode("utf-8", errors="replace").strip()
        raise MeasurementError(f"git {' '.join(args)} failed: {message}")
    return proc.stdout


def _git_root(repo: Path) -> Path:
    return Path(_git(repo, "rev-parse", "--show-toplevel").decode("utf-8").strip())


def _git_common_dir(repo: Path) -> Path:
    raw = _git(repo, "rev-parse", "--git-common-dir").decode("utf-8").strip()
    path = Path(raw)
    return _absolute(path if path.is_absolute() else repo / path)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_sha256(root: Path, prefixes: list[str] | None = None, logical_prefix: str = "") -> str:
    files: list[tuple[str, Path]] = []
    for current, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not _is_reparse_point(Path(current) / d))
        for name in sorted(names):
            path = Path(current) / name
            relative = path.relative_to(root).as_posix()
            if prefixes and not any(relative.startswith(prefix) for prefix in prefixes):
                continue
            if not _is_reparse_point(path) and path.is_file():
                files.append((relative, path))
    digest = hashlib.sha256()
    for relative, path in sorted(files):
        digest.update(f"{logical_prefix}{relative}".encode("utf-8"))
        digest.update(b"\0")
        digest.update(_sha256_file(path).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _scan_tree(
    root: Path,
    *,
    exclude_paths: set[Path] | None = None,
    largest_exclude_paths: set[Path] | None = None,
    errors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    errors = errors if errors is not None else []
    exclude_paths = exclude_paths or set()
    largest_exclude_paths = largest_exclude_paths or set()
    total = 0
    file_count = 0
    largest: list[dict[str, Any]] = []
    reparse: list[dict[str, Any]] = []

    def visit(directory: Path) -> None:
        nonlocal total, file_count
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name.casefold())
        except OSError as exc:
            errors.append({"code": "read_error", "path": str(directory), "message": str(exc)})
            return
        for entry in entries:
            path = Path(entry.path)
            absolute = _absolute(path)
            if absolute in exclude_paths:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                errors.append({"code": "stat_error", "path": str(path), "message": str(exc)})
                continue
            # 目录项的 st_size 是平台相关的元数据（Linux 常见 4096，Windows 多为 0），
            # 只累计文件体积，保证跨平台口径一致。
            if not entry.is_dir(follow_symlinks=False):
                total += info.st_size
            if _is_reparse_point(path):
                reparse.append({"path": str(path), "bytes": info.st_size})
                continue
            if entry.is_dir(follow_symlinks=False):
                visit(path)
            elif entry.is_file(follow_symlinks=False):
                file_count += 1
                if (".git" not in path.parts
                        and not any(_inside(absolute, excluded) for excluded in largest_exclude_paths)
                        and absolute not in largest_exclude_paths):
                    largest.append({"path": str(path), "bytes": info.st_size})

    if root.exists():
        if _is_reparse_point(root):
            errors.append({"code": "reparse_root", "path": str(root), "message": "root is a reparse point"})
        else:
            visit(root)
    largest.sort(key=lambda item: (-item["bytes"], item["path"].casefold(), item["path"]))
    return {
        "bytes": total,
        "files": file_count,
        "largest_files": largest,
        "reparse_points": reparse,
    }


def _validate_config(config: dict[str, Any]) -> None:
    required = {
        "mode", "timezone", "schedule", "profiles", "thresholds", "trend", "hard_gate",
        "binary_policy", "clone_policy", "exceptions_file", "external_assets_manifest", "report",
        "governance_paths",
    }
    missing = sorted(required - config.keys())
    if missing:
        raise MeasurementError(f"config missing fields: {', '.join(missing)}")
    if config["mode"] not in {"auto", "baseline", "soft", "strict"}:
        raise MeasurementError("mode must be auto, baseline, soft, or strict")
    ZoneInfo(config["timezone"])
    schedule = config["schedule"]
    baseline_until = _parse_date(schedule["baseline_until"], "baseline_until")
    soft_until = _parse_date(schedule["soft_until"], "soft_until")
    strict_raw = schedule.get("strict_from")
    strict_from = _parse_date(strict_raw, "strict_from") if strict_raw is not None else None
    if strict_from is None:
        if baseline_until >= soft_until:
            raise MeasurementError("schedule dates must satisfy baseline_until < soft_until")
    else:
        if not baseline_until < soft_until < strict_from:
            raise MeasurementError("schedule dates must satisfy baseline_until < soft_until < strict_from")
        if soft_until + timedelta(days=1) != strict_from:
            raise MeasurementError("soft_until and strict_from must be contiguous")
    for name in ("local", "ci"):
        profile = config["profiles"][name]
        if not isinstance(profile.get("workspace_root"), str):
            raise MeasurementError(f"profile {name} requires workspace_root")
        if not isinstance(profile.get("external_asset_roots"), list):
            raise MeasurementError(f"profile {name} requires external_asset_roots list")
    for name, limits in config["thresholds"].items():
        warn = limits.get("warn")
        fail = limits.get("fail")
        if not isinstance(warn, int) or warn < 0:
            raise MeasurementError(f"invalid warn threshold for {name}")
        if fail is not None and (not isinstance(fail, int) or fail < warn):
            raise MeasurementError(f"invalid fail threshold for {name}")
    trend = config["trend"]
    baseline_file = trend.get("baseline_file")
    if (not isinstance(baseline_file, str) or not baseline_file or "\\" in baseline_file
            or Path(baseline_file).is_absolute() or baseline_file.startswith("/")
            or ".." in Path(baseline_file).parts):
        raise MeasurementError("trend.baseline_file must be repository-relative")
    trend_thresholds = trend.get("thresholds")
    if not isinstance(trend_thresholds, dict) or set(trend_thresholds) != set(TREND_METRICS):
        raise MeasurementError(f"trend.thresholds must contain exactly: {', '.join(TREND_METRICS)}")
    for name, limits in trend_thresholds.items():
        warn = limits.get("warn")
        fail = limits.get("fail")
        if not isinstance(warn, int) or warn < 0:
            raise MeasurementError(f"invalid trend warn threshold for {name}")
        if fail is not None and (not isinstance(fail, int) or fail < warn):
            raise MeasurementError(f"invalid trend fail threshold for {name}")
    hard_gate = config["hard_gate"]
    if not isinstance(hard_gate, dict):
        raise MeasurementError("hard_gate must be an object")
    _parse_date(hard_gate.get("enabled_from"), "hard_gate.enabled_from")
    hard_metrics = hard_gate.get("metrics")
    if (not isinstance(hard_metrics, list)
            or not all(isinstance(name, str) for name in hard_metrics)
            or len(hard_metrics) != len(set(hard_metrics))):
        raise MeasurementError("hard_gate.metrics must be a unique string list")
    for name in hard_metrics:
        if name not in HARD_GATE_METRICS:
            raise MeasurementError(f"unsupported hard_gate metric: {name}")
        limits = config["thresholds"].get(name)
        if not isinstance(limits, dict) or limits.get("fail") is None:
            raise MeasurementError(f"hard_gate metric requires fail threshold: {name}")
    if not isinstance(hard_gate.get("binary_policy"), bool):
        raise MeasurementError("hard_gate.binary_policy must be boolean")
    if config["binary_policy"].get("default") != "deny":
        raise MeasurementError("binary_policy.default must be deny")
    _parse_date(config["clone_policy"]["strict_from"], "clone_policy.strict_from")
    if not isinstance(config["governance_paths"], list):
        raise MeasurementError("governance_paths must be a list")


def _validate_baseline(data: dict[str, Any]) -> dict[str, Any]:
    metrics = data.get("metrics")
    if not isinstance(metrics, dict) or set(metrics) != set(TREND_METRICS):
        raise MeasurementError(f"baseline metrics must contain exactly: {', '.join(TREND_METRICS)}")
    for name in TREND_METRICS:
        value = metrics[name]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise MeasurementError(f"invalid baseline metric: {name}")
    if data.get("head") is not None and not isinstance(data.get("head"), str):
        raise MeasurementError("baseline head must be a string or null")
    return data


def _validate_exception_path(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        raise MeasurementError(f"invalid exception path: {value!r}")
    path = Path(value)
    if path.is_absolute() or value.startswith("/") or ".." in path.parts or value.endswith("/"):
        raise MeasurementError(f"exception path must be repository-relative: {value!r}")
    if any(char in value for char in "*?[]"):
        raise MeasurementError(f"exception path cannot contain wildcards: {value!r}")
    return value


def _validate_exceptions(data: dict[str, Any], repo: Path, now: datetime) -> list[dict[str, Any]]:
    exceptions = data.get("exceptions")
    if not isinstance(exceptions, list):
        raise MeasurementError("exceptions must be a list")
    seen: set[str] = set()
    validated: list[dict[str, Any]] = []
    for raw in exceptions:
        item = dict(raw)
        rel = _validate_exception_path(item.get("path"))
        key = rel.casefold()
        if key in seen:
            raise MeasurementError(f"duplicate exception path: {rel}")
        seen.add(key)
        if item.get("rule") not in {
            "max_file_bytes", "commit_added_bytes", "binary_policy", "head_tracked_bytes",
            "tracked_files", "workspace_total_bytes", "var_bytes", "git_objects_bytes",
            "node_modules_bytes", "database_bytes",
        }:
            raise MeasurementError(f"invalid exception rule for {rel}")
        if item.get("kind") not in {"standard", "emergency"}:
            raise MeasurementError(f"invalid exception kind for {rel}")
        created = _parse_date(item.get("created"), f"{rel}.created")
        expires = _parse_date(item.get("expires"), f"{rel}.expires")
        if created > expires:
            raise MeasurementError(f"exception created after expiry: {rel}")
        if item["kind"] == "emergency" and expires > created + timedelta(days=7):
            raise MeasurementError(f"emergency exception exceeds 7 days: {rel}")
        history = item.get("renewal_history", [])
        if not isinstance(history, list) or len(history) > 2:
            raise MeasurementError(f"invalid renewal history for {rel}")
        for renewal in history:
            days = renewal.get("days")
            if not isinstance(days, int) or not 1 <= days <= 30:
                raise MeasurementError(f"invalid renewal duration for {rel}")
        approval = item.get("approval")
        if not isinstance(approval, dict) or not approval.get("method") or not approval.get("reference"):
            raise MeasurementError(f"exception requires approval evidence: {rel}")
        item["status"] = "inactive" if not (repo / rel).exists() else (
            "expired" if now.date() > expires else "active"
        )
        validated.append(item)
    return validated


def _validate_assets(data: dict[str, Any]) -> list[dict[str, Any]]:
    assets = data.get("assets")
    if not isinstance(assets, list):
        raise MeasurementError("assets must be a list")
    seen: set[str] = set()
    for raw in assets:
        item = dict(raw)
        asset_id = item.get("id")
        if not isinstance(asset_id, str) or not asset_id or asset_id in seen:
            raise MeasurementError(f"invalid or duplicate asset id: {asset_id!r}")
        seen.add(asset_id)
        if not isinstance(item.get("path"), str) or not item["path"]:
            raise MeasurementError(f"asset {asset_id} requires path")
        if item.get("kind") not in {"file", "directory"}:
            raise MeasurementError(f"asset {asset_id} has invalid kind")
        if not isinstance(item.get("required"), bool):
            raise MeasurementError(f"asset {asset_id} requires boolean required")
        if not isinstance(item.get("profiles"), list):
            raise MeasurementError(f"asset {asset_id} requires profiles list")
    return assets


def _resolve_mode(config: dict[str, Any], now: datetime) -> str:
    if config["mode"] != "auto":
        return config["mode"]
    schedule = config["schedule"]
    if now.date() <= _parse_date(schedule["baseline_until"], "baseline_until"):
        return "baseline"
    if schedule.get("strict_from") is None:
        return "soft"
    if now.date() <= _parse_date(schedule["soft_until"], "soft_until"):
        return "soft"
    return "strict"


def _records(raw: bytes) -> list[bytes]:
    return [item for item in raw.split(b"\0") if item]


def _measure_head(repo: Path) -> dict[str, Any]:
    try:
        raw = _git(repo, "ls-tree", "-r", "-l", "-z", "HEAD")
    except MeasurementError as exc:
        if "Not a valid object name HEAD" in str(exc):
            return {"bytes": 0, "files": [], "gitlinks": [], "head": None}
        raise
    files: list[dict[str, Any]] = []
    gitlinks: list[dict[str, Any]] = []
    for record in _records(raw):
        header, raw_path = record.split(b"\t", 1)
        parts = header.split()
        mode, kind, oid = parts[0].decode(), parts[1].decode(), parts[2].decode()
        path = raw_path.decode("utf-8", errors="surrogateescape")
        if kind == "commit":
            gitlinks.append({"path": path, "mode": mode, "oid": oid, "bytes": 0})
        else:
            files.append({"path": path, "mode": mode, "oid": oid, "bytes": int(parts[3])})
    files.sort(key=lambda item: item["path"])
    return {
        "bytes": sum(item["bytes"] for item in files),
        "files": files,
        "gitlinks": gitlinks,
        "head": _git(repo, "rev-parse", "HEAD").decode().strip(),
    }


def _measure_index(repo: Path) -> dict[str, Any]:
    raw = _git(repo, "ls-files", "--stage", "-z")
    entries: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for record in _records(raw):
        header, raw_path = record.split(b"\t", 1)
        mode, oid, stage_raw = header.split()
        stage = int(stage_raw)
        path = raw_path.decode("utf-8", errors="surrogateescape")
        if stage != 0:
            conflicts.append({"path": path, "stage": stage, "oid": oid.decode()})
            continue
        entries.append({"path": path, "mode": mode.decode(), "oid": oid.decode(), "stage": stage})
    oids = sorted({item["oid"] for item in entries})
    sizes: dict[str, tuple[str, int]] = {}
    if oids:
        payload = ("\n".join(oids) + "\n").encode("ascii")
        output = _git(
            repo, "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)",
            input_bytes=payload,
        )
        for line in output.decode("ascii").splitlines():
            oid, kind, size = line.split()
            sizes[oid] = (kind, int(size))
    files: list[dict[str, Any]] = []
    gitlinks: list[dict[str, Any]] = []
    for item in entries:
        kind, size = sizes[item["oid"]]
        if item["mode"] == "160000" or kind == "commit":
            gitlinks.append({**item, "bytes": 0, "kind": kind})
        else:
            files.append({**item, "bytes": size, "kind": kind})
    return {
        "bytes": sum(item["bytes"] for item in files),
        "files": files,
        "gitlinks": gitlinks,
        "conflicts": conflicts,
    }


def _parse_name_status(raw: bytes) -> list[tuple[str, list[str]]]:
    tokens = _records(raw)
    result: list[tuple[str, list[str]]] = []
    index = 0
    while index < len(tokens):
        status = tokens[index].decode("ascii")
        index += 1
        count = 2 if status.startswith(("R", "C")) else 1
        paths = [token.decode("utf-8", errors="surrogateescape") for token in tokens[index:index + count]]
        if len(paths) != count:
            raise MeasurementError("malformed git name-status output")
        result.append((status, paths))
        index += count
    return result


def _index_delta_bytes(repo: Path, index: dict[str, Any]) -> int:
    if not index["files"] and not index["gitlinks"]:
        return 0
    try:
        raw = _git(repo, "diff", "--cached", "--name-status", "-z", "-M")
    except MeasurementError as exc:
        if "HEAD" in str(exc):
            return index["bytes"]
        raise
    by_path = {item["path"]: item for item in index["files"]}
    total = 0
    for status, paths in _parse_name_status(raw):
        if status.startswith("D"):
            continue
        if status.startswith("R") and status == "R100":
            continue
        target = paths[-1]
        item = by_path.get(target)
        if item is not None:
            total += item["bytes"]
    return total


def _measure_working_tree(repo: Path) -> dict[str, Any]:
    raw = _git(repo, "ls-files", "-z")
    files: list[dict[str, Any]] = []
    deleted: list[str] = []
    gitlinks: list[str] = []
    reparse: list[str] = []
    for raw_path in _records(raw):
        rel = raw_path.decode("utf-8", errors="surrogateescape")
        path = repo / rel
        try:
            info = path.lstat()
        except FileNotFoundError:
            deleted.append(rel)
            continue
        except OSError as exc:
            raise MeasurementError(f"cannot stat {rel}: {exc}") from exc
        if _is_reparse_point(path):
            reparse.append(rel)
        if stat.S_ISDIR(info.st_mode):
            gitlinks.append(rel)
        else:
            files.append({"path": rel, "bytes": info.st_size, "reparse": rel in reparse})
    files.sort(key=lambda item: item["path"])
    return {
        "bytes": sum(item["bytes"] for item in files),
        "files": files,
        "deleted": sorted(deleted),
        "gitlinks": sorted(gitlinks),
        "reparse": sorted(reparse),
    }


def _blob_size_at(repo: Path, commit: str, path: str) -> int:
    oid = _git(repo, "rev-parse", "--verify", f"{commit}:{path}").decode().strip()
    return int(_git(repo, "cat-file", "-s", oid).decode().strip())


def _tree_oids(repo: Path, commit: str) -> dict[str, str]:
    raw = _git(repo, "ls-tree", "-r", "-z", commit)
    result: dict[str, str] = {}
    for record in _records(raw):
        header, raw_path = record.split(b"\t", 1)
        parts = header.split()
        if parts[1] == b"blob":
            result[raw_path.decode("utf-8", errors="surrogateescape")] = parts[2].decode()
    return result


def _commit_added_bytes(repo: Path, commit: str) -> dict[str, Any]:
    parents = _git(repo, "rev-list", "--parents", "-n", "1", commit).decode().split()[1:]
    if len(parents) >= 2:
        trees = [_tree_oids(repo, parent) for parent in parents]
        current = _tree_oids(repo, commit)
        paths = [
            path for path, oid in current.items()
            if all(tree.get(path) != oid for tree in trees)
        ]
        total = sum(_blob_size_at(repo, commit, path) for path in paths)
        return {"commit": commit, "bytes": total, "paths": sorted(paths), "merge": True}
    args = ["diff-tree", "--no-commit-id", "--name-status", "-r", "-z", "-M"]
    if not parents:
        args.append("--root")
    args.append(commit)
    changes = _parse_name_status(_git(repo, *args))
    paths: list[str] = []
    for status, names in changes:
        if status.startswith("D"):
            continue
        if status.startswith("R") and status == "R100":
            continue
        paths.append(names[-1])
    total = sum(_blob_size_at(repo, commit, path) for path in paths)
    return {"commit": commit, "bytes": total, "paths": sorted(paths), "merge": False}


def measure_commit_range(repo: Path, base: str | None, head: str) -> dict[str, Any]:
    revision = f"{base}..{head}" if base else head
    commits = _git(repo, "rev-list", "--reverse", "--topo-order", revision).decode().splitlines()
    details = [_commit_added_bytes(repo, commit) for commit in commits]
    return {
        "base": base,
        "head": head,
        "bytes": sum(item["bytes"] for item in details),
        "commits": details,
    }


def measure_history_audit(repo: Path, threshold: int) -> dict[str, Any]:
    commits = _git(repo, "rev-list", "--all", "--reverse", "--topo-order").decode().splitlines()
    details = [_commit_added_bytes(repo, commit) for commit in commits]
    largest_blob = {"bytes": 0, "path": None, "oid": None}
    objects = _git(repo, "rev-list", "--objects", "--all").decode("utf-8", errors="replace").splitlines()
    oids = [line.split(" ", 1)[0] for line in objects if line]
    if oids:
        payload = ("\n".join(oids) + "\n").encode("ascii")
        output = _git(
            repo, "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)",
            input_bytes=payload,
        )
        for line in output.decode("ascii").splitlines():
            oid, kind, size_raw = line.split()
            if kind == "blob" and int(size_raw) > largest_blob["bytes"]:
                largest_blob = {"bytes": int(size_raw), "path": None, "oid": oid}
    return {
        "commits_scanned": len(details),
        "max_commit_added_bytes": max((item["bytes"] for item in details), default=0),
        "commits_over_threshold": [item for item in details if item["bytes"] > threshold],
        "largest_blob": largest_blob,
    }


def _measure_git_objects(repo: Path) -> dict[str, Any]:
    common = _git_common_dir(repo)
    objects = common / "objects"
    scan = _scan_tree(objects)
    alternates = objects / "info" / "alternates"
    return {
        "bytes": scan["bytes"],
        "common_dir": str(common),
        "alternates": alternates.read_text(encoding="utf-8").splitlines() if alternates.exists() else [],
        "includes_external_objects": False,
        "errors": scan["reparse_points"],
    }


def _measure_databases(repo: Path) -> dict[str, Any]:
    root = repo / "var"
    databases: list[dict[str, Any]] = []
    if root.exists():
        for current, dirs, names in os.walk(root, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not _is_reparse_point(Path(current) / d))
            for name in sorted(names):
                path = Path(current) / name
                if path.suffix.lower() not in {".db", ".sqlite", ".sqlite3"} or _is_reparse_point(path):
                    continue
                try:
                    size = path.stat().st_size
                except OSError as exc:
                    raise MeasurementError(f"cannot stat database {path}: {exc}") from exc
                databases.append({"path": path.relative_to(repo).as_posix(), "bytes": size})
    databases.sort(key=lambda item: (-item["bytes"], item["path"]))
    return {
        "bytes": max((item["bytes"] for item in databases), default=0),
        "total_bytes": sum(item["bytes"] for item in databases),
        "files": databases,
    }


def _detect_clones(
    repo: Path,
    workspace_root: Path,
    external_roots: list[Path],
    config: dict[str, Any],
    now: datetime,
    mode: str,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    try:
        repo_origin = _git(repo, "remote", "get-url", "origin").decode("utf-8").strip()
    except MeasurementError:
        repo_origin = ""
    allow = {
        _absolute(repo / item["path"]): _parse_date(item["expires"], "clone allow expiry")
        for item in config["clone_policy"].get("allow", [])
    }
    strict_from = _parse_date(config["clone_policy"]["strict_from"], "clone strict_from")
    clones: list[dict[str, Any]] = []
    warnings: list[str] = []
    violations: list[str] = []
    if not workspace_root.exists():
        return clones, warnings, violations
    for entry in sorted(os.scandir(workspace_root), key=lambda item: item.name.casefold()):
        path = Path(entry.path)
        if not entry.is_dir(follow_symlinks=False) or _is_reparse_point(path):
            continue
        absolute = _absolute(path)
        if absolute == repo or any(_inside(absolute, root) for root in external_roots):
            continue
        if not (path / ".git").exists():
            continue
        try:
            origin = _git(path, "remote", "get-url", "origin").decode("utf-8").strip()
        except MeasurementError:
            origin = ""
        if not (entry.name.startswith("kitchen-repro-") or (repo_origin and origin == repo_origin)):
            continue
        rel = Path(os.path.relpath(path, repo)).as_posix()
        expiry = allow.get(absolute)
        allowed = expiry is not None and now.date() <= expiry
        item = {
            "path": rel,
            "origin": origin,
            "allow_expires": expiry.isoformat() if expiry else None,
            "allowed": allowed,
        }
        clones.append(item)
        if allowed:
            continue
        message = f"reproduction clone requires relocation or removal: {rel}"
        if mode == "strict" and now.date() >= strict_from:
            violations.append(message)
        else:
            warnings.append(message)
    return clones, warnings, violations


def _measure_external_assets(
    repo: Path,
    manifest_path: Path,
    assets: list[dict[str, Any]],
    verify: bool,
    errors: list[dict[str, Any]],
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    for asset in assets:
        path = _absolute(repo / asset["path"])
        item: dict[str, Any] = {
            "id": asset["id"],
            "path": asset["path"],
            "required": asset["required"],
            "status": "unavailable",
            "bytes": 0,
            "sha256_verified": False,
        }
        if not path.exists():
            if asset["required"]:
                errors.append({"code": "required_asset_missing", "path": str(path), "message": asset["id"]})
            results.append(item)
            continue
        if _is_reparse_point(path):
            errors.append({"code": "asset_reparse_point", "path": str(path), "message": asset["id"]})
            results.append(item)
            continue
        try:
            if asset["kind"] == "file":
                size = path.stat().st_size
                digest = _sha256_file(path) if verify else None
            else:
                size = _scan_tree(path, errors=errors)["bytes"]
                prefixes = asset.get("hash_prefixes") if asset.get("hash_scope") == "validation_tree" else None
                logical_prefix = asset.get("hash_logical_prefix", "") if prefixes else ""
                digest = _tree_sha256(path, prefixes=prefixes, logical_prefix=logical_prefix) if verify else None
        except OSError as exc:
            errors.append({"code": "asset_read_error", "path": str(path), "message": str(exc)})
            results.append(item)
            continue
        item.update(status="available", bytes=size)
        expected = asset.get("expected_sha256")
        if verify and expected:
            if digest != expected:
                errors.append({
                    "code": "asset_hash_mismatch", "path": str(path),
                    "message": f"expected {expected}, got {digest}",
                })
            else:
                item["sha256_verified"] = True
                item["sha256"] = digest
        results.append(item)
    return {
        "manifest": manifest_path.name,
        "manifest_sha256": _sha256_file(manifest_path),
        "verify": verify,
        "assets": results,
    }


def _is_binary(path: Path) -> bool:
    with path.open("rb") as fh:
        return b"\0" in fh.read(8192)


def _binary_allowed(rel: str, size: int, config: dict[str, Any]) -> bool:
    for rule in config["binary_policy"].get("allow", []):
        if rel.startswith(rule["prefix"]) and Path(rel).suffix.lower() in rule["extensions"]:
            if size <= rule.get("max_bytes", 0):
                return True
    return False


def _active_exception(exceptions: list[dict[str, Any]], rel: str, rule: str) -> dict[str, Any] | None:
    for item in exceptions:
        if item["path"] == rel and item["rule"] == rule and item["status"] == "active":
            return item
    return None


def _measure_binaries(
    repo: Path,
    working: dict[str, Any],
    config: dict[str, Any],
    exceptions: list[dict[str, Any]],
    errors: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    binaries: list[dict[str, Any]] = []
    unauthorized: list[dict[str, Any]] = []
    for item in working["files"]:
        rel = item["path"]
        path = repo / rel
        if item["reparse"]:
            continue
        try:
            binary = _is_binary(path)
        except OSError as exc:
            errors.append({"code": "binary_read_error", "path": rel, "message": str(exc)})
            continue
        if not binary:
            continue
        allowed = _binary_allowed(rel, item["bytes"], config)
        exception = _active_exception(exceptions, rel, "binary_policy")
        record = {
            "path": rel,
            "bytes": item["bytes"],
            "allowed": allowed,
            "exception": exception["path"] if exception else None,
        }
        binaries.append(record)
        if not allowed and not exception:
            unauthorized.append(record)
    binaries.sort(key=lambda item: item["path"])
    return binaries, unauthorized


def _threshold_findings(
    metrics: dict[str, Any],
    thresholds: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str]]:
    warnings: list[str] = []
    violations: list[str] = []
    for name, value in metrics.items():
        if value is None or name not in thresholds:
            continue
        limits = thresholds[name]
        if limits.get("fail") is not None and value > limits["fail"]:
            violations.append(f"{name}={value} > fail {limits['fail']}")
        elif value > limits["warn"]:
            warnings.append(f"{name}={value} > warn {limits['warn']}")
    return warnings, violations


def _hard_gate_findings(
    metrics: dict[str, Any],
    config: dict[str, Any],
    unauthorized_binaries: list[dict[str, Any]],
) -> list[str]:
    hard_gate = config["hard_gate"]
    violations: list[str] = []
    for name in hard_gate["metrics"]:
        value = metrics.get(name)
        if value is None:
            continue
        fail = config["thresholds"][name]["fail"]
        if value > fail:
            violations.append(f"hard_gate {name}={value} > fail {fail}")
    if hard_gate["binary_policy"]:
        for item in unauthorized_binaries:
            violations.append(f"hard_gate binary file requires exception: {item['path']}")
    return violations


def _trend_findings(
    metrics: dict[str, Any],
    baseline: dict[str, Any],
    thresholds: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, int]], list[str], list[str]]:
    deltas: dict[str, dict[str, int]] = {}
    warnings: list[str] = []
    violations: list[str] = []
    for name in TREND_METRICS:
        baseline_value = baseline["metrics"][name]
        current_value = metrics[name]
        delta = current_value - baseline_value
        deltas[name] = {
            "baseline": baseline_value,
            "current": current_value,
            "delta": delta,
        }
        if delta <= 0:
            continue
        limits = thresholds[name]
        if limits.get("fail") is not None and delta > limits["fail"]:
            violations.append(
                f"trend {name}=+{delta} > fail {limits['fail']} "
                f"({baseline_value}->{current_value})"
            )
        elif delta > limits["warn"]:
            warnings.append(
                f"trend {name}=+{delta} > warn {limits['warn']} "
                f"({baseline_value}->{current_value})"
            )
    return deltas, warnings, violations


def build_report(
    repo: Path,
    config: dict[str, Any],
    exceptions_data: dict[str, Any],
    assets_data: dict[str, Any],
    *,
    profile: str,
    mode: str,
    now: datetime,
    commit_base: str | None = None,
    commit_head: str | None = None,
    history_audit: bool = False,
    verify_external: bool = False,
    baseline: dict[str, Any] | None = None,
    baseline_path: Path | None = None,
    output_path: Path | None = None,
    hard_gate_enabled: bool = True,
) -> dict[str, Any]:
    repo = _git_root(repo)
    _validate_config(config)
    hard_gate_config = config["hard_gate"]
    hard_gate_active = (
        hard_gate_enabled
        and now.date() >= _parse_date(hard_gate_config["enabled_from"], "hard_gate.enabled_from")
    )
    if baseline is not None:
        _validate_baseline(baseline)
    exceptions = _validate_exceptions(exceptions_data, repo, now)
    assets = _validate_assets(assets_data)
    profile_config = config["profiles"][profile]
    workspace_root = _absolute(repo / profile_config["workspace_root"])
    external_roots = [_absolute(repo / value) for value in profile_config["external_asset_roots"]]
    if _is_reparse_point(workspace_root):
        raise MeasurementError(f"workspace root is a reparse point: {workspace_root}")

    errors: list[dict[str, Any]] = []
    head = _measure_head(repo)
    index = _measure_index(repo)
    working = _measure_working_tree(repo)
    if index["conflicts"]:
        errors.append({
            "code": "index_conflicts",
            "path": str(repo),
            "message": f"{len(index['conflicts'])} unmerged index entries",
        })

    exclude_paths = {_absolute(repo / value) for value in config["report"].get("exclude_paths", [])}
    if output_path is not None:
        exclude_paths.add(_absolute(output_path))
    workspace_scan = _scan_tree(
        workspace_root,
        exclude_paths=exclude_paths,
        largest_exclude_paths=set(external_roots),
        errors=errors,
    )
    excluded_external = 0
    external_inside: list[dict[str, Any]] = []
    for root in external_roots:
        if _inside(root, workspace_root) and root.exists():
            scan = _scan_tree(root, errors=errors)
            excluded_external += scan["bytes"]
            external_inside.append({"path": str(root), "bytes": scan["bytes"], "inside_workspace": True})
        else:
            external_inside.append({"path": str(root), "bytes": 0, "inside_workspace": False})

    git_objects = _measure_git_objects(repo)
    databases = _measure_databases(repo)
    var_scan = _scan_tree(repo / "var", errors=errors)
    node_scan = _scan_tree(repo / "web" / "node_modules", errors=errors)
    binaries, unauthorized_binaries = _measure_binaries(repo, working, config, exceptions, errors)
    clones, clone_warnings, clone_violations = _detect_clones(
        repo, workspace_root, external_roots, config, now, mode,
    )

    manifest_path = repo / config["external_assets_manifest"]
    external_assets = _measure_external_assets(
        repo, manifest_path, assets, verify_external, errors,
    )
    commit_measurement = None
    if commit_head is not None:
        commit_measurement = measure_commit_range(repo, commit_base, commit_head)

    largest_tracked = max((item["bytes"] for item in head["files"]), default=0)
    metrics = {
        "head_tracked_bytes": head["bytes"],
        "tracked_files": len(head["files"]) + len(head["gitlinks"]),
        "max_file_bytes": largest_tracked,
        "staged_bytes": index["bytes"],
        "staged_delta_bytes": _index_delta_bytes(repo, index),
        "working_tree_bytes": working["bytes"],
        "workspace_gross_bytes": workspace_scan["bytes"],
        "workspace_excluded_external_bytes": excluded_external,
        "workspace_total_bytes": workspace_scan["bytes"] - excluded_external,
        "git_objects_bytes": git_objects["bytes"],
        "var_bytes": var_scan["bytes"],
        "node_modules_bytes": node_scan["bytes"],
        "database_bytes": databases["bytes"],
        "commit_added_bytes": commit_measurement["bytes"] if commit_measurement else None,
    }
    warnings, violations = _threshold_findings(metrics, config["thresholds"])
    warnings.extend(clone_warnings)
    violations.extend(clone_violations)
    trend = None
    if baseline is not None:
        deltas, trend_warnings, trend_violations = _trend_findings(
            metrics, baseline, config["trend"]["thresholds"],
        )
        warnings.extend(trend_warnings)
        violations.extend(trend_violations)
        baseline_sha256 = None
        if baseline_path is not None:
            try:
                baseline_sha256 = _sha256_file(baseline_path)
            except OSError as exc:
                raise MeasurementError(f"cannot read baseline {baseline_path}: {exc}") from exc
        trend = {
            "baseline_file": str(baseline_path) if baseline_path is not None else None,
            "baseline_sha256": baseline_sha256,
            "baseline_head": baseline.get("head"),
            "deltas": deltas,
        }
    for item in unauthorized_binaries:
        message = f"binary file requires exception: {item['path']}"
        if mode == "strict":
            violations.append(message)
        else:
            warnings.append(message)
    for item in exceptions:
        if item["status"] == "expired" and mode == "strict":
            violations.append(f"expired exception: {item['path']} ({item['rule']})")

    hard_gate_violations = (
        _hard_gate_findings(metrics, config, unauthorized_binaries) if hard_gate_active else []
    )
    blocking_violations = list(hard_gate_violations)
    if mode == "strict":
        blocking_violations.extend(violations)

    history = measure_history_audit(repo, config["thresholds"]["commit_added_bytes"]["warn"]) if history_audit else None
    return {
        "schema": REPORT_SCHEMA,
        "generated_at": now.isoformat(),
        "profile": profile,
        "mode": mode,
        "repo_root": str(repo),
        "workspace_root": str(workspace_root),
        "head": head["head"],
        "metrics": metrics,
        "trend": trend,
        "head_files": head["files"],
        "head_gitlinks": head["gitlinks"],
        "staged_files": index["files"],
        "staged_gitlinks": index["gitlinks"],
        "index_conflicts": index["conflicts"],
        "working_tree_files": working["files"],
        "deleted_tracked": working["deleted"],
        "working_tree_gitlinks": working["gitlinks"],
        "working_tree_reparse": working["reparse"],
        "workspace": {
            "gross_bytes": workspace_scan["bytes"],
            "excluded_external_bytes": excluded_external,
            "total_bytes": workspace_scan["bytes"] - excluded_external,
            "external_roots": external_inside,
            "files": workspace_scan["files"],
            "reparse_points": workspace_scan["reparse_points"],
            "largest_files": workspace_scan["largest_files"][:config["report"].get("largest_files", 20)],
            "physical_bytes": None,
            "physical_bytes_note": "not measured; logical bytes are authoritative for budgets",
        },
        "git_objects": git_objects,
        "var": {"bytes": var_scan["bytes"], "files": var_scan["files"]},
        "node_modules": {"bytes": node_scan["bytes"], "files": node_scan["files"]},
        "databases": databases,
        "binaries": binaries,
        "unauthorized_binaries": unauthorized_binaries,
        "exceptions": exceptions,
        "clones": clones,
        "external_assets": external_assets,
        "commit_measurement": commit_measurement,
        "history_audit": history,
        "hard_gate": {
            "enabled_from": hard_gate_config["enabled_from"],
            "active": hard_gate_active,
            "disabled_by_cli": not hard_gate_enabled,
            "metrics": list(hard_gate_config["metrics"]),
            "binary_policy": hard_gate_config["binary_policy"],
            "violations": hard_gate_violations,
        },
        "warnings": warnings,
        "violations": violations,
        "blocking_violations": blocking_violations,
        "measurement_errors": errors,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only repository space budget")
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--profile", choices=("local", "ci"))
    parser.add_argument("--mode", choices=("auto", "baseline", "soft", "strict"))
    parser.add_argument("--now", help="ISO timestamp for deterministic runs")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--commit-base")
    parser.add_argument("--commit-head")
    parser.add_argument("--history-audit", action="store_true")
    parser.add_argument("--verify-external", action="store_true")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--no-hard-gate", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    repo = _absolute(args.repo_root)
    config_path = _absolute(args.config or repo / "space-budget.json")
    config = _load_json(config_path, CONFIG_SCHEMA)
    now = _now(args.now, config["timezone"])
    mode = _resolve_mode(config, now) if args.mode in (None, "auto") else args.mode
    profile = args.profile or ("ci" if os.environ.get("GITHUB_ACTIONS") == "true" else "local")
    exceptions_data = _load_json(repo / config["exceptions_file"], EXCEPTIONS_SCHEMA)
    assets_data = _load_json(repo / config["external_assets_manifest"], ASSETS_SCHEMA)
    output = _absolute(args.output) if args.output else None
    baseline_path = _absolute(args.baseline) if args.baseline else None
    try:
        baseline = _load_json(baseline_path, BASELINE_SCHEMA) if baseline_path is not None else None
        report = build_report(
            repo, config, exceptions_data, assets_data,
            profile=profile, mode=mode, now=now,
            commit_base=args.commit_base, commit_head=args.commit_head,
            history_audit=args.history_audit, verify_external=args.verify_external,
            baseline=baseline, baseline_path=baseline_path, output_path=output,
            hard_gate_enabled=not args.no_hard_gate,
        )
    except MeasurementError as exc:
        print(f"space_budget: measurement error: {exc}", file=sys.stderr)
        return 2
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if output is None:
        sys.stdout.write(payload)
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(payload, encoding="utf-8")
        print(
            f"space_budget: mode={mode} profile={profile} "
            f"tracked={report['metrics']['head_tracked_bytes']}B "
            f"workspace={report['metrics']['workspace_total_bytes']}B "
            f"warnings={len(report['warnings'])} violations={len(report['violations'])} "
            f"hard_gate={len(report['hard_gate']['violations'])} "
            f"errors={len(report['measurement_errors'])} -> {output}",
            file=sys.stderr,
        )
    for message in report["warnings"]:
        print(f"  WARN {message}", file=sys.stderr)
    for message in report["violations"]:
        print(f"  VIOLATION {message}", file=sys.stderr)
    for message in report["hard_gate"]["violations"]:
        print(f"  HARD_GATE {message}", file=sys.stderr)
    if report["measurement_errors"]:
        return 2
    if report["blocking_violations"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
