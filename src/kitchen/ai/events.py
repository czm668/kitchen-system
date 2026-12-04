# -*- coding: utf-8 -*-
"""AI 统一事件账、人力负担看板与红线回滚钩子（D11–D14）。

`llm_runs` 记模型怎么被调用，`ai_events` 记这次提议最终对人有什么影响：
策略裁决、动作价签、业务回执、审计号、工单号与撤回都落在同一条事件上。
本模块不编排模型、不执行业务动作；service 在既有链路各时点调 `record_event`，
管理端调 `event_overview`，配置层把真正的版本回滚函数接到 `rollback_hook`。

口径硬约束：
- `llm_calls` 只数真实模型调用，规则命中独立进 `rule_hits`，绝不混成累计调用；
- 看板是六个独立基础数派生五个指标，不拿调用量/审计条数冒充减负；
- 红线只看人均待办增量与人工介入率是否下降；看板读取本身无副作用，
  只有 `enforce_red_line(auto_rollback=True)` 才触发回滚钩子。
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

log = logging.getLogger("kitchen.ai.events")

__all__ = [
    "RESULT_ENUM", "POLICY_DECISIONS", "PRICE_TAGS", "EventLedger",
    "record_event", "list_events", "event_overview", "evaluate_red_line",
    "trigger_rollback", "enforce_red_line", "proposal_digest", "event_from_receipt",
    "burden_overview", "redline_status",
]

#: 终态与中间态共用一列； rejected / rolled_back / degraded 是一等结果，不是 detail 文案。
RESULT_ENUM = frozenset({
    "proposed", "pending_confirmation", "executed", "rejected", "rolled_back",
    "degraded", "failed", "noop", "archived",
})
POLICY_DECISIONS = frozenset({"ALLOW", "NEED_HUMAN", "DENY", "SILENT_ARCHIVE"})
PRICE_TAGS = frozenset({"T0", "T1", "T2", "T3"})
_PROPOSAL_RESULTS = frozenset({
    "proposed", "pending_confirmation", "executed", "rejected", "rolled_back",
    "degraded", "failed", "noop",
})
_COUNT_FIELDS = ("llm_call", "rule_hit", "auto_executed", "human_intervention")
_EVENT_FIELDS = frozenset({
    "event_uid", "scenario", "prompt_version", "proposal_hash", "policy_decision",
    "price_tag", "result_enum", "audit_id", "work_order_id", "actor", "mode",
    "model", "degraded_reason", "rollback_of", "pending_delta", "latency_ms",
    "detail", "created_at", "updated_at", *_COUNT_FIELDS,
})
_LIMITS = {
    "event_uid": 64, "scenario": 32, "prompt_version": 64, "proposal_hash": 64,
    "policy_decision": 24, "price_tag": 8, "result_enum": 24, "audit_id": 64,
    "work_order_id": 64, "actor": 64, "mode": 8, "model": 64,
    "degraded_reason": 64, "rollback_of": 64,
}


def proposal_digest(proposal: Any) -> str:
    """同输入同 hash；键序、中文与空格不影响幂等键。"""
    canonical = json.dumps(proposal, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _prompt_version(value: Any) -> str:
    # D12：act 与只读语义撞车；写账时统一新名，旧 specs 可由根代理后续改名。
    return str(value or "unversioned").replace("v2-act", "proposal-v2")[:64]


def _timestamp(value: Any) -> str:
    if value in (None, ""):
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    if isinstance(value, (int, float)):
        value = datetime.fromtimestamp(value, timezone.utc)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.replace(microsecond=0).isoformat()
    return str(value)


def _bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _int(value: Any, name: str) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须是整数") from None


class EventLedger:
    """线程安全的有界读模型；每次写入同时调用 recorder 的 SQL 写穿通道。"""

    def __init__(self, recorder: Any = None, *, capacity: int = 2000) -> None:
        if capacity < 1:
            raise ValueError("capacity 至少为 1")
        self.recorder = recorder
        self.capacity = int(capacity)
        self._events: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._restore_lock = threading.Lock()
        self._restored = recorder is None

    def _restore(self) -> None:
        """SQL → 有界读模型；同进程至多一次，异常时下次懒加载再试。"""
        recorder = self.recorder
        with self._restore_lock:
            if self._restored or recorder is None or not hasattr(recorder, "list_ai_events"):
                self._restored = True
                return
            rows = recorder.list_ai_events(limit=self.capacity)
            for row in rows:
                # detail 在 SQLite 是 JSON 文本，在 MySQL 可能已由驱动解码。
                if isinstance(row.get("detail"), str):
                    try:
                        row["detail"] = json.loads(row["detail"] or "{}")
                    except (TypeError, ValueError):
                        row["detail"] = {}
                self._merge(row)
            self._restored = True

    def _merge(self, event: Mapping[str, Any]) -> None:
        """恢复专用内存合并：绝不触 SQL，event_uid 仍是幂等键。"""
        row = dict(event)
        row["created_at"] = _timestamp(row.get("created_at"))
        row["updated_at"] = _timestamp(row.get("updated_at") or row["created_at"])
        with self._lock:
            for index, old in enumerate(self._events):
                if old["event_uid"] == row["event_uid"]:
                    self._events[index] = row
                    break
            else:
                self._events.append(row)
                del self._events[:-self.capacity]

    def record(self, event: Mapping[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
        self._restore()
        data = dict(event or {})
        data.update(fields)
        unknown = set(data) - _EVENT_FIELDS - {"proposal"}
        if unknown:
            raise ValueError(f"未知 AI 事件字段：{', '.join(sorted(unknown))}")

        scenario = str(data.get("scenario") or "").strip()
        if not scenario:
            raise ValueError("scenario 不能为空")
        result = str(data.get("result_enum") or "proposed").strip()
        if result not in RESULT_ENUM:
            raise ValueError(f"result_enum 越界：{result!r}")
        policy = str(data.get("policy_decision") or "").upper()
        if policy and policy not in POLICY_DECISIONS:
            raise ValueError(f"policy_decision 越界：{policy!r}")
        price_tag = str(data.get("price_tag") or "").upper()
        if price_tag and price_tag not in PRICE_TAGS:
            raise ValueError(f"price_tag 越界：{price_tag!r}")

        mode = str(data.get("mode") or "")[:8]
        proposal = data.get("proposal")
        proposal_hash = str(data.get("proposal_hash") or "")
        if not proposal_hash and proposal is not None:
            proposal_hash = proposal_digest(proposal)
        llm_call = (_bool(data.get("llm_call")) if data.get("llm_call") is not None
                    else mode == "live")
        rule_hit = (_bool(data.get("rule_hit")) if data.get("rule_hit") is not None
                    else mode == "rule")
        human = (_bool(data.get("human_intervention"))
                 if data.get("human_intervention") is not None
                 else policy == "NEED_HUMAN" or result == "pending_confirmation")
        auto = (_bool(data.get("auto_executed"))
                if data.get("auto_executed") is not None
                else result == "executed" and policy == "ALLOW" and not human)
        created_at = _timestamp(data.get("created_at"))
        row: dict[str, Any] = {
            "event_uid": str(data.get("event_uid") or uuid.uuid4().hex)[:64],
            "scenario": scenario[:32],
            "prompt_version": _prompt_version(data.get("prompt_version")),
            "proposal_hash": proposal_hash[:64],
            "policy_decision": policy,
            "price_tag": price_tag,
            "result_enum": result,
            "audit_id": str(data.get("audit_id") or "")[:64],
            "work_order_id": str(data.get("work_order_id") or "")[:64],
            "actor": str(data.get("actor") or "ai")[:64],
            "mode": mode,
            "model": str(data.get("model") or "")[:64],
            "degraded_reason": str(data.get("degraded_reason") or "")[:64],
            "rollback_of": str(data.get("rollback_of") or "")[:64],
            "llm_call": llm_call,
            "rule_hit": rule_hit and not llm_call,
            "auto_executed": auto,
            "human_intervention": human,
            "pending_delta": _int(data.get("pending_delta"), "pending_delta"),
            "latency_ms": max(0, _int(data.get("latency_ms"), "latency_ms")),
            "detail": dict(data.get("detail") or {}),
            "created_at": created_at,
            "updated_at": _timestamp(data.get("updated_at") or created_at),
        }

        self._merge(row)

        recorder = self.recorder
        persisted = False
        if recorder is not None and hasattr(recorder, "upsert_ai_event"):
            try:
                persisted = bool(recorder.upsert_ai_event(row))
            except Exception:  # 落库是旁路，任何适配器异常都不能拖死业务主链
                log.warning("AI 事件写穿异常：%s", row["event_uid"], exc_info=True)
        return {**row, "persisted": persisted}

    def list(self, *, limit: int = 100, scenario: str | None = None,
             result_enum: str | None = None, prompt_version: str | None = None
             ) -> list[dict[str, Any]]:
        cap = max(1, min(int(limit), self.capacity))
        self._restore()
        with self._lock:
            rows = [dict(row) for row in reversed(self._events)
                    if (not scenario or row["scenario"] == scenario)
                    and (not result_enum or row["result_enum"] == result_enum)
                    and (not prompt_version or row["prompt_version"] == prompt_version)]
        return rows[:cap]


_DEFAULT_LEDGER = EventLedger()


def _ledger(state: Any) -> EventLedger:
    if state is None:
        return _DEFAULT_LEDGER
    existing = getattr(state, "ai_event_ledger", None)
    if isinstance(existing, EventLedger):
        return existing
    ledger = EventLedger(getattr(state, "recorder", None))
    try:
        state.ai_event_ledger = ledger
    except Exception:  # 只读/ slots 状态对象仍可使用进程内默认账
        return _DEFAULT_LEDGER
    return ledger


def record_event(state: Any, event: Mapping[str, Any] | None = None,
                 **fields: Any) -> dict[str, Any]:
    """service 可调的唯一写入口；支持 `record_event(state, scenario=..., ...)`。"""
    return _ledger(state).record(event, **fields)


def list_events(state: Any, *, limit: int = 100, scenario: str | None = None,
                result_enum: str | None = None, prompt_version: str | None = None
                ) -> list[dict[str, Any]]:
    return _ledger(state).list(limit=limit, scenario=scenario,
                               result_enum=result_enum, prompt_version=prompt_version)


def _rate(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def _baseline_rate(baseline: Mapping[str, Any] | None) -> float | None:
    if baseline is None:
        return None
    metrics = baseline.get("metrics")
    if isinstance(metrics, Mapping) and "human_intervention_rate" in metrics:
        return float(metrics["human_intervention_rate"])
    if "human_intervention_rate" in baseline:
        return float(baseline["human_intervention_rate"])
    base = baseline.get("base")
    if isinstance(base, Mapping):
        interventions = int(base.get("human_interventions") or 0)
        proposals = int(base.get("proposals") or 0)
        return interventions / proposals if proposals else 0.0
    if "human_interventions" in baseline or "proposals" in baseline:
        interventions = int(baseline.get("human_interventions") or 0)
        proposals = int(baseline.get("proposals") or 0)
        return interventions / proposals if proposals else 0.0
    return None


def evaluate_red_line(metrics: Mapping[str, Any], base: Mapping[str, Any], *,
                      baseline: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """纯函数红线判定；无基线时绝不凭空调用「介入率未降」。"""
    reasons: list[str] = []
    if float(metrics.get("pending_delta_per_capita") or 0) > 0:
        reasons.append("pending_delta_per_capita_positive")
    previous = _baseline_rate(baseline)
    current = float(metrics.get("human_intervention_rate") or 0)
    compared = previous is not None and int(base.get("proposals") or 0) > 0
    if compared and previous is not None and current >= previous:
        reasons.append("human_intervention_rate_not_decreased")
    return {
        "triggered": bool(reasons), "reasons": reasons,
        "baseline_human_intervention_rate": previous,
        "intervention_rate_compared": compared,
    }


def event_overview(state: Any, *, baseline: Mapping[str, Any] | None = None,
                   staff_count: int | None = None, scenario: str | None = None,
                   prompt_version: str | None = None) -> dict[str, Any]:
    """六独立数 + 五指标；`staff_count` 应传当班人数，缺省以人工 actor 数兜底。"""
    rows = _ledger(state).list(limit=_ledger(state).capacity, scenario=scenario,
                               prompt_version=prompt_version)
    proposals = sum(1 for row in rows if row["proposal_hash"]
                    or row["result_enum"] in _PROPOSAL_RESULTS)
    llm_calls = sum(1 for row in rows if row["llm_call"])
    rule_hits = sum(1 for row in rows if row["rule_hit"] and not row["llm_call"])
    auto_executed = sum(1 for row in rows if row["auto_executed"])
    interventions = sum(1 for row in rows if row["human_intervention"])
    pending_delta = sum(int(row["pending_delta"]) for row in rows)
    base = {
        "llm_calls": llm_calls, "rule_hits": rule_hits, "proposals": proposals,
        "auto_executed": auto_executed, "human_interventions": interventions,
        "pending_delta": pending_delta,
    }
    if staff_count is None:
        staff_count = len({row["actor"] for row in rows if row["human_intervention"]
                           and row["actor"] not in {"ai", "system", "rule"}})
    staff_count = max(1, int(staff_count or 1))
    rejected = sum(1 for row in rows if row["result_enum"] == "rejected")
    rolled_back = sum(1 for row in rows if row["result_enum"] == "rolled_back")
    metrics = {
        "automation_rate": _rate(auto_executed, proposals),
        "human_intervention_rate": _rate(interventions, proposals),
        "rejection_rate": _rate(rejected, proposals),
        "rollback_rate": _rate(rolled_back, auto_executed + rolled_back),
        "pending_delta_per_capita": round(pending_delta / staff_count, 4),
    }
    by_result = {name: 0 for name in sorted(RESULT_ENUM)}
    by_scenario: dict[str, int] = {}
    for row in rows:
        by_result[row["result_enum"]] += 1
        by_scenario[row["scenario"]] = by_scenario.get(row["scenario"], 0) + 1
    return {
        "base": base, "metrics": metrics, "staff_count": staff_count,
        "event_count": len(rows), "by_result": by_result, "by_scenario": by_scenario,
        "red_line": evaluate_red_line(metrics, base, baseline=baseline),
        "recent": rows[:20],
    }


def event_from_receipt(*, scenario: str, advice: Mapping[str, Any],
                       proposal: Mapping[str, Any] | None,
                       execution: Mapping[str, Any], actor: str = "ai",
                       occurred_at: Any = None, **extra: Any) -> dict[str, Any]:
    """把既有 scene_act 回执压成统一事件字段，供 service 单次写穿。

    本函数只构造事件、不写账；调用方既可给 recorder.insert_ai_event，也可给
    record_event（后者会同时更新内存看板与 SQL）。每次执行默认生成独立 event_uid，
    同一提案的撤回通过显式 event_uid 更新对应事件，避免重数调用或覆盖其他执行。
    """
    status = str(execution.get("status") or "")
    fallback = bool(execution.get("fallback_used"))
    degraded = bool(advice.get("degraded_reason")) or fallback
    if status == "rejected":
        result = "rejected"
    elif status == "silent_archive":
        result = "archived"
    elif status == "pending_confirmation":
        result = "pending_confirmation"
    elif degraded:
        result = "degraded"
    elif status in {"ok", "partial"} or execution.get("executed"):
        result = "executed"
    elif status == "noop":
        result = "noop"
    elif status in {"blocked", "failed"}:
        result = "failed"
    else:
        result = "proposed"
    policy = str(execution.get("policy_decision") or "")
    if not policy:
        if status == "pending_confirmation":
            policy = "NEED_HUMAN"
        elif status == "rejected":
            policy = "DENY"
        elif result == "archived":
            policy = "SILENT_ARCHIVE"
        else:
            policy = "ALLOW"
    actions = execution.get("actions") or []
    receipts = [row for row in actions if isinstance(row, Mapping)]
    # 回答层把实际路径统一写成 llm/rule；既有场景仍可能是 live/rule。
    path_mode = str(advice.get("mode") or "")
    work_order_id = str(execution.get("work_order_id") or
                        (execution.get("tickets") or [""])[0])
    digest = proposal_digest(proposal or advice.get("proposal") or {})
    event = {
        "event_uid": str(extra.pop("event_uid", "") or
                        hashlib.sha256(uuid.uuid4().bytes).hexdigest()),
        "scenario": scenario,
        "prompt_version": _prompt_version(advice.get("prompt_version")),
        "proposal_hash": digest,
        "policy_decision": policy,
        "price_tag": str(extra.pop("price_tag", "") or execution.get("price_tag") or ""),
        "result_enum": result,
        "audit_id": str(execution.get("audit_id") or ""),
        "work_order_id": work_order_id,
        "actor": actor,
        "mode": path_mode,
        "model": str(advice.get("model") or ""),
        "degraded_reason": str(advice.get("degraded_reason") or
                               ("fallback_used" if fallback else "")),
        "rollback_of": str(execution.get("rollback_of") or ""),
        "llm_call": path_mode in ("live", "llm"),
        "rule_hit": path_mode == "rule",
        "auto_executed": (bool(execution.get("executed")) and policy == "ALLOW"
                          and not bool(execution.get("manual_confirmed"))),
        "human_intervention": bool(execution.get("manual_confirmed")) or
                              policy == "NEED_HUMAN",
        "pending_delta": _int(extra.pop("pending_delta", 0), "pending_delta"),
        "latency_ms": _int(advice.get("latency_ms"), "latency_ms"),
        "detail": {
            "status": status, "attempted": int(execution.get("attempted") or 0),
            "succeeded": int(execution.get("succeeded") or 0),
            "action_results": receipts,
            "rejected_reasons": list(execution.get("rejected_reasons") or
                                     execution.get("errors") or []),
            "fallback_used": fallback,
            "auto_confirmed_t2": bool(execution.get("auto_confirmed_t2")),
            "auto_executed_by_policy": bool(execution.get("auto_executed_by_policy")),
            "confirmation_source": str(execution.get("confirmation_source") or
                                       ("human" if execution.get("manual_confirmed")
                                        else "")),
        },
        "created_at": _timestamp(occurred_at),
        "updated_at": _timestamp(occurred_at),
    }
    event.update(extra)
    return event


def burden_overview(state: Any, **kwargs: Any) -> dict[str, Any]:
    """人力负担看板别名，语义比通用 event_overview 更明确。"""
    return event_overview(state, **kwargs)


def redline_status(state: Any, **kwargs: Any) -> dict[str, Any]:
    """只读红线状态；kwargs 可含 baseline/staff_count/scenario/prompt_version。"""
    return event_overview(state, **kwargs)["red_line"]


def trigger_rollback(state: Any, *, scenario: str = "system",
                     prompt_version: str = "previous", rollback_of: str = "",
                     actor: str = "system", reason: str = "red_line",
                     rollback_hook: Callable[[dict[str, Any]], Any] | None = None,
                     audit_id: str = "", work_order_id: str = "") -> dict[str, Any]:
    """记录 rolled_back 并调配置回滚钩子；未装钩子只记事件，绝不谎称已改配置。"""
    hook = (rollback_hook if rollback_hook is not None
            else getattr(state, "ai_rollback_hook", None))
    context = {"scenario": scenario, "prompt_version": prompt_version,
               "rollback_of": rollback_of, "actor": actor, "reason": reason}
    hook_executed = False
    hook_result: Any = None
    if hook is not None:
        try:
            hook_result = hook(context)
            hook_executed = hook_result is not False
        except Exception as exc:  # 回滚失败须落成 failed，而不是留下假 rolled_back
            log.error("AI 配置回滚钩子失败", exc_info=True)
            event = record_event(
                state, scenario=scenario, prompt_version=prompt_version,
                result_enum="failed", rollback_of=rollback_of, actor=actor,
                audit_id=audit_id, work_order_id=work_order_id,
                detail={"reason": reason, "rollback_error": str(exc)[:200]})
            return {"triggered": False, "hook_executed": False,
                    "error": str(exc), "event": event}
    result = "rolled_back" if hook is None or hook_executed else "failed"
    event = record_event(
        state, scenario=scenario, prompt_version=prompt_version,
        result_enum=result, rollback_of=rollback_of, actor=actor,
        audit_id=audit_id, work_order_id=work_order_id, price_tag="T1",
        policy_decision="ALLOW",
        detail={"reason": reason, "hook_executed": hook_executed,
                "hook_result": hook_result})
    return {"triggered": result == "rolled_back", "hook_executed": hook_executed,
            "event": event}


def enforce_red_line(state: Any, *, baseline: Mapping[str, Any] | None = None,
                     staff_count: int | None = None, auto_rollback: bool = False,
                     rollback_hook: Callable[[dict[str, Any]], Any] | None = None,
                     scenario: str = "system", prompt_version: str = "previous",
                     rollback_of: str = "", actor: str = "system") -> dict[str, Any]:
    """看板 + 红线执行入口；只有显式 auto_rollback=True 才触发配置钩子。"""
    overview = event_overview(state, baseline=baseline, staff_count=staff_count)
    red_line = overview["red_line"]
    rollback: dict[str, Any] = {"triggered": False}
    if red_line["triggered"] and auto_rollback:
        rollback = trigger_rollback(
            state, scenario=scenario, prompt_version=prompt_version,
            rollback_of=rollback_of, actor=actor,
            reason=",".join(red_line["reasons"]), rollback_hook=rollback_hook)
    return {**overview, "rollback": rollback,
            "rollback_recommended": red_line["triggered"]}
