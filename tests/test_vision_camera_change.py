# -*- coding: utf-8 -*-
"""换摄像头（OV2640 → OV3660 或任意非 VGA 模组）的回归测试。

验证三件事：
1. 帧尺寸从像素探测，不再信写死的 640×480（否则 YOLO 框归一化分母错）；
2. 探测结果一路传到 `Frame` / `from_yolo_rows`，ROI 归属不漂移；
3. 帧率折算有显式入口，改帧率不会让去抖与盲检窗口悄悄变。

全程只用标准库构造最小 JPEG/PNG，不依赖 Pillow / cv2 / 真机。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from kitchen.vision.detector import ScriptedDetector, from_yolo_rows  # noqa: E402
from kitchen.vision.models import BBox, VisionError                  # noqa: E402
from kitchen.vision.pipeline import VisionPipeline, tuning_for_fps  # noqa: E402
from kitchen.vision.stream import (                          # noqa: E402
    DirectoryFrameSource,
    FrameReader,
    MemoryFrameSource,
    MjpegFrameSource,
    build_replay,
    jpeg_dimensions,
    probe_image_size,
    png_dimensions,
)


def make_jpeg(width: int, height: int) -> bytes:
    """仅含 SOF0 的最小 JPEG：足够让尺寸探测工作，不需要真实图像数据。"""
    sof = (b"\xff\xc0" + (17).to_bytes(2, "big") + b"\x08"
           + height.to_bytes(2, "big") + width.to_bytes(2, "big")
           + b"\x01\x11\x00" * 3)
    return b"\xff\xd8" + sof + b"\xff\xd9"


def make_png(width: int, height: int) -> bytes:
    return (b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR"
            + width.to_bytes(4, "big") + height.to_bytes(4, "big")
            + b"\x08\x02\x00\x00\x00" + b"\x00" * 4)


class FakeConn:
    """MjpegFrameSource 只依赖 conn.read(n)，用队列即可替代真实 HTTP。"""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = list(chunks)

    def read(self, _size: int) -> bytes:
        return self.chunks.pop(0) if self.chunks else b""

    def close(self) -> None:
        pass


class TestSizeProbe:
    def test_jpeg_sof读出宽高(self):
        assert jpeg_dimensions(make_jpeg(1280, 720)) == (1280, 720)
        assert jpeg_dimensions(make_jpeg(640, 480)) == (640, 480)

    def test_png_ihdr读出宽高(self):
        assert png_dimensions(make_png(1920, 1080)) == (1920, 1080)

    def test_通用探测与非法输入(self):
        assert probe_image_size(make_jpeg(800, 600)) == (800, 600)
        assert probe_image_size(make_png(320, 240)) == (320, 240)
        assert jpeg_dimensions(b"not a jpeg") is None
        assert png_dimensions(b"\xff\xd8\xff\xd9") is None
        assert probe_image_size(b"") is None
        assert jpeg_dimensions(make_jpeg(1280, 720)[:8]) is None


class TestFrameSizeFromSource:
    def test_mjpeg首帧自动覆盖写死的尺寸(self):
        src = MjpegFrameSource("http://fake/stream")
        src._conn = FakeConn([make_jpeg(1280, 720)])
        src._configured_size = (src.width, src.height)
        got = src.read()
        assert (got.width, got.height) == (1280, 720)
        assert src.detected_size == (1280, 720)

    def test_strict模式尺寸不符直接失败(self):
        src = MjpegFrameSource("http://fake/stream", strict_size=True)
        src._conn = FakeConn([make_jpeg(1280, 720)])
        with pytest.raises(VisionError, match="尺寸与配置不符"):
            src.read()

    def test_目录帧源从首图探测(self, tmp_path):
        (tmp_path / "a.png").write_bytes(make_png(1280, 720))
        src = DirectoryFrameSource(tmp_path)
        src.open()
        assert (src.width, src.height) == (1280, 720)
        assert src.read().width == 1280

    def test_build_replay用首图尺寸(self, tmp_path):
        shot = tmp_path / "a.png"
        shot.write_bytes(make_png(1280, 720))
        source = build_replay([shot])
        assert source.frames[0].width == 1280
        assert source.frames[0].height == 720


class TestNormalizationRegression:
    def test_1280x720不再按640x480归一化(self):
        # 框心在画面正中、宽高各占 10%：正确分母下应为 0.45~0.55，
        # 若仍按 640×480 归一化，宽会变成 0.9~1.0、高变成 0.9~1.0。
        got = from_yolo_rows([[640, 360, 128, 72, 0.9, 0]], width=1280, height=720)
        assert got[0].bbox == BBox(0.45, 0.45, 0.55, 0.55)

    def test_帧元数据驱动整条链路(self, tmp_path):
        shot = tmp_path / "a.png"
        shot.write_bytes(make_png(1280, 720))
        src = build_replay([shot])
        reader = FrameReader(src)
        reader.open()
        frame = reader.read()
        dets = from_yolo_rows([[640, 360, 128, 72, 0.9, 0]],
                              width=frame.width, height=frame.height)
        roi = BBox(0.4, 0.0, 0.6, 1.0)
        assert dets[0].bbox.foot[0] == pytest.approx(0.5)
        assert roi.contains(dets[0].bbox.foot)


class TestFpsTuning:
    @pytest.mark.parametrize("fps,blind", [(5.0, 20), (2.0, 10), (15.0, 60)])
    def test_盲检帧数按四秒折算(self, fps, blind):
        _policy, frames = tuning_for_fps(fps)
        assert frames == blind

    def test_低帧率下限十帧(self):
        assert tuning_for_fps(0.5)[1] == 10

    def test_from_fps显式装配不改变默认构造(self):
        source = MemoryFrameSource(frames=[], pixels={})
        reader = FrameReader(source)
        pipe = VisionPipeline.from_fps(reader, ScriptedDetector([[]]), 2.0)
        expected_policy, expected_blind = tuning_for_fps(2.0)
        assert pipe.blind_frames == expected_blind
        assert pipe.tracker.policy.min_frames == expected_policy.min_frames
        assert VisionPipeline(reader, ScriptedDetector([[]])).blind_frames == 20


class TestCamCheckSizeArg:
    @staticmethod
    def _load_cam_check():
        path = _ROOT / "tools" / "cam_check.py"
        spec = importlib.util.spec_from_file_location("cam_check_under_test", path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @pytest.mark.parametrize("raw,expected", [
        ("1280x720", (1280, 720)), ("800×600", (800, 600)),
        ("640*480", (640, 480)), ("", None),
    ])
    def test_expect_size解析(self, raw, expected):
        assert self._load_cam_check().parse_size(raw) == expected

    @pytest.mark.parametrize("raw", ["abc", "1280", "0x720", "12x34x56"])
    def test_expect_size非法输入(self, raw):
        with pytest.raises(ValueError, match="分辨率格式"):
            self._load_cam_check().parse_size(raw)
