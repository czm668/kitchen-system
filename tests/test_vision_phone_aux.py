# -*- coding: utf-8 -*-
"""v5 双模型方案：主模型 + phone 专精模型的受控装配与合并规则。

历史背景：kitchen-v1 / clean v4 的 phone 类训练框只有 48~60 个（摊在 2 万张图），
冻结判据 C3（AP50 ≥ 0.30）过不去。v5 用 COCO cell phone 子集训练单类专精模型，
活性 manifest 的 `phone_aux` 段必须经过哈希与裁决校验才能装载——本文件钉死
「校验不放宽」和「合并只替换不投票」两条口径。
"""
from __future__ import annotations

import hashlib
import json
import sys
import types
from pathlib import Path

import pytest
from vision_support import frame

from kitchen.vision.detector import CompositeDetector, YoloDetector
from kitchen.vision.models import BBox, Detection


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _FakeDetector:
    def __init__(self, version: str, detections: list[Detection]) -> None:
        self.version = version
        self.detections = detections
        self.warmed = 0

    def warm_up(self) -> None:
        self.warmed += 1

    def detect(self, frame, frame_bytes):
        return list(self.detections)


class TestCompositeDetector:
    def test_主模型的phone框被替换而不是合并(self):
        primary = _FakeDetector("kitchen:v1", [
            Detection("person", 0.9, BBox(0.1, 0.1, 0.5, 0.9)),
            Detection("phone", 0.4, BBox(0.6, 0.6, 0.7, 0.7)),   # 低质量 phone
        ])
        aux = _FakeDetector("phone:v1", [
            Detection("phone", 0.85, BBox(0.61, 0.61, 0.72, 0.75)),
        ])
        got = CompositeDetector(primary, aux).detect(frame(1), b"x")
        classes = sorted(item.cls for item in got)
        assert classes == ["person", "phone"]
        phone = [item for item in got if item.cls == "phone"][0]
        assert phone.conf == pytest.approx(0.85), "必须用专精模型的 phone 框"

    def test_warm_up两边都加载(self):
        primary = _FakeDetector("kitchen:v1", [])
        aux = _FakeDetector("phone:v1", [])
        composed = CompositeDetector(primary, aux)
        composed.warm_up()
        assert primary.warmed == 1 and aux.warmed == 1
        assert composed.version == "kitchen:v1"
        assert composed.aux_version == "phone:v1"


def _aux_files(root: Path, *, ap50: float = 0.55, verdict: str = "PASS",
               audit_name: str = "cell phone") -> dict:
    weights = root / "phone.pt"
    weights.write_bytes(b"fake-weights")
    verdict_file = root / "verdict.json"
    verdict_file.write_text(json.dumps({
        "verdict": verdict,
        "criteria": {"c3_phone_ge_0.30": {
            "pass": verdict == "PASS", "value": ap50, "threshold": 0.30,
        }},
    }, ensure_ascii=False), encoding="utf-8")
    audit = root / "audit.json"
    audit.write_text(json.dumps({"category_name": audit_name}), encoding="utf-8")
    return {
        "model": "phone-coco-v1",
        "weights": "phone.pt",
        "weights_sha256": _sha(b"fake-weights"),
        "imgsz": 416,
        "conf": 0.25,
        "expected_AP50": ap50,
        "verdict": "verdict.json",
        "verdict_sha256": _sha(verdict_file.read_bytes()),
        "audit": "audit.json",
        "audit_sha256": _sha(audit.read_bytes()),
    }


class TestPhoneAuxManifest:
    def _validate(self, monkeypatch, tmp_path, aux: dict, *, verify=True) -> dict:
        from kitchen.ai import vision_manifest

        monkeypatch.setattr(vision_manifest, "PROJECT_ROOT", tmp_path)
        out: dict = {}
        vision_manifest._validate_phone_aux(
            {"phone_aux": aux}, out, verify_hashes=verify)
        return out

    def test_合法phone_aux通过并解析路径(self, monkeypatch, tmp_path):
        aux = _aux_files(tmp_path)
        out = self._validate(monkeypatch, tmp_path, aux)
        assert out["phone_aux_path"] == (tmp_path / "phone.pt").resolve()
        assert out["phone_aux"]["expected_AP50"] == pytest.approx(0.55)

    def test_AP低于冻结阈值拒绝(self, monkeypatch, tmp_path):
        aux = _aux_files(tmp_path, ap50=0.29)
        with pytest.raises(ValueError, match="C3=0.3"):
            self._validate(monkeypatch, tmp_path, aux)

    def test_裁决不是PASS拒绝(self, monkeypatch, tmp_path):
        aux = _aux_files(tmp_path, verdict="FAIL")
        with pytest.raises(ValueError, match="不是 PASS"):
            self._validate(monkeypatch, tmp_path, aux)

    def test_权重哈希漂移拒绝(self, monkeypatch, tmp_path):
        aux = _aux_files(tmp_path)
        aux["weights_sha256"] = "0" * 64
        with pytest.raises(ValueError, match="weights_sha256 不匹配"):
            self._validate(monkeypatch, tmp_path, aux)

    def test_审计来源不是COCO手机拒绝(self, monkeypatch, tmp_path):
        aux = _aux_files(tmp_path, audit_name="helmet")
        with pytest.raises(ValueError, match="cell phone"):
            self._validate(monkeypatch, tmp_path, aux)


def test_factory_builds_composite_when_manifest_has_phone_aux(monkeypatch, tmp_path):
    from kitchen.ai import vision_manifest

    weights = tmp_path / "kitchen.pt"
    weights.write_bytes(b"main")
    aux_weights = tmp_path / "phone.pt"
    aux_weights.write_bytes(b"aux")
    manifest = {
        "weights_path": weights,
        "weights_sha256": _sha(b"main"),
        "imgsz": 416,
        "class_names": ["person", "hat", "mask", "uniform", "cigarette", "phone"],
        "model": "kitchen-v1",
        "phone_aux_path": aux_weights,
        "phone_aux": {
            "model": "phone-coco-v1",
            "weights_sha256": _sha(b"aux"),
            "imgsz": 416,
            "conf": 0.25,
            "expected_AP50": 0.5,
        },
    }
    monkeypatch.setattr(vision_manifest, "load_active_manifest",
                        lambda *args, **kwargs: manifest)
    fake = types.ModuleType("ultralytics")
    fake.YOLO = lambda path: object()
    monkeypatch.setitem(sys.modules, "ultralytics", fake)

    detector = YoloDetector.from_active_manifest()
    assert isinstance(detector, CompositeDetector)
    assert detector.primary.weights == str(weights)
    assert detector.aux.weights == str(aux_weights)
    assert detector.aux.names == ("phone",)
    assert detector.version.startswith("kitchen-v1:")
    assert detector.aux_version.startswith("phone-coco-v1:")