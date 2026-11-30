# -*- coding: utf-8 -*-
"""D11–D14：AI 事件并账、人力负担六数五指标、红线回滚钩子。"""
from __future__ import annotations

import json
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

from kitchen.ai.events import (
    EventLedger, burden_overview, enforce_red_line, event_from_receipt,
    event_overview, list_events, record_event, redline_status, trigger_rollback,
)
from kitchen.storage import SqliteRecorder
from kitchen.storage.business import BusinessRecorderMixin


def test_result_enum真支持拒绝撤回降级():
    ledger = EventLedger()
    for result in ("rejected", "rolled_back", "degraded"):
        row = ledger.record(scenario="anomaly_explain", result_enum=result,
                            prompt_version="anomaly-explain-v2-act")
        assert row["result_enum"] == result
        assert row["prompt_version"] == "anomaly-explain-proposal-v2"
    assert [row["result_enum"] for row in ledger.list()] == [
        "degraded", "rolled_back", "rejected"]
    with pytest.raises(ValueError, match="result_enum"):
        ledger.record(scenario="anomaly_explain", result_enum=" imaginary ")


def test_事件字段与proposal_hash幂等更新():
    ledger = EventLedger()
    first = ledger.record(
        event_uid="evt-1", scenario="dispatch_hint", prompt_version="dispatch-hint-v2-act",
        proposal={"actions": [{"type": "urge_item", "item_id": 7}]},
        policy_decision="NEED_HUMAN", price_tag="T2", result_enum="pending_confirmation",
        actor="manager", audit_id="A-9", work_order_id="WO-9", mode="live",
        model="deepseek-chat", created_at="2026-11-25T08:00:00+00:00")
    assert len(first["proposal_hash"]) == 64
    assert first["llm_call"] is True and first["rule_hit"] is False
    assert first["human_intervention"] is True
    updated = ledger.record(
        event_uid="evt-1", scenario="dispatch_hint", result_enum="rolled_back",
        prompt_version="dispatch-hint-proposal-v2", proposal_hash=first["proposal_hash"],
        rollback_of=first["proposal_hash"], actor="manager", price_tag="T1")
    assert len(ledger.list()) == 1
    assert updated["rollback_of"] == first["proposal_hash"]
    assert updated["updated_at"]


def test_repeated_receipts_get_distinct_event_identity():
    def receipt():
        return event_from_receipt(
            scenario="compliance_qa", advice={"mode": "rule"},
            proposal={"evidence_refs": ["e1"], "actions": [{"type": "open_ticket"}]},
            execution={"status": "ok", "executed": True, "succeeded": 1,
                       "policy_decision": "ALLOW"},
        )

    first, second = receipt(), receipt()
    assert first["proposal_hash"] == second["proposal_hash"]
    assert first["event_uid"] != second["event_uid"]
    assert len(first["event_uid"]) == 64


def test_六独立基础数与五指标_规则命中不算模型调用():
    state = SimpleNamespace(recorder=None)
    record_event(state, scenario="a", mode="rule", result_enum="executed",
                 policy_decision="ALLOW", proposal={"n": 1})
    record_event(state, scenario="a", mode="live", result_enum="pending_confirmation",
                 policy_decision="NEED_HUMAN", proposal={"n": 2}, actor="lead")
    record_event(state, scenario="a", mode="rule", result_enum="rejected",
                 policy_decision="DENY", proposal={"n": 3}, pending_delta=5)
    view = burden_overview(state, staff_count=5)
    assert view["base"] == {
        "llm_calls": 1, "rule_hits": 2, "proposals": 3, "auto_executed": 1,
        "human_interventions": 1, "pending_delta": 5,
    }
    assert view["metrics"] == {
        "automation_rate": 0.3333, "human_intervention_rate": 0.3333,
        "rejection_rate": 0.3333, "rollback_rate": 0.0,
        "pending_delta_per_capita": 1.0,
    }
    assert len(view["base"]) == 6 and len(view["metrics"]) == 5
    assert view["red_line"]["reasons"] == ["pending_delta_per_capita_positive"]


def test_人工介入率未降才触发_无数据不拿零当改善():
    state = SimpleNamespace(recorder=None)
    record_event(state, scenario="a", result_enum="pending_confirmation",
                 policy_decision="NEED_HUMAN", proposal={"n": 1})
    red = redline_status(state, baseline={"human_intervention_rate": 0.5})
    assert red["triggered"] is True
    assert "human_intervention_rate_not_decreased" in red["reasons"]
    empty = redline_status(SimpleNamespace(recorder=None),
                           baseline={"human_intervention_rate": 0.5})
    assert empty["triggered"] is False
    assert empty["intervention_rate_compared"] is False


