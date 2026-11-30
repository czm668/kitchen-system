# -*- coding: utf-8 -*-
"""当前发布视觉模型的唯一活性 manifest 读取与证据哈希校验。"""
from __future__ import annotations

import hashlib
import json
import math
import re
import stat
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[3]
ACTIVE_MANIFEST_PATH = Path(__file__).with_name("active_vision_model.json")
SCHEMA = "active-vision-model-v1"
_HASH = re.compile(r"[0-9a-fA-F]{64}")
_FROZEN_CRITERIA = {
    "c1_orig4_ge_0.90": 0.90,
    "c2_uniform_ge_0.60": 0.60,
    "c3_phone_ge_0.30": 0.30,
}

_REQUIRED = (
    "schema", "model", "weights", "weights_sha256", "dataset_yaml", "dataset_sha256",
    "val_yaml", "val_sha256", "imgsz", "seed", "class_names",
    "expected_per_class_AP50", "run_manifest", "run_manifest_sha256",
    "verdict", "verdict_sha256", "run_dir", "train_log", "val_images",
)
_EVIDENCE_FILES = (
    ("weights", "weights_sha256", "weights_path"),
    ("dataset_yaml", "dataset_sha256", "dataset_path"),
    ("val_yaml", "val_sha256", "val_path"),
    ("run_manifest", "run_manifest_sha256", "run_manifest_path"),
    ("verdict", "verdict_sha256", "verdict_path"),
)


