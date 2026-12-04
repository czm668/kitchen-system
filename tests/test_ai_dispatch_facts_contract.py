# -*- coding: utf-8 -*-
"""派单事实契约：锁定候选集、排序、证据顺序与失败降级。"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from kitchen.ai import AiService, scene_act
from kitchen.ai.facts import (
    gather_dispatch_facts,
    gather_dispatch_facts_from_source,
)
from kitchen.api.ai_adapters import ApiDispatchFacts

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc).timestamp()


class FakeDispatchFacts:
    def __init__(self) -> None:
        self.calls = []
        self.rows = [
            {"id": 1, "dish_id": 10, "dish_name": "宫保鸡丁",
             "qty": 2, "urge_count": 1},
            {"id": 2, "dish_id": 20, "dish_name": "清蒸鱼",
             "qty": 1, "urge_count": 2},
        ]
        self.stations = {
            "stove": [
                {"id": 11, "code": "ST11"}, {"id": 12, "code": "ST12"},
                {"id": 13, "code": "ST13"}, {"id": 14, "code": "ST14"},
                {"id": 15, "code": "ST15"},
            ],
            "wok": [{"id": 21, "code": "ST21"}, {"id": 22, "code": "ST22"}],
        }

    def queue_items(self, *, limit):
        self.calls.append(("queue", limit))
        return list(self.rows)

    def order_due_at(self, item_id):
        self.calls.append(("due", item_id))
        minutes = {1: 20, 2: -5}[item_id]
        return datetime.fromtimestamp(NOW + minutes * 60, tz=timezone.utc)

    def dish_station_kind(self, dish_id):
        self.calls.append(("kind", dish_id))
        return "stove" if dish_id == 10 else "wok"

    def idle_stations(self, kind):
        self.calls.append(("stations", kind))
        return list(self.stations[kind])

    def now_epoch(self):
        self.calls.append(("now",))
        return NOW


def test_dispatch_facts_exact_port_snapshot_without_app_state():
    port = FakeDispatchFacts()

    facts = gather_dispatch_facts_from_source(port)

    assert port.calls == [
        ("now",), ("queue", 8),
        ("due", 1), ("kind", 10), ("stations", "stove"),
        ("due", 2), ("kind", 20), ("stations", "wok"),
    ]
    assert facts == {
        "source": "runtime",
        "scenario": "dispatch_hint",
        "queue": [
            {"item_id": 2, "dish": "清蒸鱼", "qty": 1, "kind": "wok",
             "due_at": "2026-11-29T11:55:00+00:00",
             "due_epoch": NOW - 300.0, "minutes_to_due": -5.0,
             "urge_count": 2, "urgency_score": 17.0,
             "idle_station_ids": [21, 22]},
            {"item_id": 1, "dish": "宫保鸡丁", "qty": 2, "kind": "stove",
             "due_at": "2026-11-29T12:20:00+00:00",
             "due_epoch": NOW + 1200.0, "minutes_to_due": 20.0,
             "urge_count": 1, "urgency_score": 4.0,
             "idle_station_ids": [11, 12, 13, 14, 15]},
        ],
        "dispatch_candidates": [
            {"item_id": 2, "station_id": 21, "kind": "wok",
             "urgency_score": 17.0, "minutes_to_due": -5.0, "urge_count": 2,
             "pending_load": 0},
            {"item_id": 2, "station_id": 22, "kind": "wok",
             "urgency_score": 17.0, "minutes_to_due": -5.0, "urge_count": 2,
             "pending_load": 0},
            {"item_id": 1, "station_id": 11, "kind": "stove",
             "urgency_score": 4.0, "minutes_to_due": 20.0, "urge_count": 1,
             "pending_load": 0},
            {"item_id": 1, "station_id": 12, "kind": "stove",
             "urgency_score": 4.0, "minutes_to_due": 20.0, "urge_count": 1,
             "pending_load": 0},
            {"item_id": 1, "station_id": 13, "kind": "stove",
             "urgency_score": 4.0, "minutes_to_due": 20.0, "urge_count": 1,
             "pending_load": 0},
            {"item_id": 1, "station_id": 14, "kind": "stove",
             "urgency_score": 4.0, "minutes_to_due": 20.0, "urge_count": 1,
             "pending_load": 0},
        ],
        "evidence": [
            {"id": "item_1",
             "text": "待派 #1 宫保鸡丁×2，要求 stove 工位，交期 "
                     "2026-11-29T12:20:00+00:00（距交期 20.0 分钟），催菜 1 次，"
                     "优先分 4.0，空闲工位 [11, 12, 13, 14, 15]"},
            {"id": "cand_1_11",
             "text": "候选：#1 → ST11（ST11 / stove，当前空闲，待上灶 0 项，优先分 4.0）"},
            {"id": "cand_1_12",
             "text": "候选：#1 → ST12（ST12 / stove，当前空闲，待上灶 0 项，优先分 4.0）"},
            {"id": "cand_1_13",
             "text": "候选：#1 → ST13（ST13 / stove，当前空闲，待上灶 0 项，优先分 4.0）"},
            {"id": "cand_1_14",
             "text": "候选：#1 → ST14（ST14 / stove，当前空闲，待上灶 0 项，优先分 4.0）"},
            {"id": "item_2",
             "text": "待派 #2 清蒸鱼×1，要求 wok 工位，交期 "
                     "2026-11-29T11:55:00+00:00（距交期 -5.0 分钟），催菜 2 次，"
                     "优先分 17.0，空闲工位 [21, 22]"},
            {"id": "cand_2_21",
             "text": "候选：#2 → ST21（ST21 / wok，当前空闲，待上灶 0 项，优先分 17.0）"},
            {"id": "cand_2_22",
             "text": "候选：#2 → ST22（ST22 / wok，当前空闲，待上灶 0 项，优先分 17.0）"},
        ],
        "evidence_ids": [
            "item_1", "cand_1_11", "cand_1_12", "cand_1_13", "cand_1_14",
            "item_2", "cand_2_21", "cand_2_22",
        ],
        "note": "以上队列/交期/工位均由 DispatchBoard 实时计算；优先分由交期与催菜"
                "确定性算出（30 分钟内计分、逾期加权、每次催菜 +2），队列与候选已按"
                "优先分降序。派单动作只能引用 dispatch_candidates 中的 (item_id, station_id)。",
    }


@pytest.mark.parametrize("limit", [0, -3])
def test_dispatch_facts_preserve_minimum_limit_and_candidate_cap(limit):
    port = FakeDispatchFacts()

    facts = gather_dispatch_facts_from_source(port, limit=limit)

    assert port.calls[1] == ("queue", limit)
    assert [row["item_id"] for row in facts["queue"]] == [1]
    assert facts["queue"][0]["idle_station_ids"] == [11, 12, 13, 14, 15]
    assert [row["station_id"] for row in facts["dispatch_candidates"]] == [
        11, 12, 13, 14,
    ]
    assert facts["evidence_ids"] == [
        "item_1", "cand_1_11", "cand_1_12", "cand_1_13", "cand_1_14",
    ]


def test_dispatch_facts_degrade_each_source_independently():
    class PartiallyBrokenPort(FakeDispatchFacts):
        def order_due_at(self, item_id):
            if item_id == 1:
                raise RuntimeError("order unavailable")
            return super().order_due_at(item_id)

        def dish_station_kind(self, dish_id):
            if dish_id == 10:
                raise RuntimeError("dish unavailable")
            return super().dish_station_kind(dish_id)

        def idle_stations(self, kind):
            if kind == "stove":
                raise RuntimeError("stations unavailable")
            return super().idle_stations(kind)

    facts = gather_dispatch_facts_from_source(PartiallyBrokenPort())

    assert [row["item_id"] for row in facts["queue"]] == [2, 1]
    degraded, healthy = facts["queue"][1], facts["queue"][0]
    assert degraded["due_at"] == "" and degraded["due_epoch"] == 0.0
    assert degraded["minutes_to_due"] is None
    assert degraded["kind"] == "stove"
    assert degraded["idle_station_ids"] == []
    assert degraded["urgency_score"] == 2.0
    assert healthy["kind"] == "wok"
    assert healthy["idle_station_ids"] == [21, 22]
    assert healthy["urgency_score"] == 17.0


def test_dispatch_facts_queue_and_clock_failures_return_empty_snapshot():
    class BrokenPort(FakeDispatchFacts):
        def now_epoch(self):
            raise RuntimeError("clock unavailable")

        def queue_items(self, *, limit):
            raise RuntimeError("queue unavailable")

    facts = gather_dispatch_facts_from_source(BrokenPort())

    assert facts["queue"] == []
    assert facts["dispatch_candidates"] == []
    assert facts["evidence"] == []
    assert facts["evidence_ids"] == []


def test_dispatch_facts_preserve_raw_evidence_and_normalized_rows():
    class RawPort(FakeDispatchFacts):
        def queue_items(self, *, limit):
            return [{"id": "01", "dish_id": 10, "dish_name": None,
                     "qty": 0, "urge_count": "02"}]

        def order_due_at(self, item_id):
            return None

        def idle_stations(self, kind):
            return [{"id": "07", "code": None}]

    facts = gather_dispatch_facts_from_source(RawPort())

    assert facts["queue"] == [{
        "item_id": 1, "dish": "", "qty": 1, "kind": "stove",
        "due_at": "", "due_epoch": 0.0, "minutes_to_due": None,
        "urge_count": 2, "urgency_score": 4.0, "idle_station_ids": [7],
    }]
    assert facts["evidence_ids"] == ["item_01", "cand_01_07"]
    assert facts["evidence"][0]["text"] == (
        "待派 #01 None×0，要求 stove 工位，交期 无（距交期 None 分钟），"
        "催菜 2 次，优先分 4.0，空闲工位 [7]"
    )
    assert facts["evidence"][1]["text"] == (
        "候选：#01 → ST07（None / stove，当前空闲，待上灶 0 项，优先分 4.0）"
    )


def test_dispatch_candidates_break_score_ties_by_descending_item_id():
    class TiedPort(FakeDispatchFacts):
        def order_due_at(self, item_id):
            return datetime.fromtimestamp(NOW + 600, tz=timezone.utc)

    port = TiedPort()
    for row in port.rows:
        row["urge_count"] = 0

    facts = gather_dispatch_facts_from_source(port)

    assert [row["item_id"] for row in facts["queue"]] == [1, 2]
    assert [(row["item_id"], row["station_id"])
            for row in facts["dispatch_candidates"]] == [
        (2, 21), (2, 22), (1, 11), (1, 12), (1, 13), (1, 14),
    ]
    assert facts["evidence_ids"][0] == "item_1"
    assert facts["evidence_ids"][5] == "item_2"


def test_dispatch_facts_compatibility_entry_accepts_composed_state():
    port = FakeDispatchFacts()
    direct = SimpleNamespace(dispatch_facts=port)
    nested = SimpleNamespace(ai=SimpleNamespace(dispatch_facts=port))

    assert gather_dispatch_facts(direct, limit=1)["queue"][0]["item_id"] == 1
    assert gather_dispatch_facts(nested, limit=1)["queue"][0]["item_id"] == 1


def test_api_dispatch_adapter_exposes_raw_rows_and_stations():
    item = SimpleNamespace(id=1, dish_id=10, dish_name="宫保鸡丁",
                           qty=2, urge_count=3)
    station = SimpleNamespace(id=11, code="ST11")
    state = SimpleNamespace(
        board=SimpleNamespace(queue=lambda: [item],
                              idle_stations=lambda kind: [station]),
        orders=SimpleNamespace(item=lambda item_id: (
            SimpleNamespace(due_at=datetime(2026, 11, 29, 12, 20, 0)), item,
        )),
        repo=SimpleNamespace(dish=lambda dish_id: SimpleNamespace(
            station_kind="stove",
        )),
        wall_epoch=lambda: NOW,
    )
    port = ApiDispatchFacts(state)

    assert list(port.queue_items(limit=8)) == [{
        "id": 1, "dish_id": 10, "dish_name": "宫保鸡丁",
        "qty": 2, "urge_count": 3,
    }]
    assert port.order_due_at(1) == datetime(2026, 11, 29, 12, 20, 0)
    assert port.dish_station_kind(10) == "stove"
    assert list(port.idle_stations("stove")) == [{"id": 11, "code": "ST11", "pending_load": 0}]
    assert port.now_epoch() == NOW


def test_ai_service_gathers_dispatch_facts_without_app_state():
    service = AiService(None, dispatch_facts=FakeDispatchFacts())

    facts = service.gather_dispatch_facts(limit=1)

    assert [row["item_id"] for row in facts["queue"]] == [1]
    assert len(facts["dispatch_candidates"]) == 4


def test_dispatch_scene_runs_with_fake_state_and_port():
    port = FakeDispatchFacts()
    state = SimpleNamespace(
        config=SimpleNamespace(tick_interval=1.0),
        to_datetime=lambda: datetime(2026, 11, 29, 12, 0, 0),
    )
    state.ai = AiService(state, dispatch_facts=port)

    result = scene_act(state, "dispatch_hint", limit=2)

    assert [row["item_id"] for row in result["facts_digest"]["queue"]] == [2, 1]
    assert len(result["facts_digest"]["candidates"]) == 6
    assert [row["id"] for row in result["evidence"]][:2] == [
        "item_1", "cand_1_11",
    ]


def test_dispatch_service_requires_explicit_port():
    service = AiService(None)

    with pytest.raises(RuntimeError, match="派单事实端口未装配"):
        service.gather_dispatch_facts()
