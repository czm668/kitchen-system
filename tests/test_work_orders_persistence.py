# -*- coding: utf-8 -*-
"""A23 收尾轮：`work_orders` 工单落库（传感器故障 / 消毒复消 / 留样销毁）。

口径（与 A23 主轮一致）：
- 内存工单仍是事实源，库是写穿镜像——开单 INSERT、接单/升级/关单按唯一键
  `order_no` UPSERT 原地更新，不做 DELETE；
- 落库是旁路：写失败只计数不抛，故障判定/复消/销毁主路径绝不因此失败；
- 写器未启用（`db_path=None`，1363+ 例既有单测路径）时行为零变化。

故障工单的时间戳存的是单调轴（判定窗口量真实采样节奏），落库前经
`persist_wall` 换算成墙钟——单调秒直接 `fromtimestamp` 会落到 1970 年。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from kitchen.process.disinfection import REWORK_TYPE, DisinfectionService
from kitchen.process.repository import MemoryProcessRepository
from kitchen.process.retention import DESTROY_TYPE, RetentionService
from kitchen.resilience.health import (
    TICKET_TYPE,
    SensorPolicy,
    SensorHealthMonitor,
)
from kitchen.storage import SqliteRecorder

from resilience_support import FakeClock as MonoClock

T0 = datetime(2026, 11, 20, 12, 0, 0)
WALL_BASE = 1_700_000_000.0


class WallClock:
    """datetime 时钟（消毒/留样服务的口径，同 test_process_retention 的 FakeClock）。"""

    def __init__(self, start: datetime = T0) -> None:
        self._now = start

    def __call__(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


def _rec(tmp_path, name: str = "wo.db") -> SqliteRecorder:
    return SqliteRecorder(tmp_path / name, device_id="kitchen-node-01")


def _work_row(rec: SqliteRecorder, order_no: str) -> tuple:
    rows = rec.conn.query(
        "SELECT order_no, type, state, ref_type, ref_id, created_at, closed_at "
        "FROM work_orders WHERE order_no = ?", (order_no,))
    assert len(rows) == 1
    return rows[0]


def _rect(rec: SqliteRecorder, order_no: str) -> dict:
    raw = rec.conn.query(
        "SELECT rectification FROM work_orders WHERE order_no = ?", (order_no,))
    return json.loads(raw[0][0])


def _health_monitor(rec: SqliteRecorder | None) -> SensorHealthMonitor:
    """单调钟 + persist_wall 逆变换，复现 api/state.py 的真实接线。"""
    mono = MonoClock()
    mon = SensorHealthMonitor(
        SensorPolicy(ranges={"fridge_temp": (0.0, 8.0)}),
        clock=mono,
        persist_wall=lambda m: WALL_BASE + m,   # scale=1 的最简逆变换
    )
    if rec is not None:
        mon.recorder = rec
    return mon


# ---------------------------------------------------------------- 传感器故障工单
def test_故障工单开单落库_时限与人读时间齐全(tmp_path):
    rec = _rec(tmp_path)
    mon = _health_monitor(rec)
    faults = mon.observe({"fridge_temp": 85.0}, now=100.0)
    assert len(faults) == 1
    row = _work_row(rec, "WO-SF-0001")
    assert row[1] == TICKET_TYPE
    assert row[2] == "open"
    assert row[3] == "sensor"
    # created_at = persist_wall(100) 的墙钟形态，不是 1970 年的单调秒
    assert row[5] == datetime.fromtimestamp(WALL_BASE + 100.0).strftime("%Y-%m-%d %H:%M:%S")
    rect = _rect(rec, "WO-SF-0001")
    assert rect["metric"] == "fridge_temp"
    assert rect["escalated"] is False
    rec.close()


def test_接单与关单原地更新同一行(tmp_path):
    rec = _rec(tmp_path)
    mon = _health_monitor(rec)
    mon.observe({"fridge_temp": 85.0}, now=100.0)
    mon.ack(1, "张组长")
    assert _work_row(rec, "WO-SF-0001")[2] == "acknowledged"
    assert _rect(rec, "WO-SF-0001")["reviewer"] == "张组长"
    mon.close(1, reviewer="李店长", note="更换探头")
    row = _work_row(rec, "WO-SF-0001")
    assert row[2] == "closed" and row[6] is not None
    assert "更换探头" in _rect(rec, "WO-SF-0001")["notes"]
    # 全程只有一行：UPSERT 原地更新，不追加
    n = rec.conn.query("SELECT COUNT(*) FROM work_orders")[0][0]
    assert n == 1
    rec.close()


def test_升级写回等级且不炸开单路径(tmp_path):
    rec = _rec(tmp_path)
    mon = _health_monitor(rec)
    mon.observe({"fridge_temp": 85.0}, now=100.0)
    mon.escalate(1)
    assert _work_row(rec, "WO-SF-0001")[2] == "open"    # 升级不是关单
    assert _rect(rec, "WO-SF-0001")["level"] == 2
    assert _rect(rec, "WO-SF-0001")["escalated"] is True
    rec.close()


def test_写器未启用行为零变化(tmp_path):
    mon = _health_monitor(None)
    faults = mon.observe({"fridge_temp": 85.0}, now=100.0)
    assert len(faults) == 1 and len(mon.tickets()) == 1


def test_落库失败只计数不拖死主路径(tmp_path):
    rec = _rec(tmp_path)
    mon = _health_monitor(rec)
    rec.close()   # 连接已关：execute 抛 sqlite3.Error，_biz 必须接住
    faults = mon.observe({"fridge_temp": 85.0}, now=100.0)
    assert len(faults) == 1
    assert len(mon.tickets()) == 1
    assert rec.write_failures >= 1


# ---------------------------------------------------------------- 消毒复消工单
def _disinfection_with(rec: SqliteRecorder):
    clock = WallClock()
    repo = MemoryProcessRepository.from_seed()
    svc = DisinfectionService(repo, clock=clock)
    svc.recorder = rec
    return clock, svc


def test_复消工单开单落库_复消达标自动关单(tmp_path):
    rec = _rec(tmp_path)
    clock, svc = _disinfection_with(rec)
    svc.start(batch_id=1)
    clock.advance(2)
    reading = svc.feed(152.0)
    assert reading.failed
    ticket = svc.tickets[0]
    row = _work_row(rec, ticket.order_no)
    assert row[1] == REWORK_TYPE and row[2] == "open"
    assert row[4] == 1          # ref_id = disinfection_record.id
    # 复消达标 → 关单落库
    svc.start_rework(ticket.id)
    for _ in range(301):
        clock.advance(2)
        if svc.feed(120.0) is None:
            break
    row = _work_row(rec, ticket.order_no)
    assert row[2] == "closed" and row[6] is not None
    rec.close()


# ---------------------------------------------------------------- 留样销毁任务
def _retention_with(rec: SqliteRecorder):
    clock = WallClock()
    repo = MemoryProcessRepository.from_seed()
    svc = RetentionService(repo, clock=clock, time_scale=2880)
    svc.recorder = rec
    return clock, svc


def test_销毁任务开单落库_登记销毁后关单(tmp_path):
    rec = _rec(tmp_path)
    clock, svc = _retention_with(rec)
    svc.weigh("B-DEMO-001", 130, staff_id=1)
    clock.advance(61)
    tasks = svc.due_for_destroy()
    assert len(tasks) == 1
    opened_at = tasks[0].opened_at
    row = _work_row(rec, tasks[0].order_no)
    assert row[1] == DESTROY_TYPE and row[2] == "open"
    assert row[3] == "retention_sample" and row[4] == 1
    assert row[5] == opened_at.strftime("%Y-%m-%d %H:%M:%S")
    svc.destroy(tasks[0].id)
    row = _work_row(rec, tasks[0].order_no)
    assert row[2] == "closed" and row[6] is not None
    # 关单写回的 created_at 是原始开单时刻，不能被 due_at 顶替
    assert row[5] == opened_at.strftime("%Y-%m-%d %H:%M:%S")
    assert json.loads(rec.conn.query(
        "SELECT rectification FROM work_orders WHERE order_no = ?",
        (tasks[0].order_no,))[0][0])["weight_g"] == 130
    rec.close()
