from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from tools import space_budget as sb

ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str, input_text: str | None = None, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, input=input_text, capture_output=True,
        text=True, encoding="utf-8", errors="replace", check=False,
    )
    if check:
        assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Space Budget Test")
    _git(path, "config", "user.email", "space-budget@example.invalid")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _config() -> dict:
    return json.loads((ROOT / "space-budget.json").read_text(encoding="utf-8"))


def _empty_exceptions() -> dict:
    return {"schema": sb.EXCEPTIONS_SCHEMA, "exceptions": []}


def _empty_assets() -> dict:
    return {"schema": sb.ASSETS_SCHEMA, "assets": []}


def _baseline(metrics: dict | None = None) -> dict:
    return {
        "schema": sb.BASELINE_SCHEMA,
        "head": "baseline-head",
        "metrics": metrics or {
            "head_tracked_bytes": 0,
            "tracked_files": 0,
            "max_file_bytes": 0,
        },
    }


def _hash_tree(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted((p for p in root.rglob("*") if p.is_file()), key=lambda p: p.as_posix()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).hexdigest().encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def test_current_configuration_and_exception_are_valid():
    config = _config()
    sb._validate_config(config)
    assert config["trend"]["baseline_file"] in config["governance_paths"]
    now = datetime.fromisoformat("2026-11-30T12:00:00+08:00")
    data = json.loads((ROOT / "space-budget-exceptions.json").read_text(encoding="utf-8"))
    exceptions = sb._validate_exceptions(data, ROOT, now)
    model = next(item for item in exceptions if item["path"] == "weights/kitchen.pt")
    assert model["rule"] == "binary_policy"
    assert model["status"] == "active"
    baseline = json.loads((ROOT / "space-budget-baseline.json").read_text(encoding="utf-8"))
    assert sb._validate_baseline(baseline) == baseline


def test_hard_gate_configuration_validation():
    config = _config()
    assert config["hard_gate"] == {
        "enabled_from": "2026-12-01",
        "metrics": [
            "head_tracked_bytes", "tracked_files", "max_file_bytes", "commit_added_bytes",
        ],
        "binary_policy": True,
    }
    for mutate in (
        lambda value: value["hard_gate"].update(enabled_from="not-a-date"),
        lambda value: value["hard_gate"].update(metrics=["workspace_total_bytes"]),
        lambda value: value["hard_gate"].update(metrics=["max_file_bytes", "max_file_bytes"]),
        lambda value: value["hard_gate"].update(binary_policy="yes"),
        lambda value: value["thresholds"]["max_file_bytes"].update(fail=None),
    ):
        invalid = _config()
        mutate(invalid)
        with pytest.raises(sb.MeasurementError):
            sb._validate_config(invalid)


def test_head_index_working_tree_and_deleted_are_separate(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo / "a.txt", b"abc")
    _commit(repo, "base")

    head = sb._measure_head(repo)
    assert head["bytes"] == 3
    assert len(head["files"]) == 1

    _write(repo / "a.txt", b"abcdef")
    _git(repo, "add", "a.txt")
    index = sb._measure_index(repo)
    assert index["bytes"] == 6
    assert sb._index_delta_bytes(repo, index) == 6
    assert sb._measure_working_tree(repo)["bytes"] == 6

    (repo / "a.txt").unlink()
    working = sb._measure_working_tree(repo)
    assert working["bytes"] == 0
    assert working["deleted"] == ["a.txt"]


def test_unmerged_index_is_reported_separately(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo / "conflict.txt", b"base")
    _commit(repo, "base")
    _git(repo, "checkout", "-q", "-b", "side")
    _write(repo / "conflict.txt", b"side")
    _commit(repo, "side")
    _git(repo, "checkout", "-q", "main")
    _write(repo / "conflict.txt", b"main")
    _commit(repo, "main")
    _git(repo, "merge", "side", check=False)
    index = sb._measure_index(repo)
    assert [item["stage"] for item in index["conflicts"]] == [1, 2, 3]
    assert index["bytes"] == 0


@pytest.mark.skipif(os.name != "nt", reason="junction behavior is Windows-specific")
def test_junction_is_not_followed(tmp_path):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    _write(outside / "large.bin", b"x" * (1024 * 1024))
    link = root / "linked"
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        pytest.skip(f"junction creation unavailable: {proc.stderr}")
    scan = sb._scan_tree(root)
    assert scan["bytes"] < 1024 * 1024
    assert scan["reparse_points"][0]["path"] == str(link)


def test_unicode_and_long_paths_are_measured(tmp_path):
    root = tmp_path / "root"
    long_dir = root / ("目录" * 8) / ("nested-" * 5)
    path = long_dir / "空间预算.txt"
    _write(path, b"12345")
    scan = sb._scan_tree(root)
    assert scan["bytes"] == 5
    assert scan["largest_files"][0]["path"] == str(path)


def test_add_then_delete_still_counts_commit_range(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo / "README.md", b"base")
    base = _commit(repo, "base")
    _write(repo / "large.bin", b"x" * (11 * 1024 * 1024))
    _commit(repo, "add large")
    (repo / "large.bin").unlink()
    head = _commit(repo, "delete large")
    result = sb.measure_commit_range(repo, base, head)
    assert result["bytes"] >= 11 * 1024 * 1024


def test_pure_rename_is_free_but_rename_with_edit_counts_new_blob(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo / "a.txt", b"1234")
    _commit(repo, "base")
    _git(repo, "mv", "a.txt", "b.txt")
    renamed = _commit(repo, "rename")
    assert sb.measure_commit_range(repo, "HEAD~1", renamed)["bytes"] == 0
    _write(repo / "b.txt", b"12345678")
    edited = _commit(repo, "edit")
    assert sb.measure_commit_range(repo, renamed, edited)["bytes"] == 8


def test_merge_does_not_double_count_branch_blob(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo / "README.md", b"base")
    base = _commit(repo, "base")
    _git(repo, "checkout", "-q", "-b", "side")
    _write(repo / "side.bin", b"s" * (2 * 1024 * 1024))
    _commit(repo, "side")
    _git(repo, "checkout", "-q", "main")
    _write(repo / "main.txt", b"main")
    _commit(repo, "main")
    _git(repo, "merge", "-q", "--no-ff", "side", "-m", "merge")
    merge = _git(repo, "rev-parse", "HEAD")
    assert sb._commit_added_bytes(repo, merge)["bytes"] == 0
    assert sb.measure_commit_range(repo, base, merge)["bytes"] >= 2 * 1024 * 1024


def test_exception_validation_rejects_traversal_wildcards_and_case_collisions(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    now = datetime.fromisoformat("2026-11-30T12:00:00+08:00")
    base = {
        "path": "safe.bin", "rule": "binary_policy", "kind": "standard",
        "created": "2026-11-30", "expires": "2027-01-31", "renewal_history": [],
        "approval": {"method": "maintainer", "reference": "test"},
    }
    for bad_path in ("../safe.bin", "/safe.bin", "*.bin", "dir/"):
        data = {"schema": sb.EXCEPTIONS_SCHEMA, "exceptions": [{**base, "path": bad_path}]}
        with pytest.raises(sb.MeasurementError):
            sb._validate_exceptions(data, repo, now)
    data = {
        "schema": sb.EXCEPTIONS_SCHEMA,
        "exceptions": [base, {**base, "path": "SAFE.BIN"}],
    }
    with pytest.raises(sb.MeasurementError):
        sb._validate_exceptions(data, repo, now)


def test_exception_expiry_emergency_and_renewal_rules(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write(repo / "safe.bin", b"x")
    now = datetime.fromisoformat("2026-11-30T12:00:00+08:00")
    base = {
        "path": "safe.bin", "rule": "binary_policy", "kind": "standard",
        "created": "2026-11-01", "expires": "2026-11-29", "renewal_history": [],
        "approval": {"method": "maintainer", "reference": "test"},
    }
    data = {"schema": sb.EXCEPTIONS_SCHEMA, "exceptions": [base]}
    assert sb._validate_exceptions(data, repo, now)[0]["status"] == "expired"
    with pytest.raises(sb.MeasurementError):
        sb._validate_exceptions(
            {"schema": sb.EXCEPTIONS_SCHEMA, "exceptions": [{**base, "kind": "emergency"}]},
            repo, now,
        )
    with pytest.raises(sb.MeasurementError):
        sb._validate_exceptions(
            {"schema": sb.EXCEPTIONS_SCHEMA, "exceptions": [{
                **base, "expires": "2027-01-31",
                "renewal_history": [{"days": 30}] * 3,
            }]},
            repo, now,
        )


def test_external_assets_missing_required_and_hash_mismatch(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    manifest = repo / "assets.json"
    manifest.write_text(json.dumps({"schema": sb.ASSETS_SCHEMA, "assets": []}), encoding="utf-8")
    errors: list[dict] = []
    assets = [
        {"id": "optional", "path": "missing", "kind": "directory", "required": False, "profiles": ["local"]},
        {"id": "required", "path": "missing-required", "kind": "directory", "required": True, "profiles": ["local"]},
    ]
    result = sb._measure_external_assets(repo, manifest, assets, False, errors)
    assert [item["status"] for item in result["assets"]] == ["unavailable", "unavailable"]
    assert any(item["code"] == "required_asset_missing" for item in errors)

    asset = repo / "asset.bin"
    _write(asset, b"abc")
    errors = []
    assets = [{
        "id": "asset", "path": "asset.bin", "kind": "file", "required": True,
        "profiles": ["local"], "expected_sha256": "0" * 64,
    }]
    sb._measure_external_assets(repo, manifest, assets, True, errors)
    assert any(item["code"] == "asset_hash_mismatch" for item in errors)


def test_validation_tree_hash_uses_logical_prefix_and_excludes_train(tmp_path):
    root = tmp_path / "dataset"
    _write(root / "images" / "val" / "a.jpg", b"image")
    _write(root / "labels" / "val" / "a.txt", b"label")
    _write(root / "images" / "train" / "ignored.jpg", b"ignored")
    digest = hashlib.sha256()
    for relative, content in (
        ("datasets/vision/images/val/a.jpg", b"image"),
        ("datasets/vision/labels/val/a.txt", b"label"),
    ):
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(content).hexdigest().encode("ascii"))
        digest.update(b"\n")
    actual = sb._tree_sha256(
        root,
        prefixes=["images/val/", "labels/val/"],
        logical_prefix="datasets/vision/",
    )
    assert actual == digest.hexdigest()


def test_clone_detection_supports_worktree_git_file_and_allowlist(tmp_path):
    workspace = tmp_path / "workspace"
    repo = workspace / "kitchen"
    _init_repo(repo)
    _write(repo / "README.md", b"base")
    _commit(repo, "base")
    origin = "https://example.invalid/kitchen.git"
    _git(repo, "remote", "add", "origin", origin)
    worktree = workspace / "kitchen-repro-test"
    _git(repo, "worktree", "add", "-q", "-b", "repro", str(worktree))
    assert (worktree / ".git").is_file()
    config = _config()
    config["clone_policy"] = {"strict_from": "2026-11-01", "allow": []}
    now = datetime.fromisoformat("2026-11-30T12:00:00+08:00")
    clones, warnings, violations = sb._detect_clones(repo, workspace, [], config, now, "strict")
    assert clones[0]["path"].endswith("kitchen-repro-test")
    assert not warnings and violations
    config["clone_policy"]["allow"] = [{"path": "../kitchen-repro-test", "expires": "2026-12-07"}]
    clones, warnings, violations = sb._detect_clones(repo, workspace, [], config, now, "strict")
    assert clones[0]["allowed"] is True
    assert not warnings and not violations


def test_mode_schedule_boundaries_are_inclusive():
    config = _config()
    assert config["schedule"]["strict_from"] is None
    assert sb._resolve_mode(config, datetime.fromisoformat("2026-12-07T23:59:59+08:00")) == "baseline"
    assert sb._resolve_mode(config, datetime.fromisoformat("2026-12-08T00:00:00+08:00")) == "soft"
    assert sb._resolve_mode(config, datetime.fromisoformat("2026-12-14T23:59:59+08:00")) == "soft"
    assert sb._resolve_mode(config, datetime.fromisoformat("2026-12-15T00:00:00+08:00")) == "soft"

    scheduled = _config()
    scheduled["schedule"]["strict_from"] = "2026-12-15"
    sb._validate_config(scheduled)
    assert sb._resolve_mode(scheduled, datetime.fromisoformat("2026-12-15T00:00:00+08:00")) == "strict"


def test_baseline_validation_rejects_missing_extra_and_invalid_metrics():
    assert sb._validate_baseline(_baseline())["metrics"]["tracked_files"] == 0
    for metrics in (
        {"head_tracked_bytes": 1, "tracked_files": 1},
        {"head_tracked_bytes": 1, "tracked_files": 1, "max_file_bytes": 1, "extra": 1},
        {"head_tracked_bytes": -1, "tracked_files": 1, "max_file_bytes": 1},
        {"head_tracked_bytes": True, "tracked_files": 1, "max_file_bytes": 1},
    ):
        with pytest.raises(sb.MeasurementError):
            sb._validate_baseline(_baseline(metrics))


def test_hard_gate_findings_only_cover_selected_metrics_and_binary_policy():
    config = _config()
    config["hard_gate"]["metrics"] = ["max_file_bytes", "commit_added_bytes"]
    config["thresholds"]["max_file_bytes"] = {"warn": 10, "fail": 20}
    config["thresholds"]["commit_added_bytes"] = {"warn": 30, "fail": 40}
    violations = sb._hard_gate_findings(
        {
            "head_tracked_bytes": 999,
            "tracked_files": 999,
            "max_file_bytes": 21,
            "commit_added_bytes": 41,
            "workspace_total_bytes": 999,
        },
        config,
        [{"path": "unapproved.bin", "bytes": 1}],
    )
    assert violations == [
        "hard_gate max_file_bytes=21 > fail 20",
        "hard_gate commit_added_bytes=41 > fail 40",
        "hard_gate binary file requires exception: unapproved.bin",
    ]


def test_trend_findings_report_growth_and_ignore_shrinkage():
    thresholds = {
        "head_tracked_bytes": {"warn": 10, "fail": 50},
        "tracked_files": {"warn": 1, "fail": 5},
        "max_file_bytes": {"warn": 20, "fail": 100},
    }
    baseline = _baseline({
        "head_tracked_bytes": 100,
        "tracked_files": 10,
        "max_file_bytes": 100,
    })
    deltas, warnings, violations = sb._trend_findings(
        {"head_tracked_bytes": 200, "tracked_files": 5, "max_file_bytes": 150},
        baseline,
        thresholds,
    )
    assert deltas["head_tracked_bytes"] == {"baseline": 100, "current": 200, "delta": 100}
    assert deltas["tracked_files"]["delta"] == -5
    assert len(warnings) == 1 and "trend max_file_bytes=+50" in warnings[0]
    assert len(violations) == 1 and "trend head_tracked_bytes=+100" in violations[0]


def test_binary_policy_allows_normal_frontend_assets():
    config = _config()
    assert sb._binary_allowed("miniapp/assets/dishes/D-BN.jpg", 44523, config)
    assert sb._binary_allowed("web/public/fonts/app.woff2", 100000, config)
    assert sb._binary_allowed("docs/figures/arch.png", 100000, config)
    assert not sb._binary_allowed("src/unknown.bin", 100, config)


def test_report_excludes_itself_and_does_not_mutate_repo(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo / "README.md", b"base")
    _commit(repo, "base")
    _write(repo / "large.bin", b"x" * 1024)
    _commit(repo, "large")
    config = _config()
    config["profiles"]["ci"] = {"workspace_root": ".", "external_asset_roots": []}
    config["external_assets_manifest"] = "space-budget-assets.json"
    (repo / "space-budget-assets.json").write_text(
        json.dumps({"schema": sb.ASSETS_SCHEMA, "assets": []}), encoding="utf-8",
    )
    output = repo / "var" / "space-budget.json"
    before = _hash_tree(repo)
    report = sb.build_report(
        repo, config, _empty_exceptions(), _empty_assets(),
        profile="ci", mode="baseline",
        now=datetime.fromisoformat("2026-11-30T12:00:00+08:00"),
        output_path=output,
    )
    after = _hash_tree(repo)
    assert before == after
    assert report["measurement_errors"] == []
    assert all(item["path"] != str(output) for item in report["workspace"]["largest_files"])


def test_cli_soft_mode_reports_violation_without_failing_and_strict_mode_fails(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo / "README.md", b"x")
    _commit(repo, "base")
    config = _config()
    config["profiles"]["ci"] = {"workspace_root": ".", "external_asset_roots": []}
    config["thresholds"]["head_tracked_bytes"] = {"warn": 0, "fail": 0}
    (repo / "space-budget.json").write_text(json.dumps(config), encoding="utf-8")
    (repo / "space-budget-exceptions.json").write_text(
        json.dumps(_empty_exceptions()), encoding="utf-8",
    )
    (repo / "space-budget-assets.json").write_text(
        json.dumps(_empty_assets()), encoding="utf-8",
    )

    soft_output = repo / "var" / "space-budget-soft.json"
    soft_code = sb.main([
        "--repo-root", str(repo), "--profile", "ci", "--mode", "soft",
        "--now", "2026-11-30T12:00:00+08:00", "--output", str(soft_output),
    ])
    soft_report = json.loads(soft_output.read_text(encoding="utf-8"))
    assert soft_code == 0
    assert any("head_tracked_bytes" in item for item in soft_report["violations"])

    strict_output = repo / "var" / "space-budget-strict.json"
    strict_code = sb.main([
        "--repo-root", str(repo), "--profile", "ci", "--mode", "strict",
        "--output", str(strict_output),
    ])
    assert strict_code == 1


def test_cli_hard_gate_blocks_selected_metric_and_no_hard_gate_bypasses(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo / "README.md", b"x")
    _commit(repo, "base")
    config = _config()
    config["profiles"]["ci"] = {"workspace_root": ".", "external_asset_roots": []}
    config["thresholds"]["head_tracked_bytes"] = {"warn": 0, "fail": 0}
    config["hard_gate"] = {
        "enabled_from": "2026-12-01",
        "metrics": ["head_tracked_bytes"],
        "binary_policy": False,
    }
    (repo / "space-budget.json").write_text(json.dumps(config), encoding="utf-8")
    (repo / "space-budget-exceptions.json").write_text(
        json.dumps(_empty_exceptions()), encoding="utf-8",
    )
    (repo / "space-budget-assets.json").write_text(
        json.dumps(_empty_assets()), encoding="utf-8",
    )

    before_output = repo / "var" / "space-budget-hard-before.json"
    before_code = sb.main([
        "--repo-root", str(repo), "--profile", "ci", "--mode", "baseline",
        "--now", "2026-11-30T23:59:59+08:00", "--output", str(before_output),
    ])
    before_report = json.loads(before_output.read_text(encoding="utf-8"))
    assert before_code == 0
    assert before_report["hard_gate"]["active"] is False

    hard_output = repo / "var" / "space-budget-hard.json"
    hard_code = sb.main([
        "--repo-root", str(repo), "--profile", "ci", "--mode", "baseline",
        "--now", "2026-12-01T00:00:00+08:00", "--output", str(hard_output),
    ])
    hard_report = json.loads(hard_output.read_text(encoding="utf-8"))
    assert hard_code == 1
    assert hard_report["hard_gate"]["active"] is True
    assert hard_report["hard_gate"]["disabled_by_cli"] is False
    assert hard_report["hard_gate"]["violations"] == [
        "hard_gate head_tracked_bytes=1 > fail 0",
    ]
    assert hard_report["blocking_violations"] == hard_report["hard_gate"]["violations"]

    bypass_output = repo / "var" / "space-budget-hard-bypass.json"
    bypass_code = sb.main([
        "--repo-root", str(repo), "--profile", "ci", "--mode", "baseline",
        "--now", "2026-12-01T00:00:00+08:00", "--no-hard-gate",
        "--output", str(bypass_output),
    ])
    bypass_report = json.loads(bypass_output.read_text(encoding="utf-8"))
    assert bypass_code == 0
    assert bypass_report["hard_gate"]["active"] is False
    assert bypass_report["hard_gate"]["disabled_by_cli"] is True
    assert bypass_report["hard_gate"]["violations"] == []
    assert bypass_report["blocking_violations"] == []


def test_cli_noisy_workspace_metric_remains_non_blocking_in_baseline(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo / "README.md", b"x")
    _commit(repo, "base")
    config = _config()
    config["profiles"]["ci"] = {"workspace_root": ".", "external_asset_roots": []}
    config["thresholds"]["workspace_total_bytes"] = {"warn": 0, "fail": 0}
    config["hard_gate"] = {
        "enabled_from": "2026-12-01", "metrics": [], "binary_policy": False,
    }
    (repo / "space-budget.json").write_text(json.dumps(config), encoding="utf-8")
    (repo / "space-budget-exceptions.json").write_text(
        json.dumps(_empty_exceptions()), encoding="utf-8",
    )
    (repo / "space-budget-assets.json").write_text(
        json.dumps(_empty_assets()), encoding="utf-8",
    )
    output = repo / "var" / "space-budget-noisy.json"
    code = sb.main([
        "--repo-root", str(repo), "--profile", "ci", "--mode", "baseline",
        "--now", "2026-12-01T12:00:00+08:00", "--output", str(output),
    ])
    report = json.loads(output.read_text(encoding="utf-8"))
    assert code == 0
    assert any("workspace_total_bytes" in item for item in report["violations"])
    assert report["hard_gate"]["active"] is True
    assert report["hard_gate"]["violations"] == []
    assert report["blocking_violations"] == []


def test_cli_hard_gate_binary_policy_honors_active_exception(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo / "unapproved.bin", b"\0binary")
    _commit(repo, "binary")
    config = _config()
    config["profiles"]["ci"] = {"workspace_root": ".", "external_asset_roots": []}
    config["hard_gate"] = {
        "enabled_from": "2026-12-01", "metrics": [], "binary_policy": True,
    }
    (repo / "space-budget.json").write_text(json.dumps(config), encoding="utf-8")
    (repo / "space-budget-assets.json").write_text(
        json.dumps(_empty_assets()), encoding="utf-8",
    )
    exception = {
        "path": "unapproved.bin", "rule": "binary_policy", "kind": "standard",
        "reason": "test", "owner": "test", "approver": "test",
        "approval": {"method": "maintainer", "reference": "test"},
        "created": "2026-12-01", "expires": "2026-12-31", "renewal_history": [],
    }
    exceptions_path = repo / "space-budget-exceptions.json"
    exceptions_path.write_text(
        json.dumps({"schema": sb.EXCEPTIONS_SCHEMA, "exceptions": []}), encoding="utf-8",
    )
    output = repo / "var" / "space-budget-binary-hard.json"
    args = [
        "--repo-root", str(repo), "--profile", "ci", "--mode", "baseline",
        "--now", "2026-12-01T12:00:00+08:00", "--output", str(output),
    ]
    assert sb.main(args) == 1
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["hard_gate"]["violations"] == [
        "hard_gate binary file requires exception: unapproved.bin",
    ]

    exceptions_path.write_text(
        json.dumps({"schema": sb.EXCEPTIONS_SCHEMA, "exceptions": [exception]}),
        encoding="utf-8",
    )
    allowed_output = repo / "var" / "space-budget-binary-allowed.json"
    assert sb.main([*args[:-1], str(allowed_output)]) == 0
    allowed_report = json.loads(allowed_output.read_text(encoding="utf-8"))
    assert allowed_report["unauthorized_binaries"] == []
    assert allowed_report["hard_gate"]["violations"] == []


def test_cli_trend_baseline_soft_mode_warns_and_strict_mode_fails(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo / "README.md", b"x")
    _commit(repo, "base")
    config = _config()
    config["profiles"]["ci"] = {"workspace_root": ".", "external_asset_roots": []}
    config["trend"]["thresholds"] = {
        name: {"warn": 0, "fail": 0} for name in sb.TREND_METRICS
    }
    (repo / "space-budget.json").write_text(json.dumps(config), encoding="utf-8")
    (repo / "space-budget-exceptions.json").write_text(
        json.dumps(_empty_exceptions()), encoding="utf-8",
    )
    (repo / "space-budget-assets.json").write_text(
        json.dumps(_empty_assets()), encoding="utf-8",
    )
    baseline = repo / "space-budget-baseline.json"
    baseline.write_text(json.dumps(_baseline()), encoding="utf-8")

    soft_output = repo / "var" / "space-budget-trend-soft.json"
    soft_code = sb.main([
        "--repo-root", str(repo), "--profile", "ci", "--mode", "soft",
        "--now", "2026-11-30T12:00:00+08:00",
        "--baseline", str(baseline), "--output", str(soft_output),
    ])
    soft_report = json.loads(soft_output.read_text(encoding="utf-8"))
    assert soft_code == 0
    assert soft_report["trend"]["baseline_head"] == "baseline-head"
    assert soft_report["trend"]["baseline_sha256"] == hashlib.sha256(baseline.read_bytes()).hexdigest()
    assert any("trend head_tracked_bytes" in item for item in soft_report["violations"])

    strict_output = repo / "var" / "space-budget-trend-strict.json"
    strict_code = sb.main([
        "--repo-root", str(repo), "--profile", "ci", "--mode", "strict",
        "--baseline", str(baseline), "--output", str(strict_output),
    ])
    assert strict_code == 1

    missing_code = sb.main([
        "--repo-root", str(repo), "--profile", "ci", "--mode", "soft",
        "--baseline", str(repo / "missing-baseline.json"),
        "--output", str(repo / "var" / "space-budget-trend-missing.json"),
    ])
    assert missing_code == 2
