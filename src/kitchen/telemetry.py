# -*- coding: utf-8 -*-
"""遥测指标与接入端口的中性契约。"""
from __future__ import annotations

from typing import Any, Mapping, Protocol

__all__ = ["METRIC_META", "METRIC_ORDER", "TelemetryIngress"]

#: 12 遥测 + 单位（顺序即前端曲线图例顺序）。第 13 类信号是 RC522 刷卡事件，
#: 不是遥测，所以不在这里——`kitchen.json` 的 12 条 metrics 才是这条口径的依据。
METRIC_META: dict[str, dict[str, str]] = {
    "t": {"unit": "°C", "label": "环境温度", "group": "env"},
    "h": {"unit": "%RH", "label": "环境湿度", "group": "env"},
    "gas_level": {"unit": "0~1", "label": "燃气浓度（MQ-2 归一化）", "group": "safety"},
    "hood_temp": {"unit": "°C", "label": "排烟罩温度", "group": "safety"},
    "sterilize_temp": {"unit": "°C", "label": "消毒柜温度", "group": "equipment"},
    "fridge_temp": {"unit": "°C", "label": "冷藏温度", "group": "cold"},
    "freezer_temp": {"unit": "°C", "label": "冷冻温度", "group": "cold"},
    "sample_temp": {"unit": "°C", "label": "留样柜温度", "group": "cold"},
    "flame_a": {"unit": "-", "label": "A 灶火焰", "group": "safety"},
    "flame_b": {"unit": "-", "label": "B 灶火焰", "group": "safety"},
    "sct_current": {"unit": "A", "label": "排烟风机电流（SCT-013）", "group": "equipment"},
    "weight_g": {"unit": "g", "label": "称重台读数", "group": "process"},
}
METRIC_ORDER: tuple[str, ...] = tuple(METRIC_META)


class TelemetryIngress(Protocol):
    @property
    def device_id(self) -> str: ...

    def tick(self, metrics: Mapping[str, float] | None = None) -> Any: ...

    def emit(self, kind: str, body: Mapping[str, Any] | None = None) -> Any: ...
