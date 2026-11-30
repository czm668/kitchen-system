"""Regressions for order commit boundaries and runtime recovery."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import pytest

from api_support import make_state
from kitchen.process.cooking import WeighError
from kitchen.process.orders import ItemState, OrderIdempotencyConflict


def _place(state):
    return state.orders.place_order(items=[("D-QJRS", 1)], channel="customer",
                                    client_event_id="commit-1")


def test_weigh_cannot_slip_between_ready_gate_and_commit(tmp_path):
    state = make_state(tmp_path)
    order = _place(state)
    item_id = order.items[0].id
    state.orders.dispatch_item(item_id, 1)
    state.orders.start_cooking(item_id)
    session = state.cooking.ensure(item_id)
    for row in session.recipe_items:
        session.weigh(row.ingredient, row.weight_g, staff_id=1)
    for step in session.steps:
        session.confirm(step.step_no, staff_id=1)

    entered = threading.Event()
    release = threading.Event()
    weighed = threading.Event()
    errors = []
    original_gate = state.orders.ready_gate

    def gated(item):
        blockers = original_gate(item)
        if not blockers:
            entered.set()
            assert release.wait(5)
        return blockers

    def bad_weigh():
        try:
            session.weigh(session.recipe_items[0].ingredient, 9999, staff_id=1)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            weighed.set()

    state.orders.ready_gate = gated
    ready = threading.Thread(target=lambda: state.orders.mark_ready(item_id, channel="tft"))
    ready.start()
    assert entered.wait(5)
    weigh = threading.Thread(target=bad_weigh)
    weigh.start()
    assert not weighed.wait(0.1), "称重不得插入 READY 门禁与提交之间"
    release.set()
    ready.join(5)
    weigh.join(5)
    assert not ready.is_alive() and not weigh.is_alive()
    assert state.orders.item(item_id)[1].state.value == "ready"
    assert len(errors) == 1 and isinstance(errors[0], WeighError)
    state.stop()


def test_db_commit_survives_missing_runtime_files(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    state.stop()
    for path in (state._runtime_path, state._runtime_archive_path, state._event_seq_path):
        path.unlink(missing_ok=True)
    original = Path.replace
    monkeypatch.setattr(Path, "replace", lambda *a: (_ for _ in ()).throw(OSError("offline")))
    restored = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    assert restored.orders.order(order.id).state.value == "created"
    assert restored.orders.order(order.id).items[0].dish_name == order.items[0].dish_name
    assert restored.orders.order(order.id).items[0].unit_price == order.items[0].unit_price
    assert len(restored.orders.events(order.id)) == 1
    monkeypatch.setattr(Path, "replace", original)
    restored.stop()


def test_snapshot_failure_after_db_commit_recovers_on_restart(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    original = Path.replace
    monkeypatch.setattr(Path, "replace", lambda *a: (_ for _ in ()).throw(OSError("offline")))
    order = _place(state)
    assert state._runtime_dirty
    restored = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    assert restored.orders.order(order.id).version == 1
    assert len(restored.orders.events(order.id)) == 1
    monkeypatch.setattr(Path, "replace", original)
    state.stop()
    restored.stop()


def test_archive_commit_survives_snapshot_failure_without_memory_rollback(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    order = _place(state)
    original_replace = Path.replace
    snapshot_tmp = state._runtime_path.with_suffix(".tmp")

    def fail_snapshot(path, target):
        if Path(path) == snapshot_tmp:
            raise OSError("snapshot replace failed after archive commit")
        return original_replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_snapshot)
    state.orders.cancel_item(order.items[0].id, reason="归档提交点")
    assert order.state.value == "cancelled"
    assert order.items[0].state.value == "cancelled"
    assert order.version == 2
    assert state._runtime_dirty
    monkeypatch.setattr(Path, "replace", original_replace)
    state.stop()

    restored = make_state(tmp_path)
    try:
        recovered = restored.orders.order(order.id)
        assert recovered.state.value == "cancelled"
        assert recovered.items[0].state.value == "cancelled"
        assert recovered.version == 2
        assert len(restored.orders.events(order.id)) == 2
    finally:
        restored.stop()


def test_terminal_archive_waits_for_event_append(tmp_path):
    state = make_state(tmp_path)
    order = _place(state)
    entered = threading.Event()
    release = threading.Event()
    flushed = threading.Event()
    original = state.orders._record

    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    state.orders._record = paused
    cancel = threading.Thread(target=lambda: state.orders.cancel_item(
        order.items[0].id, reason="archive race"))
    cancel.start()
    assert entered.wait(5)
    flush = threading.Thread(target=lambda: (state._persist_runtime(sync=True), flushed.set()))
    flush.start()
    assert not flushed.wait(0.1), "归档不得读取尚未追加事件的终态"
    release.set()
    cancel.join(5)
    flush.join(5)
    assert not cancel.is_alive() and not flush.is_alive()
    archived = json.loads(state._runtime_archive_path.read_text(encoding="utf-8").splitlines()[0])
    assert archived["order"]["version"] == order.version
    assert len(archived["events"]) == len(state.orders.events(order.id))
    state.stop()


def test_move_and_urge_sink_failures_roll_back_memory(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    original = state.recorder._write_order_event
    monkeypatch.setattr(state.recorder, "_write_order_event",
                        lambda event: (_ for _ in ()).throw(sqlite3.IntegrityError("injected")))
    with pytest.raises(OSError, match="订单与事件提交落库失败"):
        state.orders.dispatch_item(order.items[0].id, 1)
    assert state.orders.item(order.items[0].id)[1].state.value == "pending"
    assert order.version == 1
    with pytest.raises(OSError, match="订单与事件提交落库失败"):
        state.orders.urge(order.items[0].id)
    assert order.items[0].urge_count == 0
    assert order.version == 1
    monkeypatch.setattr(state.recorder, "_write_order_event", original)
    state.stop()


def test_ambiguous_commit_retry_reuses_order_and_event(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    original = state.orders._sink
    calls = 0

    def commit_then_fail(order, event):
        nonlocal calls
        calls += 1
        original(order, event)
        if calls == 1:
            raise OSError("ambiguous commit")

    monkeypatch.setattr(state.orders, "_sink", commit_then_fail)
    with pytest.raises(OSError, match="ambiguous commit"):
        _place(state)
    assert state.orders.orders() == ()
    assert state.orders.open_orders() == ()
    retried = _place(state)
    assert retried.id == 1
    assert len(state.orders.events(1)) == 1
    assert state.recorder.conn.query("SELECT COUNT(*) FROM orders", [])[0][0] == 1
    assert state.recorder.conn.query("SELECT COUNT(*) FROM order_events", [])[0][0] == 1
    state.stop()


def test_move_uncommitted_idempotency_survives_restart(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    original = state.orders._sink
    calls = 0

    def commit_then_fail(current_order, event):
        nonlocal calls
        calls += 1
        original(current_order, event)
        if calls == 1:
            raise OSError("ambiguous dispatch commit")

    monkeypatch.setattr(state.orders, "_sink", commit_then_fail)
    with pytest.raises(OSError, match="ambiguous dispatch commit"):
        state.orders.dispatch_item(order.items[0].id, 1, channel="tft",
                                   client_event_id="dispatch-ambiguous")
    assert ("tft", "dispatch-ambiguous") in state.orders._uncommitted
    state.stop()

    restored = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    recovered = restored.orders.order(order.id)
    assert recovered.items[0].state.value == "dispatched"
    assert recovered.items[0].station_id == 1
    restored.orders.dispatch_item(recovered.items[0].id, 1, channel="tft",
                                  client_event_id="dispatch-ambiguous")
    assert recovered.items[0].state.value == "dispatched"
    assert recovered.items[0].station_id == 1
    assert recovered.version == 2
    assert len(restored.orders.events(order.id)) == 2
    assert ("tft", "dispatch-ambiguous") not in restored.orders._uncommitted
    restored.stop()


def test_move_idempotency_rejects_another_item_in_same_order(tmp_path):
    state = make_state(tmp_path)
    order = state.orders.place_order(items=[("D-QJRS", 1), ("D-GBJD", 1)])
    first, second = order.items
    state.orders.dispatch_item(first.id, 1, channel="tft", client_event_id="shared")
    with pytest.raises(OrderIdempotencyConflict, match="其他订单子项"):
        state.orders.dispatch_item(second.id, 2, channel="tft", client_event_id="shared")
    assert second.state.value == "pending"
    assert second.station_id is None
    state.stop()


def test_move_idempotency_rejects_another_target_state_or_station(tmp_path):
    state = make_state(tmp_path)
    order = state.orders.place_order(items=[("D-QJRS", 1)])
    item = order.items[0]
    state.orders.dispatch_item(item.id, 1, channel="tft", client_event_id="shared")

    with pytest.raises(OrderIdempotencyConflict, match="目标状态或工位"):
        state.orders.move_item(item.id, ItemState.COOKING, channel="tft",
                               client_event_id="shared")
    assert item.state.value == "dispatched"
    assert item.station_id == 1

    with pytest.raises(OrderIdempotencyConflict, match="目标状态或工位"):
        state.orders.dispatch_item(item.id, 2, channel="tft", client_event_id="shared")
    assert item.state.value == "dispatched"
    assert item.station_id == 1
    state.stop()


def test_conflicting_event_id_is_rejected(tmp_path):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    event = state.orders.events(order.id)[0]
    assert state.recorder.persist_order_with_event(order, event)
    changed = type(event)(**{**event.__dict__, "detail": {"action": "different"}})
    with pytest.raises(OrderIdempotencyConflict, match="不同事件"):
        state.recorder.persist_order_with_event(order, changed)
    state.stop()


def test_move_idempotency_survives_later_progress_after_ambiguous_commit(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    original = state.orders._sink
    calls = 0

    def commit_then_fail(current_order, event):
        nonlocal calls
        calls += 1
        original(current_order, event)
        if calls == 1:
            raise OSError("ambiguous dispatch commit")

    monkeypatch.setattr(state.orders, "_sink", commit_then_fail)
    with pytest.raises(OSError, match="ambiguous dispatch commit"):
        state.orders.dispatch_item(order.items[0].id, 1, channel="tft",
                                   client_event_id="dispatch-ambiguous")
    assert order.items[0].state.value == "pending"
    uncertain_runtime = state.orders.export_runtime()
    assert next(row for row in uncertain_runtime["idem"]
                if row["event_id"] == "dispatch-ambiguous")["committed"] is False
    state.orders.dispatch_item(order.items[0].id, 2, channel="tft",
                               client_event_id="dispatch-normal")
    state.orders.start_cooking(order.items[0].id, channel="tft")

    calls_before_retry = calls
    retried = state.orders.dispatch_item(order.items[0].id, 1, channel="tft",
                                         client_event_id="dispatch-ambiguous")
    assert retried is order
    assert order.items[0].state.value == "cooking"
    assert order.items[0].station_id == 2
    assert calls == calls_before_retry + 1
    runtime = state.orders.export_runtime()
    assert next(row for row in runtime["idem"]
                if row["event_id"] == "dispatch-ambiguous")["committed"] is True
    state.stop()
    restored = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    recovered_order = restored.orders.order(order.id)
    restored.orders.dispatch_item(recovered_order.items[0].id, 1, channel="tft",
                                  client_event_id="dispatch-ambiguous")
    assert recovered_order.items[0].state.value == "cooking"
    assert recovered_order.items[0].station_id == 2
    assert ("tft", "dispatch-ambiguous") not in restored.orders._uncommitted
    restored.stop()


def test_precommit_move_failure_retry_writes_tentative_snapshot(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    original = state.orders._sink
    failed = False

    def fail_before_commit(current_order, event):
        nonlocal failed
        if event.client_event_id == "dispatch-precommit" and not failed:
            failed = True
            raise OSError("precommit dispatch failure")
        original(current_order, event)

    monkeypatch.setattr(state.orders, "_sink", fail_before_commit)
    with pytest.raises(OSError, match="precommit"):
        state.orders.dispatch_item(order.items[0].id, 1, channel="tft",
                                   client_event_id="dispatch-precommit")
    assert order.items[0].state.value == "pending"
    assert order.version == 1
    state.orders.dispatch_item(order.items[0].id, 1, channel="tft",
                               client_event_id="dispatch-precommit")
    row = state.recorder.conn.query(
        "SELECT state, version FROM orders WHERE id = ?", [order.id])[0]
    assert tuple(row) == ("queued", 2)
    assert state.recorder.conn.query(
        "SELECT COUNT(*) FROM order_events WHERE order_id = ?", [order.id])[0][0] == 2
    state.stop()


def test_ambiguous_placement_survives_interleaved_order(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    original = state.orders._sink
    failed = False

    def commit_then_fail(order, event):
        nonlocal failed
        original(order, event)
        if event.client_event_id == "placement-a" and not failed:
            failed = True
            raise OSError("ambiguous placement")

    monkeypatch.setattr(state.orders, "_sink", commit_then_fail)
    with pytest.raises(OSError, match="ambiguous placement"):
        state.orders.place_order(items=[("D-QJRS", 1)], channel="customer",
                                 client_event_id="placement-a")
    other = state.orders.place_order(items=[("D-GBJD", 1)], channel="customer",
                                     client_event_id="placement-b")
    assert other.id == 2
    retried = state.orders.place_order(items=[("D-QJRS", 1)], channel="customer",
                                       client_event_id="placement-a")
    assert retried.id == 1
    assert [row.id for row in state.orders.orders()] == [1, 2]
    assert state.recorder.conn.query(
        "SELECT COUNT(*) FROM orders WHERE id = 1", [])[0][0] == 1
    state.stop()


def test_precommit_idempotency_survives_restart_after_later_progress(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    original = state.orders._sink

    def fail_before_commit(current_order, event):
        if event.client_event_id == "dispatch-precommit":
            raise OSError("precommit dispatch failure")
        original(current_order, event)

    monkeypatch.setattr(state.orders, "_sink", fail_before_commit)
    with pytest.raises(OSError, match="precommit"):
        state.orders.dispatch_item(order.items[0].id, 1, channel="tft",
                                   client_event_id="dispatch-precommit")
    state.orders.dispatch_item(order.items[0].id, 2, channel="tft",
                               client_event_id="dispatch-normal")
    state.orders.start_cooking(order.items[0].id, channel="tft")
    state._persist_runtime(sync=True)
    state.stop()

    restored = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    recovered = restored.orders.order(order.id)
    assert recovered.items[0].state.value == "cooking"
    assert recovered.items[0].station_id == 2
    assert ("tft", "dispatch-precommit") in restored.orders._uncommitted
    restored.orders.dispatch_item(recovered.items[0].id, 1, channel="tft",
                                  client_event_id="dispatch-precommit")
    assert recovered.items[0].state.value == "cooking"
    assert recovered.items[0].station_id == 2
    assert ("tft", "dispatch-precommit") not in restored.orders._uncommitted
    assert len(restored.orders.events(order.id)) == 4
    restored.stop()


def test_failed_precommit_retry_keeps_snapshot_rolled_back(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    original = state.orders._sink

    def fail_twice(current_order, event):
        if event.client_event_id == "dispatch-precommit":
            raise OSError("precommit dispatch failure")
        original(current_order, event)

    monkeypatch.setattr(state.orders, "_sink", fail_twice)
    for _ in range(2):
        with pytest.raises(OSError, match="precommit"):
            state.orders.dispatch_item(order.items[0].id, 1, channel="tft",
                                       client_event_id="dispatch-precommit")
        assert order.items[0].state.value == "pending"
        assert order.items[0].station_id is None
        assert order.version == 1
    state.orders.dispatch_item(order.items[0].id, 2, channel="tft",
                               client_event_id="dispatch-normal")
    assert order.items[0].state.value == "dispatched"
    assert order.items[0].station_id == 2
    state.stop()


def test_terminal_precommit_retry_inherits_station_and_closes_session(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    order = _place(state)
    item_id = order.items[0].id
    state.orders.dispatch_item(item_id, 1)
    state.orders.start_cooking(item_id)
    state.cooking.ensure(item_id)
    monkeypatch.setattr(state.orders, "ready_gate", lambda _item: ())
    original = state.orders._sink
    attempts = 0

    def fail_once(current_order, event):
        nonlocal attempts
        if event.client_event_id == "ready-precommit":
            attempts += 1
            if attempts == 1:
                raise OSError("precommit ready failure")
        original(current_order, event)

    monkeypatch.setattr(state.orders, "_sink", fail_once)
    with pytest.raises(OSError, match="precommit"):
        state.orders.mark_ready(item_id, channel="tft", client_event_id="ready-precommit")
    assert order.items[0].state.value == "cooking"
    assert state.cooking.session(item_id) is not None

    state.orders.mark_ready(item_id, channel="tft", client_event_id="ready-precommit")
    assert order.items[0].state.value == "ready"
    assert order.items[0].station_id == 1
    assert state.cooking.session(item_id) is None
    assert ("tft", "ready-precommit") not in state.orders._uncommitted
    assert attempts == 2
    state.stop()


def test_historical_terminal_retry_after_urge_restores_ready_and_closes_session(
    tmp_path, monkeypatch,
):
    state = make_state(tmp_path)
    order = _place(state)
    item_id = order.items[0].id
    state.orders.dispatch_item(item_id, 1)
    state.orders.start_cooking(item_id)
    state.cooking.ensure(item_id)
    monkeypatch.setattr(state.orders, "ready_gate", lambda _item: ())
    original = state.orders._sink

    def fail_before_commit(current_order, event):
        if event.client_event_id == "ready-precommit":
            raise OSError("precommit ready failure")
        original(current_order, event)

    monkeypatch.setattr(state.orders, "_sink", fail_before_commit)
    with pytest.raises(OSError, match="precommit"):
        state.orders.mark_ready(item_id, channel="tft", client_event_id="ready-precommit")
    state.orders.urge(item_id)
    assert order.items[0].state.value == "cooking"
    assert order.items[0].urge_count == 1

    monkeypatch.setattr(state.orders, "_sink", original)
    state.orders.mark_ready(item_id, channel="tft", client_event_id="ready-precommit")
    assert order.items[0].state.value == "ready"
    assert order.items[0].urge_count == 1
    assert state.cooking.session(item_id) is None
    state.stop()

    restored = make_state(tmp_path)
    try:
        recovered = restored.orders.order(order.id)
        assert recovered.items[0].state.value == "ready"
        assert recovered.items[0].urge_count == 1
        assert restored.cooking.session(item_id) is None
    finally:
        restored.stop()


@pytest.mark.parametrize("legacy", [False, True])
def test_tentative_dispatch_merges_before_later_unkeyed_progress(tmp_path, monkeypatch, legacy):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    item_id = order.items[0].id
    original = state.orders._sink

    def fail_before_commit(current_order, event):
        if event.client_event_id == "dispatch-precommit":
            raise OSError("precommit dispatch failure")
        original(current_order, event)

    monkeypatch.setattr(state.orders, "_sink", fail_before_commit)
    with pytest.raises(OSError, match="precommit"):
        state.orders.dispatch_item(item_id, 1, channel="tft",
                                   client_event_id="dispatch-precommit")
    state.orders.dispatch_item(item_id, 2)
    state.orders.start_cooking(item_id)
    state._persist_runtime(sync=True)
    state.stop()

    if legacy:
        snapshot_path = state._runtime_path
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        for event in snapshot["orders"]["events"]:
            event["detail"].pop("_event_seq", None)
        snapshot_path.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
        with sqlite3.connect(tmp_path / "runtime.db") as connection:
            rows = connection.execute("SELECT id, detail FROM order_events").fetchall()
            for event_id, raw in rows:
                detail = json.loads(raw)
                detail.pop("_event_seq", None)
                connection.execute("UPDATE order_events SET detail = ? WHERE id = ?",
                                   (json.dumps(detail, ensure_ascii=False), event_id))

    restored = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    try:
        recovered = restored.orders.order(order.id)
        events = restored.orders.events(order.id)
        assert [event.client_event_id for event in events] == [
            "commit-1", "dispatch-precommit", None, None]
        if legacy:
            assert all("_event_seq" not in event.detail for event in events)
        else:
            assert [event.detail["_event_seq"] for event in events] == [1, 2, 3, 4]
        assert recovered.items[0].state.value == "cooking"
        assert recovered.items[0].station_id == 2
    finally:
        restored.stop()


def test_historical_precommit_retry_does_not_regress_after_restart(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    original = state.orders._sink

    def fail_before_commit(current_order, event):
        if event.client_event_id == "dispatch-precommit":
            raise OSError("precommit dispatch failure")
        original(current_order, event)

    monkeypatch.setattr(state.orders, "_sink", fail_before_commit)
    with pytest.raises(OSError, match="precommit"):
        state.orders.dispatch_item(order.items[0].id, 1, channel="tft",
                                   client_event_id="dispatch-precommit")
    state.orders.dispatch_item(order.items[0].id, 2, channel="tft",
                               client_event_id="dispatch-normal")
    state.orders.start_cooking(order.items[0].id, channel="tft")
    monkeypatch.setattr(state.orders, "_sink", original)
    state.orders.dispatch_item(order.items[0].id, 1, channel="tft",
                               client_event_id="dispatch-precommit")
    assert order.items[0].state.value == "cooking"
    state.stop()

    restored = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    recovered = restored.orders.order(order.id)
    assert recovered.items[0].state.value == "cooking"
    assert recovered.items[0].station_id == 2
    assert [event.client_event_id for event in restored.orders.events(order.id)] == [
        "commit-1", "dispatch-precommit", "dispatch-normal", None]
    restored.stop()


def test_multiple_tentative_events_keep_snapshot_order_on_merge(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = state.orders.place_order(items=[("D-QJRS", 1), ("D-GBJD", 1), ("D-QJRS", 1)])
    first, second, third = order.items
    original = state.orders._sink

    def fail_before_commit(current_order, event):
        if event.client_event_id in {"tentative-a", "tentative-b"}:
            raise OSError("precommit failure")
        original(current_order, event)

    monkeypatch.setattr(state.orders, "_sink", fail_before_commit)
    for item, station, key in ((first, 1, "tentative-a"), (second, 2, "tentative-b")):
        with pytest.raises(OSError, match="precommit"):
            state.orders.dispatch_item(item.id, station, channel="tft", client_event_id=key)
    state.orders.dispatch_item(third.id, 2, channel="tft", client_event_id="committed-dispatch")
    state.orders.start_cooking(third.id, channel="tft", client_event_id="committed-cooking")
    state._persist_runtime(sync=True)
    state.stop()

    restored = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    recovered = restored.orders.order(order.id)
    assert [event.client_event_id for event in restored.orders.events(order.id)] == [
        None, "tentative-a", "tentative-b", "committed-dispatch", "committed-cooking"]
    assert recovered.items[0].state.value == "dispatched"
    assert recovered.items[0].station_id == 1
    assert recovered.items[1].state.value == "dispatched"
    assert recovered.items[1].station_id == 2
    assert recovered.items[2].state.value == "cooking"
    assert recovered.items[2].station_id == 2
    restored.stop()


def test_legacy_events_keep_order_before_new_sequenced_terminal(tmp_path):
    db = tmp_path / "runtime.db"
    state = make_state(tmp_path, db_path=db)
    order = _place(state)
    item_id = order.items[0].id
    state.orders.dispatch_item(item_id, 1)
    state.orders.start_cooking(item_id)
    state.stop()
    with sqlite3.connect(db) as connection:
        rows = connection.execute(
            "SELECT id, detail FROM order_events WHERE order_id = ?", [order.id]).fetchall()
        assert len(rows) == 3
        for event_id, raw in rows:
            detail = json.loads(raw)
            detail.pop("_event_seq", None)
            connection.execute("UPDATE order_events SET detail = ? WHERE id = ?",
                               (json.dumps(detail), event_id))

    state = make_state(tmp_path, db_path=db)
    state.orders.ready_gate = None
    state.orders.mark_ready(item_id, channel="tft", client_event_id="ready-new")
    state.stop()
    restored = make_state(tmp_path, db_path=db)
    try:
        assert restored.orders.order(order.id).state.value == "ready"
        assert restored.orders.item(item_id)[1].state.value == "ready"
        assert [event.detail.get("item_to") for event in restored.orders.events(order.id)] == [
            None, "dispatched", "cooking", "ready"]
    finally:
        restored.stop()


def test_late_legacy_regression_event_is_rejected_on_restart(tmp_path):
    from kitchen.domain import InvalidTransition

    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    item_id = order.items[0].id
    state.orders.dispatch_item(item_id, 1)
    state.orders.start_cooking(item_id)
    state.orders.ready_gate = None
    state.orders.mark_ready(item_id)
    state.stop()

    with sqlite3.connect(tmp_path / "runtime.db") as connection:
        rows = connection.execute(
            "SELECT from_state, to_state, detail, ts FROM order_events "
            "WHERE order_id=? ORDER BY id", (order.id,),
        ).fetchall()
        ready = next(row for row in rows
                     if json.loads(row[2]).get("item_to") == "ready")
        connection.execute(
            "INSERT INTO order_events "
            "(order_id, from_state, to_state, actor, channel, client_event_id, detail, ts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (order.id, ready[0], ready[1], "legacy", "tft", None,
             json.dumps({"item_id": item_id, "item_from": "ready",
                         "item_to": "cooking", "station_id": 1}), ready[3]),
        )

    with pytest.raises(InvalidTransition, match="ready → cooking"):
        make_state(tmp_path, db_path=tmp_path / "runtime.db")


def test_ambiguous_urge_commit_survives_cancel_and_restart(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    item_id = order.items[0].id
    original = state.orders._sink
    failed = False

    def commit_then_fail(current_order, event):
        nonlocal failed
        original(current_order, event)
        if event.client_event_id == "urge-ambiguous" and not failed:
            failed = True
            raise OSError("ambiguous urge commit")

    monkeypatch.setattr(state.orders, "_sink", commit_then_fail)
    with pytest.raises(OSError, match="ambiguous urge"):
        state.orders.urge(item_id, actor="Alice", channel="web",
                          client_event_id="urge-ambiguous")
    assert order.items[0].urge_count == 0
    assert ("web", "urge-ambiguous") in state.orders._uncommitted
    state.orders.cancel_item(item_id, reason="复审回归")
    state.stop()

    restored = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    try:
        recovered = restored.orders.order(order.id)
        assert recovered.items[0].urge_count == 1
        assert [event.detail.get("_event_seq") for event in restored.orders.events(order.id)] == [1, 2, 3]
        before = len(restored.orders.events(order.id))
        restored.orders.urge(item_id, actor="Alice", channel="web",
                             client_event_id="urge-ambiguous")
        assert recovered.items[0].urge_count == 1
        assert len(restored.orders.events(order.id)) == before
    finally:
        restored.stop()


@pytest.mark.parametrize("commit_first", [False, True])
def test_distinct_urge_retry_after_later_urge_keeps_both(
    tmp_path, monkeypatch, commit_first,
):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    item_id = order.items[0].id
    original = state.orders._sink
    failed = False

    def fail_once(current_order, event):
        nonlocal failed
        if event.client_event_id == "urge-A" and not failed:
            failed = True
            if commit_first:
                original(current_order, event)
            raise OSError("ambiguous urge A")
        original(current_order, event)

    monkeypatch.setattr(state.orders, "_sink", fail_once)
    with pytest.raises(OSError, match="ambiguous urge A"):
        state.orders.urge(item_id, actor="Alice", client_event_id="urge-A")
    state.orders.urge(item_id, actor="Alice", client_event_id="urge-B")
    assert order.items[0].urge_count == 1

    monkeypatch.setattr(state.orders, "_sink", original)
    state.orders.urge(item_id, actor="Alice", client_event_id="urge-A")
    assert order.items[0].urge_count == 2
    state.stop()

    restored = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    try:
        recovered = restored.orders.order(order.id)
        assert recovered.items[0].urge_count == 2
        urges = [event for event in restored.orders.events(order.id)
                 if event.detail.get("action") == "urge"]
        assert len(urges) == 2
        assert recovered.items[0].urge_count == 2
    finally:
        restored.stop()


def test_unkeyed_ambiguous_urge_does_not_reuse_event_sequence(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    item_id = order.items[0].id
    original = state.orders._sink
    failed = False

    def commit_then_fail(current_order, event):
        nonlocal failed
        original(current_order, event)
        if event.detail.get("action") == "urge" and not failed:
            failed = True
            raise OSError("ambiguous unkeyed urge")

    monkeypatch.setattr(state.orders, "_sink", commit_then_fail)
    with pytest.raises(OSError, match="ambiguous unkeyed urge"):
        state.orders.urge(item_id)
    state.orders.cancel_item(item_id, reason="复审回归")
    assert [event.detail["_event_seq"] for event in state.orders.events(order.id)] == [1, 3]
    state.stop()

    restored = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    try:
        recovered = restored.orders.order(order.id)
        assert recovered.items[0].urge_count == 1
        assert [event.detail["_event_seq"] for event in restored.orders.events(order.id)] == [1, 2, 3]
    finally:
        restored.stop()


def test_precommit_urge_retry_restores_count_without_duplicate_event(tmp_path, monkeypatch):
    state = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    order = _place(state)
    item_id = order.items[0].id
    original = state.orders._sink

    def fail_before_commit(current_order, event):
        if event.client_event_id == "urge-precommit":
            raise OSError("precommit urge")
        original(current_order, event)

    monkeypatch.setattr(state.orders, "_sink", fail_before_commit)
    with pytest.raises(OSError, match="precommit urge"):
        state.orders.urge(item_id, actor="Alice", client_event_id="urge-precommit")
    state.stop()
    restored = make_state(tmp_path, db_path=tmp_path / "runtime.db")
    try:
        recovered = restored.orders.order(order.id)
        assert recovered.items[0].urge_count == 0
        restored.orders.urge(item_id, actor="Alice", client_event_id="urge-precommit")
        assert recovered.items[0].urge_count == 1
        assert len(restored.orders.events(order.id)) == 2
    finally:
        restored.stop()


def test_archived_precommit_urge_retry_survives_two_restarts(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    order = _place(state)
    item_id = order.items[0].id
    original = state.orders._sink

    def fail_before_commit(current_order, event):
        if event.client_event_id == "urge-archived":
            raise OSError("precommit archived urge")
        original(current_order, event)

    monkeypatch.setattr(state.orders, "_sink", fail_before_commit)
    with pytest.raises(OSError, match="precommit archived urge"):
        state.orders.urge(item_id, actor="Alice", client_event_id="urge-archived")
    state.orders.cancel_item(item_id, reason="归档后补交")
    assert order.id in state._archived_order_ids
    state.stop()

    restored = make_state(tmp_path)
    try:
        recovered = restored.orders.order(order.id)
        assert recovered.items[0].urge_count == 0
        restored.orders.urge(item_id, actor="Alice", client_event_id="urge-archived")
        assert recovered.items[0].urge_count == 1
        rows = [json.loads(line) for line in
                restored._runtime_archive_path.read_text(encoding="utf-8").splitlines()]
        assert len(rows) == 2
        assert rows[-1]["order"]["id"] == order.id
        assert rows[-1]["order"]["items"][0]["urge_count"] == 1
        assert rows[-1]["idem"][-1]["committed"] is True
    finally:
        restored.stop()

    restored_again = make_state(tmp_path)
    try:
        recovered = restored_again.orders.order(order.id)
        assert recovered.items[0].urge_count == 1
        assert len(restored_again.orders.events(order.id)) == 3
        restored_again.orders.urge(item_id, actor="Alice", client_event_id="urge-archived")
        assert recovered.items[0].urge_count == 1
        assert len(restored_again.orders.events(order.id)) == 3
    finally:
        restored_again.stop()


@pytest.mark.parametrize("change", ["actor", "detail"])
def test_move_idempotency_rejects_actor_or_detail_change(tmp_path, change):
    state = make_state(tmp_path)
    order = _place(state)
    item_id = order.items[0].id
    state.orders.dispatch_item(item_id, 1, actor="Alice", channel="tft",
                               client_event_id="dispatch-fingerprint", detail={"source": "A"})
    with pytest.raises(OrderIdempotencyConflict):
        state.orders.dispatch_item(
            item_id, 1, actor="Bob" if change == "actor" else "Alice", channel="tft",
            client_event_id="dispatch-fingerprint",
            detail={"source": "B" if change == "detail" else "A"})
    state.stop()
