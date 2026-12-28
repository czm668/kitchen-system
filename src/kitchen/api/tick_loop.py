# -*- coding: utf-8 -*-
"""采集循环：后台采样线程、单帧推进（tick）、事件收集与降级工单同步。

从 `api/state.py` 拆出（阶段 2 结构优化）。语句与判据逐行照搬，只把
`self` 换成显式 `state`；`AppState.start/stop/tick/...` 保留同名转发，
因此调用点、线程名、加锁顺序与外部行为零变化。

## 三条硬约束（不要在这里加"顺手优化"）

1. **tick 内不碰网络**（A6）：网络慢只能影响上报延迟，不能拉长采样间隔；
2. **首帧延迟一个间隔**：接真 broker 时 `tick_interval` 被推到 3600s 关闭假采样，
   原实现首帧立即执行会往真机帧流里打一帧 demo 剧情帧（2026-12-05 实测：
   `gas_level=0.78` → 规则#1 误触发 → CH1/CH2 被 P0 闩锁）；
3. **降级工单同步节流 30 tick**：`_degrade()` → `vision_status()` 是锁内重计算，
   每 tick 都算会让全量 pytest 从 478s 涨到 70min+（2026-12-03 实测回退）。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any, Mapping

from ..domain import CST
from ..resilience.offline import StepResult

if TYPE_CHECKING:  # 只用于类型标注，避免与 state 模块循环导入
    from .state import AppState

log = logging.getLogger("kitchen.api.tick_loop")

__all__ = [
    "collect",
    "demo_sampling_enabled",
    "heartbeat",
    "loop",
    "set_demo_sampling",
    "start_sampling",
    "stop_sampling",
    "sync_degrade_ticket",
    "tick",
]


# ---------------------------------------------------------------- 循环
def start_sampling(state: AppState) -> None:
    """起后台采样线程。**幂等**：重复调用不会起第二个线程。"""
    if state._thread is not None and state._thread.is_alive():
        return
    state._stop.clear()
    state._thread = threading.Thread(
        target=state._loop, name="kitchen-tick", daemon=True
    )
    state._thread.start()
    if state.scheduler is not None:
        state.scheduler.start()
    if state.audit_anchor is not None:
        state.audit_anchor.start()


def stop_sampling(state: AppState, *, timeout: float = 3.0) -> None:
    state._stop.set()
    thread = state._thread
    state._thread = None
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
    if state.scheduler is not None:
        state.scheduler.stop()
        state.scheduler = None
    if state.audit_anchor is not None:
        state.audit_anchor.stop(timeout=timeout)
    with state.orders.state_lock, state._runtime_lock:
        state._runtime_stopped = True
        timer = state._runtime_timer
        state._runtime_timer = None
        if timer is not None:
            timer.cancel()
        try:
            state._flush_runtime_locked()
        except Exception:
            log.exception("停止时运行态刷盘失败")
    if state.recorder is not None:
        state.recorder.close()
        state.recorder = None


def loop(state: AppState) -> None:
    # 先等一个间隔再采第一帧：接真 broker 时 tick_interval 被推到 3600s
    # 以关闭假采样，但原实现第一帧立即执行——启动瞬间就会打一帧
    # demo 剧情帧进真机帧流（2026-12-05 实测：剧情帧 gas_level=0.78 →
    # 规则#1 误触发 → CH1/CH2 被 P0 闩锁，风扇恢复动作被拦）。演示模式
    # 只晚一个间隔（默认 1s）出第一帧，无感知差异。
    state._stop.wait(max(0.05, min(float(state.config.tick_interval), 5.0)))
    while not state._stop.is_set():
        started = time.monotonic()
        # 每轮重读间隔：数据源开关（/api/demo/sampling）允许运行时在
        # 真机帧模式（3600s ≈ 不触发）与仿真演示模式（1s）之间切换
        interval = max(0.05, float(state.config.tick_interval))
        try:
            if interval >= 3600.0:
                # 真机模式：tick_interval 是「关闭假采样」的哨兵值。此时
                # 仍要按真实秒推健康监测，否则链路整体断开时心跳窗口永不
                # 触发、看板长期 online=true；同时**不再造 demo 帧**（旧实现
                # 满 3600s 会注入一帧剧情帧污染真机帧流）。
                heartbeat(state)
                interval = 5.0
            else:
                tick(state)
        except Exception:  # noqa: BLE001 - 线程里抛异常会静默死掉，必须兜住
            log.exception("采样线程异常（继续下一帧）")
        spent = time.monotonic() - started
        state._stop.wait(max(0.0, interval - spent))


def heartbeat(state: AppState) -> None:
    """真机模式心跳：不造帧、不推遥测，只让传感器掉线判定按真实秒推进。

    只调 `health.observe({})`——它内部 `_check_lost` 会对「曾上报过、
    现在超过心跳阈值无读数」的指标自动开工单（工单不自动关，待人工确认）。
    新出现的故障发一条 `fault-escalate` 事件供前端实时展示。
    """
    health = state.offline.health
    if health is None:
        return
    moment = state.monotonic()
    for fault in health.observe({}, now=moment):
        state._emit("fault-escalate", fault.to_payload())


def demo_sampling_enabled(state: AppState) -> bool:
    """内置仿真采样是否在跑（真机模式把 tick_interval 推到 3600s ≈ 不触发）。"""
    return float(state.config.tick_interval) < 3600.0


def set_demo_sampling(state: AppState, enabled: bool) -> dict[str, Any]:
    """运行时切换内置仿真采样（页面数据源开关）。

    - 开（sim）：没有真机帧时自动补仿真基线帧，纯仿真演示用；
    - 关（mqtt）：不再补仿真帧，页面只显示设备实际上报的字段，防污染数据。

    与 MQTT 网关无关：真机帧到达时网关直接调 `tick(metrics=frame)`，
    本开关只控制「没帧时是否自动造帧」。
    """
    with state._lock:
        state.config.tick_interval = 1.0 if enabled else 3600.0
        return {
            "tick_interval": float(state.config.tick_interval),
            "mode": "sim" if enabled else "mqtt",
        }


def tick(state: AppState, metrics: Mapping[str, float] | None = None) -> StepResult:
    """推进一帧。`metrics` 为空时用仿真档位采样（演示/联调用的就是这条路）。

    `moment`（单调秒）只喂仿真脚本与保护层；`wall`（业务时间）喂工单、
    档位表、遥测与落库。两根轴分开传，见 `offline.tick` 的说明。
    """
    with state._lock:
        moment = state.monotonic()
        wall = state.wall_epoch()
        frame = dict(metrics) if metrics is not None else state.demo.frame(moment)
        interlock_revision = state.controller.revision
        step = state.offline.tick(frame, now=moment, wall_epoch=wall)
        if state.controller.revision != interlock_revision:
            state._persist_runtime(sync=True)
        state.telemetry.push(wall, frame)
        if state.recorder is not None:
            state.recorder.record_frame(frame, datetime.fromtimestamp(wall, CST))
        state._ticks += 1
        state._last_tick_at = moment
        state._collect(step, frame)
        return step


def collect(state: AppState, step: StepResult, frame: Mapping[str, float]) -> None:
    """把一帧里的「值得推送的东西」转成事件，供 SSE 增量拉取。"""
    for verdict in step.verdicts:
        state._emit("rule", {
            "rule_id": verdict.rule_id, "metric": verdict.metric,
            "event": verdict.event, "level": verdict.level,
            "message": verdict.message, "actions": list(verdict.actions),
        })
    for verdict in step.guard_verdicts:
        state._emit("guard", {
            "rule_id": verdict.rule_id, "event": verdict.event,
            "metric": verdict.metric, "value": verdict.value,
            "raw": verdict.raw, "level": verdict.level,
            "message": verdict.message, "actions": list(verdict.actions),
        })
    # 规则告警工单（P1-1）：`ticket` 只在 fired/latched 时非空；released
    # 只代表回到正常，**不自动关单**——整改是否完成要人来复核，见
    # `resilience/rule_tickets.py` 的两条红线。
    for verdict in (*step.verdicts, *step.guard_verdicts):
        if verdict.ticket:
            state.rule_tickets.open(
                rule_id=verdict.rule_id, metric=verdict.metric,
                ticket_type=verdict.ticket, level=verdict.level,
                message=verdict.message,
            )
        elif verdict.event == "released":
            state.rule_tickets.recover(verdict.rule_id, verdict.metric)
    # 工单时间戳是 `state.monotonic()`（单调秒，见 offline.tick → health.observe），
    # 升级判定必须用同一个时钟域。这条链上踩过三个坑：
    # 1. 判定用 epoch、开单用单调秒（或反过来）→ `now >= due_at + grace`
    #    一边永远成立，工单一开就「超时升级」；另一边永远不成立，升级从不发生；
    # 2. 只发事件不调 `escalate()` → `escalated_at` 一直是 None，
    #    `is_due_for_escalation` 每帧都成立，同一张单每秒发 3 行进
    #    `alarm_events`，跑一天 26 万行，30 GB 盘迟早撑爆（2026-11-18 云端实测）。
    # 正确语义：开单 30 分钟没人接单 → 升级一次（L1→L2），之后不再重复。
    #
    # 为什么工单用单调秒而不是业务时间：故障判定窗口（卡死 300s / 心跳 60s）
    # 量的是真实采样节奏，演示加速不能把它们也压掉，否则每切一个仿真场景都
    # 判一次掉线。展示层负责把单调秒换算成墙钟（`views.ticket_view`）。
    moment = state.monotonic()
    for ticket in state.health.due_escalations(now=moment):
        state.health.escalate(ticket.id, now=moment)
        state._emit("fault-escalate", ticket.to_payload())
    state._sync_degrade_ticket()


def sync_degrade_ticket(state: AppState) -> None:
    """降级状态 → 独立工单（capability_degraded）。

    `degrade()` 只产出三端横幅，安全能力降级（视觉断、配置滞后）没有
    工单载体：待办里看不见、没人接单、SLA 悬空。交给
    `rule_tickets.sync_degrade` 去重——状态变化才动单，同一条降级不会
    每秒刷一张。失败只记日志：工单同步是旁路，不能拖死采集主路径。

    **节流（每 30 tick 一次）**：`_degrade()` → `vision_status()` 是
    重计算（锁内遍历工位采样覆盖度），演示加速时一个用例 tick 数万次，
    每 tick 都算曾让全量 pytest 从 478s 涨到 70min+（2026-12-03 实测
    回退）。降级是分钟级事实，30 秒粒度足够；指纹机制保证不漏不重。
    """
    if state._ticks % 30:
        return
    try:
        report = state._degrade()
    except Exception:  # noqa: BLE001 - 旁路失败不能拖死 tick
        log.warning("降级工单同步失败", exc_info=True)
        return
    unavailable = [
        str(cap.get("label") or cap.get("key") or "?")
        for cap in report.get("capabilities") or ()
        if cap.get("state") != "full"
    ]
    state.rule_tickets.sync_degrade(
        severity=str(report.get("severity") or "normal"),
        headline=str(report.get("headline") or ""),
        unavailable=unavailable,
        wall_epoch=state.wall_epoch(),
    )
