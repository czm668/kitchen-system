# -*- coding: utf-8 -*-
"""B2/A7：事故回放时间轴必须与 ai_events 原始顺序逐条一致。"""
from __future__ import annotations

from api_support import force_session, make_state
from kitchen.ai.events import list_events
from kitchen.ai.replay import replay
from kitchen.ai.service import rollback_t1, scene_act
from kitchen.ai.specs import SCENARIOS

GAP = {
    "date": "2026-12-04", "overall": "fail", "overall_label": "不合格",
    "items": [{"key": "retention", "label": "留样", "state": "fail",
               "checked": 1, "passed": 0, "gaps": ["留样不足"]}],
}


class _LiveProbe:
    mode = "live"
    model = "replay-live-probe"

    def complete(self, scenario, facts, *, system_prompt=None):
        return {"category": SCENARIOS["compliance_qa"].categories[0],
                "sentiment": "calm", "summary": "在线模型给出的一句话结论",
                "reply": "请值班人员复核。", "need_human": False,
                "confidence": 0.9, "tags": []}


def _record_one_handling(state, monkeypatch):
    monkeypatch.setattr(state.compliance, "checklist",
                        lambda persist=False: dict(GAP))
    first = scene_act(state, "compliance_qa", actor="ai", question="留样")
    # T1 撤回会把原事件更新为 rolled_back / 人工介入，不再新增一条。
    rollback_t1(state, first["execution"]["execution_id"],
                session=force_session("lead01", "lead"))
    # 撤回后同场景再处置一次，保留一条自动执行事件。
    scene_act(state, "compliance_qa", actor="ai", question="留样")
    state.ai.provider = _LiveProbe()
    scene_act(state, "compliance_qa", actor="ai", question="留样")
    return first


def test_replay_order_matches_events_and_covers_four_flags(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    try:
        _record_one_handling(state, monkeypatch)
        newest_first = list_events(state, limit=2000)
        expected = [row["event_uid"] for row in reversed(newest_first)]
        report = replay(state, audit_path=state.audit.path)

        assert report["还原误差"] == 0
        assert report["回放顺序"] == expected
        assert report["事件条数"] == len(expected) == 3
        assert report["回放耗时_ms"] >= 0

        flags = {key: any(item[key] for item in report["时间轴"]) for key in (
            "在线模型调用", "规则命中", "自动执行", "人工介入")}
        assert all(flags.values()), flags
        # 至少一条事件能挂回审计 JSONL，证明还原用了审计链。
        assert any(item["审计链记录"] for item in report["时间轴"])
    finally:
        state.stop()
