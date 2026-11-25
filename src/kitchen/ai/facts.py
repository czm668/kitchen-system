# -*- coding: utf-8 -*-
"""异常归因的**真实事实聚合器**。

这是"AI 深度融合"与"套格式问模型"的分界线：facts 不再由前端表单手填，
而是每次请求时从运行中的业务系统取——遥测环形缓冲的真实时序、规则工单台账、
当班在岗人员、当前保护阈值。模型只拿到这些**系统已经知道的事实**，
它的任务是在其上做规则做不到的跨指标关联，并产出可核验的处置方案。

每条事实都分配一个稳定 `id`（如 `gas_level_peak`、`ticket_3`、`staff_7`），
AI 的方案必须引用这些 id，业务层据此做事实核验——引用了不存在的事实即视为
幻觉，整条方案作废、回退纯规则路径。这是"让 AI 干实事但不让它乱来"的关键。
"""
from __future__ import annotations

from typing import Any, Mapping

from ..resilience.guards import GuardPolicy

__all__ = [
    "ANOMALY_METRICS", "METRIC_LABELS", "gather_anomaly_facts",
    "gather_dispatch_facts", "gather_compliance_facts", "gather_violation_facts",
]

#: 参与异常归因的指标：燃气 / 排烟罩温度 / B 灶火焰 / 排烟风机电流 / 环境温度。
#: 这几条的组合能区分"真泄漏"与"排烟不畅导致的燃气回流/误报"——单看燃气
#: 阈值的规则做不到这一点，正是 AI 的增量价值所在。
ANOMALY_METRICS: tuple[str, ...] = (
    "gas_level", "hood_temp", "flame_b", "sct_current", "t",
)
METRIC_LABELS: dict[str, str] = {
    "gas_level": "燃气浓度", "hood_temp": "排烟罩温度",
    "flame_b": "B 灶火焰", "sct_current": "排烟风机电流", "t": "环境温度",
}


def _trend(first: float, last: float, scale: float) -> str:
    """带死区的趋势判定：小抖动算持平，避免噪声被模型当成"上升趋势"。"""
    band = max(1e-4, scale * 0.02)
    delta = last - first
    if delta > band:
        return "up"
    if delta < -band:
        return "down"
    return "flat"


def _series_features(rows: list[dict[str, float]], metric: str) -> dict[str, Any]:
    """把一段时序压成模型能读懂、业务层能核验的特征。"""
    if not rows:
        return {"metric": metric, "label": METRIC_LABELS.get(metric, metric),
                "points": 0}
    ts = [float(r["ts"]) for r in rows]
    values = [float(r["v"]) for r in rows]
    peak_i = max(range(len(values)), key=lambda i: values[i])
    first, last = values[0], values[-1]
    return {
        "metric": metric, "label": METRIC_LABELS.get(metric, metric),
        "points": len(values),
        "first": round(first, 4), "last": round(last, 4),
        "peak": round(values[peak_i], 4),
        "peak_ago_sec": round(ts[-1] - ts[peak_i], 1),
        "min": round(min(values), 4), "max": round(max(values), 4),
        "trend": _trend(first, last, max(abs(v) for v in values) or 1.0),
        "window_sec": round(ts[-1] - ts[0], 1),
        "flame_on": last > 0.5 if metric.startswith("flame_") else None,
    }


def _build_evidence(features: Mapping[str, dict[str, Any]]) -> list[dict[str, str]]:
    """每个关键特征生成一条带 id 的证据，供 AI 引用、供业务层核验。"""
    out: list[dict[str, str]] = []
    for metric, feat in features.items():
        if not feat.get("points"):
            continue
        label = str(feat.get("label") or metric)
        out.append({
            "id": f"{metric}_peak",
            "text": (f"{label}窗口峰值 {feat['peak']}，出现在 {feat['peak_ago_sec']}s 前；"
                     f"最新 {feat['last']}"),
        })
        out.append({
            "id": f"{metric}_trend",
            "text": (f"{label}窗口趋势 {feat['trend']}（起点 {feat['first']} → "
                     f"最新 {feat['last']}，跨度 {feat['window_sec']}s）"),
        })
    return out


