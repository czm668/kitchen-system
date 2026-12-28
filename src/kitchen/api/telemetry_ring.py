# -*- coding: utf-8 -*-
"""遥测环形缓冲：按指标保存最近 N 个点，供曲线页与总览快照读取。

从 `api/state.py` 拆出（阶段 2 结构优化）。`AppState.telemetry` 仍持有一个实例，
`kitchen.api.TelemetryRing` 继续按原名导出，调用方零改动。
"""
from __future__ import annotations

import threading
from collections import deque
from typing import Any, Iterable, Mapping

from ..telemetry import METRIC_META, METRIC_ORDER

__all__ = ["TelemetryRing"]


class TelemetryRing:
    """按指标保存最近 N 个点。**定长**，满了顶掉最旧的。

    不定长会随运行时间线性增长：跑一整晚（8 小时 × 1Hz × 12 指标）就是 34 万
    个点，前端一次性拉全量直接卡死。定长 600 点 = 1Hz 下 10 分钟，正好是
    「排烟积热 10 分钟温升窗口」的长度。
    """

    def __init__(self, points: int = 600) -> None:
        if points < 2:
            raise ValueError("points 至少为 2")
        self.points = int(points)
        #: 采样线程 append、请求线程遍历，**必须加锁**。`deque` 在迭代时被
        #: append 会抛 `RuntimeError: deque mutated during iteration`——症状是
        #: 曲线页偶发 500，而且只在「正好在采样」的那一刻复现。
        self._lock = threading.Lock()
        self._series: dict[str, deque[tuple[float, float]]] = {
            metric: deque(maxlen=self.points) for metric in METRIC_ORDER
        }

    def push(self, ts: float, metrics: Mapping[str, float]) -> None:
        moment = float(ts)
        rows: list[tuple[str, float]] = []
        for metric in METRIC_ORDER:
            if metric not in metrics:
                continue
            try:
                value = float(metrics[metric])
            except (TypeError, ValueError):
                continue  # 坏值不进曲线：NaN 会让整条 ECharts 折线断掉
            if value != value:  # NaN
                continue
            rows.append((metric, value))
        with self._lock:
            for metric, value in rows:
                self._series[metric].append((moment, value))

    def series(
        self,
        metrics: Iterable[str] | None = None,
        *,
        points: int | None = None,
    ) -> dict[str, list[dict[str, float]]]:
        wanted = [m for m in (metrics or METRIC_ORDER) if m in self._series]
        limit = self.points if points is None else max(1, min(int(points), self.points))
        out: dict[str, list[dict[str, float]]] = {}
        with self._lock:
            snapshot = {metric: list(self._series[metric])[-limit:]
                        for metric in wanted}
        for metric, rows in snapshot.items():
            out[metric] = [{"ts": round(ts, 3), "v": round(value, 4)}
                           for ts, value in rows]
        return out

    def latest(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            snapshot = {metric: (rows[-1] if rows else None)
                        for metric, rows in self._series.items()}
        for metric, last in snapshot.items():
            meta = METRIC_META[metric]
            rows = () if last is None else (last,)
            if not rows:
                out[metric] = {**meta, "ts": None, "v": None, "stale": True}
                continue
            ts, value = rows[-1]
            out[metric] = {**meta, "ts": round(ts, 3), "v": round(value, 4),
                           "stale": False}
        return out

    def clear(self) -> None:
        with self._lock:
            for rows in self._series.values():
                rows.clear()

    def __len__(self) -> int:
        return max((len(rows) for rows in self._series.values()), default=0)
