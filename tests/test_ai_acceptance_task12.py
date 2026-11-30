# -*- coding: utf-8 -*-
"""task-12：真实基线入口、隔离红线演练与事件恢复集成验收。

本文计数是显式 shift_id=isolated-* 的故障注入夹具，不是生产人力测量。
"""
from __future__ import annotations

import pytest

from api_support import force_session, make_server, make_state
from kitchen.ai import burden, set_burden_baseline
from kitchen.ai.config import apply_config, config_path, load_config, previous_config_path
from kitchen.ai.events import list_events, record_event


BASELINE = {
    "staff_count": 2, "human_interventions": 3, "proposals": 10,
    "open_tickets": 4, "shift_id": "isolated-baseline-fixture",
    "observed_at": "2026-11-25T08:00:00+08:00",
}


def test_baseline_requires_rbac_persists_and_never_uses_demo_default(tmp_path):
    server = make_server(tmp_path)
    try:
        manager = force_session("manager", "manager")
        lead = force_session("lead", "lead")
        status, body = server.router.call("GET", "/api/ai/burden", data={}, session=lead)
        assert status == 200
        assert body["data"]["baseline_kind"] == "unmeasured"
        assert body["data"]["baseline"] == {}
        assert body["data"]["red_line"]["baseline_human_intervention_rate"] is None
        assert body["data"]["red_line"]["intervention_rate_compared"] is False
        status, _ = server.router.call("PUT", "/api/ai/burden/baseline",
                                       data=BASELINE, session=lead)
        assert status == 403
        for key in BASELINE:
            bad = dict(BASELINE)
            bad.pop(key)
            status, _ = server.router.call("PUT", "/api/ai/burden/baseline",
                                           data=bad, session=manager)
            assert status == 400, key
        status, _ = server.router.call("PUT", "/api/ai/burden/baseline",
                                       data={**BASELINE, "staff_count": True}, session=manager)
        assert status == 400
        status, _ = server.router.call("PUT", "/api/ai/burden/baseline",
                                       data={**BASELINE, "observed_at": "2026-11-25 08:00"},
                                       session=manager)
        assert status == 400
        status, body = server.router.call("PUT", "/api/ai/burden/baseline",
                                           data=BASELINE, session=manager)
        assert status == 200
        saved = body["data"]
        assert saved["baseline_kind"] == "observed_shift"
        assert saved["human_intervention_rate"] == pytest.approx(0.3)
        assert saved["recorded_by"] == "manager"
        assert load_config(tmp_path / "var" / "ai_burden_baseline.json") == saved
    finally:
        server.state.stop()

    restarted = make_state(tmp_path)
    try:
        assert burden(restarted, auto_rollback=False)["baseline"] == saved
    finally:
        restarted.stop()


def test_redline_isolated_rollback_success_then_observable_failure(tmp_path):
    """全程临时目录；回滚只作用于隔离 provider/配置，不连接云端。"""
    state = make_state(tmp_path)
    try:
        path = config_path(state.config.var_dir)
        apply_config(state.llm_provider, {"mode": "rule", "model": "isolated-old"}, path=path)
        apply_config(state.llm_provider, {"mode": "rule", "model": "isolated-new"}, path=path)
        set_burden_baseline(state, BASELINE, actor="isolated-test")
        record_event(state, event_uid="isolated-redline", scenario="anomaly_explain",
                     prompt_version="isolated", proposal={"fixture": True},
                     policy_decision="ALLOW", price_tag="T1", result_enum="executed",
                     pending_delta=1)
        success = burden(state, auto_rollback=True)
        assert success["red_line"]["triggered"] is True
        assert success["rollback"]["triggered"] is True
        assert success["rollback"]["hook_executed"] is True
        assert load_config(path)["model"] == "isolated-old"

        # 独立故障分支：交换掉旧版后移除上一版，证明失败不会伪报撤回。
        previous_config_path(path).unlink()
        failed = burden(state, auto_rollback=True)
        assert failed["rollback"]["triggered"] is False
        assert failed["rollback"]["hook_executed"] is False
        assert "没有可回滚的上一版配置" in failed["rollback"]["error"]
        assert list_events(state)[0]["result_enum"] == "failed"
        assert load_config(path)["model"] == "isolated-old"
    finally:
        state.stop()


def test_burden_get_is_read_only_even_when_red_line_triggered(tmp_path):
    """GET 看板不得回滚配置，也不得写 rolled_back/failed 事件。"""
    state = make_state(tmp_path)
    server = make_server(tmp_path, state=state)
    try:
        path = config_path(state.config.var_dir)
        apply_config(state.llm_provider, {"mode": "rule", "model": "read-old"}, path=path)
        apply_config(state.llm_provider, {"mode": "rule", "model": "read-new"}, path=path)
        set_burden_baseline(state, BASELINE, actor="isolated-test")
        record_event(state, event_uid="readonly-redline", scenario="anomaly_explain",
                     prompt_version="isolated", proposal={"fixture": True},
                     policy_decision="ALLOW", price_tag="T1", result_enum="executed",
                     pending_delta=1)
        before_events = list_events(state)
        status, body = server.router.call(
            "GET", "/api/ai/burden", data={}, session=force_session("lead", "lead"))
        assert status == 200
        assert body["data"]["red_line"]["triggered"] is True
        assert body["data"]["rollback"]["triggered"] is False
        assert load_config(path)["model"] == "read-new"
        assert list_events(state) == before_events
    finally:
        server.state.stop()


def test_event_ledger_survives_appstate_restart_without_duplicate_count(tmp_path):
    state = make_state(tmp_path, db_path=tmp_path / "isolated-events.db")
    try:
        record_event(state, event_uid="restart-fixture", scenario="compliance_qa",
                     prompt_version="isolated", proposal={"fixture": True},
                     policy_decision="ALLOW", price_tag="T1", result_enum="executed",
                     mode="rule", pending_delta=1)
        before = burden(state, auto_rollback=False)
        assert before["base"]["rule_hits"] == 1
    finally:
        state.stop()

    restarted = make_state(tmp_path, db_path=tmp_path / "isolated-events.db")
    try:
        after = burden(restarted, auto_rollback=False)
        assert after["base"] == before["base"]
        assert after["metrics"] == before["metrics"]
        assert after["event_count"] == 1
        assert list_events(restarted)[0]["event_uid"] == "restart-fixture"
        assert burden(restarted, auto_rollback=False)["event_count"] == 1
    finally:
        restarted.stop()
