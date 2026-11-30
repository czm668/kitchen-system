# -*- coding: utf-8 -*-
"""AI 执行边界的动作价签（T0/T1/T2/T3）闭环测试。

判据仍是"因为 AI 的参与，系统里实际发生了什么"：
- T1：核验通过就经既有通道建单（合规整改 / 视觉复检），30s 内可撤回；
- T2：未确认零写入，确认后走既有派单通道改订单状态；
- T3：关阀/退款等终局动作不登记进 ACTION_REGISTRY；
- 权限/幻觉/伪造目标一律挡在业务系统之外。
"""
from __future__ import annotations

import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from api_support import force_session, make_server, make_state
from kitchen.ai import rollback_t1, scene_act
from kitchen.ai.events import list_events
from kitchen.ai.actions import ACTION_REGISTRY, validate_actions
from kitchen.ai.facts import (gather_compliance_facts, gather_dispatch_facts,
                              gather_violation_facts)
from kitchen.ai.specs import SCENARIO_ACTIONS, rule_dispatch_hint


# ---------------------------------------------------------------- 价签注册表
def test_t3_actions_are_absent_from_registry():
    """关阀/断电/退款/改阈值属于 T3，AI 永远拿不到入口。"""
    for kind in ("close_gas_valve", "cut_power", "restore_power",
                 "refund", "approve_refund", "save_params", "set_amount"):
        assert kind not in ACTION_REGISTRY


def test_price_tag_mapping_matches_task_spec():
    """#40 D1–D3：ACTION_REGISTRY 的 price_tag 必须按指定映射登记。"""
    # assign_ticket / urge_item 无安全通用逆操作（无 unack/unurge 受控通道），
    # 不能自动执行后谎称可撤回——降为 T2 审计型，须真人确认 + 目标域权限。
    expected = {
        "open_ticket": "T1", "assign_ticket": "T2", "urge_item": "T2",
        "dispatch_item": "T2", "ticket_ack": "T2", "ticket_close": "T2",
        "guest_review": "T2", "sold_out": "T2",
    }
    for kind, tag in expected.items():
        assert ACTION_REGISTRY[kind].price_tag == tag, kind
    # 价签只能取 T0/T1/T2；T3 不进注册表。
    assert all(spec.price_tag in ("T0", "T1", "T2")
               for spec in ACTION_REGISTRY.values())


def test_t2_actions_carry_target_domain_permission():
    """T2 必须显式声明目标域权限，T1 不需要。"""
    for kind, spec in ACTION_REGISTRY.items():
        if spec.price_tag == "T2":
            assert spec.permission, kind
            assert spec.needs_confirm is True, kind
        else:
            assert spec.needs_confirm is False, kind


def test_scenario_action_whitelists_are_disjoint_on_dangerous_actions():
    for scenario, kinds in SCENARIO_ACTIONS.items():
        assert "dispatch_item" in kinds or "open_ticket" in kinds
        assert not any(k in kinds for k in
                       ("close_gas_valve", "cut_power", "refund", "save_params"))


# ---------------------------------------------------------------- 真实取数
def test_dispatch_facts_come_from_board_candidates():
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        order = state.orders.place_order(items=[(1, 1)])
        facts = gather_dispatch_facts(state)
        assert facts["source"] == "runtime"
        iid = order.items[0].id
        assert any(row["item_id"] == iid for row in facts["queue"])
        assert all(int(row["item_id"]) > 0 and int(row["station_id"]) > 0
                   for row in facts["dispatch_candidates"])
        assert f"item_{iid}" in facts["evidence_ids"]


def test_dispatch_facts_rank_urgent_item_first():
    """AI 的排序依据必须来自交期/催菜，离线兜底也选同一单。"""
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        state.orders.place_order(items=[(1, 1)])
        urgent = state.orders.place_order(items=[(2, 1)]).items[0].id
        state.orders.urge(urgent, actor="tester", now=state.to_datetime())
        facts = gather_dispatch_facts(state)
        assert [row["item_id"] for row in facts["queue"]][0] == urgent
        assert facts["queue"][0]["urgency_score"] > facts["queue"][1]["urgency_score"]
        assert facts["dispatch_candidates"][0]["item_id"] == urgent
        proposal = rule_dispatch_hint(facts).get("proposal") or {}
        assert proposal["actions"][0]["item_id"] == urgent
        assert "优先分" in proposal["actions"][0]["reason"]


