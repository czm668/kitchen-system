# -*- coding: utf-8 -*-
"""AiService：多融合 AI 的统一编排与只读审计聚合。

## 它做什么 / 不做什么

做：
- `advise(scenario, facts)`：按 `specs.SCENARIOS` 里的场景规格调
  `guest/llm.py::run_guarded`，产出统一 `AiResult` + 逐次审计；
- `overview()`：只读聚合**八个 AI 场景**（4 新增 + 4 既有）的调用模式、降级次数、
  提示词版本，配成答辩能一屏讲清的"多融合 AI 面板"；
- `runs()`：返回本中枢的场景调用审计（对齐 `004_llm_reports.sql::llm_runs` 列）。

不做：**不持有业务状态、不写业务表、不改任何规则判定**。派单/关阀/门禁/退款
全部由既有规则与权限层裁决，`AiResult` 里也没有 approve/decision/amount 字段。
它是"建议层"，挂在业务链旁边，摘掉它整条业务链照常运行。

命令执行已通过显式窄端口解除对 API 的导入，异常归因与派单事实采集也已改为
只读端口；其余场景的事实采集、审计/事件写入和 T1 撤回台账仍按 `state` 的结构
取值，这部分结构耦合留给后续链路治理，不能把局部解耦误报成 AI 已完全独立。

## 为什么既有四场景只读、不重写

guest 的画像/客服、finance 日报、compliance 日报已经各自落了审计
（`guest._llm_runs` / `finance._ai_runs` / `compliance._runs`）。重跑它们会造成
重复调用、重复扣 token，还可能在日报场景改写当天快照。所以 `overview()` 只做
**只读汇总**，各域怎么算还照旧——这也是"不破坏已验证业务链"的具体落实。
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from typing import TYPE_CHECKING, Any, Callable, Mapping

from ..guest.llm import AiResult, llm_run_row, run_guarded
from .config import load_config, save_config
from .specs import AI_SLOTS, SCENARIOS, SCENARIO_TITLES

if TYPE_CHECKING:
    from ..application.action_ports import (
        Actor,
        DishCommandPort,
        GuestReviewPort,
        TicketCommandPort,
    )
    from .fact_ports import AnomalyFactsPort, DispatchFactsPort

log = logging.getLogger("kitchen.ai")

__all__ = ["AiService", "advise", "anomaly_act", "scene_act", "rollback_t1",
           "ai_overview", "ai_runs", "set_burden_baseline"]

#: overview 覆盖的既有场景（只读各域已有审计，不重新调用模型）。
_LEGACY_SCENARIOS = ("profile", "support", "finance_daily", "compliance_daily")
T1_ROLLBACK_TTL_SEC = 30.0
T2_PREVIEW_CAPACITY = 256


class AiService:
    """统一 AI 建议层；持 provider、定长审计/预览缓冲与受控执行台账。"""

    def __init__(
        self, state, *, provider=None, dispatch_orders=None,
        ticket_commands: TicketCommandPort | None = None,
        guest_reviews: GuestReviewPort | None = None,
        dish_commands: DishCommandPort | None = None,
        anomaly_facts: AnomalyFactsPort | None = None,
        dispatch_facts: DispatchFactsPort | None = None,
    ) -> None:
        self.state = state
        self.anomaly_facts = anomaly_facts
        self.dispatch_facts = dispatch_facts
        self._ticket_commands = ticket_commands
        self.action_executors: dict[str, Callable[..., dict[str, Any]]] = {}
        if dispatch_orders is not None:
            from .actions import dispatch_executor
            self.action_executors["dispatch_item"] = dispatch_executor(dispatch_orders)
        if ticket_commands is not None:
            from .actions import ticket_ack_executor, ticket_close_executor
            self.action_executors["ticket_ack"] = ticket_ack_executor(ticket_commands)
            self.action_executors["ticket_close"] = ticket_close_executor(ticket_commands)
        if guest_reviews is not None:
            from .actions import guest_review_executor
            self.action_executors["guest_review"] = guest_review_executor(guest_reviews)
        if dish_commands is not None:
            from .actions import sold_out_executor
            self.action_executors["sold_out"] = sold_out_executor(dish_commands)
        # provider 由 AppState 注入（与 guest/finance/compliance 同一个实例，
        # 配 key 后八个场景一起切 live）；没给就复用 state 上的，再兜底现造。
        self.provider = provider if provider is not None else getattr(
            state, "llm_provider", None)
        if self.provider is None:
            from ..guest.llm import make_provider
            self.provider = make_provider()
        self._runs: list[dict[str, Any]] = []
        self._executions: dict[str, dict[str, Any]] = {}
        # T2 一次性预览凭证：只存绑定摘要，不复制业务状态。
        self._t2_previews: dict[str, dict[str, Any]] = {}
        self._baseline = _burden_baseline(state)
        self._lock = threading.Lock()

    def gather_anomaly_facts(self, *, points: int = 120) -> dict[str, Any]:
        if self.anomaly_facts is None:
            raise RuntimeError("异常事实端口未装配")
        from .facts import gather_anomaly_facts_from_source
        return gather_anomaly_facts_from_source(self.anomaly_facts, points=points)

    def gather_dispatch_facts(self, *, limit: int = 8) -> dict[str, Any]:
        if self.dispatch_facts is None:
            raise RuntimeError("派单事实端口未装配")
        from .facts import gather_dispatch_facts_from_source
        return gather_dispatch_facts_from_source(self.dispatch_facts, limit=limit)

    def close_ticket(self, ticket_id: str, *, actor: Actor, note: str,
                     source: str) -> dict[str, Any]:
        if self._ticket_commands is None:
            raise RuntimeError("工单命令端口未装配")
        return self._ticket_commands.close(
            ticket_id, actor=actor, note=note, source=source,
        )

    # ------------------------------------------------------------ 建议入口
    def advise(self, scenario: str, facts: Mapping[str, Any]) -> dict[str, Any]:
        """按场景规格出建议。返回 `AiResult.to_dict()` + 展示元数据。

        未知 scenario 抛 `ValueError`——不静默降级成客服回答，那会让调用方
        以为拿到了 anomaly 结论，实际是客诉模板，答非所问还难排查。
        """
        spec = SCENARIOS.get(str(scenario))
        if spec is None:
            raise ValueError(f"未知 AI 场景：{scenario!r}；"
                             f"可用：{', '.join(SCENARIOS)}")
        result: AiResult = run_guarded(self.provider, spec.scenario, facts, spec)
        status = "degraded" if result.degraded_reason else "ok"
        row = llm_run_row(result, status=status)
        with self._lock:
            self._runs.append({
                **row,
                "ts": (self.state.to_datetime().isoformat(timespec="seconds")
                       if self.state is not None else ""),
                "title": SCENARIO_TITLES.get(spec.scenario, spec.scenario),
            })
            del self._runs[:-200]  # 定长，长跑内存有界（口径同 guest 200 条）
        return {
            **result.to_dict(),
            "title": SCENARIO_TITLES.get(spec.scenario, spec.scenario),
            "slot_boundary": AI_SLOTS.get(spec.scenario, "场景最高价签 T0（只读解释）"),
            "advice_only": True,
            **_rag_fields(self, spec.scenario, facts, result),
        }

    def runs(self, limit: int = 50) -> list[dict[str, Any]]:
        cap = max(1, min(200, int(limit)))
        with self._lock:
            return [dict(row) for row in self._runs[-cap:]]

    # ------------------------------------------------------------ 只读聚合
    def _legacy_runs(self) -> dict[str, list[dict[str, Any]]]:
        """从各域已有审计缓冲只读取值，绝不重新触发模型调用。"""
        out: dict[str, list[dict[str, Any]]] = {}
        state = self.state
        if state is None:
            return out
        sources = (
            ("profile", getattr(state, "guest", None), "llm_runs"),
            ("support", getattr(state, "guest", None), "llm_runs"),
            ("finance_daily", getattr(state, "finance", None), "ai_runs"),
            ("compliance_daily", getattr(state, "compliance", None), "runs"),
        )
        for scenario, svc, method in sources:
            if svc is None or not hasattr(svc, method):
                out[scenario] = []
                continue
            try:
                rows = list(getattr(svc, method)() or [])
            except Exception:  # pragma: no cover - 审计聚合失败不该拖垮面板
                log.warning("读取 %s 审计失败", scenario, exc_info=True)
                rows = []
            if scenario in ("profile", "support"):
                rows = [row for row in rows if row.get("scenario") == scenario]
            out[scenario] = rows
        return out

    def overview(self) -> dict[str, Any]:
        """一屏多融合 AI 面板：八个场景的模式、调用数、降级数、边界口径。"""
        legacy = self._legacy_runs()
        all_by_scenario: dict[str, list[dict[str, Any]]] = {
            key: list(rows) for key, rows in legacy.items()}
        for row in self._runs:
            all_by_scenario.setdefault(str(row.get("scenario")), []).append(row)

        scenarios_out: list[dict[str, Any]] = []
        total_calls = total_live = total_rule = total_degraded = 0
        for name in (*SCENARIOS, *_LEGACY_SCENARIOS):
            rows = all_by_scenario.get(name, [])
            live = sum(1 for r in rows if r.get("mode") == "live"
                       or r.get("source") == "llm")
            degraded = sum(1 for r in rows
                           if r.get("status") == "degraded" or r.get("degraded_reason"))
            rule = len(rows) - live
            newest = rows[-1] if rows else {}
            scenarios_out.append({
                "scenario": name,
                "title": SCENARIO_TITLES.get(name, name),
                "slot_boundary": AI_SLOTS.get(name, "场景最高价签 T0（只读解释）"),
                "calls": len(rows), "live": max(0, live),
                "rule": max(0, rule), "degraded": degraded,
                "mode": getattr(newest, "get", lambda *_: "")("mode", "rule"),
                "prompt_version": newest.get("prompt_version", ""),
                "is_new": name in SCENARIOS,
            })
            total_calls += len(rows)
            total_live += max(0, live)
            total_rule += max(0, rule)
            total_degraded += degraded

        provider_state = (self.provider.status() if hasattr(self.provider, "status") else {
            "state": "OFFLINE_RULE" if getattr(self.provider, "mode", "rule") == "rule" else "UNCONFIGURED",
            "is_fault": False})
        return {
            "provider": {
                "mode": getattr(self.provider, "mode", "rule"),
                "model": getattr(self.provider, "model", "rule-engine-v1"),
                **provider_state,
            },
            "scenarios": scenarios_out,
            "totals": {
                "scenario_count": len(scenarios_out),
                "calls": total_calls, "live": total_live,
                "rule": total_rule, "degraded": total_degraded,
            },
            "guardrails": {
                "l1_read_only": True, "l2_price_tags": True,
                "offline_fallback": True, "whitelist_output": True,
                "per_call_audit": True, "privacy_filter": True,
            },
            "note": "L1 只读，L2 按价签裁决；T0/T1 自动，T2 才转人工，T3 不开放。",
        }


# ---------------------------------------------------------------- 模块级便捷函数
#: 这几个状态下的 rule 输出是**设计路径**（离线可用），不是降级。
_DESIGN_OFFLINE_STATES = frozenset({"UNCONFIGURED", "PREFLIGHT", "OFFLINE_RULE"})


def _answer_path(result: AiResult, provider: Any) -> tuple[str, bool]:
    """把「实际走哪条路径」与「是否降级」拆成两个语义（B1）。

    - `mode`：`llm` = 本次由在线模型产出；`rule` = 由本地规则/检索产出。
    - `degraded`：只有「预期用 llm 但失败」（DEGRADED / CIRCUIT_OPEN）才为真。
      UNCONFIGURED / PREFLIGHT 走 RuleProvider 是设计路径，必须为 false；
      纯离线 RuleProvider 同理。在线灰度分流走规则也不属于降级。
    """
    mode = "llm" if result.mode == "live" else "rule"
    state = ""
    status = getattr(provider, "status", None)
    if callable(status):
        try:
            state = str((status() or {}).get("state") or "")
        except Exception:  # pragma: no cover - 诊断接口异常不能拖垮回答
            state = ""
    expected_llm = getattr(provider, "mode", "rule") == "live"
    failed = result.mode != "live" and bool(result.degraded_reason)
    degraded = expected_llm and failed and state not in _DESIGN_OFFLINE_STATES
    return mode, degraded


def _rag_fields(svc: AiService, scenario: str,
                facts: Mapping[str, Any], result: AiResult) -> dict[str, Any]:
    """合规问答的引用契约与离线降级（A3/A4/A6/B1）。

    - 有命中：结论句只复述 `citations` 里的原文，模型自由文本不进入事实层；
    - 无命中：明确“知识库无依据”，清空可执行方案，绝不给出无依据结论；
    - provider 不可用：答案来自本地检索 + 模板，显式标 `degraded`；
    - 正常离线（UNCONFIGURED / PREFLIGHT / RuleProvider）不标降级。
    """
    if scenario != "compliance_qa":
        return {}
    from .rag import answer_compliance_question, record_hits
    question = str(facts.get("question") or "")
    rag = answer_compliance_question(question)
    record_hits(svc.state, question, rag)
    answer_mode, degraded = _answer_path(result, svc.provider)
    fields: dict[str, Any] = {
        "citations": rag["citations"],
        "grounded": rag["grounded"],
        # 回答层统一用 llm/rule 表达实际路径；其余场景沿用 AiResult 的 live/rule。
        "mode": answer_mode,
        "answer_mode": rag["answer_mode"],
        "degraded": degraded,
        "summary": rag["summary"],
        "reply": rag["reply"],
    }
    if not rag["grounded"]:
        # 无依据不得输出结论句，也不让模型/规则绕过引用去执行动作。
        fields["proposal"] = {}
    return fields


def advise(state, scenario: str, facts: Mapping[str, Any]) -> dict[str, Any]:
    """给路由用的薄封装：从 state 取（或建）AiService 再调 advise。"""
    return _service(state).advise(scenario, facts)


def anomaly_act(state, *, actor: str = "ai", points: int = 120,
                session: Any = None, confirmed: bool = False,
                **kwargs: Any) -> dict[str, Any]:
    """兼容入口；唯一裁决仍在 scene_act/L2，不再绕价签执行兜底方案。"""
    return scene_act(state, "anomaly_explain", actor=actor, points=points,
                     session=session, confirmed=confirmed, **kwargs)


def _scene_context(scenario: str, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """只绑定会影响取数/方案的场景参数；无关 body 字段不得使确认失效。"""
    if scenario == "anomaly_explain":
        return {"points": int(kwargs.get("points") or 120)}
    if scenario == "dispatch_hint":
        return {"limit": int(kwargs.get("limit") or 8)}
    if scenario == "compliance_qa":
        return {"question": str(kwargs.get("question") or "")}
    return {"station_id": kwargs.get("station_id")}


def _confirmation_identity(actor: str, session: Any) -> dict[str, str]:
    return {
        "actor": str(actor or ""),
        "subject": str(getattr(session, "subject", "") or ""),
        "role": str(getattr(session, "role", "") or ""),
    }


def _proposal_digest(proposal: Mapping[str, Any]) -> str:
    from .events import proposal_digest
    return proposal_digest(proposal)


def _t2_facts_digest(scenario: str, facts: Mapping[str, Any]) -> str:
    """绑定确认所需的稳定事实；剔除随时间自然变化的派生分与展示文案。"""
    bound = {key: value for key, value in facts.items()
             if key not in {"evidence", "note"}}
    if scenario == "dispatch_hint":
        for field in ("queue", "dispatch_candidates"):
            rows = []
            for row in bound.get(field) or []:
                if isinstance(row, Mapping):
                    row = {key: value for key, value in row.items()
                           if key not in {"minutes_to_due", "urgency_score"}}
                rows.append(row)
            rows.sort(key=lambda row: (
                str(row.get("item_id") or "") if isinstance(row, Mapping) else "",
                str(row.get("station_id") or "") if isinstance(row, Mapping) else "",
            ))
            bound[field] = rows
    return _proposal_digest(bound)


def _register_t2_preview(state, scenario: str, actor: str, session: Any,
                         context: Mapping[str, Any], facts: Mapping[str, Any],
                         proposal: Mapping[str, Any]) -> str:
    svc = _service(state)
    token = uuid.uuid4().hex
    record = {
        "preview_token": token,
        "scenario": scenario,
        "identity": _confirmation_identity(actor, session),
        "context": dict(context),
        "proposal_digest": _proposal_digest(proposal),
        "facts_digest": _t2_facts_digest(scenario, facts),
    }
    with svc._lock:
        svc._t2_previews[token] = record
        while len(svc._t2_previews) > T2_PREVIEW_CAPACITY:
            svc._t2_previews.pop(next(iter(svc._t2_previews)))
    return token


def _claim_t2_preview(state, scenario: str, actor: str, session: Any,
                      context: Mapping[str, Any], *, required: bool,
                      preview_token: Any = None,
                      proposal_digest: Any = None) -> dict[str, Any] | None:
    """原子领取匹配预览；显式令牌优先，旧 HTTP 路由则按身份/上下文取最新一条。"""
    svc = _service(state)
    token = str(preview_token or "").strip()
    expected_digest = str(proposal_digest or "").strip()
    identity = _confirmation_identity(actor, session)
    with svc._lock:
        record = svc._t2_previews.get(token) if token else None
        if record is None and not token:
            for key in reversed(tuple(svc._t2_previews)):
                candidate = svc._t2_previews[key]
                if (candidate.get("scenario") == scenario
                        and candidate.get("identity") == identity
                        and candidate.get("context") == dict(context)
                        and (not expected_digest
                             or candidate.get("proposal_digest") == expected_digest)):
                    record = candidate
                    break
        if record is None:
            if required or token or expected_digest:
                raise ValueError("确认凭证或上下文不匹配，请重新预览")
            return None
        if (record.get("scenario") != scenario
                or record.get("identity") != identity
                or record.get("context") != dict(context)):
            raise ValueError("确认凭证或上下文不匹配，请重新预览")
        if expected_digest and record.get("proposal_digest") != expected_digest:
            raise ValueError("确认凭证或上下文不匹配，请重新预览")
        svc._t2_previews.pop(record["preview_token"], None)
        return record


def scene_act(state, scenario: str, *, actor: str = "ai", session: Any = None,
              confirmed: bool = False, **kwargs: Any) -> dict[str, Any]:
    """真实取数 → L1 判断 → L2 价签裁决 → 受控执行；空结果只归档。"""
    from .actions import execute_actions, validate_actions
    from .facts import (gather_compliance_facts, gather_violation_facts)
    from .policy import decide_policy
    from .specs import SCENARIO_ACTIONS, SCENARIOS

    spec = SCENARIOS.get(str(scenario))
    if spec is None:
        raise ValueError(f"未知 AI 场景：{scenario!r}")
    svc = _service(state)
    allowed = set(SCENARIO_ACTIONS.get(scenario) or ())
    if scenario == "anomaly_explain":
        facts = svc.gather_anomaly_facts(points=int(kwargs.get("points") or 120))
    elif scenario == "dispatch_hint":
        facts = svc.gather_dispatch_facts(limit=int(kwargs.get("limit") or 8))
    elif scenario == "compliance_qa":
        facts = gather_compliance_facts(state, question=str(kwargs.get("question") or ""))
    else:
        facts = gather_violation_facts(state, station_id=kwargs.get("station_id"))

    advice = svc.advise(scenario, facts)
    proposal = advice.get("proposal") or {}
    digest = _proposal_digest(proposal) if proposal else ""
    context = _scene_context(scenario, kwargs)
    # 显式配置开关：打开后 T2 由系统自动确认执行（非真人），默认关闭保持红线。
    auto_confirm_t2 = bool(getattr(svc.provider, "auto_confirm_t2", False))
    # 人工复核模式（默认关）：打开后 T2 软件动作退回人工确认。
    require_human_t2 = bool(getattr(svc.provider, "require_human_t2", False))
    # 先按“未确认”判断本次是否触达 T2；T1 直接调用仍保持原有自动执行语义。
    policy = decide_policy(scenario, advice, proposal, facts, confirmed=False,
                           session_role=str(getattr(session, "role", "")),
                           auto_confirm_t2=auto_confirm_t2,
                           require_human_t2=require_human_t2)
    preview_token = ""
    confirmation = None
    if confirmed:
        confirmation = _claim_t2_preview(
            state, scenario, actor, session, context,
            required=policy["policy_decision"] == "NEED_HUMAN",
            preview_token=kwargs.get("preview_token") or kwargs.get("confirmation_token"),
            proposal_digest=kwargs.get("proposal_digest"),
        )
        if confirmation is not None:
            if confirmation.get("proposal_digest") != digest:
                raise ValueError("AI 提案已变化，请重新预览后再确认")
            if confirmation.get("facts_digest") != _t2_facts_digest(scenario, facts):
                raise ValueError("确认依据已变化，请重新预览后再确认")
            preview_token = str(confirmation.get("preview_token") or "")
        policy = decide_policy(scenario, advice, proposal, facts, confirmed=True,
                               session_role=str(getattr(session, "role", "")),
                               auto_confirm_t2=auto_confirm_t2,
                               require_human_t2=require_human_t2)

    decision = policy["policy_decision"]
    # T2 现在默认自动执行（软件动作，可人工纠正）；标记来源为策略自动放行，
    # 而非“突破红线”。物理/不可逆动作仍被白名单挡在注册表外。
    auto_confirmed_t2 = bool(policy.get("auto_confirmed_t2"))
    auto_by_policy = bool(policy.get("auto_executed_by_policy"))
    if decision == "SILENT_ARCHIVE":
        execution = _empty_execution("silent_archive", decision, policy)
    elif decision == "DENY":
        execution = _empty_execution("rejected", decision, policy)
    else:
        ok, errors = validate_actions(proposal, facts, allowed=allowed)
        if not ok:
            execution = _empty_execution("rejected", "DENY", policy)
            execution["errors"] = errors
            execution["rejected_reasons"] = errors
        elif decision == "NEED_HUMAN":
            preview_token = _register_t2_preview(
                state, scenario, actor, session, context, facts, proposal)
            execution = _empty_execution("pending_confirmation", decision, policy)
            execution.update(pending_confirmation=True, proposal=proposal,
                             preview_token=preview_token, proposal_digest=digest)
        else:
            audit_name = (f"ai.{scenario}_auto_execute" if auto_by_policy
                          else f"ai.{scenario}_execute")
            execution = execute_actions(
                state, proposal, facts, actor=actor, session=session,
                allowed=allowed, executors=svc.action_executors,
                audit_action=audit_name)
            execution.update(policy_decision=decision, price_tag=policy["price_tag"],
                             policy_reason=policy["reason"], fallback_used=False)
            if auto_by_policy:
                # 审计可追溯：软件动作由策略自动放行（非真人、非红线突破）。
                execution.update(auto_executed_by_policy=True,
                                 auto_confirmed_t2=auto_confirmed_t2,
                                 manual_confirmed=False,
                                 confirmation_source="auto_policy")
            if confirmation is not None:
                execution.update(preview_token=preview_token, proposal_digest=digest)
            if policy["price_tag"] == "T1" and execution.get("succeeded"):
                execution.update(_register_t1(state, scenario, proposal, execution, policy))
    if scenario == "anomaly_explain" and execution.get("attempted"):
        # 旧审计查询仍按此动作名过滤；实体只执行一次，别名不重复写业务。
        # 只带窄端口的测试替身没有 audit 组件，审计是增强而非执行的前提。
        audit = getattr(state, "audit", None)
        if audit is not None and hasattr(audit, "record"):
            audit.record(actor=actor or "ai",
                         role=str(getattr(session, "role", "ai") or "ai"),
                         action="ai.anomaly_execute",
                         target=", ".join(execution.get("tickets") or []),
                         after={"actions": execution.get("actions") or []},
                         source="ai_hint")
    occurred_at = state.to_datetime().isoformat(timespec="seconds")
    result = {
        "advice": advice, "execution": execution,
        "evidence": facts.get("evidence") or [],
        "facts_digest": _facts_digest(facts),
        "frontline": _frontline(state, advice, execution, facts),
        "occurred_at": occurred_at,
        "zero_click_closed": decision in ("ALLOW", "SILENT_ARCHIVE"),
    }
    if digest:
        result["proposal_digest"] = digest
    if preview_token:
        result["preview_token"] = preview_token
    if auto_by_policy:
        result["auto_executed_by_policy"] = True
    if auto_confirmed_t2:
        result["auto_confirmed_t2"] = True
    execution["manual_confirmed"] = bool(confirmed) and not auto_by_policy
    _record_event(state, scenario=scenario, advice=advice, proposal=proposal,
                  execution=execution, actor=actor, occurred_at=occurred_at,
                  price_tag=policy["price_tag"], pending_delta=_pending_delta(execution),
                  event_uid=execution.get("execution_id"))
    return result


def _empty_execution(status: str, decision: str, policy: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "executed": False, "verified": decision != "DENY", "errors": [],
        "actions": [], "tickets": [], "assigned": [], "attempted": 0,
        "succeeded": 0, "status": status, "noop": 0, "blocked": 0, "failed": 0,
        "policy_decision": decision, "price_tag": policy["price_tag"],
        "policy_reason": policy["reason"], "pending_confirmation": False,
    }


def _register_t1(state, scenario: str, proposal: Mapping[str, Any],
                 execution: Mapping[str, Any], policy: Mapping[str, Any]) -> dict[str, Any]:
    key = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
    created = state.to_datetime()
    expires_at = created.timestamp() + T1_ROLLBACK_TTL_SEC
    svc = _service(state)
    with svc._lock:
        svc._executions[key] = {
            "scenario": scenario, "proposal": dict(proposal),
            "actions": list(execution.get("actions") or []),
            "created_at": created.timestamp(), "expires_at": expires_at,
            "rolled_back": False,
        }
    execution["execution_id"] = key
    return {
        "rollback_of": key, "rollback_ttl": int(T1_ROLLBACK_TTL_SEC),
        "rollback_expires_at": _iso_epoch(expires_at), "rollback_available": True,
        "idempotency_key": key, "price_tag": "T1",
    }


def _frontline(state, advice: Mapping[str, Any], execution: Mapping[str, Any],
               facts: Mapping[str, Any]) -> dict[str, Any]:
    status = str(execution.get("status") or "")
    done = {
        "silent_archive": "已替你：归档，未建单、未派人、未改状态",
        "pending_confirmation": "需要你定一下：核对依据后确认，尚未写入",
        "rejected": "已替你：拦截无效动作，未建单、未派人、未改状态",
        "blocked": "已替你：拦截越权动作，未改状态",
        "failed": "写入未完成，请展开依据后转人工",
    }.get(status, "已替你：按动作价签完成，30 秒内可撤回" if execution.get("rollback_of")
          else "已替你：完成本次处置")
    series = facts.get("series") or {}
    windows = [float(row.get("window_sec") or 0) for row in series.values()
               if isinstance(row, Mapping)]
    points = [int(row.get("points") or 0) for row in series.values()
              if isinstance(row, Mapping)]
    window = max(windows, default=0.0)
    samples = max(points, default=0)
    tick = float(getattr(getattr(state, "config", None), "tick_interval", 1.0) or 1.0)
    return {
        "judged_at": state.to_datetime().isoformat(timespec="seconds"),
        "done_text": done, "evidence_count": len(facts.get("evidence") or []),
        "window_sec": window, "sampling_interval_sec": tick,
        "sample_count": samples, "click_count": 0,
    }


def rollback_t1(state, execution_id: str, *, session: Any) -> dict[str, Any]:
    """撤本轮 T1；执行 ID 定位服务端回执，过期/重放/非本单均不写。"""
    key = str(execution_id or "").strip()
    svc = _service(state)
    with svc._lock:
        record = svc._executions.get(key)
        if record is None:
            raise ValueError("撤回目标不存在")
        if record.get("rolled_back"):
            return {"rolled_back": False, "idempotent": True, "rollback_of": key,
                    "status": "already_rolled_back"}
        if record.get("rolling_back"):
            raise ValueError("撤回正在处理，请查询原事件状态")
        now = state.wall_epoch()
        if now > float(record["expires_at"]):
            raise ValueError("30 秒撤回窗口已结束")
        record["rolling_back"] = True  # 锁内占位，失败时下方恢复，防并发双撤。
    results: list[dict[str, Any]] = []
    try:
        for action in record["actions"]:
            if action.get("result") != "created" or not action.get("order_no"):
                continue
            order_no = str(action["order_no"])
            try:
                tid = int(order_no.rsplit("-", 1)[-1])
            except ValueError:
                raise ValueError(f"工单号不可撤回：{order_no}") from None
            ticket = state.rule_tickets.ticket(tid)
            if ticket is None or ticket.ticket_type != "ai_recommended":
                raise ValueError("只允许撤回本轮 AI 创建的工单")
            out = svc.close_ticket(
                f"rule-{tid}", actor=session,
                note=f"AI T1 撤回 rollback_of={key}", source="ai_rollback",
            )
            results.append({"order_no": order_no, "result": "closed",
                            "state": out["ticket"]["state"]})
        entry = state.audit.record(
            actor=session.subject, role=session.role, action="ai.t1_rollback",
            target=key, after={"actions": results, "rollback_of": key},
            source="ai_rollback")
    except Exception:
        with svc._lock:
            record["rolling_back"] = False
        raise
    with svc._lock:
        record["rolling_back"] = False
        record["rolled_back"] = True
    from .events import list_events, record_event
    original = next((row for row in list_events(state, limit=2000)
                     if row.get("rollback_of") == key and row["result_enum"] != "rolled_back"),
                    None)
    if original is not None:
        record_event(state, {
            **original, "result_enum": "rolled_back", "auto_executed": False,
            "human_intervention": True,
            "pending_delta": int(original.get("pending_delta") or 0) - len(results),
            "audit_id": str(getattr(entry, "id", "")),
            "updated_at": state.to_datetime(),
            "detail": {**original.get("detail", {}), "rollback_source": "ai_rollback"},
        })
    return {"rolled_back": True, "idempotent": False, "rollback_of": key,
            "actions": results, "audit_id": str(getattr(entry, "id", "")),
            "source": "ai_rollback", "status": "rolled_back"}


def _iso_epoch(value: float) -> str:
    from datetime import datetime
    from ..domain import CST
    return datetime.fromtimestamp(value, CST).isoformat(timespec="seconds")


def _baseline_path(state):
    path = config_path_for_state(state)
    return None if path is None else path.with_name("ai_burden_baseline.json")


def _burden_baseline(state) -> dict[str, Any]:
    """只接受显式录入的班次观察；开单数与演示默认值不得冒充实测基线。"""
    saved = load_config(_baseline_path(state))
    return dict(saved) if saved.get("baseline_kind") == "observed_shift" else {}


def set_burden_baseline(state, payload: Mapping[str, Any], *, actor: str) -> dict[str, Any]:
    """保存上线前同口径班次观察；无真实观察须保持未测量，而非填演示值。"""
    fields = ("staff_count", "human_interventions", "proposals", "open_tickets")
    if not isinstance(payload, Mapping) or any(field not in payload for field in fields):
        raise ValueError("基线须含 staff_count、human_interventions、proposals、open_tickets")
    if any(isinstance(payload[field], bool) for field in fields):
        raise ValueError("基线人数与计数必须是整数")
    try:
        baseline = {field: int(payload[field]) for field in fields}
    except (TypeError, ValueError):
        raise ValueError("基线人数与计数必须是整数") from None
    if any(str(payload[field]).strip() != str(baseline[field]) for field in fields):
        raise ValueError("基线人数与计数不得为小数")
    if baseline["staff_count"] < 1:
        raise ValueError("当班人数须至少为 1")
    if any(baseline[field] < 0 for field in fields[1:]):
        raise ValueError("基线计数不得为负")
    if baseline["proposals"] < 1 or baseline["human_interventions"] > baseline["proposals"]:
        raise ValueError("介入数须介于 0 与观察提案数之间，提案数须大于 0")
    observed_at = str(payload.get("observed_at") or "").strip()
    shift_id = str(payload.get("shift_id") or "").strip()[:64]
    if not observed_at or not shift_id:
        raise ValueError("真实观察须含 observed_at 与 shift_id")
    from datetime import datetime
    try:
        moment = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            raise ValueError("observed_at 须带时区")
        observed_at = moment.isoformat(timespec="seconds")
    except ValueError:
        raise ValueError("observed_at 须为 ISO 8601 时刻") from None
    baseline.update(baseline_kind="observed_shift", shift_id=shift_id,
                    observed_at=observed_at,
                    human_intervention_rate=baseline["human_interventions"] / baseline["proposals"],
                    recorded_by=str(actor or "")[:64])
    path = _baseline_path(state)
    if path is not None:
        save_config(path, baseline)
    state.ai_burden_baseline = dict(baseline)
    return dict(baseline)


def _pending_delta(execution: Mapping[str, Any]) -> int:
    """新增未闭环工单才计人的待办；撤回后由同事件负数抵消。"""
    created = sum(1 for row in execution.get("actions") or []
                  if row.get("result") == "created")
    closed = sum(1 for row in execution.get("actions") or []
                 if row.get("result") == "closed")
    return created - closed


def _record_event(state, **payload: Any) -> dict[str, Any]:
    """内存看板 + SQL 双写；旁路失败不阻断既有业务回执。"""
    try:
        from .events import event_from_receipt, record_event
        return record_event(state, event_from_receipt(**payload))
    except Exception:
        log.warning("AI 事件并账失败", exc_info=True)
        return {}


def _facts_digest(facts: Mapping[str, Any]) -> dict[str, Any]:
    """前端可展示的取数摘要，不含隐私字段。"""
    return {
        "source": facts.get("source"),
        "series": facts.get("series") or {},
        "queue": facts.get("queue") or [],
        "candidates": facts.get("dispatch_candidates") or [],
        "items": facts.get("items") or [],
        "date": facts.get("date") or "",
        "overall": facts.get("overall") or "",
        "tickets": facts.get("tickets") or [],
        "on_duty": facts.get("on_duty") or [],
        "question": facts.get("question") or "",
    }


def ai_overview(state) -> dict[str, Any]:
    return _service(state).overview()


def ai_runs(state, limit: int = 50) -> dict[str, Any]:
    svc = _service(state)
    runs = svc.runs(limit)
    return {"total": len(runs), "runs": runs,
            "provider": {"mode": getattr(svc.provider, "mode", "rule"),
                         "model": getattr(svc.provider, "model", "rule-engine-v1")}}


def burden(state, *, auto_rollback: bool = False) -> dict[str, Any]:
    """人力红线只读聚合；只有显式 `auto_rollback=True` 才触发配置回滚。"""
    from .events import enforce_red_line
    svc = _service(state)

    def _rollback(_context):
        from .config import rollback_config
        return rollback_config(state.llm_provider, config_path_for_state(state))

    baseline = getattr(state, "ai_burden_baseline", None)
    if not isinstance(baseline, Mapping) or baseline.get("baseline_kind") != "observed_shift":
        baseline = svc._baseline
    staff_count = int(baseline.get("staff_count") or
                      len(getattr(state.duty, "on_duty", lambda: ())()) or 1)
    out = enforce_red_line(state, baseline=baseline, staff_count=staff_count,
                           auto_rollback=auto_rollback,
                           rollback_hook=_rollback, actor="system")
    out.update(baseline_kind="observed_shift" if baseline else "unmeasured",
               baseline=dict(baseline),
               baseline_evidence_required="真实当班观察，禁止演示值推断减负")
    return out


def config_path_for_state(state):
    from .config import config_path
    return config_path(getattr(getattr(state, "config", None), "var_dir", None))


def _service(state) -> AiService:
    """挂在 state 上复用，避免每个请求都新建一个实例丢审计。"""
    existing = getattr(state, "ai", None)
    if isinstance(existing, AiService):
        return existing
    svc = AiService(
        state,
        anomaly_facts=getattr(state, "anomaly_facts", None),
        dispatch_facts=getattr(state, "dispatch_facts", None),
    )
    try:
        state.ai = svc
    except Exception:  # pragma: no cover - 只读对象没法挂属性时也能工作
        pass
    return svc
