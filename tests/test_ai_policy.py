# -*- coding: utf-8 -*-
"""L2 策略引擎（`ai/policy.py::decide_policy`）的纯函数单测。

不进 AppState、不调 LLM、不写库——只验证给定 scenario/advice/proposal/facts
下的决策分支是否符合价签语义。
"""
from __future__ import annotations

import pytest

from kitchen.ai.policy import (ALLOW, DENY, NEED_HUMAN, PRICE_TAGS,
                               SILENT_ARCHIVE, decide_policy)


# ---------------------------------------------------------------- 价签常量
def test_price_tags_constant():
    assert PRICE_TAGS == ("T0", "T1", "T2", "T3")


# ---------------------------------------------------------------- 未知场景
def test_unknown_scenario_deny():
    out = decide_policy("nope", {}, {}, {})
    assert out["policy_decision"] == DENY
    assert "未知场景" in out["reason"]


# ---------------------------------------------------------------- 静默归档
@pytest.mark.parametrize("category", ["其他", "无异常", "正常", "无需处理", "维持排队"])
def test_archive_categories_silent_archive(category):
    """规则或 LLM 输出「无异常/其他/维持排队」时不进执行层、不建单。"""
    proposal = {"evidence_refs": ["e1"],
                "actions": [{"type": "open_ticket", "metric": "gas_level",
                              "rule_id": "guard:gas_surge"}]}
    out = decide_policy("anomaly_explain", {"category": category}, proposal, {})
    assert out["policy_decision"] == SILENT_ARCHIVE
    assert out["actions"] == []
    assert out["rollback_ttl_s"] == 0


def test_empty_proposal_silent_archive():
    out = decide_policy("compliance_qa", {"category": "留样"}, None, {})
    assert out["policy_decision"] == SILENT_ARCHIVE

    out = decide_policy("compliance_qa", {"category": "留样"}, {}, {})
    assert out["policy_decision"] == SILENT_ARCHIVE

    out = decide_policy("compliance_qa", {"category": "留样"},
                        {"evidence_refs": [], "actions": []}, {})
    assert out["policy_decision"] == SILENT_ARCHIVE


def test_proposal_with_empty_actions_silent_archive():
    out = decide_policy("anomaly_explain", {"category": "燃气"},
                        {"evidence_refs": ["e1"], "actions": []}, {})
    assert out["policy_decision"] == SILENT_ARCHIVE


# ---------------------------------------------------------------- T1 自动
def test_t1_open_ticket_auto_allow_with_rollback():
    proposal = {"evidence_refs": ["e1"],
                "actions": [{"type": "open_ticket", "metric": "gas_level",
                              "rule_id": "guard:gas_surge"}]}
    out = decide_policy("anomaly_explain", {"category": "燃气"}, proposal, {})
    assert out["policy_decision"] == ALLOW
    assert out["price_tag"] == "T1"
    assert out["scenario_max_price_tag"] == "T2"
    assert out["rollback_ttl_s"] == 30
    assert out["proposal_digest"]
    assert out["actions"] == ["open_ticket"]


def test_t2_assign_ticket_auto_executes_without_rollback():
    """T2 是纯软件状态变更（可人工纠正），不属于物理红线，默认自动执行。"""
    proposal = {"evidence_refs": ["e1"],
                "actions": [{"type": "assign_ticket", "staff_id": 7}]}
    out = decide_policy("anomaly_explain", {"category": "燃气"}, proposal, {})
    assert out["policy_decision"] == ALLOW
    assert out["price_tag"] == "T2"
    # 无 30s 无损撤回窗口（物理红线动作则根本不在动作表内）。
    assert out["rollback_ttl_s"] == 0
    assert out["auto_executed_by_policy"] is True


def test_proposal_digest_stable():
    p = {"evidence_refs": ["a", "b"],
         "actions": [{"type": "open_ticket", "metric": "m", "rule_id": "r"}]}
    a = decide_policy("anomaly_explain", {"category": "燃气"}, p, {})
    b = decide_policy("anomaly_explain", {"category": "燃气"}, dict(p), {})
    assert a["proposal_digest"] == b["proposal_digest"]


