# -*- coding: utf-8 -*-
"""异常归因事实契约：锁定真实取数、证据顺序与失败降级。"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from api_support import make_state
from kitchen.ai import AiService, scene_act
from kitchen.ai.facts import gather_anomaly_facts


def _ticket(payload):
    return SimpleNamespace(to_payload=lambda: payload)


def _seed_series(state) -> None:
    state.telemetry.push(0.0, {"gas_level": 0.2, "hood_temp": 100.0})
    state.telemetry.push(10.0, {"gas_level": 0.8, "hood_temp": 150.0})


def test_anomaly_facts_exact_runtime_snapshot(tmp_path):
    state = make_state(tmp_path)
    _seed_series(state)
    state.rule_tickets = SimpleNamespace(tickets=lambda *, open_only: [
        _ticket({
            "id": 7, "order_no": "R-7", "rule_id": "guard:gas_surge",
            "metric": "gas_level", "level": 2, "message": "燃气突升",
            "state": "open", "opened_at": "2026-11-29 10:00:00",
            "phone": "13800000000", "openid": "private-openid",
        }),
    ])
    state.duty = SimpleNamespace(
        snapshot=lambda: {"on_duty": {"1": {"station_id": 3}}},
        on_duty=lambda: [1],
    )
    state.staff_repo = SimpleNamespace(staff=lambda staff_id: SimpleNamespace(
        name="张三", phone="13800000000",
    ))

    facts = gather_anomaly_facts(state)

    assert facts == {
        "source": "runtime",
        "window_points": 120,
        "series": {
            "gas_level": {
                "metric": "gas_level", "label": "燃气浓度", "points": 2,
                "first": 0.2, "last": 0.8, "peak": 0.8, "peak_ago_sec": 0.0,
                "min": 0.2, "max": 0.8, "trend": "up", "window_sec": 10.0,
                "flame_on": None,
            },
            "hood_temp": {
                "metric": "hood_temp", "label": "排烟罩温度", "points": 2,
                "first": 100.0, "last": 150.0, "peak": 150.0,
                "peak_ago_sec": 0.0, "min": 100.0, "max": 150.0,
                "trend": "up", "window_sec": 10.0, "flame_on": None,
            },
            "flame_b": {"metric": "flame_b", "label": "B 灶火焰", "points": 0},
            "sct_current": {
                "metric": "sct_current", "label": "排烟风机电流", "points": 0,
            },
            "t": {"metric": "t", "label": "环境温度", "points": 0},
        },
        "evidence": [
            {"id": "gas_level_peak", "text": "燃气浓度窗口峰值 0.8，出现在 0.0s 前；最新 0.8"},
            {"id": "gas_level_trend", "text": "燃气浓度窗口趋势 up（起点 0.2 → 最新 0.8，跨度 10.0s）"},
            {"id": "hood_temp_peak", "text": "排烟罩温度窗口峰值 150.0，出现在 0.0s 前；最新 150.0"},
            {"id": "hood_temp_trend", "text": "排烟罩温度窗口趋势 up（起点 100.0 → 最新 150.0，跨度 10.0s）"},
            {"id": "ticket_7", "text": "未关工单 R-7：guard:gas_surge / gas_level / 燃气突升"},
            {"id": "staff_1", "text": "在岗人员 张三（#1）工位 3"},
        ],
        "evidence_ids": [
            "gas_level_peak", "gas_level_trend", "hood_temp_peak",
            "hood_temp_trend", "ticket_7", "staff_1",
        ],
        "tickets": [{
            "id": 7, "order_no": "R-7", "rule_id": "guard:gas_surge",
            "metric": "gas_level", "level": 2, "message": "燃气突升",
            "state": "open", "opened_at": "2026-11-29 10:00:00",
        }],
        "on_duty": [{"staff_id": 1, "name": "张三", "station_id": 3}],
        "thresholds": {
            "gas_surge_abs": 0.55, "gas_surge_ratio": 2.0,
            "hood_overheat": 280.0, "flame_hold_sec": 3600.0,
        },
        "note": (
            "以上均为系统当前真实事实；你的处置方案只能引用 evidence_ids "
            "中存在的 id，只能指派 on_duty 中存在的人员。"
        ),
    }


def test_anomaly_facts_degrade_each_source_independently(tmp_path):
    state = make_state(tmp_path)

    class BrokenTelemetry:
        def series(self, *args, **kwargs):
            raise RuntimeError("telemetry unavailable")

    class BrokenTickets:
        def tickets(self, *, open_only):
            raise RuntimeError("tickets unavailable")

    class BrokenDuty:
        def snapshot(self):
            raise RuntimeError("duty unavailable")

        def on_duty(self):
            return [1]

    state.telemetry = BrokenTelemetry()
    state.rule_tickets = BrokenTickets()
    state.duty = BrokenDuty()

    facts = gather_anomaly_facts(state, points=9)

    assert facts["source"] == "runtime"
    assert facts["window_points"] == 9
    assert facts["evidence"] == []
    assert facts["evidence_ids"] == []
    assert facts["tickets"] == []
    assert facts["on_duty"] == []
    assert all(row["points"] == 0 for row in facts["series"].values())


def test_partial_ticket_failure_keeps_evidence_but_clears_tickets(tmp_path):
    state = make_state(tmp_path)

    class BrokenTicket:
        def to_payload(self):
            raise RuntimeError("bad ticket")

    state.rule_tickets = SimpleNamespace(tickets=lambda *, open_only: [
        _ticket({
            "id": 7, "order_no": "R-7", "rule_id": "guard:gas_surge",
            "metric": "gas_level", "level": 2, "message": "燃气突升",
            "state": "open", "opened_at": "2026-11-29 10:00:00",
        }),
        BrokenTicket(),
    ])

    facts = gather_anomaly_facts(state)

    assert facts["tickets"] == []
    assert facts["evidence_ids"] == ["ticket_7"]


def test_partial_staff_failure_keeps_evidence_but_clears_on_duty(tmp_path):
    state = make_state(tmp_path)
    state.duty = SimpleNamespace(
        snapshot=lambda: {"on_duty": {}}, on_duty=lambda: [1, 2],
    )

    def staff(staff_id):
        if staff_id == 2:
            raise RuntimeError("staff unavailable")
        return SimpleNamespace(name="张三")

    state.staff_repo = SimpleNamespace(staff=staff)

    facts = gather_anomaly_facts(state)

    assert facts["on_duty"] == []
    assert facts["evidence_ids"] == ["staff_1"]


def test_anomaly_facts_preserve_limits_and_metric_order(tmp_path):
    state = make_state(tmp_path)
    _seed_series(state)
    calls = []

    class Telemetry:
        def series(self, metrics, *, points):
            calls.append((tuple(metrics), points))
            return {}

    state.telemetry = Telemetry()
    state.rule_tickets = SimpleNamespace(tickets=lambda *, open_only: [
        _ticket({"id": index, "message": f"ticket-{index}"})
        for index in range(10)
    ])
    state.duty = SimpleNamespace(
        snapshot=lambda: {"on_duty": {}}, on_duty=lambda: list(range(1, 13)),
    )
    state.staff_repo = SimpleNamespace(staff=lambda staff_id: SimpleNamespace(
        name=f"员工{staff_id}",
    ))

    facts = gather_anomaly_facts(state, points=17)

    assert calls == [(
        ("gas_level", "hood_temp", "flame_b", "sct_current", "t"), 17,
    )]
    assert [row["id"] for row in facts["tickets"]] == list(range(8))
    assert [row["staff_id"] for row in facts["on_duty"]] == list(range(1, 11))
    assert list(facts["series"]) == [
        "gas_level", "hood_temp", "flame_b", "sct_current", "t",
    ]


def test_anomaly_facts_preserve_raw_evidence_and_normalized_rows(tmp_path):
    state = make_state(tmp_path)
    state.rule_tickets = SimpleNamespace(tickets=lambda *, open_only: [
        _ticket({
            "id": "07", "order_no": None, "rule_id": None, "metric": None,
            "level": None, "message": "警" * 250, "state": None,
            "opened_at": None,
        }),
    ])
    state.duty = SimpleNamespace(
        snapshot=lambda: {"on_duty": {"01": {"station_id": 4}}},
        on_duty=lambda: ["01"],
    )
    state.staff_repo = SimpleNamespace(staff=lambda staff_id: SimpleNamespace(name=""))

    facts = gather_anomaly_facts(state)

    assert facts["tickets"] == [{
        "id": 7, "order_no": "", "rule_id": "", "metric": "", "level": 0,
        "message": "警" * 200, "state": "", "opened_at": None,
    }]
    assert facts["on_duty"] == [{
        "staff_id": 1, "name": "员工#01", "station_id": 4,
    }]
    assert facts["evidence_ids"] == ["ticket_07", "staff_01"]
    assert facts["evidence"][0]["text"] == (
        f"未关工单 None：None / None / {'警' * 250}"
    )
    assert facts["evidence"][1]["text"] == "在岗人员 员工#01（#01）工位 4"


class FakeAnomalyFacts:
    def __init__(self) -> None:
        self.calls = []

    def telemetry_series(self, metrics, *, points):
        self.calls.append(("series", tuple(metrics), points))
        return {"gas_level": [{"ts": 0.0, "v": 0.2}, {"ts": 5.0, "v": 0.9}]}

    def open_tickets(self, *, limit):
        self.calls.append(("tickets", limit))
        return [{
            "id": 3, "order_no": "R-3", "rule_id": "guard:gas_surge",
            "metric": "gas_level", "level": 2, "message": "燃气突升",
            "state": "open", "opened_at": None, "evidence_id": "ticket_3",
            "evidence_order_no": "R-3", "evidence_rule_id": "guard:gas_surge",
            "evidence_metric": "gas_level", "evidence_message": "燃气突升",
        }]

    def on_duty_staff(self, *, limit):
        self.calls.append(("staff", limit))
        return [{
            "staff_id": 1, "name": "张三", "station_id": 2,
            "evidence_id": "staff_1",
        }]


def test_anomaly_facts_accept_port_without_app_state():
    port = FakeAnomalyFacts()

    facts = gather_anomaly_facts(port, points=5)

    assert port.calls == [
        ("series", ("gas_level", "hood_temp", "flame_b", "sct_current", "t"), 5),
        ("tickets", 8), ("staff", 10),
    ]
    assert facts["series"]["gas_level"]["peak"] == 0.9
    assert facts["evidence_ids"] == [
        "gas_level_peak", "gas_level_trend", "ticket_3", "staff_1",
    ]


def test_ai_service_gathers_anomaly_facts_without_app_state():
    port = FakeAnomalyFacts()
    service = AiService(None, anomaly_facts=port)

    facts = service.gather_anomaly_facts(points=7)

    assert facts["window_points"] == 7
    assert facts["tickets"][0]["id"] == 3
    assert facts["on_duty"][0]["staff_id"] == 1


def test_anomaly_scene_runs_with_fake_state_and_port():
    port = FakeAnomalyFacts()
    state = SimpleNamespace(
        config=SimpleNamespace(tick_interval=1.0),
        to_datetime=lambda: datetime(2026, 11, 29, 12, 0, 0),
    )
    state.ai = AiService(state, anomaly_facts=port)

    result = scene_act(state, "anomaly_explain", points=4)

    assert result["facts_digest"]["series"]["gas_level"]["points"] == 2
    assert [row["id"] for row in result["evidence"]] == [
        "gas_level_peak", "gas_level_trend", "ticket_3", "staff_1",
    ]


def test_anomaly_service_requires_explicit_port():
    service = AiService(None)

    try:
        service.gather_anomaly_facts()
    except RuntimeError as exc:
        assert str(exc) == "异常事实端口未装配"
    else:  # pragma: no cover
        raise AssertionError("未装配端口时必须失败")