def sha256_file(path: Path | str) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _controlled_path(root: Path, value: object, label: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"活性 manifest {label} 必须为非空工程内相对路径")
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"活性 manifest {label} 必须为工程内相对路径：{value}")
    target = root / relative
    for candidate in (target, *target.parents):
        if candidate == root.parent:
            break
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or bool(
                info.st_file_attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise ValueError(f"活性 manifest {label} 包含符号链接或目录联接点：{candidate}")
    resolved = target.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError(f"活性 manifest {label} 指向工程外：{value}")
    return resolved


def _finite_metric(value: object, label: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"活性 manifest {label} 必须为有限数值")
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise ValueError(f"活性 manifest {label} 必须为 [0, 1] 内的有限数值")


def _validate_active_evaluation(data: dict[str, Any], out: dict[str, Any]) -> None:
    evidence = json.loads(out["evaluation_path"].read_text(encoding="utf-8"))
    if not isinstance(evidence, dict) or evidence.get("schema") != "active-vision-evaluation-v1":
        raise ValueError("活性评估证据 schema 非法")
    if evidence.get("model") != data["model"]:
        raise ValueError("活性评估证据模型与 manifest 不一致")
    for key, hash_key in (("weights", "weights_sha256"),
                          ("dataset_yaml", "dataset_sha256"),
                          ("val_yaml", "val_sha256")):
        if evidence.get(key) != data[key] or evidence.get(hash_key) != data[hash_key]:
            raise ValueError(f"活性评估证据 {key} 与 manifest 不一致")
    if evidence.get("val_split") != data.get("val_split"):
        raise ValueError("活性评估证据验证集划分与 manifest 不一致")
    metrics = evidence.get("metrics")
    counts = evidence.get("counts")
    if not isinstance(metrics, dict) or not isinstance(counts, dict):
        raise ValueError("活性评估证据缺少 metrics/counts")
    per_class = metrics.get("per_class")
    instances = counts.get("instances")
    if not isinstance(per_class, dict) or list(per_class) != data["class_names"]:
        raise ValueError("活性评估证据类别顺序与 manifest 不一致")
    if not isinstance(instances, dict) or set(instances) != set(data["class_names"]):
        raise ValueError("活性评估证据实例计数类别与 manifest 不一致")
    for name, value in instances.items():
        if type(value) is not int or value < 0:
            raise ValueError(f"活性评估证据实例计数非法：{name}")
    if instances != data.get("val_class_instances"):
        raise ValueError("活性评估证据实例计数与 manifest 不一致")
    val_images = counts.get("val_images")
    if type(val_images) is not int or val_images < 0:
        raise ValueError("活性评估证据 val_images 计数非法")
    values = metrics.get("per_class_AP50")
    if not isinstance(values, list) or len(values) != len(data["class_names"]):
        raise ValueError("活性评估证据 per_class_AP50 长度非法")
    for name, actual in zip(data["class_names"], values, strict=True):
        _finite_metric(actual, f"evaluation.per_class_AP50.{name}")
        class_metric = per_class.get(name)
        if not isinstance(class_metric, dict):
            raise ValueError(f"活性评估证据缺少逐类指标：{name}")
        _finite_metric(class_metric.get("AP50"), f"evaluation.per_class.{name}.AP50")
        if not math.isclose(float(class_metric["AP50"]), float(actual),
                            rel_tol=0.0, abs_tol=1e-12):
            raise ValueError(f"活性评估证据逐类 AP50 自相矛盾：{name}")
        expected = data["expected_per_class_AP50"][name]
        if expected is None:
            if instances[name] != 0 or actual != 0.0:
                raise ValueError(f"活性评估证据无验证实例类别必须为零占位：{name}")
            continue
        if not math.isclose(float(expected), float(actual), rel_tol=0.0, abs_tol=1e-12):
            raise ValueError(f"活性评估证据指标与 manifest 不一致：{name}")
    for key, expected_key in (("mAP50", "expected_mAP50"),
                              ("mAP50-95", "expected_mAP50_95")):
        _finite_metric(metrics.get(key), f"evaluation.{key}")
        if not math.isclose(float(data[expected_key]), float(metrics[key]),
                            rel_tol=0.0, abs_tol=1e-12):
            raise ValueError(f"活性评估证据总体指标与 manifest 不一致：{key}")
    expected_ap_indices = [index for index, name in enumerate(data["class_names"])
                           if instances[name] > 0]
    if metrics.get("ap_class_index") != expected_ap_indices:
        raise ValueError("活性评估证据 ap_class_index 与有验证实例的类别不一致")


def load_active_manifest(path: Path | str | None = None, *,
                         verify_hashes: bool = True) -> dict[str, Any]:
    """读取活性 manifest，拒绝越界路径、非有限指标及任何证据哈希漂移。"""
    manifest_path = Path(path) if path is not None else ACTIVE_MANIFEST_PATH
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("活性 manifest 必须为 JSON 对象")
    missing = [key for key in _REQUIRED if key not in data]
    if missing:
        raise ValueError(f"活性 manifest 缺字段：{', '.join(missing)}")
    if data["schema"] != SCHEMA:
        raise ValueError(f"不支持的活性 manifest schema：{data['schema']}")
    if data["model"] not in ("kitchen-v1", "kitchen-v4"):
        raise ValueError(f"未知活性模型：{data['model']}")
    if type(data["imgsz"]) is not int or data["imgsz"] <= 0:
        raise ValueError("活性 manifest imgsz 必须为正整数")
    if type(data["seed"]) is not int:
        raise ValueError("活性 manifest seed 必须为整数")
    expected = data["expected_per_class_AP50"]
    if not isinstance(expected, dict) or not expected:
        raise ValueError("活性 manifest 缺少 expected_per_class_AP50")
    if (not isinstance(data["class_names"], list) or not data["class_names"]
            or set(data["class_names"]) != set(expected)
            or len(data["class_names"]) != len(set(data["class_names"]))):
        raise ValueError("活性 manifest class_names 与 expected_per_class_AP50 不一致")
    for name, value in expected.items():
        if value is not None:
            _finite_metric(value, f"expected_per_class_AP50.{name}")
    for key in ("expected_mAP50", "expected_mAP50_95", "expected_orig4_mean_AP50"):
        if data.get(key) is not None:
            _finite_metric(data[key], key)
    tolerance = data.get("tolerance")
    _finite_metric(tolerance, "tolerance")
    if tolerance > 0.1:
        raise ValueError("活性 manifest tolerance 超过允许上限 0.1")

    fallback = data.get("fallback")
    if data["model"] == "kitchen-v1":
        if (not isinstance(fallback, dict) or fallback.get("failed_verdict") != "FAIL"
                or not isinstance(fallback.get("reason"), str)
                or not fallback["reason"].strip()
                or not isinstance(fallback.get("failed_criteria"), dict)
                or not fallback["failed_criteria"]):
            raise ValueError("kitchen-v1 活性 manifest 缺少有效 FAIL 回退审计")
        if set(fallback["failed_criteria"]) != set(_FROZEN_CRITERIA):
            raise ValueError("回退审计未完整记录冻结判据 C1/C2/C3")
        failed = []
        for name, criterion in fallback["failed_criteria"].items():
            if not isinstance(criterion, dict) or type(criterion.get("pass")) is not bool:
                raise ValueError(f"回退判据格式非法：{name}")
            _finite_metric(criterion.get("value"), f"fallback.failed_criteria.{name}.value")
            _finite_metric(criterion.get("threshold"),
                           f"fallback.failed_criteria.{name}.threshold")
            if criterion["threshold"] != _FROZEN_CRITERIA[name]:
                raise ValueError(f"回退判据阈值被篡改：{name}")
            if criterion["pass"] != (criterion["value"] >= criterion["threshold"]):
                raise ValueError(f"回退判据 pass 与数值不一致：{name}")
            if not criterion["pass"]:
                failed.append(name)
        if not failed:
            raise ValueError("kitchen-v1 回退审计必须包含至少一个失败判据")
    elif fallback is not None:
        raise ValueError("PASS 活性 manifest 不得包含失败回退审计")

    for key in ("run_dir", "train_log", "val_images"):
        _controlled_path(PROJECT_ROOT, data[key], key)
    if data.get("pr_png") is not None:
        _controlled_path(PROJECT_ROOT, data["pr_png"], "pr_png")

    out = dict(data)
    out["manifest_path"] = manifest_path.resolve()
    for path_key, hash_key, resolved_key in _EVIDENCE_FILES:
        if not isinstance(data[hash_key], str) or not _HASH.fullmatch(data[hash_key]):
            raise ValueError(f"活性 manifest {hash_key} 必须为 SHA-256")
        target = _controlled_path(PROJECT_ROOT, data[path_key], path_key)
        out[resolved_key] = target
        if verify_hashes:
            if not target.is_file():
                raise FileNotFoundError(f"活性 manifest 指向的文件不存在：{target}")
            actual = sha256_file(target)
            if actual.lower() != data[hash_key].lower():
                raise ValueError(
                    f"{hash_key} 不匹配：{target} 期望 {data[hash_key]}，实际 {actual}")
    if "evaluation_sha256" in data and "evaluation" not in data:
        raise ValueError("活性 manifest 缺少 evaluation 路径")
    if "evaluation" in data:
        evaluation_hash = data.get("evaluation_sha256")
        if not isinstance(evaluation_hash, str) or not _HASH.fullmatch(evaluation_hash):
            raise ValueError("活性 manifest evaluation_sha256 必须为 SHA-256")
        target = _controlled_path(PROJECT_ROOT, data["evaluation"], "evaluation")
        out["evaluation_path"] = target
        if verify_hashes:
            if not target.is_file():
                raise FileNotFoundError(f"活性 manifest 指向的评估证据不存在：{target}")
            actual = sha256_file(target)
            if actual.lower() != evaluation_hash.lower():
                raise ValueError(
                    f"evaluation_sha256 不匹配：{target} 期望 {evaluation_hash}，实际 {actual}")
    if data["model"] == "kitchen-v1" and verify_hashes:
        if "evaluation_path" not in out:
            raise ValueError("kitchen-v1 活性 manifest 缺少独立评估证据")
        _validate_active_evaluation(data, out)
    return out
