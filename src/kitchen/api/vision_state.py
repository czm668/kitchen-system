# -*- coding: utf-8 -*-
"""视觉运行时适配：把视觉结果接进看板、#3 明火离人与通道动作下发。

从 `api/state.py` 拆出（阶段 2 结构优化）。这里的函数都只操作
`AppState` 已有的公开属性（`runtime`、`repo`、`controller`、`_vision_*`
缓存与事件入口），因此显式接收 `state`，不另建状态对象：
`AppState.vision_status()` 等方法签名与返回结构保持不变。

**两条不能改的语义**：

1. 视觉停摆时不再调用 `observe_vision`，#3 守卫 30 秒超时后降级为
   「有人 + 视觉离线」，**不能因为视觉掉线而误关阀**；
2. `vision_action` 除了改互锁状态，还必须把动作经下行发布桥发给设备；
   只改状态机不下发，真机表现是「看板已断电、继电器不动」。
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

log = logging.getLogger("kitchen.api.vision_state")

if TYPE_CHECKING:  # 只用于类型标注，避免与 state 模块循环导入
    from .state import AppState

__all__ = [
    "attach_runtime",
    "flame_card",
    "observe_tick",
    "set_setup_error",
    "vision_action",
    "vision_latest_frame",
    "vision_notify",
    "vision_on_duty",
    "vision_status",
]



def vision_on_duty(state: AppState, station_id: int):
    """工位当前在岗人（违规处置用：本人不能复核自己的违规）。"""
    for occupancy in state.board.occupancies():
        if int(occupancy.station_id) == int(station_id) and occupancy.state == "open":
            return state.staff_repo.staff(int(occupancy.staff_id))
    return None


def vision_notify(state: AppState, kind: str, payload: dict) -> None:
    """处置事件上屏（SSE）。失败只告警，不阻断处置链路。"""
    try:
        state.emit(str(kind), dict(payload))
    except Exception as exc:  # noqa: BLE001
        log.warning("视觉处置事件写入失败：%s", exc)


def flame_card(state: AppState, uid: str):
    """把 staff 域的 StaffCard 适配成 flame 守卫要的形状。

    两域卡对象的字段名不同（staff: card_uid/staff_id:int，
    flame: uid/staff_id:str/expired）。直接传会让 `_card_warnings`
    访问 `card.expired` 时 AttributeError（2026-12-06 全量测试暴露）。
    """
    card = state.staff_repo.card(uid)
    if card is None:
        return None
    from ..safety.flame import StaffCard as FlameCard

    return FlameCard(uid=str(card.card_uid), staff_id=str(card.staff_id))


def attach_runtime(state: AppState, runtime) -> None:
    with state._lock:
        state._vision_runtime = runtime
        state._vision_setup_error = ""
        state.config.vision_online = True


def set_setup_error(state: AppState, message: str) -> None:
    """视觉配置了但装配失败：管理端继续可用，看板明确报原因。"""
    with state._lock:
        state._vision_setup_error = str(message or "视觉装配失败")
        state.config.vision_online = True


def observe_tick(state: AppState, result) -> None:
    payload = {
        "frame_seq": int(result.frame.seq),
        "frame_ts": result.frame.ts.isoformat(),
        "headcount": int(result.vision.headcount),
        "station_headcount": dict(result.vision.station_headcount),
        "violations": [item.describe() for item in result.violations],
        "disposals": len(result.disposals),
        "absences": [item.describe() for item in result.absences],
        "reassigns": len(result.reassigns),
        "blind": list(result.blind),
    }
    # 视觉 → #3 明火离人：每次 tick 刷新守卫。视觉线程停摆时不再调用，
    # 守卫 30s 超时后自动降级为「有人 + 视觉离线告警」——不误关阀。
    # 单灶部署用全画面人数；多灶应给每个灶一个 guard 并用 rule_ids 圈定。
    try:
        guard = getattr(state.runtime, "flame_guard", None)
        if guard is not None:
            headcount = int(result.vision.headcount)
            guard.observe_vision(no_person=headcount == 0, headcount=headcount)
    except Exception as exc:  # noqa: BLE001 - 视觉注入失败不能中断视觉线程
        log.warning("视觉信号注入 #3 失败：%s", exc)
    with state._lock:
        state._vision_last = payload
    if payload["violations"] or payload["absences"] or payload["blind"]:
        try:
            state.emit("vision", payload)
        except Exception as exc:  # noqa: BLE001 - 观测事件失败不能中断视觉线程
            log.warning("视觉观测事件写入失败：%s", exc)


def vision_status(state: AppState) -> dict[str, Any]:
    with state._lock:
        runtime = state._vision_runtime
        configured = bool(state.config.vision_online)
        last = dict(state._vision_last) if state._vision_last is not None else None
    if runtime is None:
        business_stations = {int(station.id) for station in state.repo.stations()}
        with state._lock:
            setup_error = state._vision_setup_error
        return {
            "configured": configured,
            "running": False,
            "online": False,
            "age_sec": None,
            "frames": 0,
            "station_samples": {},
            "business_stations": sorted(business_stations),
            "configured_stations": [],
            "missing_stations": sorted(business_stations),
            "unexpected_stations": [],
            "coverage_complete": False,
            "model": None,
            "flame_linked": False,
            "flame_stations": [],
            "disposal_linked": False,
            "totals": {"violations": 0, "disposals": 0, "absences": 0},
            "last_tick": last,
            "reason": setup_error or "视觉运行时未装配",
        }
    status = runtime.snapshot()
    business_stations = {int(station.id) for station in state.repo.stations()}
    configured_stations = {
        int(roi.station_id) for roi in getattr(runtime, "rois", ())}
    station_samples = {
        int(station_id): int(samples)
        for station_id, samples in (status.get("station_samples") or {}).items()
    }
    missing_stations = business_stations - configured_stations
    unexpected_stations = configured_stations - business_stations
    status["business_stations"] = sorted(business_stations)
    status["configured_stations"] = sorted(configured_stations)
    status["missing_stations"] = sorted(missing_stations)
    status["unexpected_stations"] = sorted(unexpected_stations)
    status["station_samples"] = station_samples
    status["coverage_complete"] = bool(
        business_stations
        and not missing_stations and not unexpected_stations
        and all(station_samples.get(station_id, 0) > 0
                for station_id in business_stations))
    linked_stations = set(status.get("flame_stations") or ())
    # flame_stations 为空 = 单灶全画面接线（link.station_id=None），视为已接入；
    # 非空时仍要求覆盖全部业务工位——部分覆盖不得声称「已接入」（多灶部署
    # 漏接一个灶会让人以为整店都在保护范围内）。
    status["flame_coverage_complete"] = bool(
        business_stations and business_stations <= linked_stations)
    status["flame_linked"] = bool(
        status.get("flame_linked")
        and (not linked_stations or business_stations <= linked_stations))
    status["disposal_linked"] = bool(
        status.get("disposal_linked") and status["coverage_complete"])
    status["configured"] = configured
    status.setdefault("reason", "")
    return status



def vision_latest_frame(state: AppState) -> tuple[bytes | None, dict | None]:
    """最近一帧画面与摘要（监控页/复核页）。未装配时返回 (None, None)。"""
    with state._lock:
        runtime = state._vision_runtime
    if runtime is None or not hasattr(runtime, "latest_frame"):
        return None, None
    return runtime.latest_frame()


def vision_action(state: AppState, action: str, channel: str) -> None:
    """视觉处置的通道动作下发（切电/恢复都走这里）。

    `channel_action` 是 Web/API 触发入口（带复核人与权限校验）；视觉处置
    没有这些上下文，但它同样必须把动作转发到设备——只改互锁状态机而不
    下发，真机表现就是「看板已断电、继电器不动」。
    """
    try:
        event = state._emit("channel", {
            "action": action, "channel": channel,
            "label": "视觉处置", "by": "vision",
        })
        seq = int(event["seq"])
        publisher = state._action_publisher
        if publisher is None:
            return
        from ..channels import Channel

        publisher({
            "action": action,
            "channel": channel,
            "label": "视觉处置",
            "state": state.controller.channel_state(Channel(channel)),
            "seq": seq,
        })
    except Exception as exc:  # noqa: BLE001 - 下发失败只告警，不阻断处置
        log.warning("视觉通道动作下发失败（%s/%s）：%s", action, channel, exc)
