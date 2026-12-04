# -*- coding: utf-8 -*-
"""B3/A8：XAI 面板必须覆盖 8 个场景，且字段只以中文标签呈现。"""
from __future__ import annotations

import json

from kitchen.ai.service import _LEGACY_SCENARIOS
from kitchen.ai.specs import SCENARIOS
from kitchen.ai.xai import build_all_panels, build_panel

_RAW_FIELDS = ("rule_hit", "policy_decision", "price_tag", "latency_ms")


def _row(**overrides):
    row = {
        "created_at": "2026-12-04T21:00:00+08:00", "mode": "rule",
        "rule_hit": True, "llm_call": False,
        "policy_decision": "ALLOW", "price_tag": "T1",
        "latency_ms": 4, "result_enum": "executed",
    }
    row.update(overrides)
    return row


def test_panels_cover_eight_scenarios_with_chinese_labels():
    rows = {
        "anomaly_explain": [_row(category="燃气")],
        "dispatch_hint": [_row(policy_decision="NEED_HUMAN", result_enum="pending_confirmation")],
        "compliance_qa": [_row(mode="llm", rule_hit=False, llm_call=True, latency_ms=88)],
        "violation_explain": [_row(price_tag="T2", result_enum="archived")],
        "profile": [_row(mode="rule", price_tag="")],
        "support": [_row(mode="llm", rule_hit=False, llm_call=True)],
        "finance_daily": [_row(policy_decision="", price_tag="", latency_ms=12)],
        "compliance_daily": [_row(policy_decision="", price_tag="", latency_ms=9)],
    }
    panels = build_all_panels(rows)
    assert len(panels) == 8
    assert [panel["场景标识"] for panel in panels] == [
        *SCENARIOS, *_LEGACY_SCENARIOS]

    for panel in panels:
        labels = [field["字段"] for field in panel["字段"]]
        assert labels == ["规则命中", "策略裁决", "动作价签", "耗时（毫秒）"]
        assert panel["事件数"] == 1
        for detail in panel["明细"]:
            assert all(any("\u4e00" <= char <= "\u9fff" for char in key)
                       for key in detail), detail

    dumped = json.dumps(panels, ensure_ascii=False)
    for raw in _RAW_FIELDS:
        assert raw not in dumped, raw


def test_empty_scenario_still_renders_readable_chinese_panel():
    panel = build_panel("profile", [])
    assert panel["事件数"] == 0
    assert panel["空态提示"]
    assert [field["字段"] for field in panel["字段"]] == [
        "规则命中", "策略裁决", "动作价签", "耗时（毫秒）"]
    assert all(field["取值"] for field in panel["字段"])