def test_compliance_facts_are_not_empty_frontend_placeholder():
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        facts = gather_compliance_facts(state, question="留样")
        assert facts["source"] == "runtime"
        assert len(facts["items"]) == 6
        assert facts["question"] == "留样"
        assert all(f"check_{row['key']}" in facts["evidence_ids"]
                   for row in facts["items"])


def test_violation_facts_read_live_disposal_when_wired(monkeypatch):
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        fake = SimpleNamespace(tickets=lambda *, state=None: [
            SimpleNamespace(to_payload=lambda: {
                "id": "v1", "kind": "smoking", "station_id": 3,
                "label": "工位吸烟", "evidence_dir": "/tmp/ev",
                "power_cut": True, "repeated": True,
            })]
        )
        monkeypatch.setattr(state, "vision_disposal", fake, raising=False)
        facts = gather_violation_facts(state, station_id=3)
        assert facts["tickets"][0]["kind"] == "smoking"
        assert "violation_v1" in facts["evidence_ids"]


# ---------------------------------------------------------------- T1 执行
def test_compliance_creates_remediation_ticket_for_real_gap(monkeypatch):
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))

        def fake_checklist(*args, **kwargs):
            return {
                "date": "2026-11-25", "overall": "fail", "overall_label": "有缺口",
                "items": [{
                    "key": "retention", "label": "留样", "state": "fail",
                    "checked": 3, "passed": 1, "gaps": ["留样不足 125g"],
                }],
            }

        monkeypatch.setattr(state.compliance, "checklist", fake_checklist)
        out = scene_act(state, "compliance_qa", actor="组长甲", question="留样")
        ex = out["execution"]
        assert ex["verified"] is True and ex["executed"] is True
        assert ex["fallback_used"] is False
        assert len(ex["tickets"]) == 1
        opened = state.rule_tickets.tickets()
        assert len(opened) == 1
        assert "留样" in opened[0].message
        assert any(e.action == "ai.compliance_qa_execute" and e.source == "ai_hint"
                   for e in state.audit.entries())


def test_t1_rollback_closes_only_ai_ticket_and_updates_original_event(monkeypatch):
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        monkeypatch.setattr(state.compliance, "checklist", lambda *a, **kw: {
            "date": "2026-11-25", "overall": "fail", "items": [{
                "key": "retention", "label": "留样", "state": "fail",
                "checked": 1, "passed": 0, "gaps": ["留样不足"],
            }],
        })
        session = force_session("lead", "lead")
        out = scene_act(state, "compliance_qa", session=session, question="留样")
        key = out["execution"]["rollback_of"]
        assert len(key) == 64 and out["execution"]["rollback_ttl"] == 30
        rolled = rollback_t1(state, key, session=session)
        assert rolled["rolled_back"] is True
        assert state.rule_tickets.tickets()[0].state == "closed"
        assert list_events(state)[0]["result_enum"] == "rolled_back"
        assert list_events(state)[0]["pending_delta"] == 0
        assert any(e.source == "ai_rollback" and e.action == "ticket.close"
                   for e in state.audit.entries())
        assert rollback_t1(state, key, session=session)["idempotent"] is True
        state.ai._executions[key]["expires_at"] = state.wall_epoch() - 1
        state.ai._executions[key]["rolled_back"] = False
        with pytest.raises(ValueError, match="30 秒"):
            rollback_t1(state, key, session=session)


def test_repeated_t1_proposal_has_independent_rollback_and_audit(monkeypatch):
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        monkeypatch.setattr(state.compliance, "checklist", lambda *a, **kw: {
            "date": "2026-11-25", "overall": "fail", "items": [{
                "key": "retention", "label": "留样", "state": "fail",
                "checked": 1, "passed": 0, "gaps": ["留样不足"],
            }],
        })
        session = force_session("lead", "lead")
        first = scene_act(state, "compliance_qa", session=session, question="留样")
        first_ticket = state.rule_tickets.tickets()[0]
        state.rule_tickets.close(first_ticket.id)
        second = scene_act(state, "compliance_qa", session=session, question="留样")
        first_key = first["execution"]["rollback_of"]
        second_key = second["execution"]["rollback_of"]
        assert first_key != second_key
        assert len(list_events(state)) == 2
        rollback_t1(state, first_key, session=session)
        assert first_ticket.state == "closed"
        assert state.rule_tickets.tickets()[1].state == "open"
        rows = list_events(state)
        assert sum(row["result_enum"] == "rolled_back" for row in rows) == 1
        assert sum(row["result_enum"] == "executed" for row in rows) == 1


