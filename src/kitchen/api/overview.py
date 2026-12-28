# -*- coding: utf-8 -*-
"""总览聚合：把通道、遥测、降级、待办工单一并合成一份快照。

从 `api/state.py` 拆出（阶段 2 结构优化）。这些函数只**读** `AppState` 的公开
属性并调用它自己的查询方法，因此显式接收 `state` 而不改成独立状态对象：
`AppState.overview()` / `degrade()` / `_metric_limits()` 等公开方法签名保持不变。

**为什么不拆成多个小类**：总览的每个字段都要求「同一时刻」——通道视图、
遥测最新点、事件尾部、工单待办必须来自同一把锁内的一次读取，否则前端会看到
「工单已开但通道还 normal」这类自相矛盾的快照。拆成对象反而要额外传时钟与锁。
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # 只用于类型标注，避免与 state 模块循环导入
    from .state import AppState

__all__ = [
    "build_overview",
    "build_snapshot",
    "degrade_report",
    "disinfection_active",
    "metric_limits",
]


def build_overview(state: AppState) -> dict[str, Any]:
    # 必须走 supervisor：它保留已回落触发源，controller 的快照只有当前源。
    channels = state.supervisor.channel_view()
    degrade = state.degrade()
    moment = state.wall_epoch()
    recent_events = state.events(limit=200)
    for name, row in channels.items():
        sources = set(row.get("sources", {})) | set(row.get("last_sources", []))
        related = [event for event in recent_events
                   if event.get("rule_id") in sources
                   or (event.get("kind") == "channel" and event.get("channel") == name)]
        if related:
            row["last_event"] = related[-1]
    telemetry = state.telemetry.latest()
    for row in telemetry.values():
        row["age_sec"] = None if row["ts"] is None else round(max(0.0, moment - row["ts"]), 1)
        row["stale"] = row["ts"] is None or row["age_sec"] > 10
    return {
        "device_id": state.config.device_id,
        "server_time": state.to_datetime().isoformat(timespec="seconds"),
        "epoch": round(state.wall_epoch(), 3),
        "time_scale": state.config.time_scale,
        "online": state._online,
        "ticks": state._ticks,
        "profile": state.runtime.engine.profile,
        "channels": channels,
        "degrade": degrade,
        "telemetry": telemetry,
        "recent_events": recent_events,
        "pending_tickets": [
            {**ticket.to_payload(), "id": f"rule-{ticket.id}"}
            for ticket in state.rule_tickets.tickets(open_only=True)
        ] + [
            {**ticket.to_payload(), "source": "sensor"}
            for ticket in state.health.tickets(open_only=True)
        ] + [
            {"id": f"dis-{record.id}", "state": record.state,
             "level": 2 if record.state == "failed" else 1,
             "message": record.describe(), "source": "disinfection"}
            for record in state.disinfection.records if not record.passed
        ] + [
            {"id": f"rw-{ticket.id}", "state": ticket.state,
             "level": 2, "message": ticket.describe(), "source": "disinfection"}
            for ticket in state.disinfection.tickets if ticket.state != "closed"
        ],
        "environment": {
            "demo_enabled": state.demo_enabled,
            "time_scale": state.config.time_scale,
        },
        "counts": {
            "orders_open": len(state.orders.open_orders()),
            "queue": len(state.queue),
            "stations": len(state.repo.stations()),
            "busy_stations": len(state.board.occupancies()),
            "tickets_open": len([t for t in state.health.tickets(open_only=True)])
            + state.rule_tickets.open_count(),
            "guards": len(state.offline.guards.tripped()),
        },
        "guards": {
            "tripped": list(state.offline.guards.tripped()),
            "snapshot": state.offline.guards.snapshot(),
        },
        "metric_limits": state._metric_limits(),
        "disinfection_active": state._disinfection_active(),
        "event_seq": state._event_seq,
    }

def metric_limits(state: AppState) -> dict[str, dict[str, Any]]:
    """读数旁显示实际生效判据；没有范围规则的电流不伪造正常区间。"""
    result: dict[str, dict[str, Any]] = {}
    for rule in state.runtime.engine.get_rules():
        if not rule.enabled or not rule.accepts_profile(
                state.runtime.engine.profile, state.runtime.engine.dataset):
            continue
        row = result.setdefault(rule.metric, {"rules": []})
        row["rules"].append({
            "id": rule.id, "op": rule.op, "threshold": rule.threshold,
            "lower": rule.lower, "upper": rule.upper,
            "level": rule.level, "bound_text": rule.describe_bound(),
        })
        if rule.op == ">":
            row["max"] = rule.threshold if "max" not in row else min(row["max"], rule.threshold)
        elif rule.op == "<":
            row["min"] = rule.threshold if "min" not in row else max(row["min"], rule.threshold)
        elif rule.op == "in":
            row.update(min=rule.lower, max=rule.upper)
    # 保护阈值是独立事实；states() 未采样时为空，也必须给出。
    policy = state.offline.guards.policy
    for metric, threshold in (
        (policy.gas_metric, policy.gas_surge_abs),
        (policy.hood_metric, policy.hood_overheat),
        (policy.sterilize_metric, policy.sterilize_overheat),
    ):
        row = result.setdefault(metric, {"rules": []})
        row["protection_max"] = min(row["protection_max"], threshold) if "protection_max" in row else threshold
    result.setdefault("sct_current", {
        "note": "仅 0 A 不能判故障：需结合排风指令与设备反馈核验",
    })
    return result

def disinfection_active(state: AppState) -> dict[str, Any] | None:
    session = state.disinfection._active(None)
    if session is None:
        return None
    record = session.record
    return {
        "id": record.id, "state": record.state,
        "cumulative_sec": round(record.cumulative_sec, 1),
        "remaining_sec": round(session.remaining_sec, 1),
        "target_c": session.policy.target_c, "hold_c": session.policy.hold_c,
        "note": (f"仅 {session.policy.target_c:g}~{session.policy.hold_c:g}℃ "
                 "区间累计达标时长；当前温度不等于已达标"),
    }


def degrade_report(state: AppState) -> dict[str, Any]:
    """三端降级报告；视觉能力按实际装配与帧流健康计算。"""
    from ..resilience.degrade import build_degrade

    return build_degrade(
        network_online=state._online,
        vision=state.vision_status(),
        sensor_faults=list(state.health.faulty()),
        config_degraded=bool(state.runtime.config.degraded),
        queue_pending=len(state.queue),
        wall_epoch=state.wall_epoch(),
    ).to_payload()


def build_snapshot(state: AppState) -> dict[str, Any]:
    """全量运行时快照：把各域自己的 snapshot() 拼成一棵树（调试页/`/api/state`）。"""
    return {
        "config": {
            "device_id": state.config.device_id,
            "tick_interval": state.config.tick_interval,
            "time_scale": state.config.time_scale,
            "history_points": state.config.history_points,
            "vision_online": state.vision_status()["online"],
        },
        "runtime": state.runtime.snapshot(),
        "offline": state.offline.snapshot(now=state.monotonic()),
        "queue": state.queue.snapshot() if hasattr(state.queue, "snapshot") else {},
        "health": state.health.snapshot(now=state.monotonic()),
        "audit": state.audit.snapshot(),
        "ticks": state._ticks,
        "online": state._online,
        "demo": state.demo.snapshot(),
    }
