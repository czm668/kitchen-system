# -*- coding: utf-8 -*-
"""AI L1 · A8 XAI 可解释面板（只读聚合，不新增迁移/表/HTTP 接口）。

把 `ai_events` 里最需要向人解释的四个字段做成中文面板：

- `rule_hit`：这次结论是规则/检索产出，还是在线模型产出；
- `policy_decision`：L2 策略如何裁决；
- `price_tag`：本次动作最高价签；
- `latency_ms`：本次回答耗时。

八个 AI 场景全覆盖：4 个新场景读 `ai_events`，4 个既有场景读各自域审计
（既有 `llm_runs` / `ai_runs` / `runs`）。面板输出**只保留中文标签与中文值**
（场景标识除外），不把裸字段名直接丢给答辩材料。
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Iterable, Mapping

from .service import _LEGACY_SCENARIOS
from .specs import SCENARIOS, SCENARIO_TITLES

__all__ = ["PANEL_FIELDS", "build_panel", "build_all_panels"]

#: 面板固定展示的四个字段（内部键 → 中文标签与说明）。输出只出现中文。
PANEL_FIELDS = (
    ("rule_hit", "规则命中", "本次结论是否由本地规则/检索产出"),
    ("policy_decision", "策略裁决", "L2 策略对本次提议的确定性裁决"),
    ("price_tag", "动作价签", "本次动作触发的最高价签"),
    ("latency_ms", "耗时（毫秒）", "本次 AI 回答耗时"),
)

_DECISION_LABELS = {
    "ALLOW": "允许自动执行",
    "NEED_HUMAN": "需人工确认",
    "DENY": "拒绝",
    "SILENT_ARCHIVE": "静默归档",
}
_PRICE_LABELS = {
    "T0": "T0（解释/归档，不写业务）",
    "T1": "T1（可逆写入，30s 可撤回）",
    "T2": "T2（软件状态变更，可人工纠正）",
    "T3": "T3（物理/不可逆，不开放）",
}
_RESULT_LABELS = {
    "proposed": "已提议", "pending_confirmation": "待人工确认",
    "executed": "已执行", "rejected": "已拒绝", "rolled_back": "已撤回",
    "degraded": "降级", "failed": "失败", "noop": "无变化", "archived": "已归档",
    "ok": "完成",
}
_PATH_LABELS = {"live": "在线模型", "llm": "在线模型", "rule": "本地规则"}


def _is_llm(row: Mapping[str, Any]) -> bool:
    """兼容两种来源：ai_events 有 llm_call，既有域审计只有 mode/source。"""
    return bool(row.get("llm_call") or row.get("mode") in ("live", "llm")
                or row.get("source") == "llm")


def _is_rule(row: Mapping[str, Any]) -> bool:
    if row.get("rule_hit") is not None:
        return bool(row.get("rule_hit"))
    return not _is_llm(row) and row.get("mode") in ("rule", "") and (
        row.get("source") == "rule" or row.get("mode") == "rule")


def _counter_text(values: Iterable[str], labels: Mapping[str, str] | None = None) -> str:
    counts = Counter(str(value or "") for value in values)
    if not counts:
        return "暂无数据"
    parts = []
    for value, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        if not value:
            label = "未记录"
        elif labels:
            label = labels.get(value, value)
        else:
            label = value
        parts.append(f"{label} ×{count}")
    return "、".join(parts)


def _hit_text(rows: list[Mapping[str, Any]]) -> str:
    if not rows:
        return "暂无数据"
    hits = sum(1 for row in rows if _is_rule(row))
    calls = sum(1 for row in rows if _is_llm(row))
    return f"规则命中 {hits} 次；在线模型调用 {calls} 次；共 {len(rows)} 次"


def _latency_text(rows: list[Mapping[str, Any]]) -> str:
    values: list[int] = []
    for row in rows:
        try:
            values.append(int(row.get("latency_ms") or 0))
        except (TypeError, ValueError):
            continue
    if not values:
        return "暂无数据"
    return f"平均 {round(sum(values) / len(values), 1)}；最大 {max(values)}；共 {len(values)} 次"


def _field_value(row: Mapping[str, Any], name: str) -> Any:
    if name == "rule_hit":
        return "是" if _is_rule(row) else "否"
    if name == "latency_ms":
        try:
            return int(row.get("latency_ms") or 0)
        except (TypeError, ValueError):
            return 0
    return str(row.get(name) or "")


def _agent_panel_rows(rows: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for row in rows:
        result = str(row.get("result_enum") or row.get("status") or "")
        output.append({
            "发生时间": str(row.get("created_at") or row.get("ts")
                        or "未记录（既有域审计）"),
            "执行路径": _PATH_LABELS.get(str(row.get("mode") or ""),
                                     str(row.get("mode") or "既有域审计")),
            "策略裁决": _DECISION_LABELS.get(str(row.get("policy_decision") or ""),
                                       str(row.get("policy_decision") or "未裁决")),
            "动作价签": _PRICE_LABELS.get(str(row.get("price_tag") or ""),
                                     str(row.get("price_tag") or "未触发")),
            "规则命中": "是" if _is_rule(row) else "否",
            "在线模型调用": "是" if _is_llm(row) else "否",
            "耗时（毫秒）": _field_value(row, "latency_ms"),
            "处置结果": _RESULT_LABELS.get(result, result or "未记录"),
        })
    return output


def build_panel(scenario: str, rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """单个场景的可读面板；`rows` 可为空，空态仍输出中文字段说明。"""
    clean = [row for row in rows if isinstance(row, Mapping)]
    fields = [
        {"字段": label, "取值": value, "说明": note}
        for (_, label, note), value in zip(
            PANEL_FIELDS,
            (_hit_text(clean),
             _counter_text((str(row.get("policy_decision") or "")
                            for row in clean), _DECISION_LABELS),
             _counter_text((str(row.get("price_tag") or "")
                            for row in clean), _PRICE_LABELS),
             _latency_text(clean)))
    ]
    title = SCENARIO_TITLES.get(scenario, scenario)
    return {
        "场景": title,
        "场景标识": scenario,
        "面板标题": f"{title} · XAI 可解释面板",
        "事件数": len(clean),
        "字段": fields,
        "明细": _agent_panel_rows(clean),
        "空态提示": ("暂无 ai_events；该场景沿用既有域审计或尚未发生调用。"
                     if not clean else ""),
    }


def build_all_panels(rows_by_scenario: Mapping[str, Iterable[Mapping[str, Any]]]
                     ) -> list[dict[str, Any]]:
    """固定按 4 个新场景 + 4 个既有场景输出，保证 8 个场景全覆盖。"""
    order = (*SCENARIOS, *_LEGACY_SCENARIOS)
    return [build_panel(name, rows_by_scenario.get(name) or []) for name in order]
