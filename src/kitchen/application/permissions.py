# -*- coding: utf-8 -*-
"""与 HTTP、令牌和会话无关的角色权限策略。"""
from __future__ import annotations

__all__ = ["ROLES", "AuthError", "PermissionDenied", "can", "require"]

#: 角色集合（顺序即权限强弱，前端下拉框按这个顺序排）
ROLES: tuple[str, ...] = ("viewer", "operator", "lead", "manager")

#: 权限键 → 允许的角色。**加权限必须在这里登记**，否则默认拒绝。
_PERMISSIONS: dict[str, frozenset[str]] = {
    "state.read": frozenset(ROLES),
    "order.write": frozenset({"operator", "lead", "manager"}),
    "recipe.write": frozenset({"lead", "manager"}),
    "param.write": frozenset({"lead", "manager"}),
    "ticket.write": frozenset({"lead", "manager"}),
    "channel.trip": frozenset({"lead", "manager"}),
    # 复位（恢复类动作）只有 manager；组长的 CH3 一票走 `channel.review`
    "channel.restore": frozenset({"manager"}),
    "channel.review": frozenset({"lead", "manager"}),
    "staff.write": frozenset({"manager"}),
    # A11 客诉审批：核实证据=组长/经理；补偿终审=仅经理。
    # 单人直通（resolve）也仅经理：允许 manager 一人核实+终审，跳过双人复核；
    # 双人复核是否强制由 guest.service.DUAL_REVIEW 开关控制，默认关闭便于演示。
    "guest.review": frozenset({"lead", "manager"}),
    "guest.approve": frozenset({"manager"}),
    "guest.resolve": frozenset({"manager"}),
    # 低分单当日回访：由店长/经理执行（事件文案即"请店长当天回访"），
    # 组长不给——回访要能对顾客给结论，权限对齐终审档。
    "guest.followup": frozenset({"manager"}),
    # A12 经营账：毛利/净利/成本是店内经营数据，只给店长（manager）。
    # 组长、操作员、观察员一律 403——比阈值配置更敏感，宁可收窄。
    "finance.read": frozenset({"manager"}),
    "finance.write": frozenset({"manager"}),
    # A13 合规凭证：组长要拿检查表去现场核缺口，经理要看归档；
    # 观察员/操作员不给（缺口明细属管理信息）。导出同权限，不单独放宽。
    "compliance.read": frozenset({"lead", "manager"}),
    # A28 多融合 AI：面板/审计只读给全员（含观察员，无隐私数据），
    # 建议请求限组长/经理——防止顾客端或脚本刷在线模型调用产生费用。
    "ai.read": frozenset(ROLES),
    "ai.advise": frozenset({"lead", "manager"}),
    # A28 AI 执行：组长及以上可触发"核验后经既有通道执行"；B 层动作还要
    # 过目标域权限（order.write 等）与 confirmed 硬字段两道闸。
    "ai.execute": frozenset({"lead", "manager"}),
    # T1 撤回与 T2 确认分开授权；审计导出仅店长，配置连脱敏串也不向无权限者开放。
    "ai.rollback": frozenset({"lead", "manager"}),
    "ai.confirm_t2": frozenset({"lead", "manager"}),
    "ai.audit.export": frozenset({"manager"}),
    # 云端 AI API 配置含凭据，读写权限只给店长。
    "ai.config": frozenset({"manager"}),
}


class AuthError(ValueError):
    """鉴权失败基类。`status` 供 HTTP 层直接映射。"""

    status = 401


class PermissionDenied(AuthError):
    status = 403


def can(role: str, permission: str) -> bool:
    """角色是否具备某项权限。**未登记的权限一律拒绝**（白名单语义）。"""
    allowed = _PERMISSIONS.get(str(permission))
    if allowed is None:
        return False
    return str(role) in allowed


def require(role: str, permission: str) -> None:
    """不具备权限就抛 `PermissionDenied`，消息里点明角色与权限。"""
    if not can(role, permission):
        raise PermissionDenied(f"角色 {role} 无 {permission} 权限")
