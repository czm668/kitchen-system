# -*- coding: utf-8 -*-
"""L2 确定性策略引擎——AI 提议能不能写、谁来写、写什么价签的**唯一裁判**。

设计判据（见 `05_系统记录/20261125_AI重构D1-D14任务清单交接.md`）：
「AI 的价值 = 人的待办减少量」。所以 L1（LLM）只读，L2 按**动作价签**裁决。

**红线定义（2026-12-01 收窄）**：只有「影响物理世界 / 不可逆 / 可能造成事故」
的动作才是红线——关阀、断电、恢复供电、退款、结算、改阈值。这类动作
**不登记进 ACTION_REGISTRY**，任何输入下都 DENY，模型无裁决权。
派单/催菜/指派/关单/客诉初审/沽清/建整改单都是**纯软件状态变更**，不碰物理
世界、可由人在看板/台账直接纠正，不构成事故风险，因此默认自动执行。

| price_tag | 语义 | 默认决策 |
|---|---|---|
| T0 | 解释/归档/审计，不写业务表 | ALLOW |
| T1 | 可逆写入（建整改单，30s 可撤） | ALLOW（带撤回窗口） |
| T2 | 软件状态变更、可人工纠正（派单/催菜/指派/关单/客诉初审/沽清） | ALLOW（自动执行；无假撤回） |
| T3 | 物理/不可逆/致事故（关阀/断电/退款/结算/改阈值） | DENY（不登记进 ACTION_REGISTRY） |

特殊分支：
- 规则判「其他」/「无异常」或 proposal 为空：直接 `SILENT_ARCHIVE`，
  不进执行层、不建单（消灭 WO-RL-0002 式负价值工单）。
- 未知场景 / proposal 不在白名单 / 任何未登记价签：`DENY`。

本模块**纯函数**：不读 state、不写库、不调 LLM、不依赖时间源——
所有事实由调用方传入，方便单测与回放。
"""
from __future__ import annotations

from typing import Any, Mapping

from .actions import ACTION_REGISTRY
from .specs import SCENARIO_ACTIONS

__all__ = ["decide_policy", "PRICE_TAGS", "ALLOW", "NEED_HUMAN", "DENY", "SILENT_ARCHIVE"]

ALLOW = "ALLOW"
NEED_HUMAN = "NEED_HUMAN"
DENY = "DENY"
SILENT_ARCHIVE = "SILENT_ARCHIVE"

#: 价签字符串常量（与 ACTION_REGISTRY.price_tag 对齐）。
PRICE_TAGS = ("T0", "T1", "T2", "T3")

#: 价签语义默认值（无 confirmed 时）。
#: T2 默认 ALLOW：注册表内 T2 全是软件状态变更，不构成物理事故风险。
#: 真正红线 T3 根本不在 ACTION_REGISTRY，走到这里前的白名单校验已 DENY。
_DEFAULT_DECISION = {
    "T0": ALLOW,
    "T1": ALLOW,
    "T2": ALLOW,
    "T3": DENY,
}

#: 「无异常/其他/无可执行」分类——LLM 或规则输出这些 category 时不进执行层。
#: 由 L2 判定，模型再怎么劝都不放行。
_ARCHIVE_CATEGORIES = {"其他", "无异常", "正常", "无需处理", "维持排队"}


def _scenario_max_price_tag(scenario: str) -> str:
    """本场景白名单内最高（最贵）价签——用于 UI 文案与策略兜底。"""
    kinds = SCENARIO_ACTIONS.get(scenario) or ()
    tags = [ACTION_REGISTRY[k].price_tag for k in kinds if k in ACTION_REGISTRY]
    order = {"T0": 0, "T1": 1, "T2": 2, "T3": 3}
    if not tags:
        return "T0"
    return max(tags, key=lambda t: order.get(t, 0))


