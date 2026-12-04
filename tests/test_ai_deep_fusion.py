# -*- coding: utf-8 -*-
"""AI 深度参与样板（异常归因）的闭环测试。

判据不是"AI 说了什么"，而是"因为 AI 的参与，系统里实际发生了什么"：
工单是否真的建了、是否指派给真实在岗人员、审计是否留痕；以及幻觉方案
是否被挡在业务系统之外。
"""
from __future__ import annotations

import tempfile
import time
from pathlib import Path

import pytest

from api_support import force_session, make_server, make_state
from kitchen.ai import anomaly_act
from kitchen.ai.actions import execute_proposal, verify_proposal
from kitchen.ai.facts import gather_anomaly_facts
from kitchen.ai.specs import rule_anomaly_explain


def _seed_runtime(state, *, gas_end: float = 0.65, n: int = 24) -> None:
    """造一段真实遥测：燃气+排烟温度同升、风机电流下降、B 灶有火。"""
    now = state.wall_epoch()
    for i in range(n):
        state.telemetry.push(
            now - (n - i) * 5,
            {
                "gas_level": 0.18 + (gas_end - 0.18) * i / n,
                "hood_temp": 150 + 6 * i,
                "flame_b": 1.0,
                "sct_current": 1.4 - 0.03 * i,
                "t": 30.0,
            },
        )
    state.duty.presence(1, 2, now=now)


# ---------------------------------------------------------------- 真实取数
def test_facts_come_from_runtime_not_frontend_form():
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        _seed_runtime(state)
        facts = gather_anomaly_facts(state)
        assert facts["source"] == "runtime"
        assert facts["series"]["gas_level"]["points"] == 24
        assert facts["series"]["hood_temp"]["trend"] == "up"
        assert facts["series"]["sct_current"]["trend"] == "down"
        assert "gas_level_peak" in facts["evidence_ids"]
        assert any(row["staff_id"] == 1 for row in facts["on_duty"])
        assert facts["thresholds"]["hood_overheat"] == 280.0


def test_facts_ignore_injected_frontend_fields():
    """前端塞进来的假 facts 不会进聚合器——聚合器只读 state。"""
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        _seed_runtime(state)
        facts = gather_anomaly_facts(state)
        assert "kind" not in facts
        assert "reading" not in facts
        assert facts["series"]["gas_level"]["last"] < 1.0


# ---------------------------------------------------------------- 闭环执行
def test_offline_closure_creates_ticket_assigns_and_audits():
    """断网也要能跑通"建单 → 指派 → 留痕"——这是答辩默认路径。"""
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        state.llm_provider.set_require_human_t2(True)
        _seed_runtime(state)
        session = force_session("lead", "lead")
        preview = anomaly_act(state, actor="组长甲", session=session,
                              confirmed=False)
        assert preview["execution"]["pending_confirmation"] is True
        out = anomaly_act(state, actor="组长甲", session=session,
                          confirmed=True)
        execution = out["execution"]
        assert execution["verified"] is True
        assert execution["executed"] is True
        assert execution["status"] == "ok" and execution["succeeded"] == 2
        assert execution["fallback_used"] is False
        assert len(execution["tickets"]) == 1
        assert execution["assigned"] == ["张三"]
        assert "排烟不畅" in out["advice"]["summary"]
        assert "不关阀" in out["advice"]["summary"]
        ticket = state.rule_tickets.tickets()[0]
        assert "gas_level_peak" in ticket.message
        entries = list(state.audit.entries())
        assert any(e.action == "ai.anomaly_execute" and e.source == "ai_hint"
                   and e.actor == "组长甲" for e in entries)


def test_second_call_deduplicates_ticket():
    """同一次事故不重复开单——复用既有工单台账的去重键。"""
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        _seed_runtime(state)
        session = force_session("lead", "lead")
        anomaly_act(state, session=session, confirmed=False)
        anomaly_act(state, session=session, confirmed=True)
        anomaly_act(state, session=session, confirmed=False)
        out = anomaly_act(state, session=session, confirmed=True)
        assert out["execution"]["actions"][0]["result"] == "deduplicated"
        assert out["execution"]["status"] == "noop"
        assert out["execution"]["succeeded"] == 0
        assert len(state.rule_tickets.tickets()) == 1