def test_红线自动回滚配置钩子_失败不记假撤回():
    state = SimpleNamespace(recorder=None)
    record_event(state, scenario="a", result_enum="executed", proposal={"n": 1},
                 pending_delta=2)
    called = []

    def hook(context):
        called.append(context)
        return {"version": "previous"}

    out = enforce_red_line(state, staff_count=1, auto_rollback=True,
                           rollback_hook=hook, scenario="a", prompt_version="v3",
                           rollback_of="v4")
    assert out["rollback"]["triggered"] is True
    assert out["rollback"]["hook_executed"] is True
    assert called[0]["rollback_of"] == "v4"
    assert out["rollback"]["event"]["result_enum"] == "rolled_back"

    failed = trigger_rollback(state, rollback_hook=lambda _: 1 / 0)
    assert failed["triggered"] is False
    assert failed["event"]["result_enum"] == "failed"


def test_读红线与默认触发均无副作用():
    state = SimpleNamespace(recorder=None)
    record_event(state, scenario="a", result_enum="executed", pending_delta=1)
    before = len(list_events(state))
    view = event_overview(state, staff_count=1)
    assert view["red_line"]["triggered"] is True
    assert len(list_events(state)) == before
    enforced = enforce_red_line(state, staff_count=1)
    assert enforced["rollback_recommended"] is True
    assert enforced["rollback"]["triggered"] is False
    assert len(list_events(state)) == before


def test_scene_act回执适配与主线insert_ai_event写穿(tmp_path):
    rec = SqliteRecorder(tmp_path / "events.db")
    state = SimpleNamespace(recorder=rec)
    event = event_from_receipt(
        scenario="anomaly_explain",
        advice={"mode": "live", "model": "deepseek-chat", "latency_ms": 31,
                "prompt_version": "anomaly-explain-v2-act"},
        proposal={"evidence_refs": ["e1"], "actions": [{"type": "open_ticket"}]},
        execution={"status": "ok", "executed": True, "succeeded": 1, "attempted": 1,
                   "audit_id": "17", "tickets": ["WO-AI-1"],
                   "policy_decision": "ALLOW"},
        actor="system", occurred_at="2026-11-25T08:00:00+00:00")
    # 根代理现有接线是 recorder.insert_ai_event；同事件再过 record_event 仍幂等。
    assert rec.insert_ai_event(event) is True
    record_event(state, event)
    rows = rec.conn.query(
        "SELECT event_uid, scenario, prompt_version, result_enum, audit_id, "
        "work_order_id, actor, detail FROM ai_events", [])
    assert len(rows) == 1
    assert rows[0][1:7] == ("anomaly_explain", "anomaly-explain-proposal-v2",
                            "executed", "17", "WO-AI-1", "system")
    assert json.loads(rows[0][7])["succeeded"] == 1
    assert "ai_events" in rec.write_paths()
    rec.close()


def test_SQLite真实落库与写失败只计数(tmp_path):
    rec = SqliteRecorder(tmp_path / "events.db")
    ledger = EventLedger(rec)
    row = ledger.record(scenario="compliance_qa", result_enum="degraded",
                        prompt_version="compliance-qa-v2-act", mode="rule",
                        detail={"reason": "timeout"})
    assert row["persisted"] is True
    saved = rec.conn.query("SELECT result_enum, rule_hit, llm_call FROM ai_events", [])
    assert saved == [("degraded", 1, 0)]
    rec.conn.close()
    failed = ledger.record(scenario="compliance_qa", result_enum="rejected")
    assert failed["persisted"] is False
    assert rec.write_failures == 1
    rec.close()


def _restart_overview(path):
    rec = SqliteRecorder(path)
    state = SimpleNamespace(recorder=rec)
    view = event_overview(state, staff_count=5)
    assert rec.business_writes == 0
    return rec, state, view