def test_ai_open_ticket_forces_rollback_compatible_type():
    from kitchen.ai.actions import _exec_open_ticket

    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        out = _exec_open_ticket(
            state,
            {"rule_id": "ai:test", "metric": "m", "ticket_type": "custom", "reason": "x"},
            {"evidence_refs": ["e1"]}, "ai", force_session("ai", "manager"),
        )
        assert out["result"] == "created"
        assert state.rule_tickets.tickets()[0].ticket_type == "ai_recommended"


def test_compliance_no_gap_means_no_ticket():
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        out = scene_act(state, "compliance_qa", actor="组长甲")
        assert out["execution"]["executed"] is False
        assert not state.rule_tickets.tickets()


def test_violation_creates_recheck_ticket_from_real_ticket(monkeypatch):
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        fake = SimpleNamespace(tickets=lambda *, state=None: [
            SimpleNamespace(to_payload=lambda: {
                "id": "v1", "kind": "smoking", "station_id": 3,
                "label": "工位吸烟", "evidence_dir": "/tmp/ev",
                "power_cut": True, "repeated": True,
            })]
        )
        monkeypatch.setattr(state, "vision_disposal", fake, raising=False)
        out = scene_act(state, "violation_explain", actor="组长甲", station_id=3)
        ex = out["execution"]
        assert ex["verified"] is True and ex["executed"] is True
        assert len(ex["tickets"]) == 1
        assert "ST3" in state.rule_tickets.tickets()[0].message


# ---------------------------------------------------------------- T2 执行
def test_urge_and_assign_have_no_safe_inverse_and_need_confirmation():
    """assign/urge 无 unack/unurge 受控通道：必须 T2 + 确认 + 目标域权限。

    绝不登记成可自动执行 + 30s 撤回——那只会记 rolled_back 假成功，
    而工单仍 acknowledged、urge_count 仍 +1，原状态并未恢复。
    """
    from kitchen.ai.policy import decide_policy

    for kind, perm in (("assign_ticket", "ticket.write"), ("urge_item", "order.write")):
        spec = ACTION_REGISTRY[kind]
        assert spec.price_tag == "T2", kind
        assert spec.needs_confirm is True, kind
        assert spec.permission == perm, kind

    # 含 assign 的混案：未确认 -> NEED_HUMAN，无撤回窗口、无 proposal_digest。
    proposal = {
        "evidence_refs": ["e1"],
        "actions": [{"type": "open_ticket", "metric": "m", "rule_id": "r"},
                    {"type": "assign_ticket", "staff_id": 1}],
    }
    pol = decide_policy("anomaly_explain", {"category": "燃气"}, proposal, {},
                        confirmed=False)
    assert pol["policy_decision"] == "NEED_HUMAN"
    assert pol["price_tag"] == "T2"
    assert pol["rollback_ttl_s"] == 0 and pol["proposal_digest"] == ""

    # 纯 open_ticket 案才保留 T1 的 30s 撤回窗口。
    pure = {"evidence_refs": ["e1"],
            "actions": [{"type": "open_ticket", "metric": "m", "rule_id": "r"}]}
    pol_open = decide_policy("compliance_qa", {"category": "留样"}, pure, {},
                             confirmed=False)
    assert pol_open["price_tag"] == "T1"
    assert pol_open["policy_decision"] == "ALLOW"
    assert pol_open["rollback_ttl_s"] == 30 and pol_open["proposal_digest"]


def test_urge_without_confirmation_leaves_urge_count_unchanged():
    """派单场景离线兜底含 urge 时，未确认不得累加催菜数。"""
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        order = state.orders.place_order(items=[(1, 1)])
        iid = order.items[0].id
        before = state.orders.item(iid)[1].urge_count
        session = force_session("lead-1", "lead")
        out = scene_act(state, "dispatch_hint", session=session)
        # 派单兜底为 dispatch_item(T2)：未确认零写入。
        assert out["execution"]["pending_confirmation"] is True
        assert state.orders.item(iid)[1].urge_count == before