def test_t2_confirmation_rejects_a_changed_provider_proposal():
    """预览 A 后模型改口 B：确认必须失效，不能把 B 当成已审方案执行。"""
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        state.llm_provider.set_require_human_t2(True)
        _seed_runtime(state)
        session = force_session("lead", "lead")
        refs = ["gas_level_peak", "hood_temp_trend", "sct_current_trend"]
        proposal_a = {
            "evidence_refs": refs,
            "actions": [
                {"type": "open_ticket", "metric": "gas_level",
                 "rule_id": "guard:gas_surge", "reason": "预览方案 A"},
                {"type": "assign_ticket", "staff_id": 1},
            ],
        }
        proposal_b = {
            "evidence_refs": refs,
            "actions": [
                {"type": "open_ticket", "metric": "gas_level",
                 "rule_id": "guard:gas_surge", "reason": "确认时漂移方案 B"},
                {"type": "assign_ticket", "staff_id": 1},
            ],
        }
        state.llm_provider.swap(_FakeLiveProvider(proposal_a))
        state.llm_provider.preflight()
        preview = anomaly_act(state, session=session, confirmed=False)
        assert preview["execution"]["pending_confirmation"] is True
        assert not state.rule_tickets.tickets()

        state.llm_provider.swap(_FakeLiveProvider(proposal_b))
        state.llm_provider.preflight()
        with pytest.raises(ValueError, match="重新预览"):
            anomaly_act(state, session=session, confirmed=True)
        assert not state.rule_tickets.tickets()
        assert not state.audit.filter(action="ai.anomaly_execute")


def test_t2_confirmation_rejects_changed_request_context_without_writes():
    """同一方案但 points 改变，必要上下文已不同，必须重新预览。"""
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        state.llm_provider.set_require_human_t2(True)
        _seed_runtime(state)
        session = force_session("lead", "lead")
        state.llm_provider.swap(_FakeLiveProvider({
            "evidence_refs": ["gas_level_peak", "hood_temp_trend"],
            "actions": [
                {"type": "open_ticket", "metric": "gas_level",
                 "rule_id": "guard:gas_surge", "reason": "固定方案"},
                {"type": "assign_ticket", "staff_id": 1},
            ],
        }))
        state.llm_provider.preflight()
        preview = anomaly_act(state, session=session, points=120, confirmed=False)
        assert preview["execution"]["pending_confirmation"] is True

        with pytest.raises(ValueError, match="重新预览"):
            anomaly_act(state, session=session, points=121, confirmed=True)
        assert not state.rule_tickets.tickets()
        assert not state.audit.filter(action="ai.anomaly_execute")


def test_t2_confirmation_requires_and_accepts_exact_preview_binding():
    """无预览不能直接执行；错误 digest 被拒，精确 token/digest 才能放行。"""
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        state.llm_provider.set_require_human_t2(True)
        _seed_runtime(state)
        session = force_session("lead", "lead")
        state.llm_provider.swap(_FakeLiveProvider({
            "evidence_refs": ["gas_level_peak", "hood_temp_trend"],
            "actions": [
                {"type": "open_ticket", "metric": "gas_level",
                 "rule_id": "guard:gas_surge", "reason": "固定方案"},
                {"type": "assign_ticket", "staff_id": 1},
            ],
        }))
        state.llm_provider.preflight()
        with pytest.raises(ValueError, match="重新预览"):
            anomaly_act(state, session=session, confirmed=True)
        assert not state.rule_tickets.tickets()

        preview = anomaly_act(state, session=session, confirmed=False)
        token = preview["preview_token"]
        digest = preview["proposal_digest"]
        assert len(token) == 32 and len(digest) == 64
        with pytest.raises(ValueError, match="重新预览"):
            anomaly_act(state, session=session, confirmed=True,
                        preview_token=token, proposal_digest="0" * 64)
        assert not state.rule_tickets.tickets()

        confirmed = anomaly_act(state, session=session, confirmed=True,
                                preview_token=token, proposal_digest=digest)
        assert confirmed["execution"]["executed"] is True
        assert confirmed["preview_token"] == token
        assert len(state.rule_tickets.tickets()) == 1


