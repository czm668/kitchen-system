# -*- coding: utf-8 -*-
"""生产视觉启动链：显式装配、失败清理、版本持有边界。"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from kitchen.domain import CST
from kitchen.vision.bootstrap import VisionRuntime, build_vision_runtime, parse_rois
from kitchen.vision.models import Frame, StationRoi, VisionError, VisionFrame
from kitchen.vision.stream import StreamHealth


class FakeReader:
    def __init__(self, *, fail_open=False):
        self.opened = 0
        self.closed = 0
        self.fail_open = fail_open

    def open(self):
        self.opened += 1
        if self.fail_open:
            raise OSError("camera offline")

    def close(self):
        self.closed += 1

    def check(self):
        return StreamHealth()


class FakeDetector:
    name = "fake"
    version = "fake:v1"

    def __init__(self):
        self.warmed = 0

    def warm_up(self):
        self.warmed += 1


class FakePipeline:
    def __init__(self):
        self.ticks = 0
        self.started = threading.Event()

    def tick(self):
        self.ticks += 1
        self.started.set()
        return None


def test_parse_rois_accepts_normalized_station_boxes():
    rois = parse_rois('[{"station_id":1,"bbox":[0,0,0.42,1],"name":"灶台A"}]')
    assert len(rois) == 1
    assert rois[0].station_id == 1
    assert rois[0].name == "灶台A"


@pytest.mark.parametrize("raw", [
    "",
    "not-json",
    "[]",
    '[{"station_id":true,"bbox":[0,0,1,1]}]',
    '[{"station_id":1,"bbox":[0,0,1,1]},{"station_id":1,"bbox":[0,0,1,1]}]',
    '[{"station_id":1,"bbox":[0,0,1.1,1]}]',
    '[{"station_id":1,"bbox":[0.5,0,0.2,1]}]',
    '[{"station_id":1,"bbox":[0,0,0.6,1]},{"station_id":2,"bbox":[0.5,0,1,1]}]',
])
def test_parse_rois_rejects_ambiguous_or_invalid_geometry(raw):
    with pytest.raises(VisionError):
        parse_rois(raw)


def test_runtime_warms_detector_once_and_closes_reader():
    reader = FakeReader()
    detector = FakeDetector()
    pipeline = FakePipeline()
    runtime = VisionRuntime(
        reader, detector, fps=20.0, rois=(),
        pipeline_factory=lambda *args, **kwargs: pipeline)
    runtime.start()
    try:
        assert pipeline.started.wait(1.0)
        assert detector.warmed == 1
        assert reader.opened == 1
    finally:
        runtime.stop()
    assert reader.closed == 1
    assert runtime._thread is None


def test_runtime_open_failure_keeps_thread_for_reconnect():
    """帧源首连失败不得阻塞管理端：线程保留并持续重连（2026-12-06 真机断网）。"""
    reader = FakeReader(fail_open=True)
    runtime = VisionRuntime(
        reader, FakeDetector(), fps=5.0, rois=(),
        pipeline_factory=lambda *args, **kwargs: FakePipeline())
    runtime.start()                       # 不再抛：视觉是附加能力
    try:
        assert reader.opened == 1
        assert reader.closed == 1
        assert runtime._thread is not None
        assert runtime._thread.is_alive()
    finally:
        runtime.stop()
    assert runtime._thread is None


def test_runtime_thread_start_failure_closes_reader(monkeypatch):
    class FailedThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("thread unavailable")

    monkeypatch.setattr("kitchen.vision.bootstrap.threading.Thread", FailedThread)
    reader = FakeReader()
    runtime = VisionRuntime(
        reader, FakeDetector(), fps=5.0, rois=(),
        pipeline_factory=lambda *args, **kwargs: FakePipeline())
    with pytest.raises(RuntimeError, match="thread unavailable"):
        runtime.start()
    assert reader.opened == 1
    assert reader.closed == 1
    assert runtime._thread is None


def test_build_rejects_bad_manifest_before_opening_camera(monkeypatch):
    opened = []

    class Reader(FakeReader):
        def open(self):
            opened.append(True)
            super().open()

    monkeypatch.setattr("kitchen.vision.bootstrap.FrameReader", lambda source: Reader())

    def bad_manifest():
        raise ValueError("manifest hash drift")

    with pytest.raises(ValueError, match="manifest hash drift"):
        build_vision_runtime("http://camera/stream", (), detector_factory=bad_manifest)
    assert opened == []


def test_default_runtime_uses_active_manifest_factory(monkeypatch):
    detector = FakeDetector()
    calls = []

    def active_manifest(*, device="cpu"):
        calls.append(("active", device))
        return detector

    class Runtime:
        def __init__(self, reader, selected, *, fps, rois, on_tick=None):
            self.detector = selected
            self.started = False
            self.on_tick = on_tick

        def start(self):
            self.started = True

    monkeypatch.setattr("kitchen.vision.bootstrap.YoloDetector.from_active_manifest",
                        active_manifest)
    monkeypatch.setattr("kitchen.vision.bootstrap.VisionRuntime", Runtime)
    runtime = build_vision_runtime("http://camera/stream", (), fps=5.0)
    assert calls == [("active", "cpu")]
    assert runtime.detector is detector
    assert runtime.started is True


def test_production_main_assembles_active_manifest_runtime_once(tmp_path, monkeypatch):
    from kitchen.api import server as server_module

    class FakeState:
        recorder = None
        demo_enabled = False

        def __init__(self, **kwargs):
            self.started = False
            self.stopped = False
            states.append(self)

        def start(self):
            self.started = True

        def stop(self):
            self.stopped = True

        def attach_vision_runtime(self, runtime):
            self.vision_runtime = runtime

        def set_vision_setup_error(self, message):
            self.vision_setup_error = message

        def observe_vision_tick(self, result):
            self.vision_tick = result

    class FakeServer:
        def __init__(self, state, **kwargs):
            self.address = ("127.0.0.1", 0)
            self.url = "http://127.0.0.1:0"
            self.accounts = SimpleNamespace(source="test")
            self.stopped = False

        def serve_forever(self):
            return None

        def stop(self):
            self.stopped = True

    calls = []
    states = []
    runtime = SimpleNamespace(stopped=False)

    def stop_runtime():
        runtime.stopped = True

    runtime.stop = stop_runtime

    def build(url, rois, *, fps, on_tick=None, flame_guard=None, disposal=None,
              detector_device="cpu", detector_mode="manifest"):
        calls.append((url, rois, fps, on_tick, flame_guard, disposal,
                      detector_device, detector_mode))
        return runtime

    monkeypatch.setattr("kitchen.api.state.AppState", FakeState)
    monkeypatch.setattr(server_module, "ApiServer", FakeServer)
    monkeypatch.setattr("kitchen.vision.bootstrap.build_vision_runtime", build)
    monkeypatch.delenv("KITCHEN_API_SECRET", raising=False)
    monkeypatch.delenv("KITCHEN_VISION_MJPEG_URL", raising=False)
    monkeypatch.delenv("KITCHEN_VISION_ROIS_JSON", raising=False)

    result = server_module.main([
        "--var", str(tmp_path), "--no-seed",
        "--vision-mjpeg-url", "http://camera/stream",
        "--vision-rois-json", '[{"station_id":1,"bbox":[0,0,1,1]}]',
        "--vision-fps", "5",
    ])

    assert result == 0
    assert len(calls) == 1
    assert calls[0][0] == "http://camera/stream"
    assert calls[0][1][0].station_id == 1
    assert calls[0][2] == 5.0
    assert calls[0][3] == states[0].observe_vision_tick
    # v5：服务端必须装配 #16 处置（单路 CH3），且推理设备默认 cpu
    from kitchen.vision.disposal import ViolationDisposal

    disposal = calls[0][5]
    assert isinstance(disposal, ViolationDisposal)
    assert disposal.bank.capacity == 1
    assert calls[0][6] == "cpu"
    assert states[0].vision_runtime is runtime
    assert runtime.stopped is True

    # 镜像不支持视觉时降级继续运行（旧行为是整服务启动失败），原因进看板
    monkeypatch.setenv("KITCHEN_VISION_RUNTIME_SUPPORTED", "0")
    result = server_module.main([
        "--var", str(tmp_path), "--no-seed",
        "--vision-mjpeg-url", "http://camera/stream",
        "--vision-rois-json", '[{"station_id":1,"bbox":[0,0,1,1]}]',
    ])
    assert result == 0
    assert len(calls) == 1
    assert states[-1].stopped is True
    assert "标准生产镜像" in states[-1].vision_setup_error


def test_production_main_stops_state_when_state_start_fails(tmp_path, monkeypatch):
    from kitchen.api import server as server_module

    states = []

    class FakeState:
        recorder = None
        demo_enabled = False

        def __init__(self, **kwargs):
            self.stopped = False
            states.append(self)

        def start(self):
            raise OSError("scheduler failed")

        def stop(self):
            self.stopped = True

    monkeypatch.setattr("kitchen.api.state.AppState", FakeState)
    with pytest.raises(OSError, match="scheduler failed"):
        server_module.main(["--var", str(tmp_path), "--no-seed"])
    assert states[0].stopped is True


def test_runtime_records_tick_result_and_reports_integration_boundaries():
    now = datetime.now(CST)

    class HealthyReader(FakeReader):
        def __init__(self):
            super().__init__()
            self.health = StreamHealth(last_ts=now, frames=1)

        def check(self):
            return self.health

    class Pipeline(FakePipeline):
        pass

    captured = {}
    callbacks = []

    def factory(reader, detector, fps, **kwargs):
        captured.update(kwargs)
        return Pipeline()

    runtime = VisionRuntime(
        HealthyReader(), FakeDetector(), fps=20.0,
        rois=(StationRoi(1, None),),
        pipeline_factory=factory, on_tick=callbacks.append)
    runtime.start()
    try:
        assert runtime.pipeline.started.wait(1.0)
        result = SimpleNamespace(
            frame=Frame(1, now, 640, 480),
            vision=VisionFrame(Frame(1, now, 640, 480), headcount=1,
                               station_headcount={1: 1}, empty=False),
            violations=(object(),), disposals=(), absences=(), blind=(),
        )
        runtime._record_tick(result)
        status = runtime.snapshot()
        assert captured["on_tick"] == callbacks.append
        assert status["frames"] == 1
        assert status["totals"]["violations"] == 1
        assert status["last_tick"]["station_headcount"] == {1: 1}
        assert status["flame_linked"] is False
        assert status["disposal_linked"] is False
    finally:
        runtime.stop()


def test_runtime_processing_failure_immediately_removes_online_samples():
    now = datetime.now(CST)

    class HealthyReader(FakeReader):
        def check(self):
            return StreamHealth(last_ts=now, frames=1)

    failed = threading.Event()

    class ObservedRuntime(VisionRuntime):
        def _close_reader(self):
            super()._close_reader()
            failed.set()

    class Pipeline(FakePipeline):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def tick(self):
            self.calls += 1
            if self.calls > 1:
                raise RuntimeError("detector failed")
            return SimpleNamespace(
                frame=Frame(1, now, 640, 480),
                vision=VisionFrame(Frame(1, now, 640, 480), headcount=0,
                                   station_headcount={}, empty=True),
                violations=(), disposals=(), absences=(), blind=(),
            )

    runtime = ObservedRuntime(
        HealthyReader(), FakeDetector(), fps=20.0, rois=(),
        pipeline_factory=lambda *args, **kwargs: Pipeline())
    runtime.start()
    try:
        assert failed.wait(2.0)
        status = runtime.snapshot()
        assert status["frames"] == 1
        assert status["online"] is False
        assert "推理连续失败" in status["reason"]
    finally:
        runtime.stop()


def test_runtime_can_restart_after_clean_stop():
    pipelines = []

    def factory(*args, **kwargs):
        pipeline = FakePipeline()
        pipelines.append(pipeline)
        return pipeline

    runtime = VisionRuntime(
        FakeReader(), FakeDetector(), fps=20.0, rois=(), pipeline_factory=factory)
    runtime.start()
    assert pipelines[0].started.wait(1.0)
    runtime.stop()
    assert runtime._thread is None
    runtime.start()
    try:
        assert pipelines[1].started.wait(1.0)
        assert runtime.snapshot()["running"] is True
    finally:
        runtime.stop()


def test_runtime_stop_does_not_claim_cleanup_while_tick_is_blocked():
    entered = threading.Event()
    release = threading.Event()
    stop_started = threading.Event()
    stop_done = threading.Event()

    class BlockingPipeline(FakePipeline):
        def tick(self):
            entered.set()
            release.wait(30.0)
            return None

    reader = FakeReader()
    runtime = VisionRuntime(
        reader, FakeDetector(), fps=20.0, rois=(),
        pipeline_factory=lambda *args, **kwargs: BlockingPipeline())
    runtime.start()
    assert entered.wait(1.0)
    old_thread = runtime._thread

    def stop():
        stop_started.set()
        runtime.stop()
        stop_done.set()

    stopper = threading.Thread(target=stop)
    stopper.start()
    try:
        assert stop_started.wait(1.0)
        assert not stop_done.wait(0.1)
        stopping = runtime.snapshot()
        assert stopping["running"] is False
        assert stopping["thread_alive"] is True
        assert stopping["cleanup_pending"] is False
        assert stopping["reason"] == "视觉运行时正在停止"
        assert "停止超时" not in stopping["reason"]
        assert stop_done.wait(7.0)
        blocked = runtime.snapshot()
        assert blocked["thread_alive"] is True
        assert blocked["cleanup_pending"] is True
        assert "停止超时" in blocked["reason"]
        assert reader.closed == 1
    finally:
        release.set()
        stopper.join(2.0)
        runtime.stop()
    assert stop_done.is_set()
    assert not old_thread.is_alive()
    assert runtime._thread is None
    assert reader.closed == 1


def test_app_state_does_not_claim_unintegrated_vision_capabilities():
    from kitchen.api.state import AppState
    from kitchen.resilience.degrade import (
        CAP_VISION_DISPOSAL, CAP_VISION_FLAME, STATE_DEGRADED, STATE_FULL, STATE_OFF,
    )

    state = AppState(sock_sink=False)
    try:
        report = state.degrade()
        capabilities = {row["key"]: row for row in report["capabilities"]}
        assert capabilities[CAP_VISION_FLAME]["state"] == STATE_DEGRADED
        assert capabilities[CAP_VISION_DISPOSAL]["state"] == STATE_OFF

        class ObservationalRuntime:
            rois = tuple(StationRoi(station.id, None) for station in state.repo.stations())
            flame_stations = [station.id for station in state.repo.stations()]

            def snapshot(self):
                return {
                    "running": True, "online": True, "age_sec": 0.1, "frames": 3,
                    "model": "fake:v1", "flame_linked": True,
                    "flame_stations": list(self.flame_stations),
                    "station_samples": {station_id: 3 for station_id in self.flame_stations},
                    "disposal_linked": False,
                    "totals": {"violations": 0, "disposals": 0, "absences": 0},
                    "last_tick": None,
                }

        state.attach_vision_runtime(ObservationalRuntime())
        report = state.degrade()
        capabilities = {row["key"]: row for row in report["capabilities"]}
        assert capabilities[CAP_VISION_FLAME]["state"] == STATE_FULL
        assert capabilities[CAP_VISION_DISPOSAL]["state"] == STATE_OFF
        assert "不自动切电" in capabilities[CAP_VISION_DISPOSAL]["reason"]
        assert state.vision_status()["coverage_complete"] is True
        from kitchen.api.views import kpi_view
        kpi = kpi_view(state, {})
        assert kpi["violations"]["available"] is True
        assert kpi["violations"]["value"] == 0
        assert "仅观测" in kpi["violations"]["note"]

        class PartialRuntime(ObservationalRuntime):
            rois = (StationRoi(state.repo.stations()[0].id, None),)
            flame_stations = [state.repo.stations()[0].id]

            def snapshot(self):
                status = super().snapshot()
                status["flame_stations"] = list(self.flame_stations)
                status["station_samples"] = {
                    station_id: 3 for station_id in self.flame_stations}
                return status

        state.attach_vision_runtime(PartialRuntime())
        status = state.vision_status()
        assert status["missing_stations"]
        assert status["coverage_complete"] is False
        report = state.degrade()
        capabilities = {row["key"]: row for row in report["capabilities"]}
        assert capabilities[CAP_VISION_FLAME]["state"] == STATE_DEGRADED
        kpi = kpi_view(state, {})
        assert kpi["violations"]["available"] is False
        assert kpi["violations"]["value"] is None
        assert "不匹配" in kpi["violations"]["note"]
    finally:
        state.stop()
