# -*- coding: utf-8 -*-
"""通道动作与互锁复核：三通道手动动作、重启未知确认、双通道复核、规则源对账。

从 `api/state.py` 拆出（阶段 2 结构优化）。函数显式接收 `state`；
`AppState.channel_action()/acknowledge_restart_unknown()/review_channel()` 等
保留同名转发，路由层与测试零改动。

## 三条口径（改这段前先读）

1. `controller.request` 是**唯一成功点**：它返回后动作已提交并改了内存状态，
   后续快照落盘/事件通知/设备下发失败只能记 warning，不能伪装成动作失败；
2. 人工恢复（`is_restore` + 人工确认）**只注销** `web:*` 人工触发源，规则源与
   `restart_state_unknown` 原样拦下——绝不先改状态再失败（否则手动 fan_on 的
   占用记录会被一次被拦的 fan_off 悄悄抹掉）；
3. 声光/语音走独立 GPIO，**不在三通道状态机里**：`channel_state` 只认 CH1~CH3，
   直接查会 KeyError，现场表现是「报警按钮点了报错」。
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from ..channels import RELAY_CHANNELS, Channel, InterlockBlocked

if TYPE_CHECKING:  # 只用于类型标注，避免与 state 模块循环导入
    from .state import AppState

log = logging.getLogger("kitchen.api.channel_actions")

__all__ = [
    "acknowledge_restart_unknown",
    "channel_action",
    "reconcile_rule_sources_locked",
    "restore_rules_latch_locked",
    "review_channel",
    "set_action_publisher",
]


def set_action_publisher(state: AppState, publisher) -> None:
    """装配下行发布桥（MqttGateway.send_action）；传 None 可拆除。"""
    state._action_publisher = publisher


def channel_action(
    state: AppState,
    action: str,
    *,
    reviewer: str,
    manual_confirmed: bool,
    source: str = "",
    channel: str | None = None,
) -> dict[str, Any]:
    """三通道手动动作。controller.request 是成功点，快照/事件故障仅记 warnings。"""
    from ..channels import ACTION_BINDINGS

    if (channel is not None
            and ACTION_BINDINGS[action].channel.value != str(channel).strip()):
        raise ValueError("动作目标通道与请求路径不一致")
    binding_meta = ACTION_BINDINGS[action]
    restored_manual: list[str] = []
    if binding_meta.is_restore and manual_confirmed:
        # 人工触发源由人工恢复：仅当唯一拦路的是 web:* 人工源时，才随人工
        # 恢复语义注销它们并重试。规则源/restart_state_unknown/降级占用时
        # 原样抛错——绝不先改状态再失败（否则手动 fan_on 的占用记录被
        # 一次被拦的 fan_off 悄悄抹掉）。规则触发源仍按契约 §2.3
        # 「任一触发即开、全部恢复才关」继续拦截。
        try:
            binding = state.controller.request(
                action,
                manual_confirmed=True,
                source=source or f"web:{reviewer}",
                scenario="kitchen",
            )
        except InterlockBlocked:
            remaining = state.controller.active_sources(binding_meta.channel)
            web_sources = {
                src for src in remaining if src.startswith("web:")}
            if not web_sources or set(remaining) != web_sources:
                raise
            for src in sorted(web_sources):
                state.controller.note_recovered(binding_meta.channel, src)
                restored_manual.append(src)
            binding = state.controller.request(
                action,
                manual_confirmed=True,
                source=source or f"web:{reviewer}",
                scenario="kitchen",
            )
    else:
        binding = state.controller.request(
            action,
            manual_confirmed=bool(manual_confirmed),
            source=source or f"web:{reviewer}",
            scenario="kitchen",
        )
    if channel is not None and binding.channel.value != str(channel).strip():
        raise ValueError("动作目标通道与请求路径不一致")
    warnings: list[str] = []
    command_seq: int | None = None
    if restored_manual:
        warnings.append("已随本次人工恢复注销触发源：" + "、".join(restored_manual))
    try:
        state._persist_runtime(sync=True)
    except Exception as exc:
        # controller.request 已提交并改内存；后续缓存/通知失败不能伪装成动作失败。
        warnings.append(f"通道动作已提交，但运行态快照保存失败：{exc}")
    try:
        event = state._emit("channel", {
            "action": action, "channel": binding.channel.value,
            "label": binding.label, "by": reviewer,
        })
        command_seq = int(event["seq"])
    except Exception as exc:
        warnings.append(f"通道动作已提交，但事件通知失败：{exc}")
    # 动作时间与历史源由 InterlockController 在状态迁移时统一记录。
    # 声光/语音走独立 GPIO，**不在三通道状态机里**：直接查 `channel_state`
    # 会 KeyError（`_channels` 只有 CH1~CH3），而现场表现是「报警按钮点了报错」。
    state_text = ("signal" if binding.is_signal
                  else state.controller.channel_state(binding.channel))
    # 下行发布桥（server 装配时注入）：裁决已通过，把动作转发到设备
    # actions topic。发布失败不能伪装成动作失败——controller.request
    # 已提交并改内存，只记 warning 留给前端与审计。
    publisher = state._action_publisher
    if publisher is not None:
        if command_seq is None:
            warnings.append("通道动作已提交，但事件序号缺失，未向设备下发动作")
        else:
            try:
                publisher({
                    "action": action,
                    "channel": binding.channel.value,
                    "label": binding.label,
                    "state": state_text,
                    "seq": command_seq,
                })
            except Exception as exc:
                warnings.append(f"通道动作已提交，但设备下发失败：{exc}")
    return {
        "action": action,
        "channel": binding.channel.value,
        "label": binding.label,
        "state": state_text,
        "seq": command_seq,
        "warnings": warnings,
    }


def restore_rules_latch_locked(state: AppState) -> None:
    """恢复规则引擎闩锁；持久化文件缺失时（首次启用/旧版本数据）对账孤儿规则源。

    互锁快照/WAL 会把规则触发源（rule_id）原样带过重启。闩锁持久化在线时，
    引擎恢复闩锁并还原 alerted 标志——指标回落后 released 判决照常发出，
    规则源随帧注销。文件缺失时引擎无从配对，这类源永远等不到 released，
    会把通道闩死、人工恢复动作全部被拦（2026-12-05 实测幽灵燃气告警把
    CH1/CH2 闩死），按孤儿注销；规则条件若仍成立，下一帧会重新 trip，
    互锁安全语义不削弱。
    """
    if state._rules_latch_path is None:
        return
    if not state._rules_latch_path.exists():
        state._reconcile_rule_sources_locked()
        return
    try:
        state.runtime.engine.restore(path=str(state._rules_latch_path))
    except Exception as exc:  # noqa: BLE001 - 恢复失败不阻塞启动
        log.warning("规则闩锁状态恢复失败（按无闩锁继续）：%s", exc)


def reconcile_rule_sources_locked(state: AppState) -> None:
    """重启后规则源对账：引擎已不认领的规则触发源按孤儿注销。

    互锁快照/WAL 把规则触发源（rule_id）原样带过重启；规则条件若仍成立，
    下一帧会重新 trip（互锁安全语义不削弱）。但引擎侧已无对应闩锁的源
    永远等不到 released 判决，会把通道闩死、人工恢复动作全部被拦——
    只清这类孤儿。web:*（人工源，人工确认恢复时随路注销）与
    restart_state_unknown（只走带审计的确认入口）不在此列。
    """
    engine = state.runtime.engine
    for channel in RELAY_CHANNELS:
        for source in list(state.controller.active_sources(channel)):
            if source == "restart_state_unknown" or source.startswith("web:"):
                continue
            engine_state = engine.state_store.peek(source)
            if engine_state is not None and engine_state.latched:
                continue
            state.controller.note_recovered(channel, source)
            log.warning("重启对账：注销孤儿规则触发源 %s（通道 %s，引擎无对应闩锁）",
                        source, channel.value)


def acknowledge_restart_unknown(
    state: AppState, channel: str, *, reviewer: str, event_detail: str,
) -> dict[str, Any]:
    """人工确认重启未知状态；只走带 WAL 的确认入口，不用恢复动作绕过。"""
    target = Channel(channel)
    record = state.controller.acknowledge_restart_unknown(
        target, reviewer=reviewer, event_detail=event_detail,
    )
    state_text = state.controller.channel_state(target)
    warnings: list[str] = []
    try:
        state._persist_runtime(sync=True)
    except Exception as exc:
        warnings.append(f"确认已写入 WAL，但运行态快照保存失败：{exc}")
    try:
        state._emit("channel", {
            "action": "acknowledge_restart_unknown",
            "channel": target.value,
            "label": "人工确认重启状态未知",
            "by": reviewer,
            "event_detail": record["event_detail"],
            "state": state_text,
        })
    except Exception as exc:
        warnings.append(f"确认已写入 WAL，但事件通知失败：{exc}")
    return {
        "channel": target.value,
        "state": state_text,
        "sources": state.controller.active_sources(target),
        "acknowledgement": record,
        "warnings": warnings,
    }


def review_channel(state: AppState, channel: str, *, reviewer: str, source: str = "web") -> dict[str, Any]:
    """双通道复核：只登记「有人复核过」，不产生动作。

    `confirm_manual_reset()` 的参数要跟 `{"web","tft"}` 比对，
    所以这里传的是**通道名**，人名记审计。
    """
    reviewers = state.controller.confirm_manual_reset(channel, reviewer=source)
    state._persist_runtime(sync=True)
    return {
        "channel": Channel(channel).value,
        "reviewers": sorted(reviewers),
        "state": state.controller.channel_state(channel),
    }