def decide_policy(
    scenario: str,
    advice: Mapping[str, Any] | None,
    proposal: Mapping[str, Any] | None,
    facts: Mapping[str, Any] | None,
    confirmed: bool = False,
    session_role: str = "",
    auto_confirm_t2: bool = False,
    require_human_t2: bool = False,
) -> dict[str, Any]:
    """L2 唯一裁决入口。返回字段：

    - `policy_decision`：L2 的 ALLOW / NEED_HUMAN / DENY / SILENT_ARCHIVE（非 L1 输出）
    - `reason`：中文一句话原因（给前端/审计）
    - `price_tag`：本方案实际触发的最高价签（T0/T1/T2/T3）
    - `scenario_max_price_tag`：本场景天花板价签（用于展示）
    - `actions`：核验后允许执行的动作类型列表（SILENT_ARCHIVE/DENY 时为空）
    - `rollback_ttl_s`：T1 自动动作的撤回窗口（秒），其他价签为 0
    - `proposal_digest`：给 T1 撤回通道做幂等键的 hash（仅 ALLOW+T1 时非空）
    """
    scenario = str(scenario or "")
    scene_max = _scenario_max_price_tag(scenario)
    base = {
        "policy_decision": DENY,
        "reason": "",
        "price_tag": "T0",
        "scenario_max_price_tag": scene_max,
        "actions": [],
        "rollback_ttl_s": 0,
        "proposal_digest": "",
    }

    if scenario not in SCENARIO_ACTIONS:
        return {**base, "reason": f"未知场景：{scenario}"}

    category = str((advice or {}).get("category") or "").strip()
    if category in _ARCHIVE_CATEGORIES:
        return {**base,
                "policy_decision": SILENT_ARCHIVE,
                "reason": f"规则判「{category}」，静默归档不建单"}

    if not isinstance(proposal, Mapping) or not proposal:
        return {**base,
                "policy_decision": SILENT_ARCHIVE,
                "reason": "方案为空，静默归档"}

    actions = proposal.get("actions") or []
    if not isinstance(actions, (list, tuple)) or not actions:
        return {**base,
                "policy_decision": SILENT_ARCHIVE,
                "reason": "无可执行动作，静默归档"}

    allowed = set(SCENARIO_ACTIONS.get(scenario) or ())
    order = {"T0": 0, "T1": 1, "T2": 2, "T3": 3}
    peak = "T0"
    accepted: list[str] = []
    for a in actions:
        if not isinstance(a, Mapping):
            return {**base, "reason": "动作不是对象"}
        kind = str(a.get("type") or "")
        spec = ACTION_REGISTRY.get(kind)
        if spec is None:
            return {**base, "reason": f"动作未登记（T3 不开放）：{kind}"}
        if kind not in allowed:
            return {**base,
                    "reason": f"动作不在本场景白名单：{scenario}/{kind}"}
        if order.get(spec.price_tag, 99) > order.get(peak, 0):
            peak = spec.price_tag
        accepted.append(kind)

    decision = _DEFAULT_DECISION.get(peak, DENY)
    # 人工复核模式：显式打开 require_human_t2 时，软件 T2 退回人工确认。
    # 默认关闭 = T2 自动执行；这只影响软件动作，物理红线动作永远 DENY。
    if peak == "T2" and require_human_t2 and not confirmed:
        decision = NEED_HUMAN
    if decision == NEED_HUMAN and (confirmed or auto_confirm_t2):
        # 兼容旧路径：若将来某价签仍标 NEED_HUMAN，真人确认或显式开关可放行。
        # 默认 T2 已 ALLOW，此分支当前不触发。
        decision = ALLOW

    # 自动执行的软件动作统一标记 auto_executed_by_policy，便于审计追溯；
    # 不等同于物理动作——T3 从不进注册表，这里绝不可能是红线动作。
    auto_sw = decision == ALLOW and peak in ("T0", "T1", "T2") and not confirmed
    out = {**base,
           "policy_decision": decision,
           "price_tag": peak,
           "actions": accepted,
           "auto_confirmed_t2": bool(auto_sw and peak == "T2"),
           "auto_executed_by_policy": bool(auto_sw)}
    if peak == "T1" and decision == ALLOW:
        out["rollback_ttl_s"] = 30
        out["proposal_digest"] = _digest_proposal(proposal)
    if decision == NEED_HUMAN:
        out["reason"] = f"最高价签 {peak}，须人工确认后执行"
    elif decision == ALLOW and peak == "T2":
        out["reason"] = "软件状态变更、可人工纠正，自动执行（物理红线动作不在动作表内）"
    elif decision == ALLOW:
        out["reason"] = (f"最高价签 {peak} 自动执行" +
                         ("，30s 内可撤回" if peak == "T1" else ""))
    else:
        out["reason"] = f"价签 {peak} 不开放自动执行（物理/不可逆动作）"
    return out


def _digest_proposal(proposal: Mapping[str, Any]) -> str:
    """T1 撤回通道用的幂等键：稳定 hash（actions 顺序敏感，与 LLM 输出对齐）。"""
    import hashlib
    import json

    try:
        blob = json.dumps(proposal, sort_keys=True, ensure_ascii=False,
                          separators=(",", ":"))
    except Exception:
        return ""
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]
