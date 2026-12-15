# -*- coding: utf-8 -*-
"""生产视觉链装配：显式配置 MJPEG 后启动，PASS 模型在下一次重启生效。"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from urllib.parse import urlparse

from .detector import Detector, YoloDetector
from .link import FlameVisionLink
from .models import BBox, StationRoi, VisionError
from .pipeline import VisionPipeline
from .stream import FrameReader, MjpegFrameSource

log = logging.getLogger("kitchen.vision.bootstrap")

__all__ = ["VisionRuntime", "build_vision_runtime", "parse_rois"]


def parse_rois(raw: str) -> tuple[StationRoi, ...]:
    if not raw.strip():
        raise VisionError("启用视觉时必须配置 KITCHEN_VISION_ROIS_JSON")
    try:
        rows = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise VisionError("KITCHEN_VISION_ROIS_JSON 不是合法 JSON") from exc
    if not isinstance(rows, list) or not rows:
        raise VisionError("KITCHEN_VISION_ROIS_JSON 必须是非空数组")
    rois: list[StationRoi] = []
    station_ids: set[int] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise VisionError(f"视觉 ROI 第 {index + 1} 项必须是对象")
        station_id = row.get("station_id")
        if isinstance(station_id, bool) or not isinstance(station_id, int) or station_id <= 0:
            raise VisionError(f"视觉 ROI 第 {index + 1} 项 station_id 必须为正整数")
        if station_id in station_ids:
            raise VisionError(f"视觉 ROI station_id 重复：{station_id}")
        station_ids.add(station_id)
        box = row.get("bbox")
        if not isinstance(box, list) or len(box) != 4:
            raise VisionError(f"视觉 ROI ST{station_id} bbox 必须是四元素数组")
        values: list[float] = []
        for value in box:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise VisionError(f"视觉 ROI ST{station_id} bbox 含非数值")
            number = float(value)
            if not math.isfinite(number) or not 0.0 <= number <= 1.0:
                raise VisionError(f"视觉 ROI ST{station_id} bbox 必须在 [0,1]")
            values.append(number)
        x1, y1, x2, y2 = values
        if x2 <= x1 or y2 <= y1:
            raise VisionError(f"视觉 ROI ST{station_id} bbox 宽高必须为正")
        name = str(row.get("name") or "")[:40]
        roi = StationRoi(station_id, BBox(x1, y1, x2, y2), name)
        for previous in rois:
            overlap_w = min(roi.bbox.x2, previous.bbox.x2) - max(
                roi.bbox.x1, previous.bbox.x1)
            overlap_h = min(roi.bbox.y2, previous.bbox.y2) - max(
                roi.bbox.y1, previous.bbox.y1)
            if overlap_w > 0 and overlap_h > 0:
                raise VisionError(
                    f"视觉 ROI ST{previous.station_id} 与 ST{station_id} 重叠，无法唯一归属")
        rois.append(roi)
    return tuple(rois)


class VisionRuntime:
    """持有 reader/detector/pipeline；模型版本在本次进程内保持不变。"""

    def __init__(
        self,
        reader: FrameReader,
        detector: Detector,
        *,
        fps: float,
        rois: Sequence[StationRoi],
        pipeline_factory: Callable[..., VisionPipeline] = VisionPipeline.from_fps,
        on_tick: Callable[[object], None] | None = None,
    ) -> None:
        if not math.isfinite(fps) or fps <= 0:
            raise VisionError("视觉 fps 必须为正有限数值")
        self.reader = reader
        self.detector = detector
        self.fps = float(fps)
        self.rois = tuple(rois)
        station_ids = [roi.station_id for roi in self.rois]
        if len(station_ids) != len(set(station_ids)):
            raise VisionError("视觉 ROI station_id 重复")
        for index, roi in enumerate(self.rois):
            if roi.bbox is None:
                continue
            for previous in self.rois[:index]:
                if previous.bbox is None:
                    continue
                overlap_w = min(roi.bbox.x2, previous.bbox.x2) - max(
                    roi.bbox.x1, previous.bbox.x1)
                overlap_h = min(roi.bbox.y2, previous.bbox.y2) - max(
                    roi.bbox.y1, previous.bbox.y1)
                if overlap_w > 0 and overlap_h > 0:
                    raise VisionError(
                        f"视觉 ROI ST{previous.station_id} 与 ST{roi.station_id} 重叠")
        self._pipeline_factory = pipeline_factory
        self._on_tick = on_tick
        self._stop = threading.Event()
        self._lifecycle_lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._reader_closed = True
        self._last_success_mono: float | None = None
        self._processing_failed = False
        self._last_error = ""
        self._stop_timed_out = False
        self._frames = 0
        #: 最近一帧 JPEG 字节（监控页/复核页轮询用，不额外占用固件单客户端流）
        self._last_frame: bytes | None = None
        self._violations = 0
        self._disposals = 0
        self._absences = 0
        self._station_samples: dict[int, int] = {}
        self._last_tick: dict | None = None
        self.pipeline: VisionPipeline | None = None

    def _close_reader(self) -> None:
        with self._state_lock:
            if self._reader_closed:
                return
            self._reader_closed = True
        self.reader.close()

    def _open_reader(self) -> None:
        with self._state_lock:
            self._reader_closed = False
        try:
            self.reader.open()
        except Exception:
            self._close_reader()
            raise

    def start(self) -> None:
        with self._lifecycle_lock:
            thread = self._thread
            if thread is not None:
                if thread.is_alive():
                    return
                thread.join()
                self._thread = None
            self._stop.clear()
            with self._state_lock:
                self._last_success_mono = None
                self._processing_failed = False
                self._last_error = ""
                self._stop_timed_out = False
                self._station_samples.clear()
            self.detector.warm_up()
            self.pipeline = self._pipeline_factory(
                self.reader, self.detector, self.fps, rois=self.rois,
                **({"on_tick": self._on_tick} if self._on_tick is not None else {}))
            # 帧源首连失败（设备断电/热点重启/网线没插）不能阻塞管理端启动：
            # 视觉是附加能力，管理端照常可用、看板报「视觉离线」即可，
            # 后台线程会按 _run 的重连分支持续重试。2026-12-06 真机断网实测：
            # 旧行为直接抛 VisionError 让整个服务起不来。
            try:
                self._open_reader()
            except Exception as exc:  # noqa: BLE001 - 见上：附加能力不得拖垮主服务
                with self._state_lock:
                    self._processing_failed = True
                    self._last_error = type(exc).__name__
                log.warning("视觉帧源初始连接失败，后台线程将持续重连：%s", exc)
            if self._stop.is_set():
                self._close_reader()
                raise VisionError("视觉运行时启动已取消")
            self._thread = threading.Thread(
                target=self._run, name="kitchen-vision", daemon=True)
            try:
                self._thread.start()
            except Exception:
                self._thread = None
                self._close_reader()
                raise
        log.info("生产视觉链已启动：fps=%.2f，ROI=%d，模型=%s",
                 self.fps, len(self.rois), getattr(self.detector, "version", "unknown"))

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    assert self.pipeline is not None
                    result = self.pipeline.tick()
                    if result is not None:
                        self._record_tick(result)
                except Exception as exc:  # noqa: BLE001 - 视觉线程必须存活并持续重连
                    with self._state_lock:
                        self._processing_failed = True
                        self._last_error = type(exc).__name__
                    log.exception("视觉帧处理失败，准备重连帧源")
                    self._close_reader()
                    self._stop.wait(1.0)
                    if self._stop.is_set():
                        break
                    try:
                        self._open_reader()
                    except Exception:  # noqa: BLE001 - 重连失败由看门狗下轮继续
                        log.warning("视觉帧源重连失败", exc_info=True)
                        self._stop.wait(1.0)
                    continue
                self._stop.wait(1.0 / self.fps)
        finally:
            if self._stop.is_set():
                self._close_reader()

    def _record_tick(self, result) -> None:
        violations = len(result.violations)
        disposals = len(result.disposals)
        absences = len(result.absences)
        summary = {
            "frame_seq": int(result.frame.seq),
            "frame_ts": result.frame.ts.isoformat(),
            "headcount": int(result.vision.headcount),
            "station_headcount": dict(result.vision.station_headcount),
            "violations": violations,
            "disposals": disposals,
            "absences": absences,
            "blind": list(result.blind),
        }
        with self._state_lock:
            self._frames += 1
            self._violations += violations
            self._disposals += disposals
            self._absences += absences
            for roi in self.rois:
                station_id = int(roi.station_id)
                self._station_samples[station_id] = (
                    self._station_samples.get(station_id, 0) + 1)
            self._last_success_mono = time.monotonic()
            self._processing_failed = False
            self._last_error = ""
            self._last_tick = summary
        # 帧像素单独抓取：失败只丢这一次画面，不影响本次 tick 的统计
        try:
            self._last_frame = self.reader.read_bytes(result.frame)
        except Exception:  # noqa: BLE001 - 画面缓存失败不能打断推理循环
            pass

    def latest_frame(self) -> tuple[bytes | None, dict | None]:
        """最近一帧 JPEG 与对应摘要（前端监控页用）。"""
        with self._state_lock:
            summary = dict(self._last_tick) if self._last_tick is not None else None
            return self._last_frame, summary

    def snapshot(self) -> dict:
        health = self.reader.check()
        pipeline = self.pipeline
        link = getattr(pipeline, "link", None)
        station_id = getattr(link, "station_id", None)
        flame_stations = [] if station_id is None else [int(station_id)]
        with self._state_lock:
            last_tick = dict(self._last_tick) if self._last_tick is not None else None
            frames = self._frames
            station_samples = dict(self._station_samples)
            last_success = self._last_success_mono
            processing_failed = self._processing_failed
            last_error = self._last_error
            stop_timed_out = self._stop_timed_out
            totals = {
                "violations": self._violations,
                "disposals": self._disposals,
                "absences": self._absences,
            }
        thread = self._thread
        thread_alive = bool(thread is not None and thread.is_alive())
        running = bool(not self._stop.is_set() and thread_alive)
        age_sec = (round(max(0.0, time.monotonic() - last_success), 1)
                   if last_success is not None else
                   (round(max(0.0, (datetime.now(health.last_ts.tzinfo)
                                    - health.last_ts).total_seconds()), 1)
                    if health.last_ts is not None else None))
        fresh = bool(last_success is not None and age_sec is not None
                     and age_sec <= max(5.0, 3.0 / self.fps))
        online = bool(running and health.online and frames > 0 and fresh
                      and not processing_failed)
        if stop_timed_out and thread_alive:
            reason = "视觉运行时停止超时：处理线程仍阻塞"
        elif thread_alive and self._stop.is_set():
            reason = "视觉运行时正在停止"
        elif not running:
            reason = "视觉运行时已停止"
        elif processing_failed:
            reason = f"视觉推理连续失败（{last_error}）"
        elif frames == 0 or last_success is None:
            reason = "视觉尚无成功推理样本"
        elif not fresh:
            reason = "视觉推理样本已过期"
        elif not health.online:
            reason = health.detail or "视觉帧源离线"
        else:
            reason = ""
        return {
            "running": running,
            "thread_alive": thread_alive,
            "cleanup_pending": stop_timed_out and thread_alive,
            "online": online,
            "reason": reason,
            "age_sec": age_sec,
            "frames": frames,
            "station_samples": station_samples,
            "model": str(getattr(self.detector, "version", "unknown")),
            # link 存在即已接线；station_id=None 是单灶全画面（合法配置）——
            # 旧判断把单灶接线误报成「未接入」，看板一直显示不会联锁。
            "flame_linked": bool(link is not None),
            "flame_stations": flame_stations,
            "disposal_linked": bool(getattr(pipeline, "disposal", None) is not None),
            "totals": totals,
            "last_tick": last_tick,
            "detail": health.detail,
        }

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._stop.set()
            thread = self._thread
            if thread is not None:
                if thread is threading.current_thread():
                    return
                thread.join(timeout=6.0)
                if thread.is_alive():
                    with self._state_lock:
                        self._stop_timed_out = True
                    self._close_reader()
                    return
                self._thread = None
            with self._state_lock:
                self._stop_timed_out = False
            self._close_reader()


def build_vision_disposal(
    shared_controller=None,
    *,
    capacity: int = 1,
    on_duty=None,
    notify=None,
    approvers=None,
    voice=None,
    on_action=None,
):
    """装配 #16 视觉处置：切电走 supervisor 同一 controller（动作能下发）。

    capacity=1 是当前硬件事实：只有一路 CH3 插座继电器。两工位同时违规时
    第二路会 PowerBusyError（显式失败，不假装切了）。
    """
    from .disposal import StationPowerBank, ViolationDisposal

    bank = StationPowerBank(capacity=capacity,
                            shared_controller=shared_controller,
                            on_action=on_action)
    return ViolationDisposal(bank, on_duty=on_duty, notify=notify,
                             approvers=approvers, voice=voice)


def build_vision_runtime(
    mjpeg_url: str,
    rois: Sequence[StationRoi],
    *,
    fps: float = 5.0,
    device_id: str = "esp32cam-01",
    detector_factory: Callable[[], Detector] | None = None,
    on_tick: Callable[[object], None] | None = None,
    flame_guard=None,
    flame_station_id: int | None = None,
    disposal=None,
    detector_device: str = "cpu",
    detector_mode: str = "manifest",
) -> VisionRuntime:
    parsed = urlparse(mjpeg_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise VisionError("KITCHEN_VISION_MJPEG_URL 必须是完整 HTTP(S) 地址")
    reader = FrameReader(MjpegFrameSource(mjpeg_url, device_id=device_id))
    # 通用演示模型（COCO）的置信度分布与厨房模型不同：办公室/家用画面 person
    # 常见 0.3~0.4，用生产阈值会全部滤掉。演示模式单独放宽判定门槛，
    # 生产（manifest 模式）不受影响。
    demo_policy = None
    if str(detector_mode).strip().lower() == "general" and detector_factory is None:
        from .postprocess import AnalysisPolicy

        demo_policy = AnalysisPolicy(min_conf=0.25, person_conf=0.30,
                                     behavior_conf=0.40)
    if detector_factory is not None:
        detector = detector_factory()
    elif str(detector_mode).strip().lower() == "general":
        # 通用模式 = COCO person（任意场景）+ phone 专精（车内/桌面小手机也能检）。
        # COCO 自带的 cell phone 检出弱，直接丢弃、用专精模型的框替换。
        from .detector import CocoDemoDetector, CompositeDetector

        coco = CocoDemoDetector.from_general_manifest(device=detector_device)
        phone_aux = YoloDetector.from_phone_aux_manifest(device=detector_device)
        detector = (CompositeDetector(coco, phone_aux)
                    if phone_aux is not None else coco)
    else:
        detector = YoloDetector.from_active_manifest(device=detector_device)
    # #3 明火离人接线（A5-06）：给了守卫就把视觉帧按工位/全画面投递给它。
    # 单灶部署用 flame_station_id=None（全画面）；多灶给每个灶一个 guard+station。
    link = (FlameVisionLink(flame_guard, station_id=flame_station_id)
            if flame_guard is not None else None)
    if link is not None or disposal is not None or demo_policy is not None:
        def _factory(reader, detector, fps, **kwargs):
            return VisionPipeline.from_fps(
                reader, detector, fps, link=link, disposal=disposal,
                policy=demo_policy, **kwargs)
    else:
        _factory = VisionPipeline.from_fps
    kwargs = {"on_tick": on_tick}
    if link is not None or disposal is not None or demo_policy is not None:
        kwargs["pipeline_factory"] = _factory
    runtime = VisionRuntime(reader, detector, fps=fps, rois=rois, **kwargs)
    runtime.start()
    return runtime