def gather_anomaly_facts(state: Any, *, points: int = 120) -> dict[str, Any]:
    """从真实运行状态聚合异常归因所需的事实。

    只读，不写任何业务状态。取数失败时逐项降级为空，绝不因某个域未就绪
    就让整条建议 500——这与项目"摘掉 AI 业务链照常跑"的口径一致。
    """
    ring = getattr(state, "telemetry", None)
    series: dict[str, list[dict[str, float]]] = {}
    if ring is not None and hasattr(ring, "series"):
        try:
            series = dict(ring.series(ANOMALY_METRICS, points=points) or {})
        except Exception:  # pragma: no cover - 遥测读失败不该拖垮建议链路
            series = {}
    features = {m: _series_features(series.get(m, []), m) for m in ANOMALY_METRICS}

    evidence = _build_evidence(features)

    # 当前未关的安全工单：AI 需要知道"这条告警是不是已有单在处置"。
    tickets: list[dict[str, Any]] = []
    board = getattr(state, "rule_tickets", None)
    if board is not None and hasattr(board, "tickets"):
        try:
            for ticket in list(board.tickets(open_only=True))[:8]:
                row = (ticket.to_payload() if hasattr(ticket, "to_payload")
                       else dict(getattr(ticket, "__dict__", {})))
                tickets.append({
                    "id": int(row.get("id") or 0),
                    "order_no": str(row.get("order_no") or ""),
                    "rule_id": str(row.get("rule_id") or ""),
                    "metric": str(row.get("metric") or ""),
                    "level": int(row.get("level") or 0),
                    "message": str(row.get("message") or "")[:200],
                    "state": str(row.get("state") or ""),
                    "opened_at": row.get("opened_at"),
                })
                evidence.append({
                    "id": f"ticket_{row.get('id')}",
                    "text": (f"未关工单 {row.get('order_no')}：{row.get('rule_id')} / "
                             f"{row.get('metric')} / {row.get('message')}"),
                })
        except Exception:  # pragma: no cover
            tickets = []

    # 在岗人员：AI 只能把这些真实存在的人写进处置方案，不能编名字或工号。
    on_duty: list[dict[str, Any]] = []
    duty = getattr(state, "duty", None)
    repo = getattr(state, "staff_repo", None)
    if duty is not None and hasattr(duty, "on_duty"):
        try:
            presence = {}
            if hasattr(duty, "snapshot"):
                presence = dict(duty.snapshot().get("on_duty") or {})
            for sid in list(duty.on_duty())[:10]:
                row = presence.get(str(sid)) or {}
                person = repo.staff(int(sid)) if repo is not None and hasattr(repo, "staff") else None
                name = str(getattr(person, "name", "") or f"员工#{sid}")
                on_duty.append({
                    "staff_id": int(sid), "name": name,
                    "station_id": row.get("station_id"),
                })
                evidence.append({
                    "id": f"staff_{sid}",
                    "text": f"在岗人员 {name}（#{sid}）工位 {row.get('station_id')}",
                })
        except Exception:  # pragma: no cover
            on_duty = []

    policy = GuardPolicy()
    return {
        "source": "runtime",
        "window_points": int(points),
        "series": features,
        "evidence": evidence,
        "evidence_ids": [row["id"] for row in evidence],
        "tickets": tickets,
        "on_duty": on_duty,
        "thresholds": {
            "gas_surge_abs": policy.gas_surge_abs,
            "gas_surge_ratio": policy.gas_surge_ratio,
            "hood_overheat": policy.hood_overheat,
            "flame_hold_sec": policy.flame_hold_sec,
        },
        "note": ("以上均为系统当前真实事实；你的处置方案只能引用 evidence_ids "
                 "中存在的 id，只能指派 on_duty 中存在的人员。"),
    }


# ---------------------------------------------------------------- 派单
def _dispatch_priority(due_epoch: float, urge_count: int, now_epoch: float) -> tuple[float, float | None]:
    """把交期与催菜压成可核验的优先分——AI 排序有据，不是拍脑袋。

    30 分钟内交期开始计分，越近分越高；逾期另加权重。催菜每次 +2。
    `minutes_to_due` 保留原值供模型判断，优先分只用来排序/离线兜底。
    """
    minutes = None
    if due_epoch > 0:
        minutes = round((due_epoch - now_epoch) / 60.0, 1)
    pressure = max(0.0, (30.0 - minutes) / 5.0) if minutes is not None else 0.0
    overdue = 6.0 if minutes is not None and minutes < 0 else 0.0
    return round(urge_count * 2.0 + pressure + overdue, 2), minutes


