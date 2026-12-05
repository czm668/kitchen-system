# -*- coding: utf-8 -*-
"""Backend blocker regressions: idempotency, restart IDs, snapshots, demo safety."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from api_support import call, data_of, force_session, login, make_server, make_state
from kitchen.api.state import AppState, AppStateConfig
from kitchen.domain import CST
from kitchen.process.cooking import WeighError
from kitchen.process.disinfection import DisinfectionService
from kitchen.process.dispatch import DispatchBoard
from kitchen.process.orders import OrderService
from kitchen.process.repository import MemoryProcessRepository
from kitchen.staff.repository import MemoryStaffRepository
from kitchen.process.retention import RetentionService
from kitchen.resilience.health import SensorFault, SensorHealthMonitor, FaultKind
from kitchen.resilience.rule_tickets import RuleTicketBoard, work_order_high_water
from kitchen.storage import SqliteRecorder


def _session(server, table=3):
    return data_of(server, "POST", "/api/customer/session", table_id=table)["customer_token"]


def _body(token, event="evt", qty=1):
    return {"customer_token": token, "table_id": 3, "client_event_id": event,
            "items": [{"code": "D-QJRS", "qty": qty}]}


def test_customer_ref_collision_does_not_grant_order_access(tmp_path, monkeypatch):
    tokens = iter(["abcd" + "1" * 28, "abcd" + "2" * 28])
    monkeypatch.setattr("kitchen.api.customer.secrets.token_hex", lambda n: next(tokens))
    first = make_state(tmp_path)
    owner = first.customer.register(3)
    other = first.customer.register(3)
    assert owner["customer_ref"] == other["customer_ref"] == "T03-ABCD"
    placed = first.customer.place(
        owner["customer_token"], [{"code": "D-QJRS", "qty": 1}], 3)
    first._persist_runtime(sync=True)

    snapshot = json.loads(first._runtime_path.read_text(encoding="utf-8"))
    snapshot["customers"] = []
    first._runtime_path.write_text(json.dumps(snapshot), encoding="utf-8")
    restored = make_state(tmp_path)
    assert restored.customer.order_ids_of(owner["customer_token"]) == {placed["order_id"]}
    assert restored.customer.order_ids_of(other["customer_token"]) == set()
    first.stop()
    restored.stop()


def test_ready_gate_and_cooking_reset_are_serialized(tmp_path):
    state = make_state(tmp_path)
    order = state.orders.place_order(items=[("D-QJRS", 1)])
    item_id = order.items[0].id
    state.orders.dispatch_item(item_id, 1)
    state.orders.start_cooking(item_id)
    session = state.cooking.ensure(item_id)
    for row in session.recipe_items:
        session.weigh(row.ingredient, row.weight_g, staff_id=1)
    for step in session.steps:
        session.confirm(step.step_no, staff_id=1)
    assert session.ready

    entered = threading.Event()
    release = threading.Event()
    reset_started = threading.Event()
    reset_done = threading.Event()
    errors = []
    original_gate = state.orders.ready_gate

    def gated(item):
        blockers = original_gate(item)
        if not blockers:
            entered.set()
            assert release.wait(5)
        return blockers

    def reset():
        reset_started.set()
        try:
            state.cooking.reset(item_id)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            reset_done.set()

    state.orders.ready_gate = gated
    ready_thread = threading.Thread(
        target=lambda: state.orders.mark_ready(item_id, actor="chef", channel="tft"))
    ready_thread.start()
    assert entered.wait(5)
    reset_thread = threading.Thread(target=reset)
    reset_thread.start()
    assert reset_started.wait(5)
    assert not reset_done.wait(0.05), "reset 不得插入门禁检查与 READY 写入之间"
    release.set()
    ready_thread.join(5)
    reset_thread.join(5)
    assert not ready_thread.is_alive()
    assert not reset_thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], WeighError)
    assert state.orders.item(item_id)[1].state.value == "ready"
    assert state.cooking.session(item_id) is None
    assert state.cooking.open_items() == ()
    state.stop()


def test_order_event_failure_rolls_back_order_and_retry_is_clean(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    original = state.recorder._write_order_event

    def fail_event(event):
        raise sqlite3.IntegrityError("injected event failure")

    monkeypatch.setattr(state.recorder, "_write_order_event", fail_event)
    with pytest.raises(OSError, match="订单与事件提交落库失败"):
        state.orders.place_order(
            items=[("D-QJRS", 1)], channel="customer", client_event_id="atomic-1")
    assert state.recorder.conn.query("SELECT COUNT(*) FROM orders", [])[0][0] == 0
    assert state.recorder.conn.query("SELECT COUNT(*) FROM order_events", [])[0][0] == 0

    monkeypatch.setattr(state.recorder, "_write_order_event", original)
    placed = state.orders.place_order(
        items=[("D-QJRS", 1)], channel="customer", client_event_id="atomic-1")
    assert placed.id == 1
    assert state.recorder.conn.query("SELECT COUNT(*) FROM orders", [])[0][0] == 1
    assert state.recorder.conn.query("SELECT COUNT(*) FROM order_events", [])[0][0] == 1
    state.stop()


def test_snapshot_failure_after_db_commit_does_not_duplicate_on_retry(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    original = Path.replace
    monkeypatch.setattr(
        Path, "replace", lambda *a: (_ for _ in ()).throw(OSError("snapshot failed")))
    placed = state.orders.place_order(
        items=[("D-QJRS", 1)], channel="customer", client_event_id="snapshot-1")
    assert state._runtime_dirty
    assert state.recorder.conn.query("SELECT COUNT(*) FROM orders", [])[0][0] == 1
    assert state.recorder.conn.query("SELECT COUNT(*) FROM order_events", [])[0][0] == 1

    monkeypatch.setattr(Path, "replace", original)
    state._persist_runtime(sync=True)
    retried = state.orders.place_order(
        items=[("D-QJRS", 1)], channel="customer", client_event_id="snapshot-1")
    assert retried.id == placed.id
    assert state.recorder.conn.query("SELECT COUNT(*) FROM orders", [])[0][0] == 1
    assert state.recorder.conn.query("SELECT COUNT(*) FROM order_events", [])[0][0] == 1
    state.stop()


def test_interlock_orphan_rule_source_released_on_restart(tmp_path):
    """重启对账：引擎已不认领的规则触发源按孤儿注销。

    旧契约是「触发源一律跨重启保留」，但规则闩锁持久化接入后（见
    `_restore_rules_latch_locked`），引擎无闩锁配对的源永远等不到 released
    判决，会把通道闩死、人工恢复动作全部被拦（2026-12-05 实测幽灵燃气告警
    闩死 CH1/CH2）。规则条件若仍成立，下一帧会重新 trip，互锁不因此放空。
    """
    first = make_state(tmp_path)
    first.controller.request("gas_valve_close", source="gas_leak", priority=0)
    first._persist_runtime(sync=True)
    second = make_state(tmp_path)
    assert second.controller.active_sources("CH1") == {}
    assert second.controller.channel_state("CH1") == "releasing"
    # 通道回到可人工恢复：确认后恢复正常
    result = second.channel_action(
        "gas_valve_open", reviewer="演示员", manual_confirmed=True)
    assert result["state"] == "normal"
    first.stop()
    second.stop()


def test_interlock_rule_latched_source_survives_restart_and_releases(tmp_path):
    """引擎闩锁持久化后：规则源跨重启保留，指标回落经 released 判决随帧注销。"""
    first = make_state(tmp_path)
    first.controller.request("gas_valve_close", source="1", priority=0)
    first.controller.request("fan_on", source="1", priority=0)
    first.runtime.engine.state_store.get("1").latch(first.wall_epoch())
    first.runtime.engine._latch_dirty = True
    first._persist_runtime(sync=True)
    assert (first.config.var_dir / "runtime_rules_latch.json").exists()
    second = make_state(tmp_path)
    try:
        assert second.controller.active_sources("CH1") == {"1": 0}
        assert second.controller.active_sources("CH2") == {"1": 0}
        assert second.runtime.engine.state_store.peek("1").latched
        with pytest.raises(Exception, match="仍处闩锁|未恢复触发源"):
            second.controller.request("fan_off", manual_confirmed=True)
        # 指标回落 → 引擎还原 alerted → released 判决 → 互锁随帧注销规则源
        step = second.tick({"gas_level": 0.05})
        assert any(
            v.rule_id == "1" and v.event == "released" for v in step.verdicts)
        assert "1" not in second.controller.active_sources("CH1")
        assert "1" not in second.controller.active_sources("CH2")
    finally:
        second.stop()
    first.stop()


def test_db_only_recovery_restores_original_customer_token(tmp_path):
    db_path = tmp_path / "runtime.db"
    first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
    token = _session(first)
    placed = data_of(first, "POST", "/api/customer/orders", **_body(token))
    data_of(first, "POST", "/api/customer/table", customer_token=token, table_id=5)
    moved_body = {**_body(token, event="evt-2"), "table_id": 5}
    moved = data_of(first, "POST", "/api/customer/orders", **moved_body)
    first.state.stop()
    (tmp_path / "var" / "customer_journal.jsonl").unlink(missing_ok=True)
    (tmp_path / "var" / "runtime_state.json").unlink(missing_ok=True)

    second = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
    orders = second.state.customer.orders_of(token)
    assert [row["id"] for row in orders["orders"]] == [placed["order_id"], moved["order_id"]]
    assert orders["table_id"] == 5
    assert second.state.customer.order_ids_of(token) == {placed["order_id"], moved["order_id"]}
    assert second.state.customer.place(
        token, [{"code": "D-QJRS", "qty": 1}], 5)["table_id"] == 5
    with pytest.raises(Exception, match="令牌缺失或已失效"):
        second.state.customer.orders_of("f" * 32)
    second.state.stop()


def test_customer_crash_after_order_write_recovers_without_journal(tmp_path, monkeypatch):
    first = make_server(tmp_path)
    token = _session(first)
    body = _body(token)
    original = first.state.orders._sink

    def crash(order, event):
        original(order, event)
        raise RuntimeError("simulated crash after committed order")

    monkeypatch.setattr(first.state.orders, "_sink", crash)
    status, payload = call(first, "POST", "/api/customer/orders", **body)
    assert status == 500, payload
    monkeypatch.setattr(first.state.orders, "_sink", original)
    # journal 从未收到 placement 记录，恢复完全依赖订单事件。
    second = make_server(tmp_path)
    result = data_of(second, "POST", "/api/customer/orders", **body)
    assert result["order_id"] == 1
    assert len(second.state.orders.orders()) == 1
    event = second.state.orders.events(1)[0]
    assert len(event.client_event_id) <= 96
    assert event.client_event_id.startswith("customer-v1-")


def test_customer_journal_failure_and_runtime_replacement(tmp_path, monkeypatch):
    first = make_server(tmp_path)
    token = _session(first)
    monkeypatch.setattr("kitchen.api.customer.append_journal", lambda *a, **k: False)
    placed = data_of(first, "POST", "/api/customer/orders", **_body(token))
    # 模拟运行中的服务对象被整体替换（不复用 CustomerService 缓存）。
    replacement = type(first.state.customer)(first.state)
    replacement._profiles = first.state.customer._profiles
    replacement._orders = first.state.customer._orders
    first.state.customer = replacement
    retried = data_of(first, "POST", "/api/customer/orders", **_body(token))
    assert retried == placed
    assert len(first.state.orders.orders()) == 1


def test_customer_same_key_different_cart_after_cache_loss(tmp_path):
    first = make_server(tmp_path)
    token = _session(first)
    data_of(first, "POST", "/api/customer/orders", **_body(token))
    second = make_server(tmp_path)
    second.state.customer._order_idem.clear()
    status, payload = call(second, "POST", "/api/customer/orders",
                           **_body(token, qty=2))
    assert status == 409
    assert "购物车快照" in payload["detail"]
    assert len(second.state.orders.orders()) == 1


def test_customer_concurrent_duplicates_create_one_order(tmp_path):
    server = make_server(tmp_path)
    token = _session(server)
    barrier = threading.Barrier(8)
    results = []
    errors = []

    def place():
        try:
            barrier.wait()
            results.append(data_of(server, "POST", "/api/customer/orders",
                                   **_body(token)))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=place) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert not errors
    assert len({row["order_id"] for row in results}) == 1
    assert len(server.state.orders.orders()) == 1


@pytest.mark.parametrize("ids", [[1, 2], [1, 9000], [4, 100, 101]])
def test_dispatch_restore_advances_past_all_ids(ids):
    now = datetime(2026, 11, 26, tzinfo=CST)
    rows = [{"id": i, "station_id": 1, "staff_id": 1, "state": state,
             "started_at": now.isoformat(), "ended_at": None}
            for i, state in zip(ids, ["open", "closed", "closed"])]
    repo = MemoryProcessRepository.from_seed()
    orders = OrderService(repo)
    board = DispatchBoard(repo, orders)
    board.restore_runtime(rows)
    assert board.occupy(2, 2, now=now).id == max(ids) + 1


def test_dispatch_db_only_high_water(tmp_path):
    rec = SqliteRecorder(tmp_path / "runtime.db")
    rec.sync_baseline(MemoryProcessRepository.from_seed(),
                      MemoryStaffRepository.from_seed())
    now = datetime(2026, 11, 26, tzinfo=CST)
    rec.conn.execute("INSERT INTO station_occupancy "
                     "(id, station_id, staff_id, device_id, state, started_at) "
                     "VALUES (700, 1, 1, 'dev', 'closed', ?)", [str(now)])
    rec.close()
    state = AppState(config=AppStateConfig(db_path=tmp_path / "runtime.db"))
    assert state.board.occupy(1, 2, now=now).id == 701
    state.stop()


def test_work_order_high_water_db_failure_is_not_silently_ignored():
    class BrokenRecorder:
        _lock = threading.Lock()

        class Conn:
            @staticmethod
            def query(*args):
                raise OSError("injected DB failure")

        conn = Conn()

    with pytest.raises(OSError, match="injected DB failure"):
        work_order_high_water("WO-RL", recorder=BrokenRecorder())


def test_occupancy_high_water_db_failure_refuses_startup(tmp_path, monkeypatch):
    state = AppState(config=AppStateConfig(db_path=tmp_path / "runtime.db"))

    def fail_query(*args):
        raise OSError("injected occupancy failure")

    monkeypatch.setattr(state.recorder.conn, "query", fail_query)
    with pytest.raises(RuntimeError, match="工位占用 ID 高水位恢复失败"):
        state._recover_persisted_ids()
    state.stop()


def test_appstate_uses_db_order_id_high_water_without_snapshot(tmp_path):
    db_path = tmp_path / "runtime.db"
    first = make_state(tmp_path, db_path=db_path)
    old = first.orders.place_order(items=[("D-QJRS", 1)])
    first.stop()
    # 没有快照时也必须从写穿数据库推进游标，不能把历史主键覆盖成 1。
    first._runtime_path.unlink()

    restored = make_state(tmp_path, db_path=db_path)
    new = restored.orders.place_order(items=[("D-QJRS", 1)])
    assert new.id == old.id + 1
    assert new.items[0].id == old.items[0].id + 1
    assert restored.recorder.conn.query(
        "SELECT COUNT(*) FROM orders", [])[0][0] == 2
    restored.stop()


def _insert_work(rec, order_no, state="closed"):
    with rec.conn.transaction():
        rec.conn.execute("INSERT INTO work_orders (order_no, type, state) VALUES (?, 'legacy', ?)",
                         [order_no, state])


@pytest.mark.parametrize("producer,prefix", [
    ("rule", "WO-RL"), ("health", "WO-SF"),
    ("disinfection", "WO-DI"), ("retention", "WO-RD"),
])
def test_work_order_restart_high_water_each_producer(tmp_path, producer, prefix):
    rec = SqliteRecorder(tmp_path / "runtime.db")
    _insert_work(rec, f"{prefix}-0002")
    _insert_work(rec, f"{prefix}-0041")
    _insert_work(rec, f"{prefix}-bad")
    _insert_work(rec, "WO-OTHER-9999")
    clock = lambda: datetime(2026, 11, 26, 12, tzinfo=CST)
    if producer == "rule":
        def create(recorder):
            board = RuleTicketBoard(clock=time.time, recorder=recorder)
            board.recover_high_water()
            return board.open(rule_id="1", metric="t", ticket_type="cleanup")
    elif producer == "health":
        def create(recorder):
            board = SensorHealthMonitor(clock=time.time)
            board.recorder = recorder
            board.recover_high_water()
            fault = SensorFault("t", FaultKind.STUCK, "stuck", 1)
            return board.open_ticket(fault)
    elif producer == "disinfection":
        def create(recorder):
            board = DisinfectionService(MemoryProcessRepository.from_seed(), clock=clock)
            board.recorder = recorder
            board.recover_high_water()
            board.start(batch_id=1)
            return board.feed(151).record_id and board.tickets[0]
    else:
        def create(recorder):
            board = RetentionService(MemoryProcessRepository.from_seed(), clock=clock,
                                     time_scale=2880)
            board.recorder = recorder
            board.recover_high_water()
            board.weigh("B-DEMO-001", 130)
            return board.due_for_destroy(clock() + timedelta(minutes=2))[0]
    ticket = create(rec)
    number = ticket.order_no if hasattr(ticket, "order_no") else f"WO-SF-{ticket.id:04d}"
    assert number == f"{prefix}-0042"
    # 老行仍原样保留，且新行已提交。
    assert rec.conn.query("SELECT COUNT(*) FROM work_orders WHERE order_no LIKE ?",
                          [f"{prefix}-%"])[0][0] == 4
    rec.close()


def test_order_commit_sink_failure_rolls_back_and_retries_cleanly(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    original = state.orders._sink
    attempts = []

    def fail_once(order, event):
        attempts.append(event.id if hasattr(event, "id") else order.id)
        if len(attempts) == 1:
            raise OSError("injected commit failure")
        original(order, event)

    monkeypatch.setattr(state.orders, "_sink", fail_once)
    with pytest.raises(OSError, match="injected commit failure"):
        state.orders.place_order(items=[("D-QJRS", 1)], client_event_id="retry-me")
    assert state.orders.orders() == ()
    assert state.orders.open_orders() == ()
    assert state.orders._next_order == 2
    assert state.orders._next_item == 2
    assert set(state.orders._idem) == {("tft", "retry-me")}
    assert state.orders._uncommitted == {("tft", "retry-me")}

    retried = state.orders.place_order(
        items=[("D-QJRS", 1)], client_event_id="retry-me")
    assert retried.id == 1
    assert len(state.orders.orders()) == 1
    assert len(attempts) == 2
    state.stop()
    restored = make_state(tmp_path)
    assert len(restored.orders.orders()) == 1
    restored.stop()


def _produce_work_order(state, producer):
    if producer == "rule":
        return state.rule_tickets.open(
            rule_id="1", metric="t", ticket_type="cleanup").order_no
    if producer == "health":
        fault = SensorFault("t", FaultKind.STUCK, "stuck", 1)
        return f"WO-SF-{state.health.open_ticket(fault).id:04d}"
    if producer == "disinfection":
        state.disinfection.start(batch_id=1)
        state.disinfection.feed(151)
        return state.disinfection.tickets[0].order_no
    state.retention.weigh("B-DEMO-001", 130)
    return state.retention.due_for_destroy(
        state.to_datetime() + timedelta(days=3))[0].order_no


@pytest.mark.parametrize("producer,prefix", [
    ("rule", "WO-RL"), ("health", "WO-SF"),
    ("disinfection", "WO-DI"), ("retention", "WO-RD"),
])
def test_appstate_restart_recovers_each_db_only_work_order_prefix(
        tmp_path, producer, prefix):
    rec = SqliteRecorder(tmp_path / "runtime.db")
    _insert_work(rec, f"{prefix}-0041", state="open")
    _insert_work(rec, f"{prefix}-bad")
    rec.close()
    state = AppState(config=AppStateConfig(db_path=tmp_path / "runtime.db"))
    assert _produce_work_order(state, producer) == f"{prefix}-0042"
    assert state.recorder.conn.query(
        "SELECT COUNT(*) FROM work_orders WHERE order_no LIKE ?",
        [f"{prefix}-%"])[0][0] == 3
    state.stop()


def test_snapshot_burst_coalesces_and_bounds_loss_window(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    state._runtime_flush_interval = 0.05
    original = Path.replace
    writes = []
    written_bytes = []

    def replace(self, target):
        writes.append(self.name)
        written_bytes.append(self.stat().st_size)
        return original(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    # 本用例只验证 JSON 快照合并；写前游标由立即崩溃回归单独验收。
    monkeypatch.setattr(state, "_persist_event_seq", lambda value: None)
    for _ in range(100):
        state.emit("burst", {"value": 1})
    assert not writes
    time.sleep(0.15)
    assert len(writes) == 1
    assert sum(written_bytes) < written_bytes[0] * 10
    restored = make_state(tmp_path)
    assert restored.event_seq == 100
    state.stop()
    restored.stop()


def test_snapshot_order_commit_sync_and_shutdown_flush(tmp_path):
    state = make_state(tmp_path)
    state._runtime_flush_interval = 60
    state.orders.place_order(items=[("D-QJRS", 1)])
    assert json.loads(state._runtime_path.read_text(encoding="utf-8"))["orders"]
    committed = state._runtime_path.read_bytes()
    state.emit("pending", {})
    assert state._runtime_path.read_bytes() == committed
    state.stop()
    assert json.loads(state._runtime_path.read_text(encoding="utf-8"))["event_seq"] == 1


def test_snapshot_failed_replace_preserves_old_and_retry(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    state.emit("old", {})
    state._persist_runtime(sync=True)
    before = state._runtime_path.read_bytes()
    state.emit("new", {})
    original = Path.replace
    monkeypatch.setattr(Path, "replace", lambda *a: (_ for _ in ()).throw(OSError("replace failed")))
    with pytest.raises(OSError, match="replace failed"):
        state._persist_runtime(sync=True)
    assert state._runtime_path.read_bytes() == before
    assert state._runtime_dirty
    monkeypatch.setattr(Path, "replace", original)
    state._persist_runtime(sync=True)
    assert json.loads(state._runtime_path.read_text(encoding="utf-8"))["event_seq"] == 2
    state.stop()


def test_event_seq_restore_takes_max_of_all_persisted_sources(tmp_path):
    state = make_state(tmp_path)
    order = state.orders.place_order(items=[("D-QJRS", 1)])
    state.orders.cancel_item(order.items[0].id, reason="游标高水位回归")
    state.emit("checkpoint", {})
    state._persist_runtime(sync=True)

    snapshot = json.loads(state._runtime_path.read_text(encoding="utf-8"))
    snapshot["event_seq"] = 2
    state._runtime_path.write_text(json.dumps(snapshot), encoding="utf-8")
    archive = state._runtime_archive_path.read_text(encoding="utf-8").splitlines()
    row = json.loads(archive[0])
    row["event_seq"] = 3
    state._runtime_archive_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    state._event_seq_path.write_text("4\n", encoding="utf-8")

    restored = make_state(tmp_path)
    assert restored.event_seq == 4
    restored.stop()
    state.stop()

    # 游标意外落后时，归档仍应阻止序号回退。
    state._event_seq_path.write_text("1\n", encoding="utf-8")
    recovered = make_state(tmp_path)
    assert recovered.event_seq == 3
    recovered.stop()


def test_snapshot_corrupt_temp_does_not_break_restart(tmp_path):
    state = make_state(tmp_path)
    state.orders.place_order(items=[("D-QJRS", 1)])
    state._runtime_path.with_suffix(".tmp").write_text("{broken", encoding="utf-8")
    restored = make_state(tmp_path)
    assert len(restored.orders.orders()) == 1
    state.stop()
    restored.stop()


def test_closed_orders_move_to_append_only_archive_and_restore(tmp_path):
    state = make_state(tmp_path)
    order = state.orders.place_order(items=[("D-QJRS", 1)])
    state.orders.cancel_item(order.items[0].id, reason="回归测试退菜")
    state._persist_runtime(sync=True)

    snapshot = json.loads(state._runtime_path.read_text(encoding="utf-8"))
    assert snapshot["orders"]["orders"] == []
    archive = state._runtime_archive_path.read_text(encoding="utf-8").splitlines()
    assert len(archive) == 1
    assert json.loads(archive[0])["order"]["id"] == order.id

    restored = make_state(tmp_path)
    assert len(restored.orders.orders()) == 1
    assert restored.orders.order(order.id).state.value == "cancelled"
    assert len(restored.orders.events(order.id)) == 2
    state.stop()
    restored.stop()


def test_active_cooking_cancel_archives_terminal_event_and_version(tmp_path):
    db_path = tmp_path / "runtime.db"
    state = make_state(tmp_path, db_path=db_path)
    order = state.orders.place_order(items=[("D-QJRS", 1)])
    item_id = order.items[0].id
    state.orders.dispatch_item(item_id, 1)
    state.orders.start_cooking(item_id)
    assert state.cooking.ensure(item_id) is not None
    version = order.version
    event_count = len(state.orders.events(order.id))

    state.orders.cancel_item(item_id, reason="活动烹饪会话取消回归", force=True)

    current, item = state.orders.item(item_id)
    assert current.state.value == item.state.value == "cancelled"
    assert current.version == version + 1
    events = state.orders.events(order.id)
    assert len(events) == event_count + 1
    assert events[-1].detail["item_to"] == "cancelled"
    assert state.cooking.session(item_id) is None
    assert state.recorder.conn.query(
        "SELECT state, version FROM orders WHERE id = ?", [order.id]
    )[0] == ("cancelled", version + 1)
    persisted_events = state.recorder.conn.query(
        "SELECT detail FROM order_events WHERE order_id = ? ORDER BY id",
        [order.id],
    )
    assert len(persisted_events) == event_count + 1
    assert json.loads(persisted_events[-1][0])["item_to"] == "cancelled"

    archived = json.loads(
        state._runtime_archive_path.read_text(encoding="utf-8").splitlines()[0])
    assert archived["order"]["version"] == version + 1
    assert len(archived["events"]) == event_count + 1
    assert archived["events"][-1]["detail"]["item_to"] == "cancelled"

    restored = make_state(tmp_path, db_path=db_path)
    restored_order, restored_item = restored.orders.item(item_id)
    assert restored_order.state.value == restored_item.state.value == "cancelled"
    assert restored_order.version == current.version
    assert len(restored.orders.events(order.id)) == len(events)
    assert restored.orders.events(order.id)[-1].detail["item_to"] == "cancelled"
    assert restored.cooking.session(item_id) is None
    state.stop()
    restored.stop()


def test_cooking_close_write_failure_keeps_terminal_event_and_version(tmp_path, monkeypatch):
    db_path = tmp_path / "runtime.db"
    state = make_state(tmp_path, db_path=db_path)
    order = state.orders.place_order(items=[("D-QJRS", 1)])
    item_id = order.items[0].id
    state.orders.dispatch_item(item_id, 1)
    state.orders.start_cooking(item_id)
    assert state.cooking.ensure(item_id) is not None
    version = order.version
    event_count = len(state.orders.events(order.id))

    def fail_close_snapshot():
        raise OSError("injected cooking close snapshot failure")

    monkeypatch.setattr(state.cooking, "on_change", fail_close_snapshot)
    with pytest.raises(OSError, match="injected cooking close snapshot failure"):
        state.orders.cancel_item(item_id, reason="关闭会话写失败回归", force=True)

    current, item = state.orders.item(item_id)
    assert current.state.value == item.state.value == "cancelled"
    assert current.version == version + 1
    events = state.orders.events(order.id)
    assert len(events) == event_count + 1
    assert events[-1].detail["item_to"] == "cancelled"
    assert state.cooking.session(item_id) is None
    assert state.recorder.conn.query(
        "SELECT state, version FROM orders WHERE id = ?", [order.id]
    )[0] == ("cancelled", version + 1)
    persisted_events = state.recorder.conn.query(
        "SELECT detail FROM order_events WHERE order_id = ? ORDER BY id",
        [order.id],
    )
    assert len(persisted_events) == event_count + 1
    assert json.loads(persisted_events[-1][0])["item_to"] == "cancelled"

    restored = make_state(tmp_path, db_path=db_path)
    restored_order = restored.orders.order(order.id)
    assert restored_order.state.value == "cancelled"
    assert restored_order.version == current.version
    assert len(restored.orders.events(order.id)) == len(events)
    assert restored.orders.events(order.id)[-1].detail["item_to"] == "cancelled"
    assert restored.cooking.session(item_id) is None
    state.stop()
    restored.stop()


def test_snapshot_flush_does_not_serialize_archived_history(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    order = state.orders.place_order(items=[("D-QJRS", 1)])
    state.orders.cancel_item(order.items[0].id, reason="归档序列化范围回归")
    state._persist_runtime(sync=True)
    original = state.orders.export_runtime
    exported_ids = []

    def tracked_export(order_ids=None):
        exported_ids.append(None if order_ids is None else set(order_ids))
        return original(order_ids)

    monkeypatch.setattr(state.orders, "export_runtime", tracked_export)
    state.emit("post-archive", {})
    state._persist_runtime(sync=True)
    assert exported_ids
    assert all(order.id not in ids for ids in exported_ids if ids is not None)
    assert exported_ids[-1] == set()
    state.stop()


def test_archive_survives_crash_before_snapshot_replace(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    order = state.orders.place_order(items=[("D-QJRS", 1)])
    state._persist_runtime(sync=True)
    state.orders.cancel_item(order.items[0].id, reason="归档崩溃窗口回归")
    original = Path.replace
    monkeypatch.setattr(Path, "replace", lambda *a: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError, match="crash"):
        state._persist_runtime(sync=True)
    monkeypatch.setattr(Path, "replace", original)

    restored = make_state(tmp_path)
    assert restored.orders.order(order.id).state.value == "cancelled"
    assert len(restored.orders.events(order.id)) == 2
    state.stop()
    restored.stop()


def test_snapshot_size_does_not_grow_with_closed_order_history(tmp_path):
    state = make_state(tmp_path)
    for _ in range(12):
        order = state.orders.place_order(items=[("D-QJRS", 1)])
        state.orders.cancel_item(order.items[0].id, reason="批量归档回归")
    state._persist_runtime(sync=True)
    snapshot_size = state._runtime_path.stat().st_size
    archive_size = state._runtime_archive_path.stat().st_size
    assert archive_size > snapshot_size
    restored = make_state(tmp_path)
    assert len(restored.orders.orders()) == 12
    state.stop()
    restored.stop()


@pytest.mark.parametrize("env,config,expected", [
    ("1", False, True), ("true", False, True), ("0", True, True),
    ("1", True, False),
])
def test_demo_production_mask(tmp_path, monkeypatch, env, config, expected):
    monkeypatch.setenv("KITCHEN_DEMO", env)
    monkeypatch.setenv("KITCHEN_ENV", "production" if not expected else "development")
    monkeypatch.setenv("KITCHEN_ACCOUNTS", json.dumps([
        {"subject": "ops", "role": "manager", "password": "secret"}]))
    state = make_state(tmp_path, demo_enabled=config)
    assert state.demo_enabled is expected
    if not expected:
        with pytest.raises(PermissionError):
            state.demo.seed_orders()
        managed = make_server(tmp_path, state=state,
                              secret="7f3c9a1e5b8d2046f7a9c3e1b5d8046a")
        admin = force_session("ops", "manager")
        for path in ("/api/demo/orders", "/api/demo/inject"):
            status, _ = call(managed, "POST", path,
                             session=admin, metrics={"t": 1})
            assert status == 403
    state.stop()


def test_explicit_production_config_masks_demo(tmp_path, monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "development")
    monkeypatch.setenv("KITCHEN_DEMO", "1")
    state = make_state(tmp_path, production=True, demo_enabled=True)
    assert state.production is True
    assert state.demo_enabled is False
    state.stop()


def test_production_env_cannot_be_downgraded_by_config(tmp_path, monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "production")
    monkeypatch.setenv("KITCHEN_DEMO", "1")
    state = make_state(tmp_path, production=False, demo_enabled=True)
    assert state.production is True
    assert state.demo_enabled is False
    state.stop()


@pytest.mark.parametrize("flag", ["--demo", "--seed-demo", "--time-scale"])
def test_production_cli_demo_flags_are_forced_off(tmp_path, monkeypatch, flag):
    from kitchen.api import server as server_module

    monkeypatch.setenv("KITCHEN_ENV", "production")
    monkeypatch.setenv("KITCHEN_ACCOUNTS", json.dumps([
        {"subject": "ops", "role": "manager", "password": "secret"}]))

    class FakeServer:
        def __init__(self, state, **kwargs):
            assert state.demo_enabled is False
            self.state = state
            self.accounts = type("Accounts", (), {"source": "env"})()
            self.address = ("127.0.0.1", 0)
            self.url = "http://127.0.0.1:0"

        def serve_forever(self):
            pass

        def stop(self):
            self.state.stop()

    monkeypatch.setattr(server_module, "ApiServer", FakeServer)
    args = [flag, "60"] if flag == "--time-scale" else [flag]
    assert server_module.main([*args, "--var", str(tmp_path / "var"), "--no-seed"]) == 0
