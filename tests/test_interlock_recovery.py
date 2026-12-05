# -*- coding: utf-8 -*-
"""互锁 WAL/确认回放与订单归档 torn-tail 的确定性崩溃回归。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from api_support import call, data_of, login, make_server, make_state


def _checkpoint(state) -> None:
    state._runtime_dirty = True
    state._persist_runtime(sync=True)


def test_appstate_replays_trip_after_crash_before_snapshot(tmp_path, monkeypatch):
    first = make_state(tmp_path)
    _checkpoint(first)
    before = first._runtime_path.read_bytes()

    original_replace = Path.replace

    def fail_snapshot(*_args, **_kwargs):
        raise OSError("crash before snapshot replace")

    monkeypatch.setattr(Path, "replace", fail_snapshot)
    result = first.channel_action(
        "gas_valve_close", reviewer="安全员", manual_confirmed=False)
    assert result["state"] == "latched"
    assert result["seq"] > 0
    assert result["warnings"] and "快照保存失败" in result["warnings"][0]
    journal = tmp_path / "var" / "runtime_interlocks.wal"
    assert journal.exists()
    assert first._runtime_path.read_bytes() == before
    assert first._runtime_dirty
    monkeypatch.setattr(Path, "replace", original_replace)

    # 模拟进程丢弃尚未刷盘的内存，不调用会补刷快照的正常 stop。
    first._runtime_dirty = False
    first.stop()
    restored = make_state(tmp_path)
    try:
        assert restored.controller.active_sources("CH1") == {"web:安全员": 99}
        assert restored.controller.channel_state("CH1") == "latched"
        assert restored.controller.revision == 1
        assert not restored._runtime_dirty
        snapshot = json.loads(restored._runtime_path.read_text(encoding="utf-8"))
        assert snapshot["interlocks"]["revision"] == 1
        assert snapshot["interlocks"]["channels"]["CH1"]["sources"] == {"web:安全员": 99}
    finally:
        restored.stop()


def test_channel_action_post_commit_failures_warn_and_audit_ok(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    _checkpoint(state)
    server = make_server(tmp_path, state=state)
    admin = login(server, "admin")
    original_replace = Path.replace
    original_emit = state._emit
    monkeypatch.setattr(
        Path, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("snapshot failed")))
    monkeypatch.setattr(
        state, "_emit", lambda *a, **k: (_ for _ in ()).throw(OSError("event failed")))
    try:
        result = data_of(
            server, "POST", "/api/channels/CH1/actions", session=admin,
            action="gas_valve_close")
        assert result["state"] == "latched"
        assert result["seq"] is None
        assert len(result["warnings"]) == 2
        assert "快照保存失败" in result["warnings"][0]
        assert "事件通知失败" in result["warnings"][1]
        assert state.controller.active_sources("CH1") == {"web:admin": 99}
        entries = state.audit.filter(action="channel.action")
        assert [entry.result for entry in entries] == ["ok"]
        assert entries[0].after["state"] == "latched"
    finally:
        monkeypatch.setattr(Path, "replace", original_replace)
        monkeypatch.setattr(state, "_emit", original_emit)
        state.stop()


def test_appstate_replays_ack_after_crash_before_snapshot(tmp_path, monkeypatch):
    first = make_state(tmp_path)
    _checkpoint(first)
    first.controller.restore_runtime({})
    _checkpoint(first)
    before = first._runtime_path.read_bytes()
    original_replace = Path.replace

    def fail_snapshot(*_args, **_kwargs):
        raise OSError("crash before snapshot replace")

    monkeypatch.setattr(Path, "replace", fail_snapshot)
    result = first.acknowledge_restart_unknown(
        "CH1", reviewer="安全员", event_detail="现场复测无泄漏")
    assert result["warnings"] and "快照保存失败" in result["warnings"][0]
    journal = tmp_path / "var" / "runtime_interlocks.wal"
    record = json.loads(journal.read_text(encoding="utf-8"))
    assert record["kind"] == "acknowledge"
    assert first.controller.channel_state("CH1") == "releasing"
    assert first._runtime_path.read_bytes() == before
    monkeypatch.setattr(Path, "replace", original_replace)

    first._runtime_dirty = False
    first.stop()
    restored = make_state(tmp_path)
    try:
        assert restored.controller.active_sources("CH1") == {}
        assert restored.controller.channel_state("CH1") == "releasing"
        assert restored.controller.revision == 1
        assert restored.controller.replay_trip_intents() == 0
        snapshot = json.loads(restored._runtime_path.read_text(encoding="utf-8"))
        assert snapshot["interlocks"]["channels"]["CH1"]["state"] == "releasing"
        assert snapshot["interlocks"]["channels"]["CH1"]["sources"] == {}
    finally:
        restored.stop()


def test_restart_unknown_clear_api_requires_permission_and_audits(tmp_path):
    state = make_state(tmp_path)
    state.controller.restore_runtime({})
    _checkpoint(state)
    server = make_server(tmp_path, state=state)
    admin = login(server, "admin")
    lead = login(server, "lead01")
    path = "/api/channels/CH1/restart-unknown/acknowledge"
    try:
        assert call(server, "POST", path, event_detail="已核查")[0] == 401
        assert call(server, "POST", path, session=lead,
                    event_detail="已核查")[0] == 403
        status, payload = call(server, "POST", path, session=admin,
                               event_detail="   ")
        assert status == 400
        assert "事件详情" in payload["detail"]
        assert "restart_state_unknown" in state.controller.active_sources("CH1")

        result = data_of(
            server, "POST", path, session=admin,
            reviewer="body-spoofed", event_detail="现场复测无泄漏并人工确认",
        )
        assert result["state"] == "releasing"
        assert result["sources"] == {}
        assert result["acknowledgement"]["reviewer"] == "admin"
        entries = state.audit.filter(action="channel.acknowledge_restart_unknown")
        assert [entry.result for entry in entries] == ["blocked", "ok"]
        assert entries[-1].actor == "admin"
        assert entries[-1].target == "CH1"
        assert entries[-1].detail == "现场复测无泄漏并人工确认"
        assert "restart_state_unknown" in entries[-1].before["sources"]
        assert entries[-1].after["sources"] == {}
        event = state.events(limit=10)[-1]
        assert event["kind"] == "channel"
        assert event["action"] == "acknowledge_restart_unknown"
        assert event["by"] == "admin"

        snapshot = json.loads(state._runtime_path.read_text(encoding="utf-8"))
        assert snapshot["interlocks"]["channels"]["CH1"]["sources"] == {}
    finally:
        state.stop()

    restored = make_state(tmp_path)
    try:
        assert restored.controller.channel_state("CH1") == "releasing"
        assert restored.controller.active_sources("CH1") == {}
    finally:
        restored.stop()


def test_two_orders_survive_torn_archive_tail(tmp_path):
    first = make_state(tmp_path)
    order1 = first.orders.place_order(items=[("D-QJRS", 1)])
    first.orders.cancel_item(order1.items[0].id, reason="第一单归档")
    archive = first._runtime_archive_path
    valid_prefix = archive.read_bytes()
    assert valid_prefix.endswith(b"\n")
    with archive.open("ab") as stream:
        stream.write(b'{"order":{"id":999},"events":[')
    first.stop()

    second = make_state(tmp_path)
    order2 = second.orders.place_order(items=[("D-QJRS", 1)])
    second.orders.cancel_item(order2.items[0].id, reason="第二单归档")
    repaired = archive.read_bytes()
    assert repaired.startswith(valid_prefix)
    rows = [json.loads(line) for line in repaired.splitlines()]
    assert [row["order"]["id"] for row in rows] == [order1.id, order2.id]
    second.stop()

    restored = make_state(tmp_path)
    try:
        assert len(restored.orders.orders()) == 2
        assert restored.orders.order(order1.id).state.value == "cancelled"
        assert restored.orders.order(order2.id).state.value == "cancelled"
        assert len(restored.orders.events(order1.id)) == 2
        assert len(restored.orders.events(order2.id)) == 2
    finally:
        restored.stop()


def test_archive_repair_stops_at_first_corrupt_record(tmp_path):
    state = make_state(tmp_path)
    order1 = state.orders.place_order(items=[("D-QJRS", 1)])
    state.orders.cancel_item(order1.items[0].id, reason="保留前缀")
    archive = state._runtime_archive_path
    valid_prefix = archive.read_bytes()
    with archive.open("ab") as stream:
        stream.write(b"not-json\n")
        stream.write(b'{"order":{"id":999},"events":[],"idem":[]}\n')

    order2 = state.orders.place_order(items=[("D-QJRS", 1)])
    state.orders.cancel_item(order2.items[0].id, reason="坏行之后重新追加")
    rows = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines()]
    assert archive.read_bytes().startswith(valid_prefix)
    assert [row["order"]["id"] for row in rows] == [order1.id, order2.id]
    state.stop()


@pytest.mark.parametrize(("field", "value"), [
    ("events", [None]),
    ("idem", [None]),
    ("events", [{"order_id": "not-an-int"}]),
    ("idem", [{"order_id": "not-an-int"}]),
])
def test_archive_parser_rejects_invalid_nested_entries(field, value):
    from kitchen.api.state import AppState

    row = {"order": {"id": 1}, "events": [], "idem": []}
    row[field] = value
    with pytest.raises((TypeError, ValueError)):
        AppState._parse_runtime_archive_line(json.dumps(row))


@pytest.mark.parametrize(("field", "entry"), [
    ("events", {"order_id": 1}),
    ("events", {"order_id": 1, "from_state": "created", "to_state": "created",
                "ts": "2026-11-28T10:00:00+08:00", "detail": []}),
    ("events", {"order_id": 2, "from_state": "created", "to_state": "created",
                "ts": "2026-11-28T10:00:00+08:00"}),
    ("idem", {"order_id": 1, "event_id": "evt-1"}),
    ("idem", {"order_id": 1, "channel": "web"}),
    ("idem", {"order_id": 1, "channel": "web", "event_id": "evt-1",
              "committed": "false"}),
    ("events", {"order_id": 1.9, "from_state": "created", "to_state": "created",
                "ts": "2026-11-28T10:00:00+08:00"}),
    ("events", {"order_id": True, "from_state": "created", "to_state": "created",
                "ts": "2026-11-28T10:00:00+08:00"}),
    ("idem", {"order_id": 1, "channel": "web", "event_id": True}),
    ("idem", {"order_id": 2, "channel": "web", "event_id": "evt-1"}),
    ("events", {"order_id": 1, "from_state": "created", "to_state": "created",
                "ts": "2026-11-28T10:00:00+08:00",
                "detail": {"_event_seq": "not-an-int"}}),
    ("events", {"order_id": 1, "from_state": "created", "to_state": "created",
                "ts": "2026-11-28T10:00:00+08:00",
                "detail": {"item_id": True}}),
    ("events", {"order_id": 1, "from_state": "created", "to_state": "created",
                "ts": "2026-11-28T10:00:00+08:00",
                "detail": {"urge_count": "1"}}),
])
def test_archive_parser_rejects_missing_or_mismatched_nested_fields(field, entry):
    from kitchen.api.state import AppState

    row = {"order": {"id": 1}, "events": [], "idem": []}
    row[field] = [entry]
    with pytest.raises((KeyError, TypeError, ValueError)):
        AppState._parse_runtime_archive_line(json.dumps(row))


@pytest.mark.parametrize(("field", "value"), [
    ("order.id", "1"),
    ("order.id", True),
    ("event_seq", "1"),
    ("event_seq", True),
])
def test_archive_parser_rejects_non_integer_identifiers(field, value):
    from kitchen.api.state import AppState

    row = {"order": {"id": 1}, "events": [], "idem": [], "event_seq": 0}
    if field == "order.id":
        row["order"]["id"] = value
    else:
        row[field] = value
    with pytest.raises(TypeError):
        AppState._parse_runtime_archive_line(json.dumps(row))


def test_archive_repair_preserves_valid_blank_valid_records(tmp_path):
    state = make_state(tmp_path)
    order1 = state.orders.place_order(items=[("D-QJRS", 1)])
    state.orders.cancel_item(order1.items[0].id, reason="第一单")
    archive = state._runtime_archive_path
    first_record = archive.read_bytes()
    order2 = state.orders.place_order(items=[("D-QJRS", 1)])
    state.orders.cancel_item(order2.items[0].id, reason="第二单")
    complete = archive.read_bytes()
    blank = b"\n \t\n"
    valid_prefix = first_record + blank + complete[len(first_record):]
    archive.write_bytes(valid_prefix + b'{"order":')

    assert state._repair_runtime_archive_tail() == len(valid_prefix)
    assert archive.read_bytes() == valid_prefix
    rows = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    assert [row["order"]["id"] for row in rows] == [order1.id, order2.id]
    state.stop()


def test_archive_events_null_is_corrupt_and_repair_keeps_only_prefix(tmp_path):
    state = make_state(tmp_path)
    order1 = state.orders.place_order(items=[("D-QJRS", 1)])
    state.orders.cancel_item(order1.items[0].id, reason="保留前缀")
    archive = state._runtime_archive_path
    valid_prefix = archive.read_bytes()
    bad_row = json.loads(valid_prefix.decode("utf-8"))
    bad_row["order"]["id"] = 999
    bad_row["events"] = [None]
    archive.write_bytes(
        valid_prefix + json.dumps(bad_row).encode("utf-8") + b"\n" + valid_prefix)

    loaded = state._load_runtime_archive()
    assert [row["id"] for row in loaded["orders"]] == [order1.id]
    assert state._repair_runtime_archive_tail() == len(valid_prefix)
    assert archive.read_bytes() == valid_prefix
    state.stop()


def test_archive_repair_rejects_invalid_nested_detail_and_keeps_prefix(tmp_path):
    state = make_state(tmp_path)
    order1 = state.orders.place_order(items=[("D-QJRS", 1)])
    state.orders.cancel_item(order1.items[0].id, reason="保留前缀")
    archive = state._runtime_archive_path
    valid_prefix = archive.read_bytes()
    bad_row = json.loads(valid_prefix.decode("utf-8"))
    bad_row["order"]["id"] = 999
    bad_row["events"][0]["detail"]["item_id"] = True
    archive.write_bytes(
        valid_prefix + json.dumps(bad_row).encode("utf-8") + b"\n" + valid_prefix)

    loaded = state._load_runtime_archive()
    assert [row["id"] for row in loaded["orders"]] == [order1.id]
    assert state._repair_runtime_archive_tail() == len(valid_prefix)
    assert archive.read_bytes() == valid_prefix
    state.stop()


def test_partial_archive_append_rolls_back_and_retry_keeps_both_orders(
    tmp_path, monkeypatch,
):
    state = make_state(tmp_path)
    order1 = state.orders.place_order(items=[("D-QJRS", 1)])
    state.orders.cancel_item(order1.items[0].id, reason="第一单归档")
    archive = state._runtime_archive_path
    valid_prefix = archive.read_bytes()
    order2 = state.orders.place_order(items=[("D-QJRS", 1)])
    original_open = Path.open

    class PartialAppend:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.stream.close()

        def write(self, payload):
            self.stream.write(payload[:len(payload) // 2])
            raise OSError("partial archive append")

    def failing_open(path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        if path == archive and args and args[0] == "ab":
            return PartialAppend(stream)
        return stream

    monkeypatch.setattr(Path, "open", failing_open)
    try:
        with pytest.raises(OSError, match="partial archive append"):
            state.orders.cancel_item(order2.items[0].id, reason="第二单归档")
        assert archive.read_bytes() == valid_prefix
        assert order2.id not in state._archived_order_ids
    finally:
        monkeypatch.setattr(Path, "open", original_open)

    state.orders.cancel_item(order2.items[0].id, reason="第二单归档重试")
    state._persist_runtime(sync=True)
    rows = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines()]
    assert [row["order"]["id"] for row in rows] == [order1.id, order2.id]
    state.stop()

    restored = make_state(tmp_path)
    try:
        assert len(restored.orders.orders()) == 2
        assert restored.orders.order(order1.id).state.value == "cancelled"
        assert restored.orders.order(order2.id).state.value == "cancelled"
    finally:
        restored.stop()


def test_channel_action_and_ack_cannot_redirect_target(tmp_path):
    state = make_state(tmp_path)
    state.controller.restore_runtime({})
    server = make_server(tmp_path, state=state)
    admin = login(server, "admin")
    try:
        status, payload = call(
            server, "POST", "/api/channels/CH3/actions", session=admin,
            action="gas_valve_close", channel="CH2", manual_confirmed=False)
        assert status == 400
        assert "路径不一致" in payload["detail"]
        assert set(state.controller.active_sources("CH1")) == {"restart_state_unknown"}
        assert "restart_state_unknown" in state.controller.active_sources("CH3")
        assert not state.audit.filter(action="channel.action")

        matching = data_of(
            server, "POST", "/api/channels/CH1/actions", session=admin,
            action="gas_valve_close", channel="CH1")
        omitted = data_of(
            server, "POST", "/api/channels/CH2/actions", session=admin,
            action="fan_on")
        assert matching["channel"] == "CH1"
        assert omitted["channel"] == "CH2"
        assert [entry.result for entry in state.audit.filter(action="channel.action")] == [
            "ok", "ok"]

        status, payload = call(
            server, "POST", "/api/channels/CH1/restart-unknown/acknowledge",
            session=admin, channel="CH2", event_detail="现场核查")
        assert status == 400
        assert "请求路径一致" in payload["detail"]
        assert "restart_state_unknown" in state.controller.active_sources("CH1")
        assert "restart_state_unknown" in state.controller.active_sources("CH2")
    finally:
        state.stop()


def test_channel_review_cannot_redirect_vote_to_body_channel(tmp_path):
    state = make_state(tmp_path)
    server = make_server(tmp_path, state=state)
    lead = login(server, "lead01")
    try:
        status, payload = call(
            server, "POST", "/api/channels/CH1/review", session=lead, channel="CH3")
        assert status == 400
        assert "请求路径一致" in payload["detail"]
        snapshot = state.controller.export_runtime()
        assert snapshot["channels"]["CH3"]["reset_reviewers"] == []
        assert not state.audit.filter(action="channel.review")

        result = data_of(
            server, "POST", "/api/channels/CH3/review", session=lead, channel="CH3")
        assert result["channel"] == "CH3"
        assert result["reviewers"] == ["web"]
    finally:
        state.stop()


def test_ack_snapshot_failure_is_success_and_retry_is_idempotent(tmp_path, monkeypatch):
    state = make_state(tmp_path)
    state.controller.restore_runtime({})
    server = make_server(tmp_path, state=state)
    admin = login(server, "admin")
    original_replace = Path.replace
    monkeypatch.setattr(
        Path, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("snapshot failed")))
    path = "/api/channels/CH1/restart-unknown/acknowledge"
    try:
        first = data_of(server, "POST", path, session=admin, event_detail="现场复测无泄漏")
        assert first["state"] == "releasing"
        assert first["warnings"] and "快照保存失败" in first["warnings"][0]
        second = data_of(server, "POST", path, session=admin, event_detail="现场复测无泄漏")
        assert second["acknowledgement"] == first["acknowledgement"]
        entries = state.audit.filter(action="channel.acknowledge_restart_unknown")
        assert [entry.result for entry in entries] == ["ok", "ok"]
        assert len((tmp_path / "var" / "runtime_interlocks.wal").read_text(
            encoding="utf-8").splitlines()) == 1
    finally:
        monkeypatch.setattr(Path, "replace", original_replace)
        state.stop()


def test_corrupt_snapshot_sources_type_is_rejected(tmp_path):
    from kitchen.channels import InterlockController

    controller = InterlockController(journal_path=tmp_path / "interlocks.wal")
    snapshot = controller.export_runtime()
    snapshot["channels"]["CH1"]["sources"] = []
    with pytest.raises(ValueError, match="触发源快照非法"):
        controller.restore_runtime(snapshot)


def test_same_revision_snapshot_cannot_hide_wal_trip(tmp_path):
    from kitchen.channels import InterlockController

    journal = tmp_path / "interlocks.wal"
    first = InterlockController(journal_path=journal)
    first.note_trigger("CH1", "gas_leak", priority=99)
    snapshot = first.export_runtime()
    snapshot["channels"]["CH1"]["state"] = "normal"
    snapshot["channels"]["CH1"]["sources"] = {}

    restored = InterlockController(journal_path=journal)
    restored.restore_runtime(snapshot)
    assert restored.replay_trip_intents() == 0
    assert restored.active_sources("CH1") == {"gas_leak": 99}
    assert restored.channel_state("CH1") == "latched"


def test_revision_two_snapshot_cannot_hide_revision_one_trip(tmp_path):
    from kitchen.channels import InterlockController

    journal = tmp_path / "interlocks.wal"
    first = InterlockController(journal_path=journal)
    first.note_trigger("CH1", "gas_leak", priority=99)
    first.note_trigger("CH2", "hood_heat", priority=98)
    snapshot = first.export_runtime()
    snapshot["channels"]["CH1"]["state"] = "normal"
    snapshot["channels"]["CH1"]["sources"] = {}

    restored = InterlockController(journal_path=journal)
    restored.restore_runtime(snapshot)
    assert restored.active_sources("CH1") == {"gas_leak": 99}
    assert restored.active_sources("CH2") == {"hood_heat": 98}
    assert restored.channel_state("CH1") == "latched"
    assert restored.channel_state("CH2") == "latched"


def test_state_transitions_are_journalled_and_replayed_without_gap(tmp_path):
    from kitchen.channels import InterlockController

    journal = tmp_path / "interlocks.wal"
    first = InterlockController(journal_path=journal)
    first.request("gas_valve_close", source="gas_leak")
    snapshot = first.export_runtime()
    first.note_recovered("CH1", "gas_leak")
    first.request("gas_valve_open", manual_confirmed=True)
    first.confirm_manual_reset("CH3", "web")
    first.set_degraded(True)
    first.set_degraded(False)
    first.note_trigger("CH2", "hood_heat", priority=2)

    rows = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    assert [row["revision"] for row in rows] == list(range(1, 8))
    assert [row["kind"] for row in rows] == [
        "trip", "state", "state", "state", "state", "state", "trip",
    ]

    restored = InterlockController(journal_path=journal)
    restored.restore_runtime(snapshot)
    assert restored._journal_error is None
    assert restored.replay_trip_intents() == 6
    assert restored.revision == 7
    assert restored.channel_state("CH1") == "normal"
    assert restored.channel_state("CH2") == "latched"
    assert restored.snapshot()["CH3"]["reset_reviewers"] == ["web"]
    assert restored.replay_trip_intents() == 0


def test_newer_global_snapshot_reconciles_stale_channel_from_state_wal(tmp_path):
    from kitchen.channels import InterlockController

    journal = tmp_path / "interlocks.wal"
    first = InterlockController(journal_path=journal)
    first.request("gas_valve_close", source="gas_leak")
    first.note_recovered("CH1", "gas_leak")
    first.request("gas_valve_open", manual_confirmed=True)
    first.note_trigger("CH2", "hood_heat", priority=2)
    snapshot = first.export_runtime()
    snapshot["channels"]["CH1"].update({
        "state": "latched", "sources": {"gas_leak": 99}, "revision": 1,
    })

    restored = InterlockController(journal_path=journal)
    restored.restore_runtime(snapshot)
    assert restored.revision == 4
    assert restored.active_sources("CH1") == {}
    assert restored.channel_state("CH1") == "normal"
    assert restored.active_sources("CH2") == {"hood_heat": 2}
    assert restored.channel_state("CH2") == "latched"


def test_degraded_replay_preserves_underlying_latch_state(tmp_path):
    from kitchen.channels import InterlockController

    journal = tmp_path / "interlocks.wal"
    first = InterlockController(journal_path=journal)
    first.request("fan_on", source="hood_heat", priority=2)
    snapshot = first.export_runtime()
    first.set_degraded(True)
    assert first.channel_state("CH2") == "degraded"

    restored = InterlockController(journal_path=journal)
    restored.restore_runtime(snapshot)
    assert restored.replay_trip_intents() == 1
    assert restored.degraded
    assert restored.active_sources("CH2") == {"hood_heat": 2}
    assert restored.channel_state("CH2") == "degraded"
    restored.set_degraded(False)
    assert restored.channel_state("CH2") == "latched"

    restarted = InterlockController(journal_path=journal)
    restarted.restore_runtime(snapshot)
    assert restarted.replay_trip_intents() == 2
    assert not restarted.degraded
    assert restarted.channel_state("CH2") == "latched"


def test_state_journal_failure_fails_closed_and_replays_intent(tmp_path, monkeypatch):
    from kitchen.channels import InterlockController, InterlockPersistenceError

    journal = tmp_path / "interlocks.wal"
    first = InterlockController(journal_path=journal)
    first.request("gas_valve_close", source="gas_leak")
    append = first._append_journal

    def fail_after_append(row):
        append(row)
        raise OSError("state journal failure")

    monkeypatch.setattr(first, "_append_journal", fail_after_append)
    with pytest.raises(InterlockPersistenceError, match="state journal failure"):
        first.note_recovered("CH1", "gas_leak")
    assert first.revision == 1
    assert first.active_sources("CH1") == {"restart_state_unknown": 99}
    assert first.channel_state("CH1") == "manual_reset_required"

    restored = InterlockController(journal_path=journal)
    assert restored.replay_trip_intents() == 2
    assert restored.revision == 2
    assert restored.active_sources("CH1") == {}
    assert restored.channel_state("CH1") == "releasing"


def test_deleted_middle_wal_revision_fails_closed(tmp_path):
    from kitchen.channels import InterlockController, InterlockPersistenceError

    journal = tmp_path / "interlocks.wal"
    first = InterlockController(journal_path=journal)
    first.request("gas_valve_close", source="gas_leak")
    first.request("fan_on", source="hood_heat")
    first.request("power_cut", source="vision_violation")
    lines = journal.read_text(encoding="utf-8").splitlines(keepends=True)
    journal.write_text(lines[0] + lines[2], encoding="utf-8")

    restored = InterlockController(journal_path=journal)
    assert "连续" in restored._journal_error
    for channel in ("CH1", "CH2", "CH3"):
        assert restored.active_sources(channel) == {"restart_state_unknown": 99}
        assert restored.channel_state(channel) == "manual_reset_required"
    with pytest.raises(InterlockPersistenceError, match="损坏"):
        restored.request("gas_valve_close", source="gas_leak")


def test_wal_last_revision_must_match_high_water(tmp_path):
    from kitchen.channels import InterlockController

    journal = tmp_path / "interlocks.wal"
    first = InterlockController(journal_path=journal)
    first.request("gas_valve_close", source="gas_leak")
    first.request("fan_on", source="hood_heat")
    Path(str(journal) + ".high-water").write_text("1\n", encoding="utf-8")

    restored = InterlockController(journal_path=journal)
    assert "高水位" in restored._journal_error
    for channel in ("CH1", "CH2", "CH3"):
        assert restored.active_sources(channel) == {"restart_state_unknown": 99}
        assert restored.channel_state(channel) == "manual_reset_required"


def test_wal_tail_without_newline_fails_closed(tmp_path):
    from kitchen.channels import InterlockController

    journal = tmp_path / "interlocks.wal"
    journal.write_text(json.dumps({
        "kind": "trip", "revision": 1, "channel": "CH1",
        "source": "gas_leak", "priority": 0, "ts": 1000.0,
    }), encoding="utf-8")

    restored = InterlockController(journal_path=journal)
    assert "缺少换行" in restored._journal_error
    assert restored.active_sources("CH1") == {"restart_state_unknown": 99}
    assert restored.replay_trip_intents() == 0


def test_legacy_wal_without_sidecar_bootstraps_high_water(tmp_path):
    from kitchen.channels import InterlockController

    journal = tmp_path / "interlocks.wal"
    journal.write_text(json.dumps({
        "kind": "trip", "revision": 1, "channel": "CH1",
        "source": "gas_leak", "priority": 0, "ts": 1000.0,
    }) + "\n", encoding="utf-8")

    restored = InterlockController(journal_path=journal)
    assert restored._journal_error is None
    assert Path(str(journal) + ".high-water").read_text(encoding="utf-8").strip() == "1"
    assert restored.replay_trip_intents() == 1
    assert restored.active_sources("CH1") == {"gas_leak": 0}
    assert restored.channel_state("CH1") == "latched"


def test_complete_wal_tail_loss_fails_closed_despite_stale_snapshot(tmp_path):
    from kitchen.channels import InterlockController

    journal = tmp_path / "interlocks.wal"
    first = InterlockController(journal_path=journal)
    first.restore_runtime({})
    first.acknowledge_restart_unknown("CH1", reviewer="安全员", event_detail="已核查")
    stale_snapshot = first.export_runtime()
    first.note_trigger("CH1", "gas_leak", priority=99)
    lines = journal.read_text(encoding="utf-8").splitlines(keepends=True)
    journal.write_text(lines[0], encoding="utf-8")

    restored = InterlockController(journal_path=journal)
    restored.restore_runtime(stale_snapshot)
    assert restored.active_sources("CH1") == {"restart_state_unknown": 99}
    assert restored.channel_state("CH1") == "manual_reset_required"


def test_archive_loader_does_not_resurrect_valid_suffix_after_corruption(tmp_path):
    state = make_state(tmp_path)
    order1 = state.orders.place_order(items=[("D-QJRS", 1)])
    state.orders.cancel_item(order1.items[0].id, reason="保留前缀")
    archive = state._runtime_archive_path
    prefix = archive.read_bytes()
    valid_suffix = json.loads(prefix.decode("utf-8"))
    valid_suffix["order"]["id"] = 3
    archive.write_bytes(prefix + b"not-json\n" + json.dumps(valid_suffix).encode("utf-8") + b"\n")
    state._runtime_dirty = False
    state.stop()

    restored = make_state(tmp_path)
    assert [row.id for row in restored.orders.orders()] == [order1.id]
    order2 = restored.orders.place_order(items=[("D-QJRS", 1)])
    restored.orders.cancel_item(order2.items[0].id, reason="坏行后追加")
    restored.stop()

    final = make_state(tmp_path)
    try:
        assert [row.id for row in final.orders.orders()] == [order1.id, order2.id]
        assert final.orders.order(order2.id).state.value == "cancelled"
    finally:
        final.stop()


# ---------------------------------------------------------------- 人工恢复与下行桥
def test_manual_source_released_on_confirmed_restore(tmp_path):
    """手动 fan_on 登记的 web:* 触发源，由人工确认的 fan_off 随路注销。

    契约 §2.3「任一触发即开、全部恢复才关」不变：规则触发源仍照常拦截，
    这里只解决「人工触发源永远没有恢复路径」导致手动 fan_off 被拦死的问题。
    """
    from kitchen.channels import PRIORITY_HOOD_HEAT

    state = make_state(tmp_path)
    sent: list[dict] = []
    state.set_action_publisher(sent.append)
    try:
        on = state.channel_action("fan_on", reviewer="演示员", manual_confirmed=False)
        assert on["state"] == "latched"
        assert state.controller.active_sources("CH2") == {"web:演示员": 99}

        off = state.channel_action("fan_off", reviewer="演示员", manual_confirmed=True)
        assert off["state"] == "normal"
        assert state.controller.active_sources("CH2") == {}
        assert any("已随本次人工恢复注销触发源" in w and "web:演示员" in w
                   for w in off["warnings"])

        # 规则触发源占用期间，人工确认的恢复仍然被拦（互锁语义不被稀释）
        state.controller.note_trigger("CH2", "hood_heat", PRIORITY_HOOD_HEAT)
        with pytest.raises(Exception) as excinfo:
            state.channel_action("fan_off", reviewer="演示员", manual_confirmed=True)
        assert "仍有未恢复触发源" in str(excinfo.value)
    finally:
        state.stop()


def test_restore_without_confirmation_keeps_manual_source(tmp_path):
    """未带人工确认的恢复请求不注销任何触发源（确认门槛不旁路）。"""
    state = make_state(tmp_path)
    try:
        state.channel_action("fan_on", reviewer="演示员", manual_confirmed=False)
        with pytest.raises(Exception) as excinfo:
            state.channel_action("fan_off", reviewer="演示员", manual_confirmed=False)
        assert "人工确认" in str(excinfo.value)
        assert state.controller.active_sources("CH2") == {"web:演示员": 99}
    finally:
        state.stop()


def test_channel_action_publishes_downlink_with_seq(tmp_path):
    """装配发布桥后，裁决通过的动作经桥下发，seq 与事件流一致。"""
    state = make_state(tmp_path)
    sent: list[dict] = []
    state.set_action_publisher(sent.append)
    try:
        result = state.channel_action("fan_on", reviewer="演示员", manual_confirmed=False)
        assert len(sent) == 1
        assert sent[0]["action"] == "fan_on"
        assert sent[0]["channel"] == "CH2"
        assert sent[0]["seq"] == result["seq"] > 0
        assert sent[0]["state"] == "latched"

        off = state.channel_action("fan_off", reviewer="演示员", manual_confirmed=True)
        assert [row["action"] for row in sent] == ["fan_on", "fan_off"]
        assert off["seq"] == sent[-1]["seq"] > 0
    finally:
        state.stop()


def test_channel_action_skips_downlink_without_event_seq(tmp_path, monkeypatch):
    """事件流失败导致 seq 缺失时不下发（固件幂等去重依赖 seq），只记告警。"""
    state = make_state(tmp_path)
    sent: list[dict] = []
    state.set_action_publisher(sent.append)
    original_emit = state._emit
    monkeypatch.setattr(state, "_emit", lambda *a, **k: (_ for _ in ()).throw(
        OSError("event failed")))
    try:
        result = state.channel_action("fan_on", reviewer="演示员", manual_confirmed=False)
    finally:
        monkeypatch.setattr(state, "_emit", original_emit)
        state.stop()
    assert result["seq"] is None
    assert sent == []
    assert any("事件序号缺失" in w for w in result["warnings"])


def test_channel_action_downlink_failure_is_warning_only(tmp_path):
    """发布桥抛错不能伪装成动作失败：裁决已提交，只记 warning。"""
    state = make_state(tmp_path)

    def boom(_payload: dict) -> None:
        raise OSError("mqtt down")

    state.set_action_publisher(boom)
    try:
        result = state.channel_action("fan_on", reviewer="演示员", manual_confirmed=False)
        assert result["state"] == "latched"
        assert any("设备下发失败" in w for w in result["warnings"])
        assert state.controller.active_sources("CH2") == {"web:演示员": 99}
    finally:
        state.stop()


def test_broker_mode_sampling_loop_never_injects_demo_frame(tmp_path):
    """broker 模式（tick_interval=3600 关假采样）下，采样线程不得立即打帧。

    回归 2026-12-05：_loop 首帧立即执行 → demo 剧情帧 gas_level=0.78 进真机
    帧流 → 规则#1 误触发 → CH1/CH2 被 P0 闩锁，风扇恢复动作被拦。
    """
    from kitchen.api import AppState, AppStateConfig

    config = AppStateConfig(
        var_dir=Path(tmp_path) / "var", tick_interval=3600.0,
        demo_enabled=True,
    )
    state = AppState(config=config, online=True)
    try:
        state.start()
        state._stop.wait(0.4)  # 原实现这里早已打了 demo 帧
        assert state.ticks == 0, "broker 模式下采样线程不应注入任何 demo 帧"
        assert not [e for e in state.events() if e["kind"] == "rule"]
    finally:
        state.stop()


def test_restore_blocked_by_rule_source_keeps_manual_source(tmp_path):
    """恢复被规则源拦截时不得先注销手动源（不先改状态再失败）。"""
    from kitchen.channels import PRIORITY_HOOD_HEAT

    state = make_state(tmp_path)
    try:
        state.channel_action("fan_on", reviewer="演示员", manual_confirmed=False)
        state.controller.note_trigger("CH2", "hood_heat", PRIORITY_HOOD_HEAT)
        with pytest.raises(Exception, match="仍有未恢复触发源"):
            state.channel_action("fan_off", reviewer="演示员", manual_confirmed=True)
        assert state.controller.active_sources("CH2") == {
            "web:演示员": 99, "hood_heat": 2}
        # 规则源恢复后，人工确认的恢复随路注销手动源并放行
        state.controller.note_recovered("CH2", "hood_heat")
        off = state.channel_action("fan_off", reviewer="演示员", manual_confirmed=True)
        assert off["state"] == "normal"
        assert state.controller.active_sources("CH2") == {}
    finally:
        state.stop()