# ---------------------------------------------------------------- 幻觉闸门
def test_hallucinated_evidence_ref_is_rejected():
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        _seed_runtime(state)
        facts = gather_anomaly_facts(state)
        bad = {
            "evidence_refs": ["gas_level_peak", "sensor_999_imaginary"],
            "actions": [{"type": "open_ticket", "metric": "gas_level",
                         "rule_id": "guard:gas_surge"}],
        }
        ok, errors = verify_proposal(bad, facts)
        assert ok is False
        assert any("证据引用不存在" in e for e in errors)
        result = execute_proposal(state, bad, facts)
        assert result["executed"] is False
        assert not state.rule_tickets.tickets()


def test_forged_staff_id_is_rejected():
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        _seed_runtime(state)
        facts = gather_anomaly_facts(state)
        bad = {
            "evidence_refs": ["gas_level_peak", "hood_temp_trend"],
            "actions": [
                {"type": "open_ticket", "metric": "gas_level",
                 "rule_id": "guard:gas_surge"},
                {"type": "assign_ticket", "staff_id": 99999},
            ],
        }
        ok, errors = verify_proposal(bad, facts)
        assert ok is False
        assert any("不在岗" in e for e in errors)


def test_dangerous_actions_are_not_in_whitelist():
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        _seed_runtime(state)
        facts = gather_anomaly_facts(state)
        bad = {
            "evidence_refs": ["gas_level_peak", "hood_temp_trend"],
            "actions": [{"type": "close_gas_valve"}, {"type": "cut_power"}],
        }
        ok, errors = verify_proposal(bad, facts)
        assert ok is False
        assert len([e for e in errors if "白名单" in e]) == 2


def test_hallucination_falls_back_to_rule_plan_not_noop():
    """幻觉方案作废后用离线保守方案执行——闭环不断，但标记降级。"""
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        _seed_runtime(state)
        facts = gather_anomaly_facts(state)
        bad = {
            "evidence_refs": ["totally_fake"],
            "actions": [{"type": "open_ticket", "metric": "gas_level",
                         "rule_id": "guard:gas_surge"}],
        }
        fallback = rule_anomaly_explain(facts)["proposal"]
        from kitchen.ai.actions import execute_with_fallback
        out = execute_with_fallback(state, bad, facts, fallback, actor="组长甲")
        assert out["fallback_used"] is True
        assert out["rejected_reasons"]
        assert out["executed"] is True
        assert len(out["tickets"]) == 1
        assert out["assigned"] == []
        assert out["actions"][1]["result"] == "blocked"


# ---------------------------------------------------------------- 在线路径
class _FakeLiveProvider:
    """模拟在线模型：返回带真实证据引用的可执行方案。"""

    mode = "live"
    model = "fake-live"

    def __init__(self, proposal):
        self.proposal = proposal

    def complete(self, scenario, facts, *, system_prompt=None):
        return {
            "category": "排烟积热", "sentiment": "calm",
            "summary": "在线判断：风机弱化伴随排烟温升，倾向回流而非泄漏",
            "reply": "建议派在岗人员查排烟管道，维持燃气阀原状",
            "need_human": True, "confidence": 0.86, "tags": [],
            "proposal": self.proposal,
        }