def gather_dispatch_facts(state: Any, *, limit: int = 8) -> dict[str, Any]:
    """从 DispatchBoard 真实队列/工位/资质聚合派单事实。

    关键：**候选集由规则层（idle_stations + 菜品 station_kind）算出**，AI 只能
    从候选里挑，不能自造工位号。队列额外带 `urgency_score / minutes_to_due`，
    让模型做"约束排序"有明确依据；断网离线规则也按同一优先分选首个组合。
    """
    board = getattr(state, "board", None)
    repo = getattr(state, "repo", None)
    queue: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    evidence: list[dict[str, str]] = []
    try:
        now_epoch = float(state.wall_epoch())
    except Exception:  # pragma: no cover - 兼容只带 to_datetime 的测试替身
        now_epoch = 0.0
    if board is not None:
        try:
            rows = list(board.queue())[:max(1, int(limit))]
        except Exception:  # pragma: no cover
            rows = []
        for item in rows:
            try:
                order, _it = state.orders.item(int(item.id))
                due = order.due_at.isoformat(timespec="seconds")
                due_epoch = order.due_at.timestamp()
            except Exception:  # pragma: no cover
                due, due_epoch = "", 0.0
            urge_count = int(item.urge_count or 0)
            score, minutes = _dispatch_priority(due_epoch, urge_count, now_epoch)
            kind = "stove"
            if repo is not None and hasattr(repo, "dish"):
                try:
                    kind = str(getattr(repo.dish(int(item.dish_id)), "station_kind", "stove"))
                except Exception:  # pragma: no cover
                    # 菜品工位类型读不到就沿用 stove 默认值；资质仍由 board 裁决。
                    pass
            stations = []
            try:
                stations = list(board.idle_stations(kind))
            except Exception:  # pragma: no cover
                stations = []
            queue.append({
                "item_id": int(item.id), "dish": str(item.dish_name or ""),
                "qty": int(item.qty or 1), "kind": kind,
                "due_at": due, "due_epoch": due_epoch,
                "minutes_to_due": minutes, "urge_count": urge_count,
                "urgency_score": score,
                "idle_station_ids": [int(s.id) for s in stations],
            })
            evidence.append({
                "id": f"item_{item.id}",
                "text": (f"待派 #{item.id} {item.dish_name}×{item.qty}，要求 {kind} 工位，"
                         f"交期 {due or '无'}（距交期 {minutes} 分钟），催菜 {urge_count} 次，"
                         f"优先分 {score}，空闲工位 {[int(s.id) for s in stations]}"),
            })
            for st in stations[:4]:
                candidates.append({"item_id": int(item.id), "station_id": int(st.id),
                                   "kind": kind, "urgency_score": score,
                                   "minutes_to_due": minutes, "urge_count": urge_count})
                evidence.append({
                    "id": f"cand_{item.id}_{st.id}",
                    "text": (f"候选：#{item.id} → ST{st.id}（{st.code} / {kind}，当前空闲，"
                             f"优先分 {score}）"),
                })
    # 让队列与候选都按优先分降序：模型与离线规则拿到的第一项就是最该派的。
    queue.sort(key=lambda row: (-float(row.get("urgency_score") or 0),
                                float(row.get("due_epoch") or 0)))
    candidates.sort(key=lambda row: (-float(row.get("urgency_score") or 0),
                                     -int(row.get("item_id") or 0)))
    return {
        "source": "runtime", "scenario": "dispatch_hint",
        "queue": queue, "dispatch_candidates": candidates,
        "evidence": evidence, "evidence_ids": [row["id"] for row in evidence],
        "note": ("以上队列/交期/工位均由 DispatchBoard 实时计算；优先分由交期与催菜"
                 "确定性算出（30 分钟内计分、逾期加权、每次催菜 +2），队列与候选已按"
                 "优先分降序。派单动作只能引用 dispatch_candidates 中的 (item_id, station_id)。"),
    }


