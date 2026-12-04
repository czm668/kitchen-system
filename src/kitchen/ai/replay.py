# -*- coding: utf-8 -*-
"""AI L1 · A7 事故回放时间轴（只读，不新增迁移/表/HTTP 接口）。

## 做什么

给定一次真实处置，按 **既有 `ai_events` 的写入顺序**还原完整时序，并把
审计 JSONL 中同 `audit_id` 的记录挂到对应事件上，供复盘逐条核对。

- 事件来源：`EventLedger` / `recorder.list_ai_events` 的既有读模型；
- 审计来源：`AuditLog` 落盘的 JSONL（权威留痕），按 `audit_id` 关联；
- 输出：中文时间轴 + 原始顺序比对 + 回放耗时（毫秒）。

## 不做什么

不加表、不加迁移、不加 HTTP 接口；不改 `ai_events` 结构；不重新执行业务动作。
排序口径固定为 `ai_events` 的原始写入顺序，不做按时间戳重排——同一秒内的
多条事件如果按时间戳排序会丢顺序，无法做到“逐条一致”。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

from .events import list_events

__all__ = ["FLAG_LABELS", "load_audit_rows", "build_timeline", "replay"]

#: 回放面板用中文标签，避免复盘材料出现裸字段名。
FLAG_LABELS = {
    "llm_call": "在线模型调用",
    "rule_hit": "规则命中",
    "auto_executed": "自动执行",
    "human_intervention": "人工介入",
}


def load_audit_rows(path: str | Path | None) -> list[dict[str, Any]]:
    """读审计 JSONL；坏行跳过（与 AuditLog 读取口径一致），文件缺失返回空。"""
    if path is None:
        return []
    target = Path(path)
    if not target.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in target.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _audit_view(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "审计号": row.get("id"),
        "时间": row.get("time"),
        "操作人": row.get("actor"),
        "角色": row.get("role"),
        "动作": row.get("action"),
        "对象": row.get("target"),
        "结果": row.get("result"),
        "来源": row.get("source"),
    }


def build_timeline(events: Iterable[Mapping[str, Any]],
                   audit_rows: Iterable[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
    """按给定顺序逐条生成中文时间轴；`events` 必须是 ai_events 原始写入顺序。"""
    by_audit = {str(row.get("id")): row for row in audit_rows}
    items: list[dict[str, Any]] = []
    for event in events:
        audit_id = str(event.get("audit_id") or "")
        audit = by_audit.get(audit_id) if audit_id else None
        items.append({
            "序号": len(items) + 1,
            "事件号": str(event.get("event_uid") or ""),
            "场景": str(event.get("scenario") or ""),
            "发生时间": str(event.get("created_at") or ""),
            "处置结果": str(event.get("result_enum") or ""),
            "策略裁决": str(event.get("policy_decision") or ""),
            "动作价签": str(event.get("price_tag") or ""),
            **{FLAG_LABELS[key]: bool(event.get(key)) for key in FLAG_LABELS},
            "审计号": audit_id,
            "审计链记录": _audit_view(audit) if audit is not None else None,
        })
    return items


def replay(state: Any, *, audit_path: str | Path | None = None,
           limit: int = 2000) -> dict[str, Any]:
    """回放一次处置：原始顺序比对 + 审计挂接 + 耗时。"""
    started = time.perf_counter()
    newest_first = list(list_events(state, limit=limit))
    events = list(reversed(newest_first))  # 恢复 ai_events 的原始写入顺序
    audit_rows = load_audit_rows(audit_path)
    timeline = build_timeline(events, audit_rows)
    expected = [str(row.get("event_uid") or "") for row in events]
    actual = [str(item["事件号"]) for item in timeline]
    error = sum(1 for left, right in zip(expected, actual) if left != right)
    error += abs(len(expected) - len(actual))
    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    return {
        "事件来源": "ai_events（既有表，只读）",
        "审计来源": str(audit_path) if audit_path is not None else "",
        "事件条数": len(events),
        "原始顺序": expected,
        "回放顺序": actual,
        "还原误差": error,
        "回放耗时_ms": elapsed_ms,
        "时间轴": timeline,
    }
