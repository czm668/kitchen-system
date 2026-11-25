# -*- coding: utf-8 -*-
"""真机抓拍回读回归（P0-1.1）。

真机帧源 `MjpegFrameSource` 只在内部 `_pixels` 里保留最近 keep 帧的像素，
**没有 `frames` 属性**；回放源 `MemoryFrameSource` 才有。旧版
`VisionPipeline._read_seq()` 直接翻 `source.frames`，真机上返回空字节 →
证据包拒绝生成 → blocked="抓拍失败" → #16 卖点失效。演示一直用回放帧源，
所以从未暴露。

本测试用一个「只由 read_bytes 供像素、刻意不提供 frames 属性」的帧源跑
**完整违规抓拍链路**（pipeline → disposal → EvidenceStore），钉死两种帧源
统一走 `reader.read_bytes(frame)` 的契约。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from vision_support import P1, ROIS, full_kit, hand_of, phone

from kitchen.domain import CST
from kitchen.vision.detector import ScriptedDetector
from kitchen.vision.disposal import StationPowerBank, ViolationDisposal
from kitchen.vision.evidence import EvidenceStore
from kitchen.vision.models import Frame
from kitchen.vision.pipeline import VisionPipeline
from kitchen.vision.stream import FrameReader
from kitchen.vision.violations import ViolationPolicy, ViolationTracker

T0 = datetime(2026, 11, 12, 11, 30, tzinfo=CST)
PIXELS = b"\xff\xd8\xff\xe0fake-jpeg" + b"x" * 64


class BytesOnlyFrameSource:
    """真机帧源语义：无 `frames` 属性，像素只经 `read_bytes(frame)` 提供。

    故意用 `_pixels` / `_order` 字段名对齐 `MjpegFrameSource`，且**不定义**
    `frames`，以便旧实现 `getattr(source, "frames", None)` 必然拿到 None。
    """

    device_id = "esp32cam-01"

    def __init__(self, frames: list[Frame]) -> None:
        self._frames = list(frames)
        self._pixels: dict[str, bytes] = {f.uri: PIXELS for f in frames}
        self._cursor = 0

    def open(self) -> None:
        self._cursor = 0

    def read(self) -> Frame | None:
        if self._cursor >= len(self._frames):
            return None
        frame = self._frames[self._cursor]
        self._cursor += 1
        return frame

    def read_bytes(self, frame: Frame) -> bytes:
        return self._pixels.get(frame.uri, b"")

    def close(self) -> None:
        pass


def _pipeline_with_bytes_only_source(tmp_path):
    script = [full_kit(P1) + [phone(hand_of(P1))]] * 4
    frames = [
        Frame(seq=i + 1, ts=T0 + timedelta(seconds=0.8 * i),
              width=640, height=480, uri=f"mjpeg:{i + 1}")
        for i in range(len(script))
    ]
    source = BytesOnlyFrameSource(frames)
    assert not hasattr(source, "frames"), "测试前提：该帧源没有 frames 属性"
    reader = FrameReader(source, clock=lambda: T0)
    reader.open()

    tracker = ViolationTracker(ViolationPolicy(min_sec=1.0))
    store = EvidenceStore(tmp_path / "evidence", model_name="yolo",
                          model_version="kitchen-v1")
    disposal = ViolationDisposal(
        StationPowerBank(), tracker=tracker, evidence=store,
        approvers=lambda n: True, clock=lambda: T0,
    )
    pipe = VisionPipeline(
        reader, ScriptedDetector(script, strict=True),
        rois=ROIS, tracker=tracker, disposal=disposal, blind_frames=5,
    )
    return pipe, store


def test_真机帧源无frames属性仍能完整抓拍(tmp_path):
    """回归：真机语义帧源下，违规抓拍必须落证据包且 blocked 为空。"""
    pipe, store = _pipeline_with_bytes_only_source(tmp_path)
    disposals = []
    for _ in range(4):
        result = pipe.tick()
        if result and result.disposals:
            disposals.extend(result.disposals)

    assert disposals, "4 帧持续违规应触发处置"
    first = disposals[0]
    assert first.evidence_dir, "必须落证据包（旧实现在此为空）"
    assert not any("抓拍失败" in b for b in first.blocked), (
        f"真机帧源不应出现抓拍失败：{first.blocked}")

    packages = store.list_day(T0)
    assert len(packages) == 1, "证据包应落盘且只有一份"
    assert store.verify(packages[0]) == [], "证据包内容应完整可校验"


def test_帧对象缓存有界不随帧数增长():
    """帧缓存必须定长（20 帧），长跑内存有界。"""
    frames = [
        Frame(seq=i + 1, ts=T0 + timedelta(seconds=i * 0.2),
              width=640, height=480, uri=f"mjpeg:{i + 1}")
        for i in range(60)
    ]
    source = BytesOnlyFrameSource(frames)
    reader = FrameReader(source, clock=lambda: T0)
    reader.open()
    pipe = VisionPipeline(reader, ScriptedDetector([[]] * 60, strict=True),
                          rois=ROIS, blind_frames=5)
    pipe.run()
    assert len(pipe._frame_cache) <= 20, "帧缓存必须定长，不能随帧数增长"
    assert 1 not in pipe._frame_cache, "最早的帧应被淘汰"
    assert 60 in pipe._frame_cache, "最新的帧应仍在缓存"