def test_dispatch_without_confirmation_writes_nothing():
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        order = state.orders.place_order(items=[(1, 1)])
        iid = order.items[0].id
        session = force_session("lead-1", "lead")
        out = scene_act(state, "dispatch_hint", session=session)
        assert out["execution"]["pending_confirmation"] is True
        assert out["execution"]["executed"] is False
        assert state.orders.item(iid)[1].state.value == "pending"


def test_dispatch_after_confirmation_goes_through_existing_channel():
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        order = state.orders.place_order(items=[(1, 1)])
        iid = order.items[0].id
        session = force_session("lead-1", "lead")
        preview = scene_act(state, "dispatch_hint", session=session)
        assert preview["execution"]["pending_confirmation"] is True
        out = scene_act(state, "dispatch_hint", session=session, confirmed=True)
        ex = out["execution"]
        assert ex["verified"] is True and ex["executed"] is True
        assert ex["actions"][0]["result"] == "dispatched"
        assert state.orders.item(iid)[1].state.value == "dispatched"
        assert any(e.action == "order.dispatch" and e.source == "ai_hint"
                   for e in state.audit.entries())


def test_dispatch_requires_target_domain_permission_even_when_confirmed():
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        state.orders.place_order(items=[(1, 1)])
        viewer = force_session("watch", "viewer")
        preview = scene_act(state, "dispatch_hint", session=viewer)
        assert preview["execution"]["pending_confirmation"] is True
        out = scene_act(state, "dispatch_hint", session=viewer, confirmed=True)
        ex = out["execution"]
        assert ex["actions"][0]["result"] == "blocked"
        assert "order.write" in ex["actions"][0]["error"]
        # 跑过执行器 != 业务已落地：回执必须把"被边界拦截"说清楚。
        assert ex["attempted"] == 1 and ex["succeeded"] == 0
        assert ex["status"] == "blocked" and ex["executed"] is False
        assert state.orders.item(1)[1].state.value == "pending"


# ---------------------------------------------------------------- 幻觉闸门
def test_forged_dispatch_target_is_rejected():
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        state.orders.place_order(items=[(1, 1)])
        facts = gather_dispatch_facts(state)
        bad = {
            "evidence_refs": [facts["evidence_ids"][0]],
            "actions": [{"type": "dispatch_item", "item_id": 1, "station_id": 999}],
        }
        ok, errors = validate_actions(bad, facts, allowed=set(SCENARIO_ACTIONS["dispatch_hint"]))
        assert ok is False
        assert any("候选集" in e for e in errors)


def test_forged_urge_target_is_rejected():
    """催办虽是 T1，也必须指向本次取数里的真实子项。"""
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        state.orders.place_order(items=[(1, 1)])
        facts = gather_dispatch_facts(state)
        bad = {
            "evidence_refs": [facts["evidence_ids"][0]],
            "actions": [{"type": "urge_item", "item_id": 999999}],
        }
        ok, errors = validate_actions(bad, facts, allowed=set(SCENARIO_ACTIONS["dispatch_hint"]))
        assert ok is False
        assert any("催办目标" in e for e in errors)


def test_assign_ticket_cannot_ack_forged_ticket():
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        facts = {
            "evidence_ids": ["staff_1"], "on_duty": [{"staff_id": 1, "name": "张三"}],
            "tickets": [{"id": 7}],
        }
        bad = {
            "evidence_refs": ["staff_1"],
            "actions": [{"type": "assign_ticket", "staff_id": 1, "ticket_id": 999}],
        }
        ok, errors = validate_actions(bad, facts, allowed={"assign_ticket"})
        assert ok is False
        assert any("指派工单不在真实台账" in e for e in errors)


def test_hallucinated_compliance_check_key_is_rejected():
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        facts = gather_compliance_facts(state)
        bad = {
            "evidence_refs": ["check_fake_item"],
            "actions": [{"type": "open_ticket", "metric": "fake_item",
                         "rule_id": "compliance:fake_item"}],
        }
        ok, errors = validate_actions(bad, facts, allowed=set(SCENARIO_ACTIONS["compliance_qa"]))
        assert ok is False
        assert any("证据引用不存在" in e for e in errors)


