# -*- coding: utf-8 -*-
"""阶段 2 拆分出的协作者单测：直接测搬出去的那一层，而不是只测门面。

`api/state.py` 拆成 assembly / runtime_clock / tick_loop / runtime_restore /
runtime_persist / runtime_archive / overview / vision_state / channel_actions /
telemetry_ring / demo_seed 之后，端到端用例仍然只证明「门面还能用」。这里补的是：

- 纯函数与文件 IO 的**分支**（归档 torn tail、短写回滚、版本合并、菜品回填缺失）；
- 聚合函数在**异常装配态**下的输出（视觉未装配、无生效规则、无消毒会话）；
- 门面转发的**同名契约**（`AppState._overview()` == `overview.build_overview(state)`）。

刻意不重复 tests/test_interlock_recovery.py 已覆盖的归档解析边界。
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from kitchen.api import runtime_archive
from kitchen.api.state import AppState, AppStateConfig


# ------------------------------------------------------------------ 归档纯函数
def test_merge_sources_prefers_newer_archived_order():
    archived = {"orders": [{"id": 1, "version": 5, "updated_at": "2026-12-01T10:00:00"}],
                "events": [{"order_id": 1, "seq": "archived"}],
                "idem": [{"order_id": 1, "event_id": "a"}],
                "event_seq": 9}
    snapshot = {"orders": {"orders": [{"id": 1, "version": 2, "updated_at": "2026-12-01T09:00:00"}],
                           "events": [{"order_id": 1, "seq": "snapshot"}],
                           "idem": [{"order_id": 1, "event_id": "s"}]},
                "event_seq": 4}
    merged = runtime_archive.merge_sources(archived, snapshot)
    assert merged["orders"]["orders"] == [{"id": 1, "version": 5, "updated_at": "2026-12-01T10:00:00"}]
    assert [row["seq"] for row in merged["orders"]["events"]] == ["archived"]
    assert merged["event_seq"] == 9


def test_merge_sources_prefers_newer_snapshot_order():
    archived = {"orders": [{"id": 1, "version": 2, "updated_at": "2026-12-01T09:00:00"}],
                "events": [{"order_id": 1, "seq": "archived"}],
                "idem": [], "event_seq": 3}
    snapshot = {"orders": {"orders": [{"id": 1, "version": 7, "updated_at": "2026-12-01T11:00:00"}],
                           "events": [{"order_id": 1, "seq": "snapshot"}],
                           "idem": []},
                "event_seq": 8}
    merged = runtime_archive.merge_sources(archived, snapshot)
    assert merged["orders"]["orders"][0]["version"] == 7
    assert [row["seq"] for row in merged["orders"]["events"]] == ["snapshot"]


def test_load_archive_ignores_torn_tail(tmp_path):
    path = tmp_path / "runtime_orders_archive.jsonl"
    good = {"order": {"id": 1}, "events": [], "idem": [], "event_seq": 2}
    path.write_bytes((json.dumps(good) + "\n").encode("utf-8") + b'{"order": {"id": 2}')
    payload, ids = runtime_archive.load_archive(path)
    assert ids == {1}
    assert [row["id"] for row in payload["orders"]] == [1]
    assert payload["event_seq"] == 2


def test_load_archive_missing_file_returns_empty(tmp_path):
    payload, ids = runtime_archive.load_archive(tmp_path / "none.jsonl")
    assert payload == {"orders": [], "events": [], "idem": [], "event_seq": 0}
    assert ids == set()


def test_append_records_repairs_torn_tail_then_appends(tmp_path):
    path = tmp_path / "runtime_orders_archive.jsonl"
    path.write_bytes(b'{"order": {"id": 9}, "events": [], "idem": [], "event_s')
    record = {"order": {"id": 2}, "events": [], "idem": [], "event_seq": 1}
    runtime_archive.append_records(path, [record])
    _, ids = runtime_archive.load_archive(path)
    assert ids == {2}
    assert path.read_bytes().endswith(b"\n")


def test_append_records_rolls_back_when_fsync_fails(tmp_path, monkeypatch):
    path = tmp_path / "runtime_orders_archive.jsonl"
    path.write_bytes(b"")

    def boom(_path):
        raise OSError("目录 fsync 失败")

    monkeypatch.setattr(runtime_archive, "fsync_directory", boom)
    record = {"order": {"id": 3}, "events": [], "idem": [], "event_seq": 1}
    with pytest.raises(OSError):
        runtime_archive.append_records(path, [record])
    # 回滚到追加前长度：文件仍为空，坏记录不会留给下次启动
    assert path.read_bytes() == b""


# ------------------------------------------------------------ 库事实合并（恢复）
def _db_payload():
    return {
        "orders": [{
            "id": 1, "version": 2, "state": "created", "table_id": None,
            "customer_ref": None, "guest_key": None,
            "items": [{"id": 10, "dish_id": 7, "state": "created"}],
        }],
        "events": [
            {"order_id": 1, "from_state": "", "to_state": "created", "actor": "web",
             "channel": "web", "ts": "2026-12-01T10:00:00+08:00", "detail": {}},
            {"order_id": 1, "from_state": "created", "to_state": "cooking", "actor": "web",
             "channel": "web", "ts": "2026-12-01T10:01:00+08:00",
             "detail": {"action": "place", "customer_key": "k" * 64,
                        "customer_ref": "ref-1", "guest_key": "guest-1",
                        "item_snapshots": [{"id": 10, "dish_name": "宫保鸡丁",
                                            "unit_price": 28.0}]}},
        ],
        "idem": [], "next_order": 2, "next_item": 11,
    }


def test_merge_db_order_runtime_without_dish_lookup_keeps_blank_name():
    from kitchen.api.runtime_restore import merge_db_order_runtime

    payload = _db_payload()
    for event in payload["events"]:
        (event.get("detail") or {}).pop("item_snapshots", None)
    merged = merge_db_order_runtime(payload, {})
    item = merged["orders"]["orders"][0]["items"][0]
    # 没有 dish_lookup 且快照没有 item_snapshots 时，只能留空而不是伪造菜名
    assert item["dish_id"] == 7
    assert item["dish_name"] == ""


def test_merge_db_order_runtime_backfills_profile_and_snapshot_name():
    from kitchen.api.runtime_restore import merge_db_order_runtime

    merged = merge_db_order_runtime(
        _db_payload(), {}, dish_lookup=None, profiles={"k" * 64: {"customer_ref": "ref-p"}},
    )
    order = merged["orders"]["orders"][0]
    assert order["customer_ref"] == "ref-1"
    assert order["guest_key"] == "guest-1"
    assert order["items"][0]["dish_name"] == "宫保鸡丁"
    assert order["items"][0]["unit_price"] == 28.0
    assert merged["next_order"] == 2 and merged["next_item"] == 11


# -------------------------------------------------------------- 总览聚合（stub）
class _Rule:
    def __init__(self, rid, metric, op, threshold=0.0, lower=0.0, upper=0.0,
                 level=1, enabled=True, accepted=True):
        self.id, self.metric, self.op = rid, metric, op
        self.threshold, self.lower, self.upper = threshold, lower, upper
        self.level, self.enabled, self._accepted = level, enabled, accepted

    def accepts_profile(self, profile, dataset):
        return self._accepted

    def describe_bound(self):
        return f"{self.metric} {self.op} {self.threshold}"


class _Engine:
    profile = "default"
    dataset = "builtin"

    def __init__(self, rules):
        self._rules = rules

    def get_rules(self):
        return self._rules


def _overview_stub(rules):
    policy = SimpleNamespace(gas_metric="gas_level", gas_surge_abs=0.4,
                             hood_metric="hood_temp", hood_overheat=240.0,
                             sterilize_metric="sterilize_temp", sterilize_overheat=90.0)
    return SimpleNamespace(
        runtime=SimpleNamespace(engine=_Engine(rules)),
        offline=SimpleNamespace(guards=SimpleNamespace(policy=policy)),
    )


def test_metric_limits_collects_bounds_and_protection_floor():
    from kitchen.api.overview import metric_limits

    stub = _overview_stub([
        _Rule("R1", "gas_level", ">", threshold=0.4),
        _Rule("R2", "hood_temp", "in", lower=0.0, upper=120.0),
        _Rule("R3", "hood_temp", ">", threshold=80.0),
    ])
    limits = metric_limits(stub)
    assert [row["id"] for row in limits["gas_level"]["rules"]] == ["R1"]
    # 保护阈值独立于告警规则：即使没有规则也要给出
    assert limits["gas_level"]["protection_max"] == pytest.approx(0.4)
    # in 规则给出 0~120 区间后，"> 80" 把上限收紧到 80（取更严的一侧）
    assert limits["hood_temp"]["min"] == 0.0 and limits["hood_temp"]["max"] == 80.0
    assert limits["hood_temp"]["protection_max"] == pytest.approx(240.0)
    assert "仅 0 A 不能判故障" in limits["sct_current"]["note"]


def test_metric_limits_skips_disabled_and_foreign_profile_rules():
    from kitchen.api.overview import metric_limits

    stub = _overview_stub([
        _Rule("R1", "gas_level", ">", threshold=0.4, enabled=False),
        _Rule("R2", "hood_temp", ">", threshold=200.0, accepted=False),
    ])
    limits = metric_limits(stub)
    assert "rules" not in limits.get("gas_level", {}) or limits["gas_level"]["rules"] == []
    assert limits.get("hood_temp", {}).get("rules", []) == []
    # 没有任何规则时仍然保留保护阈值与 sct 口径
    assert limits["hood_temp"]["protection_max"] == pytest.approx(240.0)


def test_disinfection_active_returns_none_without_session():
    from kitchen.api.overview import disinfection_active

    stub = SimpleNamespace(disinfection=SimpleNamespace(_active=lambda _clock: None))
    assert disinfection_active(stub) is None


# ------------------------------------------------------------- 视觉适配（stub）
class _VisionRuntime:
    def __init__(self, station_samples, flame_stations=()):
        self.rois = [SimpleNamespace(station_id=sid) for sid in station_samples]
        self._samples = dict(station_samples)
        self._flame = list(flame_stations)

    def snapshot(self):
        return {"online": True, "frames": 3,
                "station_samples": self._samples,
                "flame_stations": self._flame,
                "flame_linked": True, "disposal_linked": True}


def _vision_stub(runtime=None, stations=(1, 2)):
    return SimpleNamespace(
        _lock=threading.RLock(),
        _vision_runtime=runtime,
        _vision_last=None,
        _vision_setup_error="",
        config=SimpleNamespace(vision_online=True),
        repo=SimpleNamespace(stations=lambda: [SimpleNamespace(id=s) for s in stations]),
        controller=SimpleNamespace(channel_state=lambda ch: "normal"),
        _emit=lambda kind, body: {"seq": 7, **body},
        _action_publisher=None,
    )


def test_vision_status_unassembled_reports_missing_stations():
    from kitchen.api.vision_state import vision_status

    status = vision_status(_vision_stub(None))
    assert status["running"] is False and status["online"] is False
    assert status["missing_stations"] == [1, 2]
    assert status["coverage_complete"] is False
    assert status["reason"] == "视觉运行时未装配"


def test_vision_status_setup_error_is_surfaced():
    from kitchen.api.vision_state import vision_status

    stub = _vision_stub(None)
    stub._vision_setup_error = "模型加载失败"
    assert vision_status(stub)["reason"] == "模型加载失败"


def test_vision_status_coverage_requires_all_business_stations():
    from kitchen.api.vision_state import vision_status

    full = vision_status(_vision_stub(_VisionRuntime({1: 5, 2: 4})))
    assert full["coverage_complete"] is True
    assert full["disposal_linked"] is True
    # flame_stations 为空 = 单灶全画面接线，视为已接入
    assert full["flame_linked"] is True

    partial = vision_status(_vision_stub(_VisionRuntime({1: 5}, flame_stations=[1])))
    assert partial["coverage_complete"] is False
    # 多灶部署只接部分工位不得声称「已接入」
    assert partial["flame_linked"] is False


def test_vision_action_without_publisher_only_emits():
    from kitchen.api.vision_state import vision_action

    stub = _vision_stub(None)
    vision_action(stub, "fan_off", "CH2")  # 不应抛错，也不应尝试下发


def test_vision_action_forwards_command_seq_to_publisher():
    from kitchen.api.vision_state import vision_action

    sent = []
    stub = _vision_stub(None)
    stub._action_publisher = sent.append
    vision_action(stub, "fan_off", "CH2")
    assert sent and sent[0]["seq"] == 7 and sent[0]["channel"] == "CH2"


# --------------------------------------------------------------- 采集循环开关
def test_tick_loop_demo_sampling_switch_roundtrip():
    from kitchen.api import tick_loop

    state = SimpleNamespace(_lock=threading.RLock(),
                            config=SimpleNamespace(tick_interval=1.0))
    off = tick_loop.set_demo_sampling(state, False)
    assert off == {"tick_interval": 3600.0, "mode": "mqtt"}
    assert tick_loop.demo_sampling_enabled(state) is False
    on = tick_loop.set_demo_sampling(state, True)
    assert on == {"tick_interval": 1.0, "mode": "sim"}
    assert tick_loop.demo_sampling_enabled(state) is True


# ------------------------------------------------------------- 装配与门面契约
def test_assembly_installs_all_domains_and_keeps_scheduler_off_by_default():
    state = AppState(config=AppStateConfig())
    try:
        for name in ("repo", "staff_repo", "orders", "board", "cooking", "customer",
                     "guest", "finance", "trace", "compliance", "duty", "runtime",
                     "supervisor", "controller", "health", "rule_tickets", "queue",
                     "offline", "telemetry", "audit", "order_dispatch", "ai", "demo"):
            assert hasattr(state, name), name
        assert state.scheduler is None
        assert state.telemetry is not None and len(state.telemetry) == 0
    finally:
        state.stop()


def test_overview_facade_matches_builder_output():
    from kitchen.api.overview import build_overview

    state = AppState(config=AppStateConfig())
    try:
        # 两次调用之间时钟在走（epoch/age_sec），只比对稳定投影
        facade = state._overview()
        direct = build_overview(state)
        assert set(facade) == set(direct)
        assert set(facade["channels"]) == set(direct["channels"])
        assert set(facade["telemetry"]) == set(direct["telemetry"])
        assert state.overview()["device_id"] == state.config.device_id
    finally:
        state.stop()


def test_reconcile_rule_sources_skips_web_and_restart_unknown():
    from kitchen.api.channel_actions import reconcile_rule_sources_locked

    class _Controller:
        def __init__(self):
            self.recovered = []

        def active_sources(self, channel):
            return ["web:演示员", "restart_state_unknown", "1"]

        def note_recovered(self, channel, source):
            self.recovered.append(source)

    controller = _Controller()
    stub = SimpleNamespace(
        runtime=SimpleNamespace(engine=SimpleNamespace(
            state_store=SimpleNamespace(peek=lambda source: None))),
        controller=controller,
    )
    reconcile_rule_sources_locked(stub)
    # 只注销引擎已不认领的规则源；人工源与重启未知走各自入口
    assert controller.recovered == ["1"] * 3  # CH1~CH3 各一个孤儿源
