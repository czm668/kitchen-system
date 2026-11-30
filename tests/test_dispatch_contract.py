# -*- coding: utf-8 -*-
"""派单命令的行为保持契约。"""
from __future__ import annotations

import pytest

from api_support import force_session, make_server, make_state
from kitchen.ai import scene_act
from kitchen.application.order_dispatch import DispatchCommand, DispatchOrderService
from kitchen.process.orders import OrderService
from kitchen.process.repository import MemoryProcessRepository


def _new_order(state):
    return state.orders.place_order(items=[(1, 1)])


def test_manual_dispatch_keeps_response_audit_event_and_domain_detail(tmp_path):
    state = make_state(tmp_path)
    server = make_server(tmp_path, state=state)
    order = _new_order(state)
    item_id = order.items[0].id
    session = force_session("lead-1", "lead")

    status, payload = server.router.call(
        "POST", f"/api/orders/items/{item_id}/dispatch",
        data={"station_id": 1, "source": " ai_hint "}, session=session,
    )

    assert status == 200
    assert payload["data"]["item"] == {
        "id": item_id, "dish": order.items[0].dish_name,
        "state": "dispatched", "station_id": 1, "urge_count": 0,
    }
    audit = state.audit.filter(action="order.dispatch")[-1]
    assert audit.actor == "lead-1" and audit.role == "lead"
    assert audit.target == f"item#{item_id}"
    assert audit.before == {"state": "pending"}
    assert audit.after == {"state": "dispatched", "station_id": 1}
    assert audit.source == " ai_hint "

    domain_event = state.orders.events(order.id)[-1]
    assert domain_event.actor == "lead-1" and domain_event.channel == "web"
    assert domain_event.detail["source"] == "ai_hint"
    business_event = [row for row in state.events() if row["kind"] == "order"][-1]
    assert business_event["item_id"] == item_id
    assert business_event["station_id"] == 1
    assert business_event["state"] == "dispatched"
    assert business_event["by"] == "lead-1"
    assert state.board.occupancy_of(1) is None
    assert state.board.assigned_staff() == {}


def test_manual_dispatch_idempotent_replay_still_audits_and_emits(tmp_path):
    state = make_state(tmp_path)
    server = make_server(tmp_path, state=state)
    order = _new_order(state)
    item_id = order.items[0].id
    session = force_session("lead-1", "lead")

    for _ in range(2):
        status, payload = server.router.call(
            "POST", f"/api/orders/items/{item_id}/dispatch",
            data={"station_id": 1, "client_event_id": "dispatch-retry"},
            session=session,
        )
        assert status == 200
        assert payload["data"]["item"]["state"] == "dispatched"

    dispatch_events = [
        event for event in state.orders.events(order.id)
        if event.detail.get("item_to") == "dispatched"
    ]
    assert len(dispatch_events) == 1
    assert len(state.audit.filter(action="order.dispatch")) == 2
    assert len([row for row in state.events() if row["kind"] == "order"]) == 2


def test_manual_dispatch_does_not_apply_board_candidate_validation(tmp_path):
    state = make_state(tmp_path)
    server = make_server(tmp_path, state=state)
    order = _new_order(state)
    item_id = order.items[0].id

    status, payload = server.router.call(
        "POST", f"/api/orders/items/{item_id}/dispatch",
        data={"station_id": 999}, session=force_session("lead-1", "lead"),
    )

    assert status == 200
    assert payload["data"]["item"]["station_id"] == 999
    assert state.orders.item(item_id)[1].state.value == "dispatched"
    assert state.board.occupancy_of(999) is None


def test_manual_dispatch_rejects_nonpositive_station_without_writes(tmp_path):
    state = make_state(tmp_path)
    server = make_server(tmp_path, state=state)
    order = _new_order(state)
    item_id = order.items[0].id

    status, payload = server.router.call(
        "POST", f"/api/orders/items/{item_id}/dispatch",
        data={"station_id": 0}, session=force_session("lead-1", "lead"),
    )

    assert status == 400
    assert payload["detail"] == "dispatch 需要 station_id"
    assert state.orders.item(item_id)[1].state.value == "pending"
    assert not state.audit.filter(action="order.dispatch")
    assert [row for row in state.events() if row["kind"] == "order"] == []