def test_SQLite真实重启恢复六数五指标_幂等且撤回不重数(tmp_path):
    path = tmp_path / "restart-events.db"
    rec = SqliteRecorder(path)
    state = SimpleNamespace(recorder=rec)
    record_event(state, event_uid="evt-rule-auto", scenario="dispatch_hint",
                 prompt_version="dispatch-hint-v2-act", proposal={"n": 1},
                 result_enum="executed", policy_decision="ALLOW", mode="rule",
                 price_tag="T1", pending_delta=-2, detail={"工单": "一"},
                 created_at="2026-11-25T08:00:00+00:00")
    record_event(state, event_uid="evt-live-human", scenario="compliance_qa",
                 proposal={"n": 2}, result_enum="pending_confirmation",
                 policy_decision="NEED_HUMAN", mode="live", actor="manager",
                 pending_delta=5, created_at="2026-11-25T08:01:00+00:00")
    record_event(state, event_uid="evt-rejected", scenario="anomaly_explain",
                 proposal={"n": 3}, result_enum="rejected", policy_decision="DENY",
                 mode="rule", created_at="2026-11-25T08:02:00+00:00")
    before = event_overview(state, staff_count=5)
    assert before["base"] == {
        "llm_calls": 1, "rule_hits": 2, "proposals": 3, "auto_executed": 1,
        "human_interventions": 1, "pending_delta": 3,
    }
    # 既有撤回口径：同 event_uid 更新一条事件，不新增一次模型调用/提案。
    original = list_events(state, limit=1, scenario="dispatch_hint")[0]
    record_event(state, original, result_enum="rolled_back", rollback_of=original["proposal_hash"],
                 auto_executed=False, human_intervention=True, actor="manager",
                 pending_delta=0, updated_at="2026-11-25T08:03:00+00:00")
    before = event_overview(state, staff_count=5)
    assert before["base"] == {
        "llm_calls": 1, "rule_hits": 2, "proposals": 3, "auto_executed": 0,
        "human_interventions": 2, "pending_delta": 5,
    }
    assert before["metrics"] == {
        "automation_rate": 0.0, "human_intervention_rate": 0.6667,
        "rejection_rate": 0.3333, "rollback_rate": 1.0,
        "pending_delta_per_capita": 1.0,
    }
    writes = rec.business_writes
    assert writes == 4
    assert rec.conn.query("SELECT COUNT(*) FROM ai_events", []) == [(3,)]
    rec.close()

    rec2, state2, restored = _restart_overview(path)
    assert restored["base"] == before["base"]
    assert restored["metrics"] == before["metrics"]
    assert restored["event_count"] == 3
    assert rec2.conn.query("SELECT COUNT(*) FROM ai_events", []) == [(3,)]
    restored_rows = list_events(state2, limit=10)
    assert [row["event_uid"] for row in restored_rows] == [
        "evt-rejected", "evt-live-human", "evt-rule-auto"]
    assert restored_rows[2]["detail"] == {"工单": "一"}
    assert restored_rows[2]["result_enum"] == "rolled_back"
    # 多次懒加载读取不能回写 SQL，也不能重复计六数。
    assert event_overview(state2, staff_count=5)["base"] == before["base"]
    assert rec2.business_writes == 0
    rec2.close()

    rec3, state3, again = _restart_overview(path)
    assert again["base"] == before["base"]
    assert again["metrics"] == before["metrics"]
    rec3.close()


def test_恢复兼容MySQL_datetime与已解码JSON_异常可重试():
    class FakeConn:
        def __init__(self):
            self.calls = []

        def query(self, sql, args=()):
            self.calls.append((sql, args))
            return [("evt-mysql", "compliance_qa", "v1", "p" * 64, "ALLOW", "T1",
                     "executed", "A-1", "WO-1", "ai", "live", "deepseek-chat", "", "",
                     1, 0, 1, 0, -1, 23, {"attempted": 1},
                     datetime(2026, 11, 25, 8, 0, 0), datetime(2026, 11, 25, 8, 0, 1))]

    class FakeRecorder:
        def __init__(self):
            self.conn = FakeConn()
            self._lock = threading.Lock()
            self.writes = 0

        list_ai_events = BusinessRecorderMixin.list_ai_events

        def upsert_ai_event(self, event):
            self.writes += 1
            return True

    recorder = FakeRecorder()
    ledger = EventLedger(recorder)
    view = event_overview(SimpleNamespace(ai_event_ledger=ledger), staff_count=2)
    assert view["base"] == {
        "llm_calls": 1, "rule_hits": 0, "proposals": 1, "auto_executed": 1,
        "human_interventions": 0, "pending_delta": -1,
    }
    assert view["metrics"] == {
        "automation_rate": 1.0, "human_intervention_rate": 0.0,
        "rejection_rate": 0.0, "rollback_rate": 0.0,
        "pending_delta_per_capita": -0.5,
    }
    assert ledger.list()[0]["created_at"] == "2026-11-25T08:00:00+00:00"
    assert recorder.conn.calls[0][1] == (2000,)
    assert recorder.writes == 0

    class Broken(FakeRecorder):
        def __init__(self):
            super().__init__()
            self.fail = True

        def list_ai_events(self, *, limit=2000):
            if self.fail:
                self.fail = False
                raise RuntimeError("database unavailable")
            return super().list_ai_events(limit=limit)

    broken = Broken()
    recovering = EventLedger(broken)
    with pytest.raises(RuntimeError, match="database unavailable"):
        recovering.list()
    assert recovering.list()[0]["event_uid"] == "evt-mysql"
    assert broken.writes == 0