# ---------------------------------------------------------------- T2 自动执行 / 人工复核可选
def test_t2_dispatch_auto_by_default():
    """默认全自动：派单是软件动作、可在看板人工纠正，不属物理红线。"""
    proposal = {"evidence_refs": ["item_1"],
                "actions": [{"type": "dispatch_item", "item_id": 1, "station_id": 2}]}
    out = decide_policy("dispatch_hint", {"category": "尽快派单"}, proposal, {})
    assert out["policy_decision"] == ALLOW
    assert out["price_tag"] == "T2"
    assert out["scenario_max_price_tag"] == "T2"
    assert out["rollback_ttl_s"] == 0
    assert out["auto_executed_by_policy"] is True


def test_t2_dispatch_need_human_in_review_mode():
    """人工复核模式打开时，软件 T2 退回人工确认（严格复核选项）。"""
    proposal = {"evidence_refs": ["item_1"],
                "actions": [{"type": "dispatch_item", "item_id": 1, "station_id": 2}]}
    out = decide_policy("dispatch_hint", {"category": "尽快派单"}, proposal, {},
                        require_human_t2=True)
    assert out["policy_decision"] == NEED_HUMAN
    assert out["price_tag"] == "T2"


def test_t2_dispatch_allow_after_confirm():
    proposal = {"evidence_refs": ["item_1"],
                "actions": [{"type": "dispatch_item", "item_id": 1, "station_id": 2}]}
    out = decide_policy("dispatch_hint", {"category": "尽快派单"}, proposal, {},
                        confirmed=True, session_role="lead")
    assert out["policy_decision"] == ALLOW
    assert out["price_tag"] == "T2"
    # T2 没有 30s 撤回窗口——只能走 ticket_close 等补偿通道。
    assert out["rollback_ttl_s"] == 0


def test_t2_mixed_with_t1_peaks_at_t2():
    proposal = {"evidence_refs": ["e1"],
                "actions": [{"type": "urge_item", "item_id": 1},
                            {"type": "dispatch_item", "item_id": 1, "station_id": 2}]}
    out = decide_policy("dispatch_hint", {"category": "尽快派单"}, proposal, {})
    assert out["price_tag"] == "T2"
    assert out["policy_decision"] == ALLOW


# ---------------------------------------------------------------- 白名单闸门
def test_action_not_in_scenario_whitelist_deny():
    """dispatch_hint 不允许 open_ticket；compliance_qa 不允许 dispatch_item。"""
    proposal = {"evidence_refs": ["e1"],
                "actions": [{"type": "open_ticket", "metric": "m", "rule_id": "r"}]}
    out = decide_policy("dispatch_hint", {"category": "尽快派单"}, proposal, {})
    assert out["policy_decision"] == DENY
    assert "白名单" in out["reason"]

    proposal2 = {"evidence_refs": ["e1"],
                 "actions": [{"type": "dispatch_item", "item_id": 1, "station_id": 2}]}
    out2 = decide_policy("compliance_qa", {"category": "留样"}, proposal2, {})
    assert out2["policy_decision"] == DENY


def test_unregistered_action_deny():
    """T3（关阀/退款）根本不登记，L2 直接 DENY。"""
    proposal = {"evidence_refs": ["e1"],
                "actions": [{"type": "close_gas_valve"}]}
    out = decide_policy("anomaly_explain", {"category": "燃气"}, proposal, {})
    assert out["policy_decision"] == DENY
    assert "未登记" in out["reason"]


def test_non_mapping_action_deny():
    proposal = {"evidence_refs": ["e1"], "actions": ["open_ticket"]}
    out = decide_policy("anomaly_explain", {"category": "燃气"}, proposal, {})
    assert out["policy_decision"] == DENY


# ---------------------------------------------------------------- 场景天花板
def test_scenario_max_price_tag_table():
    """含无通用逆操作动作的场景天花板为 T2；纯建单场景仍为 T1。"""
    expected = {
        "anomaly_explain": "T2",
        "dispatch_hint": "T2",
        "compliance_qa": "T1",
        "violation_explain": "T2",
    }
    for scenario, tag in expected.items():
        # 用空 proposal 拿到 scenario_max_price_tag 即可（此时整体 SILENT_ARCHIVE）。
        out = decide_policy(scenario, {"category": "其他"}, None, {})
        assert out["scenario_max_price_tag"] == tag, scenario
