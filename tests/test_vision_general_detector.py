# -*- coding: utf-8 -*-
"""通用演示检测器（COCO）：只保留 person / cell phone → phone，且受 manifest 哈希约束。

kitchen-v1 按厨房场景训练，办公室坐姿/暗光会零检测；演示环境用 COCO 预训练模型，
但它必须明确是「演示检测器」，不得混入活性模型口径。
"""
from __future__ import annotations

import numpy as np
import pytest
from vision_support import frame

from kitchen.vision.detector import CocoDemoDetector
from kitchen.vision.models import VisionError


class _Box:
    def __init__(self, cls_id, conf, coords):
        self.cls = [cls_id]
        self.conf = [conf]
        self.xyxy = [np.array(coords, dtype=float)]


class _Result:
    def __init__(self, boxes):
        self.boxes = boxes


class _FakeYOLO:
    def __init__(self, boxes):
        self.boxes = boxes

    def predict(self, image, **kwargs):
        return [_Result(self.boxes)]


def _detector(boxes):
    det = CocoDemoDetector("weights/general-coco.pt", device="cpu")
    det._model = _FakeYOLO(boxes)
    det._decode = lambda data: data          # 跳过 cv2 解码
    return det


def test_只保留person与cell_phone并映射为phone():
    det = _detector([
        _Box(0, 0.8, (10, 20, 110, 220)),      # person
        _Box(67, 0.7, (120, 30, 160, 70)),     # cell phone
        _Box(2, 0.9, (0, 0, 50, 50)),          # car：必须丢弃
    ])
    got = sorted(det.detect(frame(1), b"jpeg"), key=lambda d: -d.conf)
    assert [d.cls for d in got] == ["person", "phone"]
    assert got[1].bbox.x1 == pytest.approx(120 / 640)


def test_空像素数据报错():
    det = _detector([])
    with pytest.raises(VisionError, match="没有像素数据"):
        det.detect(frame(1), b"")


def test_manifest缺general_aux时报错(monkeypatch):
    from kitchen.ai import vision_manifest

    monkeypatch.setattr(vision_manifest, "load_active_manifest",
                        lambda *args, **kwargs: {})
    with pytest.raises(VisionError, match="general_aux"):
        CocoDemoDetector.from_general_manifest()


def test_general_aux哈希漂移拒绝(monkeypatch, tmp_path):
    from kitchen.ai import vision_manifest

    weights = tmp_path / "general.pt"
    weights.write_bytes(b"demo-weights")
    import hashlib
    monkeypatch.setattr(vision_manifest, "PROJECT_ROOT", tmp_path)
    aux = {
        "model": "coco-yolov8s", "weights": "general.pt",
        "weights_sha256": "0" * 64, "imgsz": 640, "conf": 0.25,
        "source": "ultralytics",
    }
    with pytest.raises(ValueError, match="哈希不匹配"):
        vision_manifest._validate_general_aux({"general_aux": aux}, {}, verify_hashes=True)
