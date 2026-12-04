# -*- coding: utf-8 -*-
"""AI 处置方案的**核验与执行**层——"AI 不是嘴炮"的落点。

`run_guarded` 产出的 `proposal` 只是提议：这里先核验它引用的每条证据、
每个人、每个指标是否真的存在于本次 facts 中，核验通过才经**既有受控通道**
执行。AI 拿不到关阀/断电/退款等终局入口，动作白名单之外一律拒绝。

## 动作价签（T0 / T1 / T2 / T3）

判据是「AI 的价值 = 人的待办减少量」，定价按**动作代价**而不是场景命名：

| 价签 | 含义 | 例子 | 确认要求 |
|---|---|---|---|
| T0 | 解释/归档/审计，不写业务表 | 静默归档、只读解释 | 自动（L2 ALLOW） |
| T1 | 可逆、低风险写入 | 建单（`open_ticket`，撤回=经既有通道关单，可证原状态恢复） | 自动 + 事后 30s 可撤回 |
| T2 | 软件状态变更、可人工在看板直接纠正 | 派单、工单接单/关单、停售菜品、客诉初审、**指派（`assign_ticket`）、催办（`urge_item`）** | 默认自动执行 + 目标域权限；`require_human_t2=true` 时转人工确认 |

> **`assign_ticket` / `urge_item` 为何不是 T1**：二者分别把工单置为
> `acknowledged`、把子项 `urge_count` 累加并落事件，现有受控通道**没有
> unack / unurge 逆操作**——无法证明"原状态恢复"。若仍标 T1，撤回通道只能
> 记 `rolled_back` 假成功。故降为 **T2 审计型**：默认自动执行 + 目标域权限
> （`require_human_t2=true` 时转人工确认），全程 `ai.action_execute` /
> `ai.{scenario}_execute` 审计留痕，**无 30s 自动撤回**。
> 含此类动作的方案 peak=T2，`_register_t1` 不触发，杜绝假撤回。
| T3 | 终局不可逆 | 关阀、恢复供电、退款金额、改阈值 | **不登记**：AI 拿不到入口 |

T3 刻意不在注册表里——AI 再怎么判断都拿不到这些动作的入口。
L2 策略引擎（`ai/policy.py::decide_policy`）按本表裁决 ALLOW/NEED_HUMAN/DENY/
SILENT_ARCHIVE，模型无裁决权。

## 两条铁律

1. **核验不过，零执行**。幻觉方案不会留下任何工单或指派。
2. **执行走既有通道**。建单用 `RuleTicketBoard.open`、派单用应用服务，
   工单/客诉/沽清经组合根注入的窄命令端口调用既有 handler——AI 不直接写库、
   不绕过权限层，摘掉 AI 整条链业务照常运行。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .specs import ANOMALY_ACTIONS

log = logging.getLogger("kitchen.ai.actions")

__all__ = [
    "verify_proposal", "execute_proposal", "execute_with_fallback",
    "ActionSpec", "ACTION_REGISTRY", "validate_actions", "execute_actions",
    "dispatch_executor", "ticket_ack_executor", "ticket_close_executor",
    "guest_review_executor", "sold_out_executor", "AI_TICKET_TYPE",
]

#: AI 建议开的工单类型——与规则告警单分键，避免去重键冲突。
AI_TICKET_TYPE = "ai_recommended"


# ---------------------------------------------------------------- 动作注册表
@dataclass(frozen=True)
class ActionSpec:
    """一个可执行动作的声明：价签、权限、核验器、执行器。

    `verify(action, facts) -> 错误列表`；`execute(state, action, facts, actor, session) -> 结果 dict`。
    执行器只调既有 service / command port，不写库。
    """
    name: str
    price_tag: str  # "T0" | "T1" | "T2"（T3 不登记进注册表）
    permission: str = ""  # T2 需要的目标域权限；T0/T1 空
    verify: Callable[[Mapping[str, Any], Mapping[str, Any]], list[str]] | None = None
    execute: Callable[..., dict[str, Any]] | None = None
    needs_confirm: bool = False  # T2 恒 True


def _err_open_ticket(action: Mapping[str, Any], facts: Mapping[str, Any]) -> list[str]:
    """开单目标必须真实存在：遥测指标 / 合规检查项 / 违规工单工位三者之一。"""
    errors: list[str] = []
    metric = str(action.get("metric") or "")
    series = facts.get("series") or {}
    items = facts.get("items") or []
    tickets = facts.get("tickets") or []
    rule_id = str(action.get("rule_id") or "")
    if series:
        real = bool(series.get(metric))
    elif rule_id.startswith("compliance:"):
        real = any(isinstance(row, Mapping) and str(row.get("key") or "") == metric
                   and str(row.get("state") or "") in ("fail", "warn")
                   for row in items)
    elif rule_id.startswith("vision:"):
        real = any(isinstance(row, Mapping)
                   and str(row.get("station_id") or "") and
                   f"ST{row.get('station_id')}" == metric for row in tickets)
    else:
        real = False
    if not real:
        errors.append(f"开单目标无真实数据：{metric}")
    if not rule_id.strip():
        errors.append("开单缺少规则来源")
    return errors


def _err_staff(action: Mapping[str, Any], facts: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    try:
        sid = int(action.get("staff_id"))
    except (TypeError, ValueError):
        return ["指派工号非数字"]
    on_duty = {int(row.get("staff_id")) for row in (facts.get("on_duty") or [])
               if isinstance(row, Mapping) and row.get("staff_id") is not None}
    if sid not in on_duty:
        errors.append(f"指派对象不在岗：{sid}")
    # 显式 ticket_id 也必须来自 facts；否则模型可以借"指派"之名 ack 任意工单。
    # 旧方案没有 ticket_id，靠 execute_proposal 注入的 _new_ticket_id 指本轮新建单。
    tid = action.get("ticket_id")
    if tid not in (None, ""):
        known = {str(row.get("id") or "") for row in (facts.get("tickets") or [])
                 if isinstance(row, Mapping)}
        if str(tid) not in known:
            errors.append(f"指派工单不在真实台账：{tid}")
    return errors


def _err_item_ref(action: Mapping[str, Any], facts: Mapping[str, Any]) -> list[str]:
    """T1 催办：item_id 必须是本次 facts 队列里的真实子项。"""
    try:
        iid = int(action.get("item_id"))
    except (TypeError, ValueError):
        return ["催办目标必须是数字 item_id"]
    known = {int(row.get("item_id") or -1) for row in (facts.get("queue") or [])
             if isinstance(row, Mapping)}
    return [] if iid in known else [f"催办目标不在当前队列：item#{iid}"]


def _err_item_station(action: Mapping[str, Any], facts: Mapping[str, Any]) -> list[str]:
    """T2 派单：item_id / station_id 必须来自 facts 给出的真实候选集。"""
    errors: list[str] = []
    try:
        iid, sid = int(action.get("item_id")), int(action.get("station_id"))
    except (TypeError, ValueError):
        return ["派单目标必须含数字 item_id 与 station_id"]
    candidates = facts.get("dispatch_candidates") or []
    ok = any(isinstance(row, Mapping) and int(row.get("item_id") or -1) == iid
             and int(row.get("station_id") or -1) == sid for row in candidates)
    if not ok:
        errors.append(f"派单目标不在资质候选集：item#{iid}→ST{sid}")
    return errors


def _err_ticket_ref(action: Mapping[str, Any], facts: Mapping[str, Any]) -> list[str]:
    tid = str(action.get("ticket_id") or "")
    allowed = {str(row.get("id") or "") for row in (facts.get("tickets") or [])
               if isinstance(row, Mapping)}
    return [] if tid in allowed else [f"工单不在真实台账：{tid}"]


def _err_complaint_ref(action: Mapping[str, Any], facts: Mapping[str, Any]) -> list[str]:
    cid = str(action.get("complaint_id") or "")
    allowed = {str(row.get("id") or "") for row in (facts.get("complaints") or [])
               if isinstance(row, Mapping)}
    return [] if cid in allowed else [f"客诉单不在真实台账：{cid}"]


def _err_dish_ref(action: Mapping[str, Any], facts: Mapping[str, Any]) -> list[str]:
    did = str(action.get("dish_id") or "")
    allowed = {str(row.get("id") or "") for row in (facts.get("dishes") or [])
               if isinstance(row, Mapping)}
    return [] if did in allowed else [f"菜品不在真实台账：{did}"]


# ---------------------------------------------------------------- 执行器
def _exec_open_ticket(state, action, facts, actor, session) -> dict[str, Any]:
    board = getattr(state, "rule_tickets", None)
    if board is None:
        return {"type": "open_ticket", "result": "failed", "error": "无工单台账"}
    refs = [str(x) for x in (facts.get("evidence_refs") or [])]
    message = str(action.get("reason") or "")[:200]
    ticket = board.open(
        rule_id=str(action.get("rule_id") or "ai:anomaly"),
        metric=str(action.get("metric") or ""),
        ticket_type=AI_TICKET_TYPE,
        level=int(action.get("level") or 2),
        message=f"[AI 归因] {message}｜依据：{', '.join(refs[:4])}",
    )
    if ticket is None:
        return {"type": "open_ticket", "result": "deduplicated"}
    return {"type": "open_ticket", "result": "created", "order_no": ticket.order_no,
            "_id": int(ticket.id)}


def _exec_assign_ticket(state, action, facts, actor, session) -> dict[str, Any]:
    board = getattr(state, "rule_tickets", None)
    sid = int(action.get("staff_id"))
    tid = action.get("ticket_id")
    if board is None:
        return {"type": "assign_ticket", "result": "failed", "error": "无工单台账"}
    person = next((row for row in (facts.get("on_duty") or [])
                   if int(row.get("staff_id") or -1) == sid), {})
    name = str(person.get("name") or f"#{sid}")
    # 显式 ticket_id 优先（新方案）；旧方案沿用"本轮新建的单"。
    target = int(tid) if tid is not None else action.get("_new_ticket_id")
    if target is None:
        return {"type": "assign_ticket", "result": "skipped_no_ticket"}
    board.ack(int(target), reviewer=f"AI 建议→{name}",
              wall_epoch=state.wall_epoch())
    return {"type": "assign_ticket", "result": "assigned", "staff": name}


def _exec_urge_item(state, action, facts, actor, session) -> dict[str, Any]:
    iid = int(action.get("item_id"))
    state.orders.urge(iid, actor=actor or "ai", now=state.to_datetime())
    return {"type": "urge_item", "result": "urged", "item_id": iid}


def dispatch_executor(dispatch_orders):
    def execute(state, action, facts, actor, session) -> dict[str, Any]:
        from ..application.order_dispatch import DispatchCommand

        iid, sid = int(action.get("item_id")), int(action.get("station_id"))
        _, item = dispatch_orders.dispatch(DispatchCommand(
            item_id=iid,
            station_id=sid,
            actor=str(getattr(session, "subject", "") or actor or "ai"),
            role=str(getattr(session, "role", "") or "ai"),
            channel="web",
            source="ai_hint",
        ))
        return {"type": "dispatch_item", "result": "dispatched",
                "item_id": iid, "station_id": sid, "state": item.state.value}

    return execute


def _exec_dispatch_item(state, action, facts, actor, session) -> dict[str, Any]:
    service = getattr(state, "order_dispatch", None)
    if service is None:
        raise RuntimeError("派单应用服务未装配")
    return dispatch_executor(service)(state, action, facts, actor, session)


def ticket_ack_executor(commands):
    def execute(state, action, facts, actor, session) -> dict[str, Any]:
        tid = str(action.get("ticket_id") or "")
        commands.acknowledge(tid, actor=session, source="ai_hint")
        return {"type": "ticket_ack", "result": "acked", "ticket_id": tid}

    return execute


def ticket_close_executor(commands):
    def execute(state, action, facts, actor, session) -> dict[str, Any]:
        tid = str(action.get("ticket_id") or "")
        commands.close(
            tid, actor=session,
            note=str(action.get("note") or "AI 建议复核后关单"),
            source="ai_hint",
        )
        return {"type": "ticket_close", "result": "closed", "ticket_id": tid}

    return execute


def guest_review_executor(reviews):
    def execute(state, action, facts, actor, session) -> dict[str, Any]:
        cid = str(action.get("complaint_id") or "")
        result = reviews.review(
            cid, actor=session, evidence_ids=action.get("evidence_ids") or [],
            note=str(action.get("note") or "AI 建议核实"),
        )
        return {"type": "guest_review", "result": "reviewed", "complaint_id": cid,
                "state": (result.get("complaint") or {}).get("state")}

    return execute


def sold_out_executor(commands):
    def execute(state, action, facts, actor, session) -> dict[str, Any]:
        did = int(action.get("dish_id"))
        commands.mark_sold_out(did, actor=session, source="ai_hint")
        return {"type": "sold_out", "result": "sold_out", "dish_id": did}

    return execute


def _exec_ticket_ack(state, action, facts, actor, session) -> dict[str, Any]:
    raise RuntimeError("工单命令端口未装配")


def _exec_ticket_close(state, action, facts, actor, session) -> dict[str, Any]:
    raise RuntimeError("工单命令端口未装配")


def _exec_guest_review(state, action, facts, actor, session) -> dict[str, Any]:
    raise RuntimeError("客诉核实端口未装配")


def _exec_sold_out(state, action, facts, actor, session) -> dict[str, Any]:
    raise RuntimeError("沽清命令端口未装配")


#: 回执口径：只有这些 result 才算"真的改了业务状态"。
#: `deduplicated / skipped_no_ticket` 是幂等无写入，`blocked / failed` 是没做成——
#: 以前一律报 executed=True，前端会把"被权限挡住"显示成"已执行"，属于嘴炮回执。
_SUCCEEDED_RESULTS = frozenset({
    "created", "assigned", "urged", "dispatched", "acked", "closed",
    "reviewed", "sold_out",
})
_NOOP_RESULTS = frozenset({"deduplicated", "skipped_no_ticket"})


#: T1：核验通过即执行，30s 内可撤回。T2：必须 manual_confirmed + 目标域权限。
#: T0 是解释/归档（无 ACTION 执行器，由 L2 直接 SILENT_ARCHIVE）；T3 不登记。
ACTION_REGISTRY: dict[str, ActionSpec] = {
    "open_ticket": ActionSpec("open_ticket", "T1", verify=_err_open_ticket,
                              execute=_exec_open_ticket),
    # assign_ticket / urge_item 无安全通用逆操作（无 unack/unurge 受控通道），
    # 不能谎称 30s 可撤回——降为 T2 审计型：默认自动执行 + 目标域权限，
    # require_human_t2=true 时转人工确认。
    "assign_ticket": ActionSpec("assign_ticket", "T2", "ticket.write",
                                _err_staff, _exec_assign_ticket, True),
    "urge_item": ActionSpec("urge_item", "T2", "order.write",
                            _err_item_ref, _exec_urge_item, True),
    "dispatch_item": ActionSpec("dispatch_item", "T2", "order.write",
                                _err_item_station, _exec_dispatch_item, True),
    "ticket_ack": ActionSpec("ticket_ack", "T2", "ticket.write",
                             _err_ticket_ref, _exec_ticket_ack, True),
    "ticket_close": ActionSpec("ticket_close", "T2", "ticket.write",
                               _err_ticket_ref, _exec_ticket_close, True),
    "guest_review": ActionSpec("guest_review", "T2", "guest.review",
                               _err_complaint_ref, _exec_guest_review, True),
    "sold_out": ActionSpec("sold_out", "T2", "recipe.write",
                           _err_dish_ref, _exec_sold_out, True),
}


# ---------------------------------------------------------------- 通用核验
def validate_actions(proposal: Mapping[str, Any] | None,
                     facts: Mapping[str, Any], *,
                     allowed: set[str] | None = None) -> tuple[bool, list[str]]:
    """核验方案：证据引用真实、动作在白名单、每个动作的参数与 facts 一致。"""
    errors: list[str] = []
    if not isinstance(proposal, Mapping) or not proposal:
        return False, ["方案为空"]
    actions = proposal.get("actions") or []
    if not isinstance(actions, (list, tuple)) or not actions:
        return False, ["方案没有可执行动作"]
    if len(actions) > 3:
        return False, ["动作数超过 3"]

    known_evidence = set(facts.get("evidence_ids") or [])
    refs = proposal.get("evidence_refs") or []
    for ref in refs:
        if str(ref) not in known_evidence:
            errors.append(f"证据引用不存在：{ref}")
    if not refs:
        errors.append("方案没有给出任何证据引用")
    facts_with_refs = {**facts, "evidence_refs": [str(x) for x in refs]}

    whitelist = allowed if allowed is not None else set(ACTION_REGISTRY)
    for action in actions:
        if not isinstance(action, Mapping):
            errors.append("动作不是对象")
            continue
        kind = str(action.get("type") or "")
        spec = ACTION_REGISTRY.get(kind)
        if spec is None or kind not in whitelist:
            errors.append(f"动作不在白名单：{kind}")
            continue
        if spec.verify is not None:
            errors.extend(spec.verify(action, facts_with_refs))
    return (not errors), errors


# ---------------------------------------------------------------- 异常兼容接口
def verify_proposal(proposal: Mapping[str, Any] | None,
                    facts: Mapping[str, Any]) -> tuple[bool, list[str]]:
    """异常归因专用核验（保持既有测试与调用签名）。"""
    return validate_actions(proposal, facts, allowed=set(ANOMALY_ACTIONS))


def execute_proposal(state: Any, proposal: Mapping[str, Any],
                     facts: Mapping[str, Any], *, actor: str = "ai",
                     session: Any = None,
                     allowed: set[str] | None = None,
                     executors: Mapping[str, Callable[..., dict[str, Any]]] | None = None,
                     ) -> dict[str, Any]:
    """核验通过后执行方案。返回逐动作结果与业务回执（工单号、指派人）。"""
    ok, errors = validate_actions(proposal, facts, allowed=allowed)
    if not ok:
        return {"executed": False, "verified": False, "errors": errors,
                "actions": [], "tickets": [], "assigned": [],
                "attempted": 0, "succeeded": 0, "status": "rejected",
                "noop": 0, "blocked": 0, "failed": 0}

    refs = [str(x) for x in (proposal.get("evidence_refs") or [])]
    results: list[dict[str, Any]] = []
    tickets: list[str] = []
    assigned: list[str] = []
    new_ticket_id: int | None = None

    for action in proposal.get("actions") or []:
        kind = str(action.get("type") or "")
        spec = ACTION_REGISTRY.get(kind)
        if spec is None:
            continue
        if spec.price_tag == "T2":
            if session is None:
                results.append({"type": kind, "result": "blocked",
                                "error": "T2 价签动作需要真人会话"})
                continue
            from ..application.permissions import PermissionDenied, require

            try:
                require(getattr(session, "role", ""), spec.permission)
            except PermissionDenied as exc:
                results.append({"type": kind, "result": "blocked",
                                "error": f"缺少权限 {spec.permission}"})
                continue
        enriched = dict(action)
        if new_ticket_id is not None:
            enriched["_new_ticket_id"] = new_ticket_id
        executor = (executors or {}).get(kind) or spec.execute
        try:
            out = executor(state, enriched, {**facts, "evidence_refs": refs},
                           actor, session)
        except Exception as exc:  # pragma: no cover - 业务异常不该抛到前端
            log.warning("AI 动作执行失败 type=%s", kind, exc_info=True)
            out = {"type": kind, "result": "failed", "error": str(exc)[:120]}
        results.append(out)
        if out.get("result") == "created" and out.get("order_no"):
            tickets.append(out["order_no"])
            new_ticket_id = out.get("_id")
        if out.get("result") == "assigned":
            assigned.append(out.get("staff") or "")
        out.pop("_id", None)

    succeeded = sum(1 for r in results if r.get("result") in _SUCCEEDED_RESULTS)
    noop = sum(1 for r in results if r.get("result") in _NOOP_RESULTS)
    blocked = sum(1 for r in results if r.get("result") == "blocked")
    failed = sum(1 for r in results if r.get("result") == "failed")
    if succeeded and not (blocked or failed):
        status = "ok"
    elif succeeded:
        status = "partial"
    elif blocked:
        status = "blocked"
    elif failed:
        status = "failed"
    else:
        status = "noop"
    attempted = len(results)

    audit_id = ""
    audit = getattr(state, "audit", None)
    if audit is not None and hasattr(audit, "record"):
        try:
            entry = audit.record(
                actor=str(getattr(session, "subject", None) or actor or "ai"),
                role=str(getattr(session, "role", None) or "ai"),
                action="ai.action_execute", target=", ".join(tickets),
                after={"actions": results, "evidence_refs": refs,
                       "status": status, "succeeded": succeeded},
                source="ai_hint",
            )
            audit_id = str(getattr(entry, "id", ""))
        except Exception:  # pragma: no cover - 审计写失败不回滚已执行的动作
            log.warning("AI 动作审计写入失败", exc_info=True)
    return {
        # executed 现在只表示"确实改了状态"；attempted 保留"跑过执行器"的口径。
        "executed": succeeded > 0, "verified": True, "errors": [],
        "actions": results, "tickets": tickets, "assigned": assigned,
        "audit_id": audit_id, "attempted": attempted, "succeeded": succeeded,
        "noop": noop, "blocked": blocked, "failed": failed, "status": status,
    }


def execute_actions(state: Any, proposal: Mapping[str, Any],
                    facts: Mapping[str, Any], *, actor: str = "ai",
                    session: Any = None, allowed: set[str] | None = None,
                    executors: Mapping[str, Callable[..., dict[str, Any]]] | None = None,
                    audit_action: str = "ai.action_execute") -> dict[str, Any]:
    """通用执行入口（T1+T2）。`execute_proposal` 的别名，保留语义清晰。"""
    out = execute_proposal(state, proposal, facts, actor=actor, session=session,
                           allowed=allowed, executors=executors)
    if audit_action != "ai.action_execute" and out.get("attempted"):
        audit = getattr(state, "audit", None)
        if audit is not None and hasattr(audit, "record"):
            try:
                audit.record(
                    actor=str(getattr(session, "subject", None) or actor or "ai"),
                    role=str(getattr(session, "role", None) or "ai"),
                    action=audit_action, target=", ".join(out.get("tickets") or []),
                    after={"actions": out.get("actions") or []}, source="ai_hint")
            except Exception:  # pragma: no cover
                # 补充审计失败不回滚已落地动作；主审计在 execute_proposal 已写。
                pass
    return out


def execute_with_fallback(state: Any, proposal: Mapping[str, Any] | None,
                          facts: Mapping[str, Any], fallback: Mapping[str, Any],
                          *, actor: str = "ai", session: Any = None,
                          allowed: set[str] | None = None,
                          executors: Mapping[str, Callable[..., dict[str, Any]]] | None = None,
                          ) -> dict[str, Any]:
    """AI 方案核验不过时用离线保守方案执行——闭环不断，但标记降级。"""
    ok, errors = validate_actions(proposal, facts, allowed=allowed)
    if ok:
        out = execute_proposal(state, proposal, facts, actor=actor, session=session,
                               allowed=allowed, executors=executors)
        out["fallback_used"] = False
        return out
    out = execute_proposal(state, fallback, facts, actor=actor, session=session,
                           allowed=allowed, executors=executors)
    out["fallback_used"] = True
    out["rejected_reasons"] = errors
    return out