def test_audit_failure_does_not_roll_back_committed_dispatch(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    server = make_server(tmp_path, state=state)
    order = _new_order(state)
    item_id = order.items[0].id

    def fail_audit(**_kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(state.audit, "record", fail_audit)
    status, _ = server.router.call(
        "POST", f"/api/orders/items/{item_id}/dispatch",
        data={"station_id": 1}, session=force_session("lead-1", "lead"),
    )

    assert status == 500
    assert state.orders.item(item_id)[1].state.value == "dispatched"
    assert len([
        event for event in state.orders.events(order.id)
        if event.detail.get("item_to") == "dispatched"
    ]) == 1
    assert [row for row in state.events() if row["kind"] == "order"] == []


def test_event_failure_does_not_roll_back_committed_dispatch(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    server = make_server(tmp_path, state=state)
    order = _new_order(state)
    item_id = order.items[0].id

    def fail_event(*_args, **_kwargs):
        raise RuntimeError("event unavailable")

    monkeypatch.setattr(state, "emit", fail_event)
    status, _ = server.router.call(
        "POST", f"/api/orders/items/{item_id}/dispatch",
        data={"station_id": 1}, session=force_session("lead-1", "lead"),
    )

    assert status == 500
    assert state.orders.item(item_id)[1].state.value == "dispatched"
    assert len([
        event for event in state.orders.events(order.id)
        if event.detail.get("item_to") == "dispatched"
    ]) == 1
    assert len(state.audit.filter(action="order.dispatch")) == 1


def test_sink_failure_rolls_back_dispatch_before_audit_and_event(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    server = make_server(tmp_path, state=state)
    order = _new_order(state)
    item_id = order.items[0].id

    def fail_sink(_order, _event):
        raise OSError("dispatch sink failed")

    monkeypatch.setattr(state.orders, "_sink", fail_sink)
    status, _ = server.router.call(
        "POST", f"/api/orders/items/{item_id}/dispatch",
        data={"station_id": 1}, session=force_session("lead-1", "lead"),
    )

    assert status == 500
    assert state.orders.item(item_id)[1].state.value == "pending"
    assert state.orders.item(item_id)[1].station_id is None
    assert not [
        event for event in state.orders.events(order.id)
        if event.detail.get("item_to") == "dispatched"
    ]
    assert not state.audit.filter(action="order.dispatch")
    assert [row for row in state.events() if row["kind"] == "order"] == []


def test_ai_dispatch_keeps_web_channel_and_ai_hint_source(tmp_path):
    state = make_state(tmp_path)
    order = _new_order(state)
    item_id = order.items[0].id
    session = force_session("lead-1", "lead")

    preview = scene_act(state, "dispatch_hint", session=session)
    assert preview["execution"]["pending_confirmation"] is True
    result = scene_act(state, "dispatch_hint", session=session, confirmed=True)

    assert result["execution"]["executed"] is True
    assert state.orders.item(item_id)[1].state.value == "dispatched"
    domain_event = state.orders.events(order.id)[-1]
    assert domain_event.actor == "lead-1" and domain_event.channel == "web"
    assert domain_event.detail["source"] == "ai_hint"
    audit = state.audit.filter(action="order.dispatch")[-1]
    assert audit.actor == "lead-1" and audit.source == "ai_hint"


def test_application_service_works_without_app_state():
    orders = OrderService(MemoryProcessRepository.from_seed())
    order = orders.place_order(items=[(1, 1)])
    audit_calls = []
    events = []

    class AuditSpy:
        def record(self, **kwargs):
            audit_calls.append(kwargs)

    class EventSpy:
        def emit(self, kind, payload):
            events.append((kind, payload))

    service = DispatchOrderService(orders, audit=AuditSpy(), events=EventSpy())
    returned_order, item = service.dispatch(DispatchCommand(
        item_id=order.items[0].id,
        station_id=1,
        actor="lead-1",
        role="lead",
        source=" ai_hint ",
    ))

    assert returned_order.id == order.id
    assert item.state.value == "dispatched" and item.station_id == 1
    assert audit_calls == [{
        "actor": "lead-1", "role": "lead", "action": "order.dispatch",
        "target": f"item#{item.id}",
        "before": {"state": "pending"},
        "after": {"state": "dispatched", "station_id": 1},
        "source": " ai_hint ",
    }]
    assert events == [("order", {
        "item_id": item.id, "station_id": 1,
        "state": "dispatched", "by": "lead-1",
    })]
    assert orders.events(order.id)[-1].detail["source"] == "ai_hint"
