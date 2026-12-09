# -*- coding: utf-8 -*-
"""v4 活性 manifest + 现场复现回归（假 YOLO，不加载 CUDA）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from kitchen.ai import vision_manifest
from kitchen.ai.vision_manifest import load_active_manifest
from tools import vision_repro as repro
from tools.vision_assets import DATASET_ROOT, PACKAGE_MANIFEST


class _FakeBox:
    def __init__(self, values: dict[str, float]) -> None:
        self.map = values["mAP50-95"]
        self.map50 = values["mAP50"]
        self.mp = values["precision"]
        self.mr = values["recall"]
        self.ap50 = [0.0 if value is None else value
                     for value in values["per_class_AP50"].values()]


class _FakeYOLO:
    calls: list[tuple[str, dict]] = []
    values: dict[str, float] = {}

    def __init__(self, weights: str) -> None:
        self.weights = weights

    def val(self, **kwargs):
        type(self).calls.append((self.weights, kwargs))
        return SimpleNamespace(box=_FakeBox(type(self).values))


@pytest.fixture
def fake_yolo(monkeypatch):
    _FakeYOLO.calls = []
    manifest = load_active_manifest(allow_missing_aux=True)
    if manifest["expected_mAP50"] is None or manifest["expected_mAP50_95"] is None:
        pytest.skip("活性 manifest 为 pending，暂无完整基线指标可复算比对")
    if (not PACKAGE_MANIFEST.is_file()
            or not (DATASET_ROOT / "images" / "val").is_dir()):
        pytest.skip(
            "clean-val 受控资产未配置；请设置 KITCHEN_VISION_PACKAGE_DIR "
            "和 KITCHEN_VISION_DATASET_ROOT")
    values = {
        "mAP50": float(manifest["expected_mAP50"]),
        "mAP50-95": float(manifest["expected_mAP50_95"]),
        "precision": 0.807,
        "recall": 0.747,
        "per_class_AP50": {
            name: (0.0 if value is None else
                   value + (0.05 if name == "person" else 0.0))
            for name, value in manifest["expected_per_class_AP50"].items()
        },
    }
    _FakeYOLO.values = values
    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=_FakeYOLO))
    monkeypatch.setattr(repro, "_ensure_font_cache", lambda: None)
    return manifest, values


def test_external_dataset_root_generates_absolute_runtime_yaml(monkeypatch, tmp_path):
    clean_yaml = tmp_path / "vision_dataset_clean.yaml"
    clean_yaml.write_text(
        "path: datasets/vcln\ntrain: images/train\nval: images/val\ntest: images/test\n",
        encoding="utf-8")
    external_root = tmp_path / "external" / "vcln"
    monkeypatch.setattr(repro, "ROOT", tmp_path)
    monkeypatch.setattr(repro, "CLEAN_VAL_YAML", clean_yaml)
    monkeypatch.setattr(repro, "DATASET_ROOT", external_root)

    runtime_yaml = repro._runtime_val_yaml()

    assert runtime_yaml == tmp_path / ".local" / "vision-validation" / clean_yaml.name
    assert external_root.resolve().as_posix() in runtime_yaml.read_text(encoding="utf-8")
    assert repro._yaml_problems(runtime_yaml, external_root) == []


def test_baseline_uses_active_model_clean_val_416_seed_and_determinism(fake_yolo):
    manifest, values = fake_yolo
    metrics = repro._validate(manifest, augment=False)

    weights, kwargs = _FakeYOLO.calls[-1]
    assert weights == str(manifest["weights_path"])
    assert Path(weights).name == ("kitchen-v4.pt" if manifest["model"] == "kitchen-v4"
                                  else "kitchen.pt")
    assert kwargs["data"] == str(repro._runtime_val_yaml())
    assert Path(kwargs["data"]).name == "vision_dataset_clean.yaml"
    assert kwargs["imgsz"] == 416
    assert kwargs["seed"] == 2026
    assert kwargs["deterministic"] is True
    assert kwargs["plots"] is False
    assert kwargs["cache"] is False
    assert Path(kwargs["save_dir"]) == repro.ROOT / ".local" / "vision-validation"
    assert metrics["per_class_AP50"] == values["per_class_AP50"]
    errors = repro.compare_metrics(metrics, manifest)
    assert any(error.startswith("person:") for error in errors)


def test_repro_rejects_manifest_bound_to_another_val_yaml(monkeypatch, tmp_path):
    monkeypatch.setattr(repro, "verify_extracted", lambda: pytest.fail("不应校验其他数据集"))
    manifest = {"val_path": tmp_path / "vision.yaml", "val_split": "val"}
    with pytest.raises(ValueError, match="未绑定 clean val YAML"):
        repro._validate_clean_manifest(manifest)


def test_repro_rejects_train_or_test_split(monkeypatch):
    monkeypatch.setattr(repro, "verify_extracted", lambda: pytest.fail("不应评测其他 split"))
    manifest = {"val_path": repro.CLEAN_VAL_YAML, "val_split": "test"}
    with pytest.raises(ValueError, match="只允许 clean val"):
        repro._validate_clean_manifest(manifest)


def test_repro_checks_clean_yaml_and_extracted_tree(monkeypatch):
    calls = []
    monkeypatch.setattr(repro, "_yaml_problems", lambda *args: calls.append("yaml") or [])
    monkeypatch.setattr(repro, "verify_extracted", lambda: calls.append("tree"))
    repro._validate_clean_manifest({"val_path": repro.CLEAN_VAL_YAML, "val_split": "val"})
    assert calls == ["yaml", "tree"]


def test_pending_overall_metrics_are_reported_as_incomplete():
    metrics = {"mAP50": 0.7, "mAP50-95": 0.5, "per_class_AP50": {}}
    manifest = {
        "tolerance": 0.01, "expected_per_class_AP50": {},
        "expected_mAP50": None, "expected_mAP50_95": None,
    }
    errors = repro.compare_metrics(metrics, manifest)
    assert errors == ["mAP50: 活性指标尚未完成复算", "mAP50-95: 活性指标尚未完成复算"]


def test_per_class_metric_drift_is_rejected(fake_yolo):
    manifest, values = fake_yolo
    metrics = repro._validate(manifest, augment=False)
    metrics["per_class_AP50"]["person"] += 0.05
    errors = repro.compare_metrics(metrics, manifest)
    assert any(error.startswith("person:") for error in errors)


def test_manifest_hash_mismatch_fails_before_model_load(fake_yolo, tmp_path, monkeypatch):
    manifest, _ = fake_yolo
    data = json.loads(manifest["manifest_path"].read_text(encoding="utf-8"))
    data["weights_sha256"] = "0" * 64
    path = tmp_path / "active_vision_model.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    _FakeYOLO.calls = []

    with pytest.raises(ValueError, match="weights_sha256 不匹配"):
        load_active_manifest(path)
    assert _FakeYOLO.calls == []


def test_missing_instance_zero_placeholder_is_not_treated_as_measured_ap(fake_yolo):
    manifest, values = fake_yolo
    metrics = repro._validate(manifest, augment=False)
    metrics["per_class_AP50"]["phone"] = 0.0
    metrics["per_class_AP50"]["person"] = manifest["expected_per_class_AP50"]["person"]
    changed = dict(manifest)
    changed["expected_per_class_AP50"] = dict(metrics["per_class_AP50"])
    changed["expected_per_class_AP50"]["phone"] = None
    assert repro.compare_metrics(metrics, changed) == []
    metrics["per_class_AP50"]["phone"] = 0.1
    assert any("无验证实例" in error for error in repro.compare_metrics(metrics, changed))


def _metric_fixture():
    return (
        {"mAP50": 0.6, "mAP50-95": 0.4, "per_class_AP50": {"person": 0.8}},
        {"tolerance": 0.01, "expected_per_class_AP50": {"person": 0.8},
         "expected_mAP50": 0.6, "expected_mAP50_95": 0.4},
    )


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), True,
                                 False, "0.01", -0.01, 0.11, 1.1])
def test_compare_rejects_invalid_tolerance(bad):
    metrics, manifest = _metric_fixture()
    manifest["tolerance"] = bad
    with pytest.raises(ValueError, match="tolerance"):
        repro.compare_metrics(metrics, manifest)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), True, "0.8", -0.1, 1.1])
@pytest.mark.parametrize("location", ["actual", "expected", "overall"])
def test_compare_rejects_nonfinite_or_invalid_metrics(bad, location):
    metrics, manifest = _metric_fixture()
    if location == "actual":
        metrics["per_class_AP50"]["person"] = bad
    elif location == "expected":
        manifest["expected_per_class_AP50"]["person"] = bad
    else:
        metrics["mAP50"] = bad
    with pytest.raises(ValueError):
        repro.compare_metrics(metrics, manifest)


def test_compare_accepts_exact_tolerance_boundary_despite_float_error():
    metrics, manifest = _metric_fixture()
    metrics["per_class_AP50"]["person"] = 0.81
    manifest["expected_per_class_AP50"]["person"] = 0.8
    assert repro.compare_metrics(metrics, manifest) == []
    metrics["per_class_AP50"]["person"] = 0.810001
    assert any(error.startswith("person:") for error in repro.compare_metrics(metrics, manifest))


@pytest.mark.parametrize("key", ["run_manifest_sha256", "verdict_sha256", "evaluation_sha256"])
def test_manifest_rejects_zeroed_evidence_hash(fake_yolo, tmp_path, key):
    manifest, _ = fake_yolo
    data = json.loads(manifest["manifest_path"].read_text(encoding="utf-8"))
    data[key] = "0" * 64
    path = tmp_path / "active_vision_model.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match=f"{key} 不匹配"):
        load_active_manifest(path)


@pytest.mark.parametrize("key", ["run_manifest", "verdict", "evaluation"])
def test_manifest_rejects_missing_evidence_file(fake_yolo, tmp_path, key):
    manifest, _ = fake_yolo
    data = json.loads(manifest["manifest_path"].read_text(encoding="utf-8"))
    data[key] = "missing-evidence.json"
    path = tmp_path / "active_vision_model.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="不存在"):
        load_active_manifest(path)


def test_v1_manifest_requires_independent_evaluation(fake_yolo, tmp_path):
    manifest, _ = fake_yolo
    data = json.loads(manifest["manifest_path"].read_text(encoding="utf-8"))
    data.pop("evaluation")
    data.pop("evaluation_sha256")
    path = tmp_path / "active_vision_model.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="缺少独立评估证据"):
        load_active_manifest(path)


@pytest.mark.parametrize("mutation", ["overall", "class_order", "instances"])
def test_v1_manifest_rejects_evaluation_metric_or_count_drift(fake_yolo, tmp_path,
                                                              mutation):
    manifest, _ = fake_yolo
    data = json.loads(manifest["manifest_path"].read_text(encoding="utf-8"))
    if mutation == "overall":
        data["expected_mAP50"] += 0.02
    elif mutation == "class_order":
        data["class_names"].reverse()
    else:
        data["val_class_instances"]["person"] += 1
    path = tmp_path / "active_vision_model.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        load_active_manifest(path)


def test_active_evaluation_rejects_internal_per_class_drift(fake_yolo, tmp_path):
    manifest, _ = fake_yolo
    evidence = json.loads(manifest["evaluation_path"].read_text(encoding="utf-8"))
    evidence["metrics"]["per_class"]["person"]["AP50"] += 0.02
    path = tmp_path / "evaluation.json"
    path.write_text(json.dumps(evidence), encoding="utf-8")
    with pytest.raises(ValueError, match="逐类 AP50 自相矛盾"):
        vision_manifest._validate_active_evaluation(
            json.loads(manifest["manifest_path"].read_text(encoding="utf-8")),
            {"evaluation_path": path})


def test_active_evaluation_accepts_excluded_class_without_instances(fake_yolo, tmp_path):
    manifest, _ = fake_yolo
    data = json.loads(manifest["manifest_path"].read_text(encoding="utf-8"))
    evidence = json.loads(manifest["evaluation_path"].read_text(encoding="utf-8"))
    phone_index = data["class_names"].index("phone")
    data["val_class_instances"]["phone"] = 0
    data["expected_per_class_AP50"]["phone"] = None
    evidence["counts"]["instances"]["phone"] = 0
    evidence["metrics"]["per_class_AP50"][phone_index] = 0.0
    evidence["metrics"]["per_class"]["phone"]["AP50"] = 0.0
    evidence["metrics"]["ap_class_index"] = [
        index for index in evidence["metrics"]["ap_class_index"] if index != phone_index]
    path = tmp_path / "evaluation.json"
    path.write_text(json.dumps(evidence), encoding="utf-8")
    vision_manifest._validate_active_evaluation(data, {"evaluation_path": path})


@pytest.mark.parametrize("key,value", [
    ("schema", "wrong-schema"),
    ("model", "unknown"),
    ("weights", "../outside.pt"),
    ("dataset_yaml", "fixtures/vision_dataset.yaml"),
    ("run_dir", "C:/Windows/Temp/outside"),
    ("train_log", "C:/Windows/Temp/outside.log"),
    ("val_images", "C:/Windows/Temp/outside"),
    ("pr_png", "C:/Windows/Temp/outside.png"),
])
def test_manifest_rejects_schema_and_uncontrolled_paths(fake_yolo, tmp_path, key, value):
    manifest, _ = fake_yolo
    data = json.loads(manifest["manifest_path"].read_text(encoding="utf-8"))
    data[key] = value
    path = tmp_path / "active_vision_model.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        load_active_manifest(path)


def test_manifest_rejects_missing_fallback_for_v1(fake_yolo, tmp_path):
    manifest, _ = fake_yolo
    data = json.loads(manifest["manifest_path"].read_text(encoding="utf-8"))
    data.pop("fallback")
    path = tmp_path / "active_vision_model.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="回退审计"):
        load_active_manifest(path)


@pytest.mark.parametrize("mutation", [
    "empty_reason", "empty_criteria", "no_failure", "bad_value",
    "fabricated_criterion", "wrong_threshold", "inconsistent_pass",
])
def test_manifest_rejects_incomplete_fallback_audit(fake_yolo, tmp_path, mutation):
    manifest, _ = fake_yolo
    data = json.loads(manifest["manifest_path"].read_text(encoding="utf-8"))
    fallback = data["fallback"]
    if mutation == "empty_reason":
        fallback["reason"] = " "
    elif mutation == "empty_criteria":
        fallback["failed_criteria"] = {}
    elif mutation == "no_failure":
        for criterion in fallback["failed_criteria"].values():
            criterion["pass"] = True
    elif mutation == "fabricated_criterion":
        fallback["failed_criteria"]["fabricated_criterion"] = {
            "pass": False, "value": 0.95, "threshold": 0.90,
        }
    elif mutation == "wrong_threshold":
        fallback["failed_criteria"]["c3_phone_ge_0.30"]["threshold"] = 0.10
    elif mutation == "inconsistent_pass":
        fallback["failed_criteria"]["c3_phone_ge_0.30"]["pass"] = True
    else:
        next(iter(fallback["failed_criteria"].values()))["value"] = float("nan")
    path = tmp_path / "active_vision_model.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        load_active_manifest(path)
