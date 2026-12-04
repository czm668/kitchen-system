# -*- coding: utf-8 -*-
"""工单治理四件套：人话文案 / 重复建单治理 / 能力降级工单 / 处置复核分离。

2026-12-03 答辩责任人裁决的四个问题：
1. 出问题的东西指向不明确，粗暴塞同一类 → 工单文案与 payload 带人话对象名；
2. 重复建单 → 同一故障只允许一张未关工单（持续不开、冷却期内复发重开原单）；
3. freezer_temp 这类专业用语 → 文案一律用 METRIC_META 中文名；
4. 能力降级没有工单载体 + 处置复核未分离 → capability_degraded 工单 +
   接单人不得复核自己的关单。
"""
from __future__ import annotations

import pytest
from api_support import force_session, make_state
from resilience_support import FakeClock

from kitchen.api.actions import close_ticket
from kitchen.resilience.degrade import build_degrade
from kitchen.resilience.health import SensorHealthMonitor, SensorPolicy
from kitchen.resilience.rule_tickets import RuleTicketBoard

T0 = 1_700_000_000.0


# ---------------------------------------------------------------- 人话文案
class TestHumanReadableNaming:
    def test_故障文案用中文对象名不带原始键名(self):
        mon = SensorHealthMonitor(SensorPolicy(), clock=FakeClock(start=T0))
        faults = mon.observe({"freezer_temp": 85.0}, now=T0)
        assert faults and "冷冻温度" in faults[0].message
        assert "freezer_temp" not in faults[0].message

    def test_丢失文案点名对象(self):
        mon = SensorHealthMonitor(
            SensorPolicy(heartbeat_timeout_sec=60.0), clock=FakeClock(start=T0))
        mon.observe({"freezer_temp": -18.0}, now=T0)
        faults = mon.observe({"t": 24.0}, now=T0 + 120.0)
        lost = next(f for f in faults if f.kind.value == "lost")
        assert lost.message.startswith("冷冻温度")

    def test_工单payload带metric_label(self):
        mon = SensorHealthMonitor(SensorPolicy(), clock=FakeClock(start=T0))
        mon.observe({"fridge_temp": 85.0}, now=T0)
        payload = mon.ticket(1).to_payload()
        assert payload["metric_label"] == "冷藏温度"
        assert payload["metric"] == "fridge_temp"

    def test_未知指标回退原名(self):
        from kitchen.resilience.health import metric_label

        assert metric_label("freezer_temp") == "冷冻温度"
        assert metric_label("no_such_metric") == "no_such_metric"

    def test_降级能力清单用中文名(self):
        fault = {"metric": "freezer_temp", "kind": None}
        report = build_degrade(sensor_faults=[fault], wall_epoch=T0)
        sensor = report.capability("sensor_integrity")
        assert "冷冻温度" in sensor.reason
        assert "freezer_temp" not in sensor.reason


# ---------------------------------------------------------- 重复建单治理
class TestDedupe:
    def _monitor(self) -> SensorHealthMonitor:
        # 心跳阈值放大：只关注开单去重，不让「没喂帧」的 LOST 单干扰计数
        return SensorHealthMonitor(
            SensorPolicy(heartbeat_timeout_sec=10_000.0), clock=FakeClock(start=T0))

    def test_闪断复发跨冷却期工单数量恒为一(self):
        """真实重复建单场景：故障闪断（恢复又坏）跨过冷却期——旧实现会
        再开一张而旧单还开着，同一件事两张待办；新实现只往原单追加记录。"""
        mon = self._monitor()
        mon.observe({"hood_temp": 900.0}, now=T0)          # 坏 → 开单 #1
        for i in range(1, 11):                             # 每 5 分钟闪断一次，跨 50 分钟
            base = T0 + i * 300.0
            mon.observe({"hood_temp": 20.0}, now=base)     # 好（故障解除，单仍开待复核）
            mon.observe({"hood_temp": 900.0}, now=base + 10.0)   # 又坏 → 复发
        assert len(mon.tickets()) == 1
        assert any("复发" in note for note in mon.ticket(1).notes)

    def test_冷却期内复发重开原单(self):
        mon = self._monitor()
        mon.observe({"hood_temp": 900.0}, now=T0)
        first = mon.ticket(1)
        mon.close(1, reviewer="运维:王", note="换探头", wall_epoch=T0 + 60.0)
        mon.observe({"hood_temp": 20.0}, now=T0 + 70.0)
        mon.observe({"hood_temp": 900.0}, now=T0 + 80.0)
        assert len(mon.tickets()) == 1
        assert first.state == "open" and first.closed_at is None
        assert any("重开" in note for note in first.notes)

    def test_超冷却期复发是新事故开新单(self):
        mon = self._monitor()
        mon.observe({"hood_temp": 900.0}, now=T0)
        mon.close(1, wall_epoch=T0 + 60.0)
        mon.observe({"hood_temp": 20.0}, now=T0 + 70.0)
        mon.observe({"hood_temp": 900.0}, now=T0 + 60.0 + 1801.0)
        assert len(mon.tickets()) == 2
        assert mon.tickets()[1].id != 1

    def test_重开的单恢复后再次等待人工关闭(self):
        mon = self._monitor()
        mon.observe({"hood_temp": 900.0}, now=T0)
        mon.close(1, wall_epoch=T0 + 60.0)
        mon.observe({"hood_temp": 20.0}, now=T0 + 70.0)
        mon.observe({"hood_temp": 900.0}, now=T0 + 80.0)
        mon.observe({"hood_temp": 20.0}, now=T0 + 90.0)
        assert mon.ticket(1).state == "open"
        assert any("待人工确认关闭" in note for note in mon.ticket(1).notes[-2:])