# ---------------------------------------------------------------- HTTP 边界
def test_act_route_enforces_permission_and_confirmation():
    with tempfile.TemporaryDirectory() as d:
        server = make_server(Path(d))
        server.state.orders.place_order(items=[(1, 1)])
        viewer = force_session("watch", "viewer")
        lead = force_session("lead-1", "lead")

        status, _ = server.router.call(
            "POST", "/api/ai/act/dispatch_hint", data={}, session=viewer)
        assert status in (401, 403)

        status, body = server.router.call(
            "POST", "/api/ai/act/dispatch_hint", data={}, session=lead)
        assert status == 200
        assert body["data"]["execution"]["pending_confirmation"] is True
        assert server.state.orders.item(1)[1].state.value == "pending"

        status, body = server.router.call(
            "POST", "/api/ai/act/dispatch_hint",
            data={"confirmed": True, "manual_confirmed": True,
                  "station_id": 999}, session=lead)
        assert status == 200
        assert server.state.orders.item(1)[1].state.value == "dispatched"


def test_act_route_forwards_preview_binding(monkeypatch):
    from kitchen.api import ai_api

    captured = {}

    def fake_scene_act(state, scenario, **kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(ai_api, "scene_act", fake_scene_act)
    session = force_session("lead-1", "lead")
    result = ai_api._scene_act(
        object(), session, {"scenario": "dispatch_hint"},
        {"confirmed": True, "manual_confirmed": True,
         "preview_token": "preview-token", "proposal_digest": "a" * 64,
         "limit": 3},
    )
    assert result == {"ok": True}
    assert captured["preview_token"] == "preview-token"
    assert captured["proposal_digest"] == "a" * 64
    assert captured["limit"] == 3
    assert captured["confirmed"] is True


def test_act_route_ignores_forged_facts_in_body():
    with tempfile.TemporaryDirectory() as d:
        server = make_server(Path(d))
        server.state.orders.place_order(items=[(1, 1)])
        session = force_session("lead-1", "lead")
        forged = {"queue": [{"item_id": 999}], "dispatch_candidates": [
            {"item_id": 999, "station_id": 999}]}
        status, preview = server.router.call(
            "POST", "/api/ai/act/dispatch_hint",
            data=forged, session=session)
        assert status == 200
        assert preview["data"]["execution"]["pending_confirmation"] is True

        status, body = server.router.call(
            "POST", "/api/ai/act/dispatch_hint",
            data={**forged, "confirmed": True, "manual_confirmed": True},
            session=session)
        assert status == 200
        digest = body["data"]["facts_digest"]
        assert all(row["item_id"] != 999 for row in digest["candidates"])
        assert body["data"]["execution"]["actions"][0]["item_id"] == 1


def test_act_route_json_false_keeps_t2_pending_with_zero_writes():
    """真正的 JSON false 是合法布尔值，但双确认不成立，必须零动作零工单。"""
    with tempfile.TemporaryDirectory() as d:
        server = make_server(Path(d))
        server.state.orders.place_order(items=[(1, 1)])
        session = force_session("lead-1", "lead")
        status, body = server.router.call(
            "POST", "/api/ai/act/dispatch_hint",
            data={"confirmed": False, "manual_confirmed": False}, session=session)
        assert status == 200
        execution = body["data"]["execution"]
        assert execution["pending_confirmation"] is True
        assert execution["actions"] == [] and execution["tickets"] == []
        assert server.state.orders.item(1)[1].state.value == "pending"
        assert not server.state.rule_tickets.tickets()


@pytest.mark.parametrize("payload", [
    {"confirmed": "false", "manual_confirmed": True},
    {"confirmed": True, "manual_confirmed": "false"},
    {"confirmed": 1, "manual_confirmed": True},
    {"confirmed": True, "manual_confirmed": 0},
    {"confirmed": None, "manual_confirmed": True},
    {"confirmed": True, "manual_confirmed": None},
    {"confirmed": [], "manual_confirmed": {}},
])
def test_act_route_rejects_non_boolean_confirmation_without_writes(payload):
    """字符串/数字/null/容器不能借 bool() 变 true，必须 HTTP 400 且零写入。"""
    with tempfile.TemporaryDirectory() as d:
        server = make_server(Path(d))
        server.state.orders.place_order(items=[(1, 1)])
        session = force_session("lead-1", "lead")
        status, _ = server.router.call(
            "POST", "/api/ai/act/dispatch_hint", data=payload, session=session)
        assert status == 400
        assert server.state.orders.item(1)[1].state.value == "pending"
        assert not server.state.rule_tickets.tickets()
