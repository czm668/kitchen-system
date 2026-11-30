# -*- coding: utf-8 -*-
"""R6 验收基线守卫（审查报告缺陷 #13）。

钉死三件事：
1. 外部超阈值但本机健康 → 判开发机出网抖动，不算服务端回归（不误报）；
2. 两端都慢 → 真回归，必须失败；
3. 无基线 → 退化为旧口径，但明细里明确「无法区分抖动来源」。

外加预采样本 JSON 的读取。这些都是纯函数，不需要云端。
"""
from __future__ import annotations

import json
import sqlite3

from tools import miniapp_cloud_check
from tools.miniapp_cloud_check import (
    SELF_HOST_HEALTHY_MS,
    classify_poll_latency,
    cleanup_sql,
    load_self_host_samples,
)


def test_external_jitter_with_healthy_self_host_is_not_a_regression():
    # 开发机出网 3.57s，服务器本机 1.2ms —— 审查报告里的真实数字
    ok, cause, detail = classify_poll_latency(
        [40, 60, 3570, 55, 48], [1.1, 1.2, 1.0, 1.4, 0.9])
    assert ok is True
    assert cause == "network_jitter"
    assert "非服务端回归" in detail
    assert "p100=3570ms" in detail
    assert "本机 p50=1ms p100=1ms" in detail


def test_both_sides_slow_is_a_real_regression():
    ok, cause, detail = classify_poll_latency(
        [1200, 1500, 1800], [900, 1100, 1300])
    assert ok is False
    assert cause == "server_slow"
    assert "真服务端回归" in detail


def test_external_fast_passes_with_or_without_baseline():
    ok, cause, _ = classify_poll_latency([20, 40, 60], None)
    assert (ok, cause) == (True, "no_baseline")
    ok, cause, _ = classify_poll_latency([20, 40, 60], [1, 2, 3])
    assert (ok, cause) == (True, "ok")


def test_no_baseline_external_slow_fails_but_says_why():
    ok, cause, detail = classify_poll_latency([300, 400, 2500], None)
    assert ok is False
    assert cause == "no_baseline"
    assert "无法区分" in detail


def test_self_host_threshold_is_the_documented_200ms():
    # 200ms 是"服务端健康"的红线，外部延迟超 1s 时才用它做归因
    assert SELF_HOST_HEALTHY_MS == 200.0
    ok, cause, _ = classify_poll_latency([1500], [199])
    assert (ok, cause) == (True, "network_jitter")
    ok, cause, _ = classify_poll_latency([1500], [201])
    assert (ok, cause) == (False, "server_slow")


def test_load_self_host_samples_array_and_object(tmp_path):
    arr = tmp_path / "a.json"
    arr.write_text(json.dumps([1.0, 2.5, 3]), encoding="utf-8")
    assert load_self_host_samples(str(arr)) == [1.0, 2.5, 3.0]

    obj = tmp_path / "b.json"
    obj.write_text(json.dumps({"samples_ms": [4, 5], "host": "127.0.0.1"}),
                   encoding="utf-8")
    assert load_self_host_samples(str(obj)) == [4.0, 5.0]


def test_load_self_host_samples_rejects_bad_shape(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"nope": 1}), encoding="utf-8")
    try:
        load_self_host_samples(str(bad))
    except ValueError:
        pass
    else:
        raise AssertionError("基线形状不对时应抛 ValueError")