# ------------------------------------------------------ 能力降级独立工单
class TestCapabilityDegradeTicket:
    def _board(self) -> RuleTicketBoard:
        return RuleTicketBoard(clock=FakeClock(start=T0))

    def test_降级开单列出不可用能力(self):
        board = self._board()
        ticket = board.sync_degrade(
            severity="degraded", headline="安全能力降级：须人工值守",
            unavailable=["明火离人（视觉）", "着装与行为监管"], wall_epoch=T0)
        assert ticket is not None and ticket.ticket_type == "capability_degraded"
        assert "明火离人（视觉）" in ticket.message
        assert "着装与行为监管" in ticket.message

    def test_同一降级状态存续不开新单(self):
        board = self._board()
        board.sync_degrade(severity="degraded", headline="x",
                           unavailable=["明火离人（视觉）"], wall_epoch=T0)
        again = board.sync_degrade(severity="degraded", headline="x",
                                   unavailable=["明火离人（视觉）"],
                                   wall_epoch=T0 + 60.0)
        assert again is None
        assert len([t for t in board.tickets()
                    if t.ticket_type == "capability_degraded"]) == 1

    def test_能力清单变化旧单待复核并开新单(self):
        board = self._board()
        first = board.sync_degrade(severity="degraded", headline="x",
                                   unavailable=["明火离人（视觉）"], wall_epoch=T0)
        board.sync_degrade(severity="degraded", headline="x",
                           unavailable=["明火离人（视觉）", "数据上报"],
                           wall_epoch=T0 + 60.0)
        assert first.recovered_at == T0 + 60.0
        assert first.state == "open"       # 不自动关，等复核
        assert len([t for t in board.tickets()
                    if t.ticket_type == "capability_degraded"]) == 2

    def test_恢复后旧单待复核不自动关(self):
        board = self._board()
        ticket = board.sync_degrade(severity="offline", headline="离线模式",
                                    unavailable=["数据上报"], wall_epoch=T0)
        board.sync_degrade(severity="normal", headline="运行正常",
                           unavailable=[], wall_epoch=T0 + 120.0)
        assert ticket.recovered_at == T0 + 120.0
        assert ticket.state == "open"
        # 恢复后再同步同指纹：不再动单
        assert board.sync_degrade(severity="normal", headline="运行正常",
                                  unavailable=[], wall_epoch=T0 + 130.0) is None

    def test_state每次tick同步且同指纹不重复开单(self, tmp_path):
        state = make_state(tmp_path)
        # 测试态视觉运行时未装配 → 视觉两项能力本就不可用 → 首次同步即降级开单
        state._sync_degrade_ticket()
        first = [t for t in state.rule_tickets.tickets()
                 if t.ticket_type == "capability_degraded"]
        assert len(first) == 1
        state._sync_degrade_ticket()       # 同指纹存续：不重复开单
        state._sync_degrade_ticket()
        again = [t for t in state.rule_tickets.tickets()
                 if t.ticket_type == "capability_degraded"]
        assert len(again) == 1 and again[0].id == first[0].id


# ---------------------------------------------------------- 处置复核分离
class TestReviewSeparation:
    def _rule_ticket(self, state):
        return state.rule_tickets.open(
            rule_id="review-test", metric="gas_level",
            ticket_type="gas_disposal", message="燃气处置复核测试",
        )

    def _sensor_ticket(self, state):
        mon = state.health
        mon.observe({"freezer_temp": 85.0},
                    now=mon._clock())
        return mon.ticket(1)

    def test_处置人复核自己的规则工单被拒(self, tmp_path):
        state = make_state(tmp_path)
        ticket = self._rule_ticket(state)
        session = force_session("lead-1", "lead")
        state.rule_tickets.ack(ticket.id, session.subject,
                               wall_epoch=state.wall_epoch())
        params = {"ticket_id": f"rule-{ticket.id}"}
        with pytest.raises(ValueError, match="他人复核"):
            close_ticket(state, session, params, {"note": "自己给自己验收"})

    def test_他人复核规则工单放行(self, tmp_path):
        state = make_state(tmp_path)
        ticket = self._rule_ticket(state)
        handler = force_session("lead-1", "lead")
        reviewer = force_session("lead-2", "lead")
        state.rule_tickets.ack(ticket.id, handler.subject,
                               wall_epoch=state.wall_epoch())
        params = {"ticket_id": f"rule-{ticket.id}"}
        body = {"note": "处置完成，他人复核通过"}
        result = close_ticket(state, reviewer, params, body)
        assert result["ticket"]["state"] == "closed"

    def test_处置人复核自己的传感器工单被拒(self, tmp_path):
        state = make_state(tmp_path)
        ticket = self._sensor_ticket(state)
        session = force_session("lead-1", "lead")
        state.health.ack(ticket.id, session.subject)
        params = {"ticket_id": str(ticket.id)}
        with pytest.raises(ValueError, match="他人复核"):
            close_ticket(state, session, params, {"note": "自审自关"})

    def test_未接单关单放行且备注留痕(self, tmp_path):
        state = make_state(tmp_path)
        ticket = self._sensor_ticket(state)
        session = force_session("lead-1", "lead")
        params = {"ticket_id": str(ticket.id)}
        result = close_ticket(state, session, params, {"note": "顺手处理了"})
        assert result["ticket"]["state"] == "closed"
        assert any("未接单" in note for note in state.health.ticket(1).notes)