# ---------------------------------------------------------------- 合规
def gather_compliance_facts(state: Any, *, question: str = "") -> dict[str, Any]:
    """把 `compliance.checklist()` 的真实结论喂给 AI，修掉前端 items=[] 空值。"""
    svc = getattr(state, "compliance", None)
    check: dict[str, Any] = {}
    if svc is not None and hasattr(svc, "checklist"):
        try:
            check = dict(svc.checklist(persist=False) or {})
        except Exception:  # pragma: no cover
            check = {}
    items: list[dict[str, Any]] = []
    evidence: list[dict[str, str]] = []
    for row in check.get("items") or []:
        if not isinstance(row, Mapping):
            continue
        key = str(row.get("key") or "")
        entry = {
            "key": key, "label": str(row.get("label") or key),
            "state": str(row.get("state") or "na"),
            "checked": int(row.get("checked") or 0),
            "passed": int(row.get("passed") or 0),
            "gaps": [str(x) for x in (row.get("gaps") or [])[:8]],
        }
        items.append(entry)
        evidence.append({
            "id": f"check_{key}",
            "text": (f"{entry['label']}：{entry['state']}，"
                     f"{entry['passed']}/{entry['checked']} 达标；"
                     f"缺口 {entry['gaps'][:3]}"),
        })
    return {
        "source": "runtime", "scenario": "compliance_qa",
        "date": str(check.get("date") or ""),
        "overall": str(check.get("overall") or "no_data"),
        "overall_label": str(check.get("overall_label") or ""),
        "items": items,
        "question": str(question or "")[:300],
        "evidence": evidence, "evidence_ids": [row["id"] for row in evidence],
        "note": ("检查表由合规域确定性判定；AI 只解释缺口并生成整改工单，"
                 "不改判定、不放行门禁。"),
    }


# ---------------------------------------------------------------- 视觉违规
def gather_violation_facts(state: Any, *, station_id: int | None = None) -> dict[str, Any]:
    """从视觉处置台账与规则工单聚合真实违规事实。

    `ViolationDisposal` 当前未装配进 AppState——本聚合器兼容两种来源：
    装配了就读真实处置台账；没装配就从 rule_tickets 里读已落库的视觉类工单。
    没有真实违规数据时 evidence 为空，AI 不得编造违规。
    """
    tickets: list[dict[str, Any]] = []
    evidence: list[dict[str, str]] = []

    disposal = getattr(state, "vision_disposal", None)
    if disposal is not None and hasattr(disposal, "tickets"):
        try:
            for t in list(disposal.tickets(state="open"))[:8]:
                row = t.to_payload() if hasattr(t, "to_payload") else dict(t.__dict__)
                if station_id is not None and int(row.get("station_id") or -1) != int(station_id):
                    continue
                entry = {
                    "id": str(row.get("id") or ""), "type": "vision_violation",
                    "kind": str(row.get("kind") or ""),
                    "station_id": int(row.get("station_id") or 0),
                    "evidence": bool(row.get("evidence_dir")),
                    "power_cut": bool(row.get("power_cut")),
                    "repeated": bool(row.get("repeated")),
                    "label": str(row.get("label") or ""),
                }
                tickets.append(entry)
                evidence.append({
                    "id": f"violation_{entry['id']}",
                    "text": (f"未关视觉工单 #{entry['id']}：{entry['label']} / ST"
                             f"{entry['station_id']} / 证据 {'齐' if entry['evidence'] else '缺'}"
                             f" / 断电 {'是' if entry['power_cut'] else '否'}"
                             f" / 复发 {'是' if entry['repeated'] else '否'}"),
                })
        except Exception:  # pragma: no cover
            tickets = []

    board = getattr(state, "rule_tickets", None)
    if board is not None:
        try:
            for t in list(board.tickets(open_only=True))[:8]:
                if "vision" not in str(getattr(t, "rule_id", "")).lower():
                    continue
                row = t.to_payload()
                tickets.append({
                    "id": str(row.get("id") or ""), "type": "rule_alarm",
                    "kind": str(row.get("metric") or ""),
                    "station_id": 0, "evidence": False,
                    "power_cut": False, "repeated": False,
                    "label": str(row.get("message") or "")[:80],
                })
                evidence.append({
                    "id": f"rule_ticket_{row.get('id')}",
                    "text": f"视觉相关规则工单 #{row.get('id')}：{row.get('message')}",
                })
        except Exception:  # pragma: no cover
            # 视觉处置台账未装配或读取失败时用已有工单来源，不阻塞 AI 页面。
            pass

    return {
        "source": "runtime", "scenario": "violation_explain",
        "tickets": tickets, "evidence": evidence,
        "evidence_ids": [row["id"] for row in evidence],
        "note": ("违规判定由视觉模型与规则层完成；AI 只做复检安排，"
                 "不改工单、不复核、不恢复供电。"),
    }