def test_cloud_readonly_only_issues_get_and_never_creates_session_or_portrait(monkeypatch):
    menu = {"total": 1, "dishes": [
        {"code": "D-1", "name": "测试菜", "price": 12, "sold_out": False},
    ]}

    class FakeClient:
        def __init__(self):
            self.calls = []

        def call(self, method, path, payload=None, token=None, timeout=None):
            self.calls.append((method, path, dict(payload or {}), token))
            if path == "/api/customer/orders":
                return 401, {"ok": False}, 1.0
            if path == "/api/customer/trace":
                return 200, {"ok": True, "data": {"code": "TC-DEMO-0001"}}, 1.0
            return 200, {"ok": True, "data": menu}, 1.0

        def data(self, method, path, payload=None, token=None):
            status, body, _ = self.call(method, path, payload, token)
            return status, body.get("data") if body.get("ok") else body, 1.0

        def raw(self, path, query=None):
            self.calls.append(("GET", path, dict(query or {}), None))
            return 200, "image/png", b"\x89PNG\r\n\x1a\nrest"

    monkeypatch.setattr(miniapp_cloud_check.time, "sleep", lambda _: None)
    client = FakeClient()
    report = miniapp_cloud_check.Report()
    token, _, _ = miniapp_cloud_check.check_readonly(client, report, 3)
    assert token == ""
    assert report.failures == 0
    assert all(method == "GET" for method, _, _, _ in client.calls)
    assert not any(path in {"/api/customer/session", "/api/customer/guest/profile",
                            "/api/customer/guest/chat"}
                   for _, path, _, _ in client.calls)


def _cleanup_db():
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript("""
CREATE TABLE orders (id INTEGER PRIMARY KEY, order_no TEXT UNIQUE NOT NULL);
CREATE TABLE order_items (id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id));
CREATE TABLE order_events (id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id));
CREATE TABLE process_events (id INTEGER PRIMARY KEY, order_item_id INTEGER REFERENCES order_items(id));
CREATE TABLE station_occupancy (id INTEGER PRIMARY KEY, order_item_id INTEGER REFERENCES order_items(id));
CREATE TABLE guest_complaints (id INTEGER PRIMARY KEY, order_id INTEGER REFERENCES orders(id));
CREATE TABLE guest_evidence (id INTEGER PRIMARY KEY, complaint_id INTEGER NOT NULL REFERENCES guest_complaints(id));
CREATE TABLE guest_compensation_vouchers (id INTEGER PRIMARY KEY, complaint_id INTEGER NOT NULL REFERENCES guest_complaints(id));
INSERT INTO orders VALUES (1, 'ORDER-TARGET'), (2, 'ORDER-KEEP');
INSERT INTO order_items VALUES (10, 1), (20, 2);
INSERT INTO order_events VALUES (100, 1), (200, 2);
INSERT INTO process_events VALUES (1000, 10), (2000, 20);
INSERT INTO station_occupancy VALUES (1000, 10), (2000, 20);
INSERT INTO guest_complaints VALUES (100, 1), (200, 2);
INSERT INTO guest_evidence VALUES (1000, 100), (2000, 200);
INSERT INTO guest_compensation_vouchers VALUES (1000, 100), (2000, 200);
""")
    return conn


def test_cleanup_sql_deletes_full_fk_closure_and_preserves_other_orders():
    conn = _cleanup_db()
    try:
        conn.executescript(cleanup_sql("ORDER-TARGET"))
        assert conn.execute("SELECT order_no FROM orders").fetchall() == [("ORDER-KEEP",)]
        for table in ("order_items", "order_events", "process_events",
                      "station_occupancy", "guest_complaints", "guest_evidence",
                      "guest_compensation_vouchers"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    finally:
        conn.close()


def test_cleanup_sql_rolls_back_every_delete_when_a_later_step_fails():
    conn = _cleanup_db()
    try:
        conn.executescript("""
CREATE TRIGGER fail_item_delete BEFORE DELETE ON order_items
WHEN OLD.order_id = 1
BEGIN SELECT RAISE(ABORT, 'probe failure'); END;
""")
        try:
            conn.executescript(cleanup_sql("ORDER-TARGET"))
        except sqlite3.IntegrityError:
            conn.rollback()
        else:
            raise AssertionError("探针失败必须中断清理")
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 2
        for table in ("order_items", "order_events", "process_events",
                      "station_occupancy", "guest_complaints", "guest_evidence",
                      "guest_compensation_vouchers"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 2
    finally:
        conn.close()
