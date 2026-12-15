# -*- coding: utf-8 -*-
"""真机 MJPEG 流 → YOLO 推理 → 判定层 端到端联调（A5-01 → A5-02）。

## 它验的是什么

`cam_check.py` 只验流层（帧间隔/大小/完整性）。这个脚本验**系统真的在用这路流**：

1. **模型链路**：检测器从唯一活性 manifest 加载（版本 + 权重 sha256 由
   `from_active_manifest` 校验），打印实际生效的模型版本——不是「目录里有个
   kitchen.pt 就算数」；
2. **帧率折算**：按实测帧率装配 `VisionPipeline.from_fps`，低帧率环境下
   `min_frames`/盲检帧数自动折算，打印折算后的策略值；
3. **类别分布**：统计 person/hat/mask/uniform/phone/cigarette 检出数，
   是「模型在看真画面」还是「模型在瞎」一眼可见；
4. **遮挡盲检**：连续空帧时是否报 `blind`（带 `--rois` 时按工位归属）；
5. **推理耗时**：CPU 上 416 输入的单帧耗时，决定调度周期能不能跟上。

## 用法

```
python tools/vision_live_check.py --url http://10.55.103.137/stream --seconds 60
python tools/vision_live_check.py --url http://<ip>/stream --seconds 120 \
  --rois '[{"station_id":1,"bbox":[0.05,0.15,0.55,0.95]}]'
python -X utf8 tools/vision_live_check.py --url ... --json var/vision_live.json
```

无网络/无相机/模型不匹配时直接退出码 2 并说明，不假装通过。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kitchen.vision.detector import YoloDetector
from kitchen.vision.models import BBox, CLASSES, Detection, Frame, StationRoi
from kitchen.vision.pipeline import VisionPipeline, tuning_for_fps
from kitchen.vision.stream import FrameReader, MjpegFrameSource


class CountingDetector:
    """包一层检测器，统计原始检测类别分布（Pipeline 只暴露 PersonState）。"""

    name = "yolo-counting"

    def __init__(self, inner: YoloDetector) -> None:
        self.inner = inner
        self.version = getattr(inner, "version", "unknown")
        self.counts: Counter[str] = Counter()
        self.frames_with_person = 0
        self.detect_ms: list[float] = []

    def detect(self, frame: Frame, frame_bytes: bytes) -> list[Detection]:
        started = time.perf_counter()
        detections = self.inner.detect(frame, frame_bytes)
        self.detect_ms.append((time.perf_counter() - started) * 1000.0)
        self.counts.update(det.cls for det in detections)
        if any(det.cls == "person" for det in detections):
            self.frames_with_person += 1
        return detections


def measure_fps(reader: FrameReader, frames: int = 40) -> float:
    """先收一小段算实测帧率，用于 from_fps 折算。"""
    stamps: list[float] = []
    deadline = time.monotonic() + 60.0
    while len(stamps) < frames and time.monotonic() < deadline:
        frame = reader.read()
        if frame is None:
            time.sleep(0.01)
            continue
        stamps.append(time.monotonic())
    if len(stamps) < 2:
        raise RuntimeError("60 秒内收不到 2 帧，帧源不可用")
    span = stamps[-1] - stamps[0]
    return (len(stamps) - 1) / span if span > 0 else 0.0


def parse_rois(raw: str) -> tuple[StationRoi, ...]:
    if not raw.strip():
        return ()
    rows = json.loads(raw)
    if not isinstance(rows, list):
        raise ValueError("--rois 必须是 JSON 数组")
    rois: list[StationRoi] = []
    for index, row in enumerate(rows):
        bbox = row.get("bbox") if isinstance(row, dict) else None
        if not isinstance(bbox, list) or len(bbox) != 4:
            raise ValueError(f"--rois 第 {index + 1} 项 bbox 必须是四元素数组")
        x1, y1, x2, y2 = (float(v) for v in bbox)
        if not (0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0):
            raise ValueError(f"--rois 第 {index + 1} 项 bbox 越界或宽高为负")
        station_id = int(row.get("station_id", index + 1))
        rois.append(StationRoi(station_id, BBox(x1, y1, x2, y2),
                               str(row.get("name") or "")))
    return tuple(rois)


def run(url: str, seconds: float, conf: float, fps_override: float | None,
        rois: tuple[StationRoi, ...], assume_occupied: bool = False) -> dict[str, Any]:
    inner = YoloDetector.from_active_manifest(conf=conf)
    detector = CountingDetector(inner)
    source = MjpegFrameSource(url, device_id="esp32cam-01")
    reader = FrameReader(source, stale_after_sec=30.0)
    reader.open()
    try:
        fps = fps_override if fps_override else measure_fps(reader)
        policy, blind_frames = tuning_for_fps(fps)
        print(f"实测帧率 {fps:.2f}fps → min_frames={policy.min_frames} "
              f"min_sec={policy.min_sec} blind_frames={blind_frames}")
        print(f"模型 {inner.version}  imgsz={inner.imgsz}  conf={inner.conf}  "
              f"ROI {len(rois)} 个  遮挡演练={'开' if assume_occupied else '关'}")

        # 遮挡演练：把所有 ROI 工位视为「占用中」，连续空帧达到 blind_frames
        # 就应报盲检。没有这个开关时 occupant_of=None，盲检按设计不触发
        # （避免把「本来就没人的工位」误报成遮挡）。
        occupant_of = (lambda station_id: 1) if assume_occupied else None
        pipeline = VisionPipeline.from_fps(
            reader, detector, fps, rois=rois, occupant_of=occupant_of)
        violations = 0
        blinds = 0
        ticks = 0
        tick_ms: list[float] = []
        started = time.monotonic()
        deadline = started + seconds
        while time.monotonic() < deadline:
            tick_started = time.perf_counter()
            result = pipeline.tick()
            if result is None:
                time.sleep(0.01)
                continue
            tick_ms.append((time.perf_counter() - tick_started) * 1000.0)
            ticks += 1
            violations += len(result.violations)
            blinds += len(result.blind)
            for violation in result.violations:
                print(f"违规 ST{violation.station_id} {violation.kind} "
                      f"{violation.frames}帧 {violation.elapsed:.1f}s")
            if result.blind:
                print(f"遮挡告警 工位 {result.blind}")

        elapsed = time.monotonic() - started
        summary = {
            "url": url,
            "model_version": inner.version,
            "measured_fps": round(fps, 2),
            "policy_min_frames": policy.min_frames,
            "blind_frames": blind_frames,
            "seconds": round(elapsed, 1),
            "ticks": ticks,
            "frames_with_person": detector.frames_with_person,
            "class_counts": {name: detector.counts.get(name, 0) for name in CLASSES},
            "violations": violations,
            "blind_alerts": blinds,
            "detect_ms_avg": round(sum(detector.detect_ms) / len(detector.detect_ms), 1)
            if detector.detect_ms else 0.0,
            "detect_ms_max": round(max(detector.detect_ms), 1) if detector.detect_ms else 0.0,
            "tick_ms_avg": round(sum(tick_ms) / len(tick_ms), 1) if tick_ms else 0.0,
            "clock_fixes": reader.health.clock_fixes,
            "misses": reader.health.misses,
        }
        return summary
    finally:
        reader.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="真机流 → 检测 → 判定 端到端联调")
    parser.add_argument("--url", required=True, help="MJPEG 流地址，如 http://<ip>/stream")
    parser.add_argument("--seconds", type=float, default=60.0, help="联调时长（秒）")
    parser.add_argument("--conf", type=float, default=0.25, help="模型侧低门槛置信度")
    parser.add_argument("--fps", type=float, default=None, help="跳过实测直接指定帧率")
    parser.add_argument("--rois", default="", help="ROI JSON，如 '[{\"station_id\":1,\"bbox\":[x1,y1,x2,y2]}]'")
    parser.add_argument("--assume-occupied", action="store_true",
                        help="遮挡演练：把 ROI 工位视为占用，空帧达标即报盲检")
    parser.add_argument("--json", default="", help="摘要写入该路径")
    args = parser.parse_args(argv)

    try:
        rois = parse_rois(args.rois)
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"ROI 参数无效：{exc}", file=sys.stderr)
        return 2
    try:
        summary = run(args.url, args.seconds, args.conf, args.fps, rois,
                      assume_occupied=args.assume_occupied)
    except Exception as exc:  # noqa: BLE001 - 诊断脚本要给出原因而不是栈淹没
        print(f"联调失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    print("\n== 联调摘要 ==")
    for key, value in summary.items():
        print(f"  {key:18} {value}")
    if args.json:
        Path(args.json).write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"  已写入 {args.json}")
    ok = summary["ticks"] > 0 and summary["clock_fixes"] == 0
    print(f"\n结论：{'通过（流→推理→判定 闭环）' if ok else '不通过，见上方计数'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())