def test_online_provider_proposal_executes_after_verification():
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        state.llm_provider.set_require_human_t2(True)
        _seed_runtime(state)
        facts = gather_anomaly_facts(state)
        good = {
            "evidence_refs": ["gas_level_trend", "hood_temp_trend", "sct_current_trend"],
            "actions": [
                {"type": "open_ticket", "metric": "hood_temp",
                 "rule_id": "guard:hood_overheat", "reason": "在线判断回流"},
                {"type": "assign_ticket", "staff_id": 1},
            ],
        }
        state.llm_provider.swap(_FakeLiveProvider(good))
        state.llm_provider.preflight()
        session = force_session("lead", "lead")
        preview = anomaly_act(state, session=session, confirmed=False)
        assert preview["execution"]["pending_confirmation"] is True
        out = anomaly_act(state, session=session, confirmed=True)
        assert out["advice"]["mode"] == "live"
        assert out["advice"]["proposal"]["actions"][0]["type"] == "open_ticket"
        assert out["execution"]["executed"] is True
        assert out["execution"]["fallback_used"] is False
        assert out["execution"]["assigned"] == ["张三"]
        assert "回流" in state.rule_tickets.tickets()[0].message


# ---------------------------------------------------------------- API 边界
def test_act_route_requires_t2_confirmation_and_ignores_forged_body_facts():
    """含不可通逆的指派，未确认零写入；前端伪造 facts 进不来。"""
    with tempfile.TemporaryDirectory() as d:
        server = make_server(Path(d))
        server.state.llm_provider.set_require_human_t2(True)
        _seed_runtime(server.state)
        session = force_session("lead-1", "lead")
        status, body = server.router.call(
            "POST", "/api/ai/advise/anomaly/act",
            data={"kind": "燃气", "reading": 9999, "station_id": 99},
            session=session,
        )
        assert status == 200
        data = body["data"]
        execution = data["execution"]
        assert execution["executed"] is False
        assert execution["pending_confirmation"] is True
        assert execution["policy_decision"] == "NEED_HUMAN"
        assert execution["price_tag"] == "T2"
        assert not execution["rollback_of"] if "rollback_of" in execution else True
        assert execution["tickets"] == []
        assert len(server.state.rule_tickets.tickets()) == 0
        assert data["facts_digest"]["series"]["gas_level"]["last"] < 1.0
        assert "reading" not in data["facts_digest"]


def test_act_confirm_route_still_writes_with_explicit_confirm():
    """双确认后才走既有工单/指派通道，且不伪造 T1 撤回窗口。"""
    with tempfile.TemporaryDirectory() as d:
        server = make_server(Path(d))
        server.state.llm_provider.set_require_human_t2(True)
        _seed_runtime(server.state)
        session = force_session("lead-1", "lead")
        status, preview = server.router.call(
            "POST", "/api/ai/act/anomaly_explain", data={}, session=session)
        assert status == 200
        assert preview["data"]["execution"]["pending_confirmation"] is True
        status, body = server.router.call(
            "POST", "/api/ai/act/anomaly_explain",
            data={"confirmed": True, "manual_confirmed": True}, session=session)
        assert status == 200
        ex = body["data"]["execution"]
        assert ex["executed"] is True
        assert ex["succeeded"] >= 1
        assert "rollback_of" not in ex
        assert len(server.state.rule_tickets.tickets()) == 1


def test_act_route_requires_advise_permission():
    with tempfile.TemporaryDirectory() as d:
        server = make_server(Path(d))
        _seed_runtime(server.state)
        viewer = force_session("watch", "viewer")
        status, _ = server.router.call(
            "POST", "/api/ai/advise/anomaly/act", data={}, session=viewer)
        assert status in (401, 403)
        assert not server.state.rule_tickets.tickets()


# ---------------------------------------------------------------- 诚实降级
def test_no_telemetry_no_fabricated_ticket():
    """L2 判「其他/无异常」即 SILENT_ARCHIVE：零执行、零工单，不伪造异常。"""
    with tempfile.TemporaryDirectory() as d:
        state = make_state(Path(d))
        out = anomaly_act(state)
        execution = out["execution"]
        assert out["advice"]["category"] == "其他"
        assert execution["verified"] is True
        assert execution["executed"] is False
        assert execution["status"] == "silent_archive"
        assert execution["policy_decision"] == "SILENT_ARCHIVE"
        assert execution["actions"] == [] and execution["tickets"] == []
        assert out["zero_click_closed"] is True
        assert not state.rule_tickets.tickets()
