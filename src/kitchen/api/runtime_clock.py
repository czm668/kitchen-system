# -*- coding: utf-8 -*-
"""时间轴：一根加速轴（墙钟）+ 一根真实轴（单调秒），以及演示时长对照表。

从 `api/state.py` 拆出（阶段 2 结构优化）。函数显式接收 `state`，
`AppState.monotonic()/wall_epoch()/to_datetime()/set_time_scale()/demo_map()`
保留同名转发，调用点零变化。

| 轴 | 来源 | 用途 |
|---|---|---|
| `monotonic()` | `time.monotonic() - t0` | 保护层去抖、视觉去抖、SSE 节流 |
| `wall_epoch()` | `wall_base + 真实流逝 × time_scale` | 业务域 datetime、审计时间、展示 |

**两根轴不能混**：把加速后的秒喂给保护层，`#1` 的 30 秒确认窗口会变成 0.5 秒，
一次传感器抖动就能关阀；反过来把单调秒喂给业务域，订单 ETA 会显示成 1970 年。
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..domain import CST

if TYPE_CHECKING:  # 只用于类型标注，避免与 state 模块循环导入
    from .state import AppState

__all__ = [
    "demo_map",
    "monotonic",
    "set_time_scale",
    "to_datetime",
    "wall_epoch",
    "wall_from_monotonic",
]



def _duration_text(seconds: float) -> str:
    seconds = float(seconds)
    if seconds >= 3600:
        hours = seconds / 3600.0
        return f"{hours:.0f} 小时" if abs(hours - round(hours)) < 0.05 else f"{hours:.1f} 小时"
    if seconds >= 60:
        return f"{seconds / 60:.0f} 分钟"
    return f"{seconds:.1f} 秒"


# ---------------------------------------------------------------- 时间
# R5（审查报告 §3/§5.3）：两个时间轴必须用名字区分，不再叫 now/wall。
# 11-18 的告警刷屏正是把单调秒当 epoch 传进 due_escalations 造成的。
def monotonic(state: AppState) -> float:
    """单调秒（从启动起算，**不受 time_scale 影响**）。只用于计时/超时。"""
    return time.monotonic() - state._t0


def wall_epoch(state: AppState) -> float:
    """加速后的 epoch 秒。展示、落库与业务时间戳用这个。"""
    return state._wall_base + monotonic(state) * state.config.time_scale


def wall_from_monotonic(state: AppState, mono: float) -> float:
    """把** recorded 的单调秒**换算成墙钟（含当前 time_scale）。

    展示层换算历史时间戳必须走这里，不能用「当刻 wall_epoch − 当刻 monotonic」
    得到的漂移量去外推——那个量含 `mono_now × (scale−1)`，加速档下会把
    几小时前开的单显示到几天以后（审查 P1-1，scale=60 时实测偏 113 小时）。

    已知边界：`set_time_scale()` 会把已流逝时间按旧因子结清并重设 `_wall_base`，
    因此跨过变速点的老工单用当前线性式换算仍有偏差。演示期在启动时定档，
    不中途变速；真要支持中途变速，得把开单时的墙钟一并记在工单上。
    """
    return state._wall_base + float(mono) * state.config.time_scale


def to_datetime(state: AppState) -> datetime:
    return datetime.fromtimestamp(wall_epoch(state), CST)


def set_time_scale(state: AppState, scale: float) -> dict[str, Any]:
    """改加速因子。**要把已经流逝的时间按旧因子结清**，否则历史会被重算。"""
    scale = float(scale)
    if not 1 <= scale <= 3600:
        raise ValueError("time_scale 必须在 1~3600 之间")
    with state._lock:
        elapsed = monotonic(state)
        state._wall_base = wall_epoch(state) - elapsed * scale
        state.config.time_scale = scale
        # `GuardPolicy` 是 frozen dataclass：**整体替换**而不是改字段。
        # 只换 policy 对象、保留 guards 实例，触发状态（燃气基线、长烧计时）
        # 才不会因为「演示时拖了一下滑杆」被清零。
        import dataclasses

        guards = state.offline.guards
        guards.policy = dataclasses.replace(guards.policy, time_scale=scale)
        return demo_map(state)


def demo_map(state: AppState) -> dict[str, Any]:
    """A7-09 要求：**演示阈值与真实值的对应关系可查**（答辩防质疑）。

    静态时长来自 fixtures/kitchen_constants.json（审查报告 §3 P2）；
    长烧时长是运行期配置 `flame_hold_sec`，不写死在常量表里。
    """
    from ..constants import constants as _constants

    scale = state.config.time_scale
    policy = state.offline.guards.policy
    conf = _constants()
    specs = [(row["label"], float(row["real_sec"]), row["note"])
             for row in conf["demo_durations"]]
    # 长烧项由运行期配置决定，按 JSON 里的 insert_at 插回原顺序
    insert_at = int(conf.get("demo_durations_insert_at", len(specs)))
    specs.insert(insert_at, (
        "#3 长烧无人看管", state.config.flame_hold_sec,
        "设计值：60 分钟无刷卡/按键 → 关气源"))
    rows = []
    for label, real_sec, note in specs:
        effective = real_sec / scale if scale > 1 else real_sec
        rows.append({
            "item": label,
            "real_sec": real_sec,
            "real_text": _duration_text(real_sec),
            "effective_sec": round(effective, 2),
            "effective_text": _duration_text(effective),
            "note": note,
        })
    return {
        "time_scale": scale,
        "scale_note": (
            "1 真实秒 = %.1f 演示秒；仅压缩时间轴，判定逻辑与阈值不变" % scale
            if scale != 1 else "真实时间（未加速）"
        ),
        "hold_effective_sec": round(policy.hold_effective_sec, 2),
        "rows": rows,
        "hard_rule": (
            "所有阈值都是配置值，没有任何一条因为演示被改小；"
            "加速只压缩真实等待时长："
            + ("×%d 下业务时长 1 分钟只需真实等待 %s，判定窗口在业务时间轴上仍是完整的 1 分钟。"
               % (int(scale), _duration_text(60.0 / scale)) if scale > 1
               else "当前 ×1 未加速，业务 1 分钟 = 真实等待 1 分钟；推到 ×N 后 1 分钟只需真实等待 60/N 秒。")
        ),
    }
