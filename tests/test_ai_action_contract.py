"""AI 工单、客诉与沽清动作的行为保持契约。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from api_support import data_of, force_session, make_server, make_state
from kitchen.ai.actions import execute_actions


def _execute(state, kind, target_key, target, *, session=None, **fields):
    facts = {
        "evidence_ids": ["evidence-1"],
        "tickets": [{"id": str(target)}],
        "complaints": [{"id": str(target)}],
        "dishes": [{"id": str(target)}],
    }
    proposal = {
        "evidence_refs": ["evidence-1"],
        "actions": [{"type": kind, target_key: target, **fields}],
    }
    return execute_actions(
        state, proposal, facts, actor="ai", session=session,
        executors=state.ai.action_executors,
    )


def _ticket(state, *, ticket_type="cleanup"):
    return state.rule_tickets.open(
        rule_id="ai-contract", metric="temperature",
        ticket_type=ticket_type, message="测试工单",
    )


def _trace(state):
    operations = []
    record = state.audit.record
    emit = state.emit

    def traced_record(**kwargs):
        operations.append(("audit", kwargs["action"]))
        return record(**kwargs)

    def traced_emit(kind, payload):
        operations.append(("event", kind))
        return emit(kind, payload)

    state.audit.record = traced_record
    state.emit = traced_emit
    return operations


def _complaint(state):
    server = make_server(state.config.var_dir.parent, state=state)
    guest = data_of(server, "POST", "/api/customer/session",
                    table_id=3, guest_key="g-ai-contract")
    order = data_of(server, "POST", "/api/customer/orders",
                    customer_token=guest["customer_token"], table_id=3,
                    items=[{"code": "D-QJRS", "qty": 1}])
    submitted = data_of(
        server, "POST", "/api/customer/guest/complaints",
        customer_token=guest["customer_token"], guest_key=guest["guest_key"],
        text="菜里有异物，要求退款", order_id=order["order_id"],
        wants_refund=True,
        evidences=[{"kind": "photo", "content": "现场照片"}],
        client_event_id="ai-contract-submit",
    )
    return next(
        complaint for complaint in state.guest.all_complaints()
        if complaint.complaint_no == submitted["complaint_no"]
    )


def test_ai_ticket_ack_preserves_receipt_audit_event_and_ignored_source(tmp_path):
    state = make_state(tmp_path)
    ticket = _ticket(state)
    session = force_session("lead-1", "lead")
    operations = _trace(state)

    result = _execute(state, "ticket_ack", "ticket_id", f"rule-{ticket.id}",
                      session=session)

    assert result["status"] == "ok" and result["executed"] is True
    assert result["attempted"] == result["succeeded"] == 1
    assert result["actions"] == [{
        "type": "ticket_ack", "result": "acked",
        "ticket_id": f"rule-{ticket.id}",
    }]
    assert state.rule_tickets.ticket(ticket.id).state == "acknowledged"
    audit = state.audit.filter(action="ticket.ack")[-1]
    assert audit.actor == "lead-1" and audit.role == "lead"
    assert audit.after == {"state": "acknowledged"} and audit.source == ""
    assert state.events()[-1]["kind"] == "ticket"
    assert operations == [
        ("audit", "ticket.ack"), ("event", "ticket"),
        ("audit", "ai.action_execute"),
    ]


def test_ai_ticket_close_preserves_default_note_source_and_event(tmp_path):
    state = make_state(tmp_path)
    ticket = _ticket(state)
    session = force_session("lead-1", "lead")
    operations = _trace(state)

    result = _execute(state, "ticket_close", "ticket_id", f"rule-{ticket.id}",
                      session=session)

    assert result["status"] == "ok" and result["executed"] is True
    assert result["actions"] == [{
        "type": "ticket_close", "result": "closed",
        "ticket_id": f"rule-{ticket.id}",
    }]
    closed = state.rule_tickets.ticket(ticket.id)
    assert closed.state == "closed"
    assert closed.notes == ["AI 建议复核后关单"]
    audit = state.audit.filter(action="ticket.close")[-1]
    assert audit.before == {"state": "closed"}
    assert audit.after == {"state": "closed"}
    assert audit.detail == "AI 建议复核后关单" and audit.source == "ai_hint"
    assert operations == [
        ("audit", "ticket.close"), ("event", "ticket"),
        ("audit", "ai.action_execute"),
    ]


def test_ai_guest_review_preserves_selected_evidence_and_receipt(tmp_path):
    state = make_state(tmp_path)
    complaint = _complaint(state)
    evidence_id = complaint.evidences[0].id
    before_version = complaint.version
    session = force_session("lead-1", "lead")
    operations = _trace(state)

    result = _execute(
        state, "guest_review", "complaint_id", complaint.id,
        session=session, evidence_ids=[evidence_id],
    )

    assert result["status"] == "ok" and result["executed"] is True
    assert result["actions"] == [{
        "type": "guest_review", "result": "reviewed",
        "complaint_id": str(complaint.id), "state": "evidence_ok",
    }]
    reviewed = state.guest.complaint(complaint.id)
    assert reviewed.state == "evidence_ok"
    assert reviewed.reviewer == "lead-1" and reviewed.version == before_version + 1
    assert reviewed.evidences[0].verified is True
    assert reviewed.evidences[0].verified_by == "lead-1"
    assert reviewed.evidences[0].note == "AI 建议核实"
    audit = state.audit.filter(action="guest.evidence_review")[-1]
    assert audit.actor == "lead-1" and audit.role == "lead"
    assert audit.after == {"verified": 1, "amount": complaint.amount}
    assert state.events()[-1]["kind"] == "complaint"
    assert operations == [
        ("event", "complaint"), ("audit", "guest.evidence_review"),
        ("audit", "ai.action_execute"),
    ]


def test_ai_sold_out_preserves_receipt_audit_event_and_ignored_source(tmp_path):
    state = make_state(tmp_path)
    dish = state.repo.dish(1)
    assert dish.sold_out is False
    session = force_session("lead-1", "lead")
    operations = _trace(state)

    result = _execute(state, "sold_out", "dish_id", dish.id, session=session)

    assert result["status"] == "ok" and result["executed"] is True
    assert result["actions"] == [{
        "type": "sold_out", "result": "sold_out", "dish_id": dish.id,
    }]
    assert state.repo.dish(dish.id).sold_out is True
    audit = state.audit.filter(action="dish.soldout")[-1]
    assert audit.actor == "lead-1" and audit.role == "lead"
    assert audit.before == {"sold_out": False}
    assert audit.after == {"sold_out": True} and audit.source == ""
    event = state.events()[-1]
    assert event["kind"] == "dish"
    assert event["dish"] == dish.name
    assert event["sold_out"] is True and event["by"] == "lead-1"
    assert operations == [
        ("audit", "dish.soldout"), ("event", "dish"),
        ("audit", "ai.action_execute"),
    ]


def test_all_four_t2_actions_require_a_human_session(tmp_path):
    state = make_state(tmp_path)
    ticket = _ticket(state)
    complaint = _complaint(state)
    cases = (
        ("ticket_ack", "ticket_id", f"rule-{ticket.id}"),
        ("ticket_close", "ticket_id", f"rule-{ticket.id}"),
        ("guest_review", "complaint_id", complaint.id),
        ("sold_out", "dish_id", 1),
    )

    for kind, key, target in cases:
        result = _execute(state, kind, key, target, session=None)
        assert result["status"] == "blocked" and result["executed"] is False
        assert result["actions"] == [{
            "type": kind, "result": "blocked", "error": "T2 价签动作需要真人会话",
        }]

    assert state.rule_tickets.ticket(ticket.id).state == "open"
    assert state.guest.complaint(complaint.id).state == "submitted"
    assert state.repo.dish(1).sold_out is False
    blocked_audits = state.audit.filter(action="ai.action_execute")
    assert len(blocked_audits) == 4
    assert all(entry.after["status"] == "blocked" for entry in blocked_audits)
    assert not state.audit.filter(action="ticket.ack")
    assert not state.audit.filter(action="ticket.close")
    assert not state.audit.filter(action="guest.evidence_review")
    assert not state.audit.filter(action="dish.soldout")


def test_all_four_t2_actions_enforce_target_domain_permissions(tmp_path):
    state = make_state(tmp_path)
    ticket = _ticket(state)
    complaint = _complaint(state)
    viewer = force_session("viewer-1", "viewer")
    operator = force_session("operator-1", "operator")
    cases = (
        ("ticket_ack", "ticket_id", f"rule-{ticket.id}", viewer),
        ("ticket_close", "ticket_id", f"rule-{ticket.id}", viewer),
        ("guest_review", "complaint_id", complaint.id, operator),
        ("sold_out", "dish_id", 1, operator),
    )

    for kind, key, target, session in cases:
        result = _execute(state, kind, key, target, session=session)
        permission = {
            "ticket_ack": "ticket.write", "ticket_close": "ticket.write",
            "guest_review": "guest.review", "sold_out": "recipe.write",
        }[kind]
        assert result["status"] == "blocked" and result["executed"] is False
        assert result["actions"] == [{
            "type": kind, "result": "blocked", "error": f"缺少权限 {permission}",
        }]

    assert state.rule_tickets.ticket(ticket.id).state == "open"
    assert state.guest.complaint(complaint.id).state == "submitted"
    assert state.repo.dish(1).sold_out is False
    blocked_audits = state.audit.filter(action="ai.action_execute")
    assert len(blocked_audits) == 4
    assert all(entry.after["status"] == "blocked" for entry in blocked_audits)
    assert not state.audit.filter(action="ticket.ack")
    assert not state.audit.filter(action="ticket.close")
    assert not state.audit.filter(action="guest.evidence_review")
    assert not state.audit.filter(action="dish.soldout")


def test_executor_exception_is_a_failed_receipt_not_an_http_error(tmp_path):
    state = make_state(tmp_path)
    ticket = _ticket(state)
    session = force_session("lead-1", "lead")

    def fail(*_args):
        raise RuntimeError("工单通道不可用")

    executors = dict(state.ai.action_executors)
    executors["ticket_ack"] = fail
    facts = {"evidence_ids": ["e"], "tickets": [{"id": f"rule-{ticket.id}"}]}
    result = execute_actions(
        state, {"evidence_refs": ["e"], "actions": [{
            "type": "ticket_ack", "ticket_id": f"rule-{ticket.id}",
        }]}, facts, session=session, executors=executors,
    )

    assert result["status"] == "failed" and result["executed"] is False
    assert result["failed"] == 1 and result["attempted"] == 1
    assert result["actions"] == [{
        "type": "ticket_ack", "result": "failed", "error": "工单通道不可用",
    }]
    assert state.rule_tickets.ticket(ticket.id).state == "open"
    assert not state.audit.filter(action="ticket.ack")
    assert state.audit.filter(action="ai.action_execute")[-1].after["status"] == "failed"


def test_ai_command_execution_uses_fake_ports_without_app_state():
    from kitchen.ai.service import AiService
    from kitchen.guest.llm import RuleProvider

    calls = []
    actor = SimpleNamespace(subject="lead-1", role="lead")

    class Tickets:
        def acknowledge(self, ticket_id, *, actor, source=""):
            calls.append(("ack", ticket_id, actor, source))
            return {"ticket": {"state": "acknowledged"}}

        def close(self, ticket_id, *, actor, note, source=""):
            calls.append(("close", ticket_id, actor, note, source))
            return {"ticket": {"state": "closed"}}

    class Reviews:
        def review(self, complaint_id, *, actor, evidence_ids, note):
            calls.append(("review", complaint_id, actor, evidence_ids, note))
            return {"complaint": {"state": "evidence_ok"}}

    class Dishes:
        def mark_sold_out(self, dish_id, *, actor, source=""):
            calls.append(("dish", dish_id, actor, source))
            return {"dish": {"id": dish_id, "sold_out": True}}

    service = AiService(
        None, provider=RuleProvider(), ticket_commands=Tickets(),
        guest_reviews=Reviews(), dish_commands=Dishes(),
    )

    def run(kind, key, target, **fields):
        facts = {
            "evidence_ids": ["e"], "tickets": [{"id": str(target)}],
            "complaints": [{"id": str(target)}], "dishes": [{"id": str(target)}],
        }
        return execute_actions(
            None, {"evidence_refs": ["e"],
                   "actions": [{"type": kind, key: target, **fields}]},
            facts, session=actor, executors=service.action_executors,
        )

    assert run("ticket_ack", "ticket_id", "rule-7")["status"] == "ok"
    assert run("ticket_close", "ticket_id", "rule-8")["status"] == "ok"
    assert run("guest_review", "complaint_id", 9,
               evidence_ids=[4])["actions"][0]["state"] == "evidence_ok"
    assert run("sold_out", "dish_id", 1)["status"] == "ok"
    assert calls == [
        ("ack", "rule-7", actor, "ai_hint"),
        ("close", "rule-8", actor, "AI 建议复核后关单", "ai_hint"),
        ("review", "9", actor, [4], "AI 建议核实"),
        ("dish", 1, actor, "ai_hint"),
    ]

    assert service.close_ticket(
        "rule-8", actor=actor, note="AI T1 撤回", source="ai_rollback",
    ) == {"ticket": {"state": "closed"}}
    assert calls[-1] == ("close", "rule-8", actor, "AI T1 撤回", "ai_rollback")


def test_ai_does_not_discover_command_ports_from_state():
    from kitchen.ai.service import AiService
    from kitchen.guest.llm import RuleProvider

    state = SimpleNamespace(ticket_commands=object())
    service = AiService(state, provider=RuleProvider())
    actor = SimpleNamespace(subject="lead-1", role="lead")
    result = execute_actions(
        state, {"evidence_refs": ["e"], "actions": [{
            "type": "ticket_ack", "ticket_id": "rule-7",
        }]}, {"evidence_ids": ["e"], "tickets": [{"id": "rule-7"}]},
        session=actor, executors=service.action_executors,
    )

    assert result["status"] == "failed"
    assert result["actions"] == [{
        "type": "ticket_ack", "result": "failed", "error": "工单命令端口未装配",
    }]


def test_permission_policy_is_neutral_with_api_compatible_exception_identity():
    from kitchen.api.auth import AuthError, PermissionDenied, can, require
    from kitchen.application.permissions import (
        AuthError as NeutralAuthError,
        PermissionDenied as NeutralPermissionDenied,
    )

    assert AuthError is NeutralAuthError
    assert PermissionDenied is NeutralPermissionDenied
    assert issubclass(PermissionDenied, AuthError)
    assert PermissionDenied.status == 403
    assert can("lead", "ticket.write") is True
    assert can("viewer", "ticket.write") is False
    assert can("manager", "unknown.permission") is False
    with pytest.raises(PermissionDenied, match="角色 viewer 无 ticket.write 权限"):
        require("viewer", "ticket.write")
