# -*- coding: utf-8 -*-
"""视觉监控帧接口（/api/vision/frame）：转推理流最近一帧，不额外占用固件流。"""
from __future__ import annotations

from kitchen.api.views import vision_frame_view


class _State:
    def __init__(self, payload=None, summary=None):
        self._payload = payload
        self._summary = summary

    def vision_latest_frame(self):
        return self._payload, self._summary


def test_未装配视觉时返回不可用而不是报错():
    got = vision_frame_view(_State(None, None), {})
    assert got["available"] is False
    assert got["jpeg_b64"] == ""
    assert "暂无可用画面" in got["reason"]


def test_有帧时返回base64与摘要():
    raw = b"fake-jpeg"
    summary = {"frame_ts": "2026-12-07T13:00:00+08:00", "headcount": 1}
    got = vision_frame_view(_State(raw, summary), {})
    assert got["available"] is True
    import base64
    assert base64.b64decode(got["jpeg_b64"]) == raw
    assert got["frame"] == summary


def test_带since且无新帧时返回unchanged小包():
    """前端每 2 秒轮询；没有新帧时只回小包，不重复传 base64（避免监控页卡顿）。"""
    summary = {"frame_seq": 10, "headcount": 0}
    got = vision_frame_view(_State(b"jpeg-bytes", summary), {"since": "10"})
    assert got["available"] is True
    assert got["unchanged"] is True
    assert got["jpeg_b64"] == ""
    assert got["frame"] == summary
