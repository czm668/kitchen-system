# -*- coding: utf-8 -*-
"""A9 顾客通道：开桌/菜单/下单/进度/催菜限频/归属隔离/溯源/通知。

顾客通道的测试重点不是「下单能不能成功」（那是 OrderService 的事），而是
**顾客视角的边界**：只能看自己的单、催菜限频、溯源公开但只读、员工令牌
进不来这条通道的身份混淆。
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import timedelta

import pytest

from api_support import call, data_of, login, make_server, make_state  # noqa: F401


@pytest.fixture()
def server(tmp_path):
    return make_server(tmp_path)


@pytest.fixture()
def chef(server):
    return login(server, "chef01")


# ----------------------------------------------------------------- 开桌
class TestSession:
    def test_开桌发令牌且可重复开(self, server):
        first = data_of(server, "POST", "/api/customer/session")
        second = data_of(server, "POST", "/api/customer/session")
        assert first["customer_token"] != second["customer_token"]
        assert len(first["customer_token"]) >= 16

    def test_换var目录令牌失效(self, tmp_path):
        """令牌摘要持久化在各自 var_dir：换一个目录（相当于换一套数据）就查不到。
        同目录重启后令牌仍有效——见 TestSessionPersistence。
        注意**不调 stop()**：`make_server` 不起 serve 线程，`shutdown()` 会
        永久阻塞（http.server 的经典坑）。"""
        first = make_server(tmp_path)
        token = data_of(first, "POST", "/api/customer/session")["customer_token"]

        second = make_server(tmp_path / "again")
        status, payload = call(second, "GET", "/api/customer/orders",
                               customer_token=token)
        assert status == 401

    def test_无令牌查单401(self, server):
        status, payload = call(server, "GET", "/api/customer/orders")
        assert status == 401
        assert "重新开桌" in payload.get("detail", "")


class TestSessionPersistence:
    """顾客会话跨重启持久化：token 与订单归属不丢（否则重启后顾客看不到自己的单）。"""

    def test_同目录重启后令牌仍有效且会话档案恢复(self, tmp_path):
        """重启后令牌不再 401，脱敏编号/桌号/guest_key 随会话恢复。

        边界：裸 order_id 归属**刻意不回放**——订单本体纯内存、id 每进程
        从 seed 重分配，回放旧 id 会撞号造成越权催菜。订单能否显示取决于
        订单系统自身的持久化，是另一个设计边界；这里保证的是会话层不 401。
        """
        first = make_server(tmp_path)
        session = data_of(first, "POST", "/api/customer/session",
                          table_id=3, guest_key="gk-persist")
        token = session["customer_token"]
        menu = data_of(first, "GET", "/api/customer/menu")
        code = menu["dishes"][0]["code"]
        data_of(first, "POST", "/api/customer/orders",
                customer_token=token, items=[{"code": code, "qty": 1}])

        # 同一 var_dir 重建 = 模拟服务重启
        second = make_server(tmp_path)
        status, payload = call(second, "GET", "/api/customer/orders",
                               customer_token=token)
        assert status == 200, payload          # 关键：不再 401
        after = payload["data"]
        # 脱敏编号/桌号/guest_key 随会话恢复
        assert after["customer_ref"] == session["customer_ref"]
        assert after["table_id"] == 3
        assert second.state.customer.profile_of(token)["guest_key"] == "gk-persist"
        # 订单运行态恢复后，旧订单归属按原 id 精确恢复，不会撞到新订单
        assert second.state.customer.order_ids_of(token) == {1}
        assert second.state.orders.order(1).table_id == 3
        assert second.state.orders.order(1).customer_ref == session["customer_ref"]
        assert second.state.orders.order(1).items[0].dish_name
        assert second.state.event_seq >= 1
        assert second.state.customer.journal_stats["applied"] >= 1

    def test_重启后新订单归属不串到旧会话(self, tmp_path):
        """回归：回放的旧 order_id 不得让新会话的催菜被误判为不属于自己。"""
        first = make_server(tmp_path)
        data_of(first, "POST", "/api/customer/session", guest_key="gk-old")
        menu = data_of(first, "GET", "/api/customer/menu")
        code = menu["dishes"][0]["code"]
        # 旧会话下过一单（order_id=1 进了 journal）
        s = data_of(first, "POST", "/api/customer/session", guest_key="gk-old2")
        data_of(first, "POST", "/api/customer/orders",
                customer_token=s["customer_token"],
                items=[{"code": code, "qty": 1}])

        second = make_server(tmp_path)
        # 新进程里开新桌、下新单（id 从 seed 重新分配，大概率也是 1）
        s2 = data_of(second, "POST", "/api/customer/session", guest_key="gk-new")
        data_of(second, "POST", "/api/customer/orders",
                customer_token=s2["customer_token"],
                items=[{"code": code, "qty": 2}])
        st, p = call(second, "GET", "/api/customer/orders",
                     customer_token=s2["customer_token"])
        item = p["data"]["orders"][0]["items"][0]
        # 催自己的新单应成功，而不是被回放的旧归属撞成 404
        st, p = call(second, "POST",
                     f"/api/customer/orders/items/{item['id']}/urge",
                     customer_token=s2["customer_token"])
        assert st == 200, p

    def test_重启后guest_key双因子校验仍生效(self, tmp_path):
        first = make_server(tmp_path)
        session = data_of(first, "POST", "/api/customer/session",
                          guest_key="gk-right")
        token = session["customer_token"]
        second = make_server(tmp_path)
        # 令牌对、guest_key 错 → 仍拒绝（持久化没削弱安全边界）
        status, _ = call(second, "GET", "/api/customer/guest/profile",
                         customer_token=token, guest_key="gk-wrong")
        assert status == 401
        status, payload = call(second, "GET", "/api/customer/guest/profile",
                               customer_token=token, guest_key="gk-right")
        assert status == 200, payload

    def test_journal不落明文令牌(self, tmp_path):
        first = make_server(tmp_path)
        session = data_of(first, "POST", "/api/customer/session",
                          guest_key="gk-noleak")
        token = session["customer_token"]
        menu = data_of(first, "GET", "/api/customer/menu")
        data_of(first, "POST", "/api/customer/orders", customer_token=token,
                items=[{"code": menu["dishes"][0]["code"], "qty": 1}])
        journal = (tmp_path / "var" / "customer_journal.jsonl")
        text = journal.read_text(encoding="utf-8")
        assert token not in text, "journal 不得出现明文令牌"
        assert "token_sha256" in text


# ----------------------------------------------------------------- 菜单
class TestMenu:
    def test_菜单不含停售菜与内部字段(self, server):
        data = data_of(server, "GET", "/api/customer/menu")
        assert data["total"] > 0
        for row in data["dishes"]:
            # 顾客不需要、也不该看到后厨的配方/工位编排
            assert "recipe_id" not in row
            assert "station_kind" not in row
            assert {"id", "code", "name", "category",
                    "price", "sold_out", "estimate_minutes"} <= set(row)

    def test_菜单匿名可看(self, server):
        status, _ = call(server, "GET", "/api/customer/menu")
        assert status == 200

    def test_全品类菜单分类齐全(self, server):
        """全品类种子：7 大品类都有菜，前端据此自动生成分类导航。"""
        data = data_of(server, "GET", "/api/customer/menu")
        cats = {row["category"] for row in data["dishes"]}
        assert {"热菜", "凉菜", "素菜", "汤羹", "主食", "甜品", "饮品"} <= cats
        assert data["total"] >= 24

    def test_过期批次菜标记下架并说明原因(self, server):
        """酸辣土豆丝(D-SLTD)唯一批次 B-DEMO-004 已过期 → 菜单标沽清+原因。"""
        rows = {r["code"]: r for r in data_of(server, "GET", "/api/customer/menu")["dishes"]}
        sltd = rows["D-SLTD"]
        assert sltd["sold_out"] is True
        assert "保质期" in sltd["unavailable_reason"]
        # 有新鲜批次的菜照常卖
        assert rows["D-QJRS"]["sold_out"] is False
        # 有新鲜批次的全品类菜照常卖（不因溯源信息被误判下架）
        assert rows["D-HSJR"]["sold_out"] is False


# ----------------------------------------------------------------- 下单
class TestPlace:
    def test_顾客下单归属自己(self, server):
        token = data_of(server, "POST", "/api/customer/session")["customer_token"]
        order = data_of(server, "POST", "/api/customer/orders",
                        customer_token=token, table_id=3,
                        items=[{"code": "D-QJRS", "qty": 1}])
        assert order["order_no"].startswith("O")
        mine = data_of(server, "GET", "/api/customer/orders",
                       customer_token=token)
        assert mine["total"] == 1
        assert mine["orders"][0]["order_no"] == order["order_no"]
        # 进度字段齐全：三档 eta_state 直接给前端画条
        item = mine["orders"][0]["items"][0]
        assert item["eta_state"] in ("cooking", "soon", "done")
        assert isinstance(item["remain_minutes"], int)

    def test_已开桌令牌不能伪造他桌下单(self, server):
        token = data_of(server, "POST", "/api/customer/session", table_id=1)["customer_token"]
        status, payload = call(server, "POST", "/api/customer/orders",
                               customer_token=token, table_id=99,
                               items=[{"code": "D-QJRS", "qty": 1}])
        assert status == 409
        assert "桌号已变更为 1" in payload.get("detail", "")
        assert server.state.orders.orders() == ()

    def test_改桌同步会话后按新桌号下单(self, server):
        token = data_of(server, "POST", "/api/customer/session", table_id=3)["customer_token"]
        changed = data_of(server, "POST", "/api/customer/table",
                          customer_token=token, table_id=5)
        assert changed["table_id"] == 5
        assert changed["customer_ref"].startswith("T05-")
        order = data_of(server, "POST", "/api/customer/orders",
                        customer_token=token, table_id=5,
                        items=[{"code": "D-QJRS", "qty": 1}])
        assert order["table_id"] == 5
        assert server.state.orders.order(order["order_id"]).table_id == 5

    def test_同幂等键同快照重试返回同一订单(self, server):
        token = data_of(server, "POST", "/api/customer/session", table_id=3)["customer_token"]
        body = {"customer_token": token, "table_id": 3,
                "client_event_id": "evt-stable",
                "items": [{"code": "D-QJRS", "qty": 1}]}
        first = data_of(server, "POST", "/api/customer/orders", **body)
        second = data_of(server, "POST", "/api/customer/orders", **body)
        assert first["order_id"] == second["order_id"]
        assert len(server.state.orders.orders()) == 1

    def test_同幂等键不同购物车快照明确冲突(self, server):
        token = data_of(server, "POST", "/api/customer/session", table_id=3)["customer_token"]
        data_of(server, "POST", "/api/customer/orders", customer_token=token,
                table_id=3, client_event_id="evt-stable",
                items=[{"code": "D-QJRS", "qty": 1}])
        status, payload = call(server, "POST", "/api/customer/orders",
                               customer_token=token, table_id=3,
                               client_event_id="evt-stable",
                               items=[{"code": "D-QJRS", "qty": 2}])
        assert status == 409
        assert "购物车快照" in payload.get("detail", "")
        assert len(server.state.orders.orders()) == 1

    def test_重启后同幂等键仍返回原订单(self, tmp_path):
        first = make_server(tmp_path)
        token = data_of(first, "POST", "/api/customer/session", table_id=3)["customer_token"]
        body = {"customer_token": token, "table_id": 3,
                "client_event_id": "evt-restart",
                "items": [{"code": "D-QJRS", "qty": 1}]}
        placed = data_of(first, "POST", "/api/customer/orders", **body)
        first.state.stop()
        second = make_server(tmp_path)
        try:
            retried = data_of(second, "POST", "/api/customer/orders", **body)
            assert retried["order_id"] == placed["order_id"]
            assert retried["order_no"] == placed["order_no"]
        finally:
            second.state.stop()

    def test_DB快照丢失时从事件重放并恢复顾客幂等与归属(self, tmp_path):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        session = data_of(first, "POST", "/api/customer/session",
                          table_id=3, guest_key="gk-db-only")
        token = session["customer_token"]
        # 模拟订单已提交 DB，但 customer journal 尚未写入 placement。
        first.state.customer._persist_session = lambda key: True
        body = {"customer_token": token, "table_id": 3,
                "client_event_id": "evt-db-only",
                "items": [{"code": "D-QJRS", "qty": 1}]}
        placed = data_of(first, "POST", "/api/customer/orders", **body)
        order = first.state.orders.order(placed["order_id"])
        first.state.orders.dispatch_item(order.items[0].id, 1)
        first.state.orders.urge(order.items[0].id)
        assert len(first.state.orders.events(order.id)) == 3
        first.state.stop()

        var = tmp_path / "var"
        for name in ("runtime_state.json", "runtime_state.tmp",
                     "runtime_orders_archive.jsonl", "runtime_event_seq.wal",
                     "runtime_event_seq.tmp"):
            (var / name).unlink(missing_ok=True)
        journal = (var / "customer_journal.jsonl").read_text(encoding="utf-8")
        assert "evt-db-only" not in journal

        second = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        restored = second.state.orders.order(placed["order_id"])
        assert restored.state.value == "queued"
        assert restored.version == 3
        assert len(second.state.orders.events(restored.id)) == 3
        assert restored.customer_ref == session["customer_ref"]
        assert restored.guest_key == "gk-db-only"
        assert second.state.customer.order_ids_of(token) == {restored.id}

        retried = data_of(second, "POST", "/api/customer/orders", **body)
        assert retried == placed
        assert len(second.state.orders.orders()) == 1
        assert second.state.recorder.conn.query(
            "SELECT COUNT(*) FROM orders", [])[0][0] == 1
        assert second.state.recorder.conn.query(
            "SELECT COUNT(*) FROM order_events", [])[0][0] == 3

        status, payload = call(second, "POST", "/api/customer/orders",
                               **{**body, "items": [{"code": "D-QJRS", "qty": 2}]})
        assert status == 409
        assert "购物车快照" in payload["detail"]
        other = data_of(second, "POST", "/api/customer/session", table_id=4)
        assert second.state.customer.order_ids_of(other["customer_token"]) == set()
        second.state.stop()

    def test_改桌后不下单直接重启仍保持新桌号(self, tmp_path):
        first = make_server(tmp_path)
        session = data_of(first, "POST", "/api/customer/session",
                          table_id=3, guest_key="gk-move-restart")
        token = session["customer_token"]
        code = data_of(first, "GET", "/api/customer/menu")["dishes"][0]["code"]
        data_of(first, "POST", "/api/customer/orders", customer_token=token,
                table_id=3, items=[{"code": code, "qty": 1}])
        changed = data_of(first, "POST", "/api/customer/table",
                          customer_token=token, table_id=5)
        assert changed["table_id"] == 5

        second = make_server(tmp_path)
        try:
            status, payload = call(second, "GET", "/api/customer/orders",
                                   customer_token=token)
            assert status == 200, payload
            assert payload["data"]["table_id"] == 5
            assert payload["data"]["customer_ref"] == changed["customer_ref"]
            assert second.state.customer.profile_of(token)["table_id"] == 5
            retried = data_of(second, "POST", "/api/customer/orders",
                              customer_token=token, table_id=5,
                              items=[{"code": code, "qty": 1}])
            assert retried["table_id"] == 5
        finally:
            second.state.stop()

    def test_DB_only改桌后不下单仍恢复新桌号(self, tmp_path):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        session = data_of(first, "POST", "/api/customer/session",
                          table_id=3, guest_key="gk-db-move")
        token = session["customer_token"]
        first.state.customer._persist_session = lambda key: True
        code = data_of(first, "GET", "/api/customer/menu")["dishes"][0]["code"]
        placed = data_of(first, "POST", "/api/customer/orders",
                         customer_token=token, table_id=3,
                         items=[{"code": code, "qty": 1}])
        changed = data_of(first, "POST", "/api/customer/table",
                          customer_token=token, table_id=5)
        assert changed["table_id"] == 5
        assert len(first.state.orders.orders()) == 1
        first.state.stop()

        var = tmp_path / "var"
        for name in ("runtime_state.json", "runtime_state.tmp",
                     "runtime_orders_archive.jsonl", "runtime_event_seq.wal",
                     "runtime_event_seq.tmp"):
            (var / name).unlink(missing_ok=True)
        (var / "customer_journal.jsonl").write_text("", encoding="utf-8")

        second = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            assert len(second.state.orders.orders()) == 1
            assert second.state.customer.profile_of(token)["table_id"] == 5
            assert second.state.customer.profile_of(token)["customer_ref"] == changed["customer_ref"]
            assert second.state.customer.order_ids_of(token) == {placed["order_id"]}
            status, payload = call(second, "GET", "/api/customer/orders",
                                   customer_token=token)
            assert status == 200, payload
            assert payload["data"]["table_id"] == 5
        finally:
            second.state.stop()

    def test_改桌落库失败时内存会话与订单版本不变(self, tmp_path, monkeypatch):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            session = data_of(first, "POST", "/api/customer/session", table_id=3)
            token = session["customer_token"]
            code = data_of(first, "GET", "/api/customer/menu")["dishes"][0]["code"]
            placed = data_of(first, "POST", "/api/customer/orders",
                             customer_token=token, table_id=3,
                             items=[{"code": code, "qty": 1}])
            order = first.state.orders.order(placed["order_id"])
            version = order.version
            event_count = len(first.state.orders.events(order.id))
            monkeypatch.setattr(first.state.recorder, "persist_order_with_event",
                                lambda order, event: False)
            with pytest.raises(OSError, match="提交落库失败"):
                first.state.customer.set_table(token, 5)
            assert first.state.customer.profile_of(token)["table_id"] == 3
            assert order.version == version
            assert len(first.state.orders.events(order.id)) == event_count
        finally:
            first.state.stop()

    def test_改桌落库成功但journal失败时不被旧快照回退(self, tmp_path):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        session = data_of(first, "POST", "/api/customer/session", table_id=3)
        token = session["customer_token"]
        code = data_of(first, "GET", "/api/customer/menu")["dishes"][0]["code"]
        data_of(first, "POST", "/api/customer/orders", customer_token=token,
                table_id=3, items=[{"code": code, "qty": 1}])
        first.state.customer._persist_session = lambda key: False
        changed = data_of(first, "POST", "/api/customer/table",
                          customer_token=token, table_id=5)
        first.state.stop()

        second = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            profile = second.state.customer.profile_of(token)
            assert profile["table_id"] == 5
            assert profile["customer_ref"] == changed["customer_ref"]
        finally:
            second.state.stop()

    def test_journal快照与跨会话幂等写入串行且不抛字典迭代异常(
            self, tmp_path, monkeypatch):
        first = make_server(tmp_path)
        try:
            token_a = data_of(first, "POST", "/api/customer/session", table_id=3)["customer_token"]
            token_b = data_of(first, "POST", "/api/customer/session", table_id=3)["customer_token"]
            code = data_of(first, "GET", "/api/customer/menu")["dishes"][0]["code"]
            for token, event_id in ((token_a, "seed-a"), (token_b, "seed-b")):
                data_of(first, "POST", "/api/customer/orders", customer_token=token,
                        table_id=3, client_event_id=event_id,
                        items=[{"code": code, "qty": 1}])
            customer = first.state.customer
            key_a = customer._key(token_a)
            key_b = customer._key(token_b)
            snapshot_started = threading.Event()
            release_snapshot = threading.Event()
            writer_key = (key_b, "concurrent-b")

            class PausingItems(dict):
                def items(self):
                    rows = iter(super().items())
                    first_row = next(rows)
                    snapshot_started.set()
                    assert release_snapshot.wait(5)
                    yield first_row
                    yield from rows

                def __setitem__(self, key, value):
                    super().__setitem__(key, value)
                    if key == writer_key:
                        release_snapshot.set()

            class ObservedGuard:
                def __init__(self):
                    self.lock = threading.Lock()

                def __enter__(self):
                    if self.lock.locked():
                        release_snapshot.set()
                    self.lock.acquire()
                    return self

                def __exit__(self, exc_type, exc, tb):
                    self.lock.release()

            monkeypatch.setattr(customer, "_order_idem", PausingItems(customer._order_idem))
            monkeypatch.setattr(customer, "_place_locks_guard", ObservedGuard())
            errors = []
            placed = []

            def persist():
                try:
                    assert customer._persist_session(key_a)
                except Exception as exc:  # noqa: BLE001 - 线程断言需要回传
                    errors.append(exc)

            def place():
                try:
                    placed.append(customer.place(
                        token_b, [{"code": code, "qty": 1}], 3, "concurrent-b"))
                except Exception as exc:  # noqa: BLE001 - 线程断言需要回传
                    errors.append(exc)

            persist_thread = threading.Thread(target=persist)
            place_thread = threading.Thread(target=place)
            persist_thread.start()
            assert snapshot_started.wait(5)
            place_thread.start()
            assert release_snapshot.wait(5)
            persist_thread.join(5)
            place_thread.join(5)
            assert not persist_thread.is_alive() and not place_thread.is_alive()
            assert not errors
            assert placed[0]["order_id"] == 3
            assert writer_key in customer._order_idem
        finally:
            first.state.stop()

    def test_改桌提交后抛错可一次受限重试且不重复事件(self, tmp_path, monkeypatch):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            session = data_of(first, "POST", "/api/customer/session", table_id=3)
            token = session["customer_token"]
            code = data_of(first, "GET", "/api/customer/menu")["dishes"][0]["code"]
            placed = data_of(first, "POST", "/api/customer/orders",
                             customer_token=token, table_id=3,
                             items=[{"code": code, "qty": 1}])
            order = first.state.orders.order(placed["order_id"])
            persist = first.state.recorder.persist_order_with_event
            calls = []

            def commit_then_fail(current, event):
                result = persist(current, event)
                calls.append(event.client_event_id)
                if len(calls) == 1:
                    raise OSError("提交后响应丢失")
                return result

            monkeypatch.setattr(first.state.recorder, "persist_order_with_event",
                                commit_then_fail)
            changed = data_of(first, "POST", "/api/customer/table",
                              customer_token=token, table_id=5)
            assert changed["table_id"] == 5
            assert len(calls) == 2
            table_events = [event for event in first.state.orders.events(order.id)
                            if event.detail.get("action") == "customer_table"]
            assert len(table_events) == 1
            assert table_events[0].client_event_id == calls[0]
            assert first.state.customer.profile_of(token)["table_id"] == 5
        finally:
            first.state.stop()

        for name in ("runtime_state.json", "runtime_state.tmp",
                     "runtime_orders_archive.jsonl", "runtime_event_seq.wal",
                     "runtime_event_seq.tmp"):
            (tmp_path / "var" / name).unlink(missing_ok=True)
        (tmp_path / "var/customer_journal.jsonl").write_text("", encoding="utf-8")
        second = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            assert second.state.customer.profile_of(token)["table_id"] == 5
            events = second.state.orders.events(placed["order_id"])
            assert sum(row.detail.get("action") == "customer_table" for row in events) == 1
        finally:
            second.state.stop()

    def test_改桌重试持续失败不推进版本且恢复后仍只写一条事件(self, tmp_path, monkeypatch):
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=tmp_path / "runtime.db"))
        try:
            session = data_of(first, "POST", "/api/customer/session", table_id=3)
            token = session["customer_token"]
            code = data_of(first, "GET", "/api/customer/menu")["dishes"][0]["code"]
            placed = data_of(first, "POST", "/api/customer/orders",
                             customer_token=token, table_id=3,
                             items=[{"code": code, "qty": 1}])
            order = first.state.orders.order(placed["order_id"])
            version = order.version
            event_count = len(first.state.orders.events(order.id))
            persist = first.state.recorder.persist_order_with_event
            monkeypatch.setattr(first.state.recorder, "persist_order_with_event",
                                lambda current, event: False)
            for _ in range(2):
                with pytest.raises(OSError, match="提交落库失败"):
                    first.state.customer.set_table(token, 5)
                assert order.version == version
                assert len(first.state.orders.events(order.id)) == event_count
                assert first.state.customer.profile_of(token)["table_id"] == 3
            monkeypatch.setattr(first.state.recorder, "persist_order_with_event", persist)
            assert first.state.customer.set_table(token, 5)["table_id"] == 5
            assert first.state.customer.set_table(token, 5)["table_id"] == 5
            table_events = [event for event in first.state.orders.events(order.id)
                            if event.detail.get("action") == "customer_table"]
            assert len(table_events) == 1
            assert order.version == version + 1
        finally:
            first.state.stop()

    def test_下单预提交失败后同键重试必须补写DB(self, tmp_path, monkeypatch):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            token = data_of(first, "POST", "/api/customer/session", table_id=3)["customer_token"]
            code = data_of(first, "GET", "/api/customer/menu")["dishes"][0]["code"]
            persist = first.state.recorder.persist_order_with_event
            calls = []

            def fail_before_commit(current, event):
                calls.append(event.client_event_id)
                if len(calls) == 1:
                    return False
                return persist(current, event)

            monkeypatch.setattr(first.state.recorder, "persist_order_with_event",
                                fail_before_commit)
            body = {"customer_token": token, "table_id": 3,
                    "client_event_id": "evt-retry-commit",
                    "items": [{"code": code, "qty": 1}]}
            with pytest.raises(OSError, match="提交落库失败"):
                first.state.customer.place(
                    token, body["items"], body["table_id"], body["client_event_id"])
            with sqlite3.connect(db_path) as conn:
                assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM order_events").fetchone()[0] == 0
            pending = {row for row in first.state.orders._idem if row[0] == "customer"}
            assert pending and pending <= first.state.orders._uncommitted

            placed = data_of(first, "POST", "/api/customer/orders", **body)
            assert len(calls) == 2 and calls[0] == calls[1]
            assert not first.state.orders._uncommitted
            with sqlite3.connect(db_path) as conn:
                assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM order_events").fetchone()[0] == 1
        finally:
            first.state.stop()

        for name in ("runtime_state.json", "runtime_state.tmp",
                     "runtime_orders_archive.jsonl", "runtime_event_seq.wal",
                     "runtime_event_seq.tmp"):
            (tmp_path / "var" / name).unlink(missing_ok=True)
        (tmp_path / "var/customer_journal.jsonl").write_text("", encoding="utf-8")
        second = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            assert second.state.customer.order_ids_of(token) == {placed["order_id"]}
            assert second.state.orders.order(placed["order_id"]).table_id == 3
        finally:
            second.state.stop()

    def test_下单预提交失败改桌先补交再DB重启不产生重复订单(self, tmp_path, monkeypatch):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            token = data_of(first, "POST", "/api/customer/session", table_id=3)["customer_token"]
            persist = first.state.recorder.persist_order_with_event
            calls = []

            def fail_first_before_commit(current, event):
                calls.append((event.detail.get("action"), event.client_event_id))
                if len(calls) == 1:
                    return False
                return persist(current, event)

            monkeypatch.setattr(first.state.recorder, "persist_order_with_event",
                                fail_first_before_commit)
            body = {"customer_token": token, "table_id": 3,
                    "client_event_id": "evt-move-before-commit",
                    "items": [{"code": "D-QJRS", "qty": 1}]}
            status, _ = call(first, "POST", "/api/customer/orders", **body)
            assert status == 500
            assert first.state.customer.set_table(token, 5)["table_id"] == 5
            assert [row[0] for row in calls] == ["place", "place", "customer_table"]
            order_id = first.state.orders.orders()[0].id
            assert first.state.customer.order_ids_of(token) == {order_id}
        finally:
            first.state.stop()

        for name in ("runtime_state.json", "runtime_state.tmp",
                     "runtime_orders_archive.jsonl", "runtime_event_seq.wal",
                     "runtime_event_seq.tmp"):
            (tmp_path / "var" / name).unlink(missing_ok=True)
        (tmp_path / "var/customer_journal.jsonl").write_text("", encoding="utf-8")
        second = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            assert second.state.customer.profile_of(token)["table_id"] == 5
            assert second.state.customer.order_ids_of(token) == {order_id}
            replayed = data_of(second, "POST", "/api/customer/orders", **body)
            assert replayed["order_id"] == order_id
            assert replayed["table_id"] == 3
            assert second.state.customer.profile_of(token)["table_id"] == 5
            assert len(second.state.orders.orders()) == 1
        finally:
            second.state.stop()

    def test_下单预提交失败改桌补交仍失败不得写孤立改桌订单(self, tmp_path, monkeypatch):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            token = data_of(first, "POST", "/api/customer/session", table_id=3)["customer_token"]
            persist = first.state.recorder.persist_order_with_event
            actions = []

            def fail_before_commit(current, event):
                actions.append(event.detail.get("action"))
                return False

            monkeypatch.setattr(first.state.recorder, "persist_order_with_event",
                                fail_before_commit)
            body = {"customer_token": token, "table_id": 3,
                    "client_event_id": "evt-move-commit-fails",
                    "items": [{"code": "D-QJRS", "qty": 1}]}
            status, _ = call(first, "POST", "/api/customer/orders", **body)
            assert status == 500
            with pytest.raises(OSError, match="提交落库失败"):
                first.state.customer.set_table(token, 5)
            assert actions == ["place", "place"]
            assert first.state.customer.profile_of(token)["table_id"] == 3
            assert first.state.customer.order_ids_of(token) == set()
            with sqlite3.connect(db_path) as conn:
                assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM order_events").fetchone()[0] == 0
        finally:
            first.state.stop()

    def test_下单预提交失败先推进订单必须补交placement再落后续事件(self, tmp_path, monkeypatch):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            token = data_of(first, "POST", "/api/customer/session", table_id=3)["customer_token"]
            persist = first.state.recorder.persist_order_with_event
            calls = []

            def fail_first_before_commit(current, event):
                calls.append(event.detail.get("action"))
                if len(calls) == 1:
                    return False
                return persist(current, event)

            monkeypatch.setattr(first.state.recorder, "persist_order_with_event",
                                fail_first_before_commit)
            body = {"customer_token": token, "table_id": 3,
                    "client_event_id": "evt-dispatch-before-commit",
                    "items": [{"code": "D-QJRS", "qty": 1}]}
            status, _ = call(first, "POST", "/api/customer/orders", **body)
            assert status == 500
            assert first.state.orders.orders() == ()
            order = first.state.orders._staged_order(1)
            item_id = order.items[0].id
            admin = login(first)
            assert call(first, "POST", f"/api/orders/items/{item_id}/dispatch",
                        session=admin, station_id=1)[0] == 404
            assert call(first, "POST", f"/api/orders/items/{item_id}/urge",
                        session=admin)[0] == 404
            assert calls == ["place"]
            first.state.orders.dispatch_item(item_id, 1)
            assert calls[:2] == ["place", "place"]
            assert first.state.customer.order_ids_of(token) == set()
            with sqlite3.connect(db_path) as conn:
                facts = [row[0] for row in conn.execute(
                    "SELECT COALESCE(json_extract(detail, '$.action'), "
                    "json_extract(detail, '$.item_to')) FROM order_events ORDER BY id")]
            assert facts == ["place", "dispatched"]
        finally:
            first.state.stop()

        for name in ("runtime_state.json", "runtime_state.tmp",
                     "runtime_orders_archive.jsonl", "runtime_event_seq.wal",
                     "runtime_event_seq.tmp"):
            (tmp_path / "var" / name).unlink(missing_ok=True)
        (tmp_path / "var/customer_journal.jsonl").write_text("", encoding="utf-8")
        second = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            replayed = data_of(second, "POST", "/api/customer/orders", **body)
            assert replayed["order_id"] == order.id
            assert second.state.customer.order_ids_of(token) == {order.id}
            assert len(second.state.orders.orders()) == 1
            with sqlite3.connect(db_path) as conn:
                assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
        finally:
            second.state.stop()

    def test_下单预提交失败推进订单补交仍失败不得落后续事件(self, tmp_path, monkeypatch):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            token = data_of(first, "POST", "/api/customer/session", table_id=3)["customer_token"]
            persist = first.state.recorder.persist_order_with_event
            actions = []

            def fail_before_commit(current, event):
                actions.append(event.detail.get("action") or event.detail.get("item_to"))
                return False

            monkeypatch.setattr(first.state.recorder, "persist_order_with_event",
                                fail_before_commit)
            body = {"customer_token": token, "table_id": 3,
                    "client_event_id": "evt-dispatch-commit-fails",
                    "items": [{"code": "D-QJRS", "qty": 1}]}
            status, _ = call(first, "POST", "/api/customer/orders", **body)
            assert status == 500
            assert first.state.orders.orders() == ()
            order = first.state.orders._staged_order(1)
            with pytest.raises(OSError, match="提交落库失败"):
                first.state.orders.dispatch_item(order.items[0].id, 1)
            assert actions == ["place", "place"]
            assert first.state.orders.events(order.id) == ()
            assert len(first.state.orders._events[order.id]) == 1
            assert order.items[0].state.value == "pending"
            with sqlite3.connect(db_path) as conn:
                assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM order_events").fetchone()[0] == 0

            monkeypatch.setattr(first.state.recorder, "persist_order_with_event", persist)
            first.state.orders.dispatch_item(order.items[0].id, 1)
            assert len(first.state.orders.events(order.id)) == 2
            with sqlite3.connect(db_path) as conn:
                assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM order_events").fetchone()[0] == 2
        finally:
            first.state.stop()

    @pytest.mark.parametrize("action", ["dispatch", "urge"])
    def test_下单预提交失败后续动作再失败DB重启不得保留未提交动作(
            self, tmp_path, monkeypatch, action):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            token = data_of(first, "POST", "/api/customer/session", table_id=3)["customer_token"]
            persist = first.state.recorder.persist_order_with_event
            calls = []

            def fail_first_and_third(current, event):
                calls.append(event.detail.get("action") or event.detail.get("item_to"))
                if len(calls) in {1, 3}:
                    return False
                return persist(current, event)

            monkeypatch.setattr(first.state.recorder, "persist_order_with_event",
                                fail_first_and_third)
            body = {"customer_token": token, "table_id": 3,
                    "client_event_id": f"evt-{action}-snapshot-rollback",
                    "items": [{"code": "D-QJRS", "qty": 1}]}
            status, _ = call(first, "POST", "/api/customer/orders", **body)
            assert status == 500
            assert first.state.orders.orders() == ()
            order = first.state.orders._staged_order(1)
            with pytest.raises(OSError, match="提交落库失败"):
                if action == "dispatch":
                    first.state.orders.dispatch_item(order.items[0].id, 1)
                else:
                    first.state.orders.urge(order.items[0].id)
            assert calls[:3] == ["place", "place", "dispatched" if action == "dispatch" else "urge"]
            assert order.items[0].state.value == "pending"
            assert order.items[0].station_id is None
            assert order.items[0].urge_count == 0
            assert order.version == 1
            assert len(first.state.orders.events(order.id)) == 1
        finally:
            first.state.stop()

        for name in ("runtime_state.json", "runtime_state.tmp",
                     "runtime_orders_archive.jsonl", "runtime_event_seq.wal",
                     "runtime_event_seq.tmp"):
            (tmp_path / "var" / name).unlink(missing_ok=True)
        (tmp_path / "var/customer_journal.jsonl").write_text("", encoding="utf-8")
        second = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            recovered = second.state.orders.order(order.id)
            assert recovered.items[0].state.value == "pending"
            assert recovered.items[0].station_id is None
            assert recovered.items[0].urge_count == 0
            assert recovered.version == 1
            assert len(second.state.orders.events(order.id)) == 1
            replayed = data_of(second, "POST", "/api/customer/orders", **body)
            assert replayed["order_id"] == order.id
            assert len(second.state.orders.orders()) == 1
        finally:
            second.state.stop()

    def test_改桌提交后连续失败再推进订单仍复用同一事件(self, tmp_path, monkeypatch):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            token = data_of(first, "POST", "/api/customer/session", table_id=3)["customer_token"]
            code = data_of(first, "GET", "/api/customer/menu")["dishes"][0]["code"]
            placed = data_of(first, "POST", "/api/customer/orders",
                             customer_token=token, table_id=3,
                             items=[{"code": code, "qty": 1}])
            order = first.state.orders.order(placed["order_id"])
            persist = first.state.recorder.persist_order_with_event
            calls = []

            def commit_then_fail_twice(current, event):
                result = persist(current, event)
                calls.append(event.client_event_id)
                if len(calls) <= 2:
                    raise OSError("提交后响应丢失")
                return result

            monkeypatch.setattr(first.state.recorder, "persist_order_with_event",
                                commit_then_fail_twice)
            with pytest.raises(OSError, match="提交后响应丢失"):
                first.state.customer.set_table(token, 5)
            assert first.state.customer.profile_of(token)["table_id"] == 3
            first.state.orders.dispatch_item(order.items[0].id, 1)
            assert first.state.customer.set_table(token, 5)["table_id"] == 5
            table_calls = [row for row in calls if row is not None]
            assert len(table_calls) == 3 and len(set(table_calls)) == 1
            with sqlite3.connect(db_path) as conn:
                count = conn.execute(
                    "SELECT COUNT(*) FROM order_events WHERE client_event_id LIKE ?",
                    ("customer-table:%",)).fetchone()[0]
            assert count == 1
        finally:
            first.state.stop()

    def test_无订单改桌journal失败后DB下单桌号覆盖旧快照(self, tmp_path, monkeypatch):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            token = data_of(first, "POST", "/api/customer/session", table_id=3)["customer_token"]
            monkeypatch.setattr(first.state.customer, "_persist_session", lambda key: False)
            assert first.state.customer.set_table(token, 5)["table_id"] == 5
            code = data_of(first, "GET", "/api/customer/menu")["dishes"][0]["code"]
            placed = data_of(first, "POST", "/api/customer/orders",
                             customer_token=token, table_id=5,
                             client_event_id="evt-no-order-move",
                             items=[{"code": code, "qty": 1}])
            assert placed["table_id"] == 5
        finally:
            first.state.stop()

        for name in ("runtime_state.json", "runtime_state.tmp",
                     "runtime_orders_archive.jsonl", "runtime_event_seq.wal",
                     "runtime_event_seq.tmp"):
            (tmp_path / "var" / name).unlink(missing_ok=True)
        second = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            assert second.state.customer.profile_of(token)["table_id"] == 5
            assert second.state.orders.order(placed["order_id"]).table_id == 5
        finally:
            second.state.stop()

    def test_journal缓存命中他会话同号订单时必须拒绝且不建单(self, tmp_path):
        first = make_server(tmp_path)
        try:
            session_a = data_of(first, "POST", "/api/customer/session", table_id=3)
            token_a = session_a["customer_token"]
            body_a = {"customer_token": token_a, "table_id": 3,
                      "client_event_id": "evt-session-a",
                      "items": [{"code": "D-QJRS", "qty": 1}]}
            original = data_of(first, "POST", "/api/customer/orders", **body_a)
        finally:
            first.state.stop()

        for name in ("runtime_state.json", "runtime_state.tmp",
                     "runtime_orders_archive.jsonl", "runtime_event_seq.wal",
                     "runtime_event_seq.tmp"):
            (tmp_path / "var" / name).unlink(missing_ok=True)
        second = make_server(tmp_path)
        try:
            session_b = data_of(second, "POST", "/api/customer/session", table_id=3)
            token_b = session_b["customer_token"]
            other = data_of(second, "POST", "/api/customer/orders",
                            customer_token=token_b, table_id=3,
                            items=[{"code": "D-QJRS", "qty": 1}])
            assert other["order_id"] == original["order_id"] == 1
            status, payload = call(second, "POST", "/api/customer/orders", **body_a)
            assert status == 409
            assert "归属" in payload.get("detail", "")
            assert len(second.state.orders.orders()) == 1
            assert second.state.customer.order_ids_of(token_a) == set()
            assert second.state.customer.order_ids_of(token_b) == {other["order_id"]}
        finally:
            second.state.stop()

    def test_下单提交后失败改桌仍可按原幂等键补归属(self, tmp_path, monkeypatch):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            token = data_of(first, "POST", "/api/customer/session", table_id=3)["customer_token"]
            persist = first.state.recorder.persist_order_with_event

            calls = []

            def commit_then_fail(current, event):
                persist(current, event)
                calls.append(event.client_event_id)
                if len(calls) == 1:
                    raise OSError("提交后响应丢失")
                return True

            monkeypatch.setattr(first.state.recorder, "persist_order_with_event",
                                commit_then_fail)
            body = {"customer_token": token, "table_id": 3,
                    "client_event_id": "evt-move-after-commit",
                    "items": [{"code": "D-QJRS", "qty": 1}]}
            status, _ = call(first, "POST", "/api/customer/orders", **body)
            assert status == 500
            assert first.state.customer.order_ids_of(token) == set()
            assert first.state.customer.set_table(token, 5)["table_id"] == 5

            recovered = data_of(first, "POST", "/api/customer/orders", **body)
            assert recovered["table_id"] == 3
            assert first.state.customer.order_ids_of(token) == {recovered["order_id"]}
            assert first.state.customer.profile_of(token)["table_id"] == 5
            assert len(first.state.orders.orders()) == 1
        finally:
            first.state.stop()

    def test_下单提交后失败改桌DB重启保留新桌号(self, tmp_path, monkeypatch):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            token = data_of(first, "POST", "/api/customer/session", table_id=3)["customer_token"]
            persist = first.state.recorder.persist_order_with_event
            calls = []

            def commit_then_fail(current, event):
                result = persist(current, event)
                calls.append(event.client_event_id)
                if len(calls) == 1:
                    raise OSError("提交后响应丢失")
                return result

            monkeypatch.setattr(first.state.recorder, "persist_order_with_event",
                                commit_then_fail)
            body = {"customer_token": token, "table_id": 3,
                    "client_event_id": "evt-move-before-db-restart",
                    "items": [{"code": "D-QJRS", "qty": 1}]}
            status, _ = call(first, "POST", "/api/customer/orders", **body)
            assert status == 500
            assert first.state.customer.order_ids_of(token) == set()
            assert first.state.customer.set_table(token, 5)["table_id"] == 5
            order_id = first.state.orders.orders()[0].id
        finally:
            first.state.stop()

        for name in ("runtime_state.json", "runtime_state.tmp",
                     "runtime_orders_archive.jsonl", "runtime_event_seq.wal",
                     "runtime_event_seq.tmp"):
            (tmp_path / "var" / name).unlink(missing_ok=True)
        (tmp_path / "var/customer_journal.jsonl").write_text("", encoding="utf-8")
        second = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            assert second.state.customer.profile_of(token)["table_id"] == 5
            assert second.state.customer.order_ids_of(token) == {order_id}
            assert second.state.orders.order(order_id).table_id == 3
            replayed = data_of(second, "POST", "/api/customer/orders", **body)
            assert replayed["order_id"] == order_id
            assert replayed["table_id"] == 3
            assert second.state.customer.profile_of(token)["table_id"] == 5
        finally:
            second.state.stop()

    def test_下单读桌号后改桌必须等下单完成(self, tmp_path, monkeypatch):
        first = make_server(tmp_path)
        try:
            session = data_of(first, "POST", "/api/customer/session", table_id=3)
            token = session["customer_token"]
            key = first.state.customer._key(token)
            code = data_of(first, "GET", "/api/customer/menu")["dishes"][0]["code"]
            read_table = threading.Event()
            release_place = threading.Event()
            contended = threading.Event()
            sequence = []

            class ObservedRLock:
                def __init__(self):
                    self.lock = threading.RLock()
                    self.owner = None
                    self.depth = 0

                def __enter__(self):
                    ident = threading.get_ident()
                    if self.owner is not None and self.owner != ident:
                        contended.set()
                    self.lock.acquire()
                    if self.depth == 0:
                        self.owner = ident
                    self.depth += 1
                    return self

                def __exit__(self, exc_type, exc, tb):
                    self.depth -= 1
                    if self.depth == 0:
                        self.owner = None
                    self.lock.release()

            first.state.customer._session_locks[key] = ObservedRLock()
            snapshot = first.state.customer._order_snapshot

            def paused_snapshot(table, items):
                sequence.append("place_read")
                read_table.set()
                assert release_place.wait(5)
                return snapshot(table, items)

            place_order = first.state.orders.place_order

            def observed_place(**kwargs):
                result = place_order(**kwargs)
                sequence.append("place_committed")
                return result

            record_table = first.state.orders.record_customer_table

            def observed_table(*args, **kwargs):
                result = record_table(*args, **kwargs)
                sequence.append("table_changed")
                return result

            monkeypatch.setattr(first.state.customer, "_order_snapshot", paused_snapshot)
            monkeypatch.setattr(first.state.orders, "place_order", observed_place)
            monkeypatch.setattr(first.state.orders, "record_customer_table", observed_table)
            placed = []
            errors = []

            def place():
                try:
                    placed.append(first.state.customer.place(
                        token, [{"code": code, "qty": 1}], 3, "race-order"))
                except Exception as exc:  # noqa: BLE001 - 线程断言需要回传
                    errors.append(exc)

            def change_table():
                first.state.customer.set_table(token, 5)

            place_thread = threading.Thread(target=place)
            table_thread = threading.Thread(target=change_table)
            place_thread.start()
            assert read_table.wait(5)
            table_thread.start()
            assert contended.wait(5)
            release_place.set()
            place_thread.join(5)
            table_thread.join(5)
            assert not place_thread.is_alive() and not table_thread.is_alive()
            assert not errors
            assert sequence == ["place_read", "place_committed", "table_changed"]
            assert first.state.orders.order(placed[0]["order_id"]).table_id == 3
            assert first.state.customer.profile_of(token)["table_id"] == 5
        finally:
            first.state.stop()

    def test_DB_only改桌按订单与事件序号排序不受墙钟回拨影响(self, tmp_path):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        session = data_of(first, "POST", "/api/customer/session", table_id=3)
        token = session["customer_token"]
        customer = first.state.customer
        orders = first.state.orders
        key = customer._key(token)
        profile = customer._profiles[key]
        base = orders.now()
        first_order = orders.place_order(
            table_id=3, items=[("D-QJRS", 1)], channel="customer", now=base,
            customer_key=key, customer_ref=profile["customer_ref"])
        customer._orders[key].add(first_order.id)
        orders.record_customer_table(
            first_order.id, table_id=5, customer_ref="T05-TEST", customer_key=key,
            now=base + timedelta(minutes=10))
        second_order = orders.place_order(
            table_id=5, items=[("D-QJRS", 1)], channel="customer",
            now=base + timedelta(minutes=20), customer_key=key, customer_ref="T05-TEST")
        customer._orders[key].add(second_order.id)
        orders.record_customer_table(
            second_order.id, table_id=7, customer_ref="T07-TEST", customer_key=key,
            now=base - timedelta(minutes=5))
        first.state.stop()
        for name in ("runtime_state.json", "runtime_state.tmp",
                     "runtime_orders_archive.jsonl", "runtime_event_seq.wal",
                     "runtime_event_seq.tmp"):
            (tmp_path / "var" / name).unlink(missing_ok=True)
        (tmp_path / "var/customer_journal.jsonl").write_text("", encoding="utf-8")

        second = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            assert second.state.customer.profile_of(token)["table_id"] == 7
            assert second.state.customer.order_ids_of(token) == {first_order.id, second_order.id}
        finally:
            second.state.stop()

    def test_DB_only按最新订单桌号补档案且不被旧订单覆盖(self, tmp_path):
        db_path = tmp_path / "runtime.db"
        first = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        session = data_of(first, "POST", "/api/customer/session", table_id=3)
        token = session["customer_token"]
        first.state.customer._persist_session = lambda key: True
        code = data_of(first, "GET", "/api/customer/menu")["dishes"][0]["code"]
        for table in (3, 5):
            data_of(first, "POST", "/api/customer/table",
                    customer_token=token, table_id=table)
            data_of(first, "POST", "/api/customer/orders", customer_token=token,
                    table_id=table, items=[{"code": code, "qty": 1}])
        first.state.stop()
        for name in ("runtime_state.json", "runtime_state.tmp",
                     "runtime_orders_archive.jsonl", "runtime_event_seq.wal",
                     "runtime_event_seq.tmp"):
            (tmp_path / "var" / name).unlink(missing_ok=True)
        (tmp_path / "var/customer_journal.jsonl").write_text("", encoding="utf-8")

        second = make_server(tmp_path, state=make_state(tmp_path, db_path=db_path))
        try:
            assert second.state.customer.profile_of(token)["table_id"] == 5
            assert second.state.customer.order_ids_of(token) == {1, 2}
        finally:
            second.state.stop()

    def test_散客仍可按需补桌号(self, server):
        token = data_of(server, "POST", "/api/customer/session")["customer_token"]
        order = data_of(server, "POST", "/api/customer/orders",
                        customer_token=token, table_id=3,
                        items=[{"code": "D-QJRS", "qty": 1}])
        assert order["table_id"] == 3

    def test_两桌互相看不见对方的单(self, server):
        """归属隔离是这条通道的安全底线：B 桌查不到 A 桌的任何字段。"""
        token_a = data_of(server, "POST", "/api/customer/session")["customer_token"]
        token_b = data_of(server, "POST", "/api/customer/session")["customer_token"]
        data_of(server, "POST", "/api/customer/orders", customer_token=token_a,
                items=[{"code": "D-QJRS", "qty": 1}])
        mine_b = data_of(server, "GET", "/api/customer/orders",
                         customer_token=token_b)
        assert mine_b["total"] == 0

    def test_空items拒400(self, server):
        token = data_of(server, "POST", "/api/customer/session")["customer_token"]
        status, payload = call(server, "POST", "/api/customer/orders",
                               customer_token=token, items=[])
        assert status == 400

    def test_沽清整单拒绝并列出菜名(self, server, chef):
        """复用 OrderService 的沽清口径：整单 409 + 全部沽清项。"""
        lead = login(server, "lead01")
        data_of(server, "POST", "/api/dishes/1/soldout", session=lead,
                sold_out=True)
        token = data_of(server, "POST", "/api/customer/session")["customer_token"]
        status, payload = call(server, "POST", "/api/customer/orders",
                               customer_token=token,
                               items=[{"code": "D-QJRS", "qty": 1}])
        assert status == 409
        assert "青椒肉丝" in payload.get("detail", "")

    def test_过期批次菜下单被拦截(self, server):
        """菜单隐藏还不够：直接调下单接口也拦，避免绕过菜单买到过期食材。"""
        token = data_of(server, "POST", "/api/customer/session")["customer_token"]
        status, payload = call(server, "POST", "/api/customer/orders",
                               customer_token=token,
                               items=[{"code": "D-SLTD", "qty": 1}])
        assert status == 409
        assert "酸辣土豆丝" in payload.get("detail", "")
        # 确认没有污染归属簿：这单没成，查单应为空
        mine = data_of(server, "GET", "/api/customer/orders", customer_token=token)
        assert mine["total"] == 0

    def test_顾客单对员工可见_同一状态机(self, server, chef):
        """顾客下的单出现在员工 /api/orders 里（来源 miniapp）——
        三端共用一条状态机，不是顾客单单独一套。"""
        token = data_of(server, "POST", "/api/customer/session")["customer_token"]
        order = data_of(server, "POST", "/api/customer/orders",
                        customer_token=token,
                        items=[{"code": "D-QJRS", "qty": 1}])
        staff = data_of(server, "GET", "/api/orders", session=chef)
        assert any(row["order_no"] == order["order_no"] for row in staff["orders"])


# ----------------------------------------------------------------- 催菜
class TestUrge:
    @pytest.fixture()
    def placed(self, server):
        token = data_of(server, "POST", "/api/customer/session")["customer_token"]
        order = data_of(server, "POST", "/api/customer/orders",
                        customer_token=token,
                        items=[{"code": "D-QJRS", "qty": 1}])
        mine = data_of(server, "GET", "/api/customer/orders",
                       customer_token=token)
        item_id = mine["orders"][0]["items"][0]["id"]
        return token, item_id, order

    def test_催菜成功计数_加(self, server, placed):
        token, item_id, _ = placed
        data = data_of(server, "POST",
                       f"/api/customer/orders/items/{item_id}/urge",
                       customer_token=token)
        assert data["urge_count"] == 1

    def test_30秒内二次催菜429(self, server, placed):
        token, item_id, _ = placed
        data_of(server, "POST", f"/api/customer/orders/items/{item_id}/urge",
                customer_token=token)
        status, payload = call(server, "POST",
                               f"/api/customer/orders/items/{item_id}/urge",
                               customer_token=token)
        assert status == 429
        assert "30" in payload.get("detail", "")

    def test_催别人的单404_不泄漏存在性(self, server, placed):
        """A 桌的单，B 桌拿 item_id 直接催：404（而不是 403——403 等于
        告诉陌生人「这单存在但不是你的」）。"""
        token, item_id, _ = placed
        other = data_of(server, "POST", "/api/customer/session")["customer_token"]
        status, _ = call(server, "POST",
                         f"/api/customer/orders/items/{item_id}/urge",
                         customer_token=other)
        assert status == 404

    def test_顾客催菜进审计与事件流(self, server, placed):
        token, item_id, _ = placed
        data_of(server, "POST", f"/api/customer/orders/items/{item_id}/urge",
                customer_token=token)
        rows = server.state.audit.entries()
        assert any(row.action == "customer.order" for row in rows)
        events = server.state.events()
        assert any(row["kind"] == "order" and row.get("urge") == 1
                   for row in events)


# ----------------------------------------------------------------- 通知
class TestNotifications:
    def test_下单催菜产生通知且只给自己(self, server):
        token = data_of(server, "POST", "/api/customer/session")["customer_token"]
        other = data_of(server, "POST", "/api/customer/session")["customer_token"]
        data_of(server, "POST", "/api/customer/orders", customer_token=token,
                items=[{"code": "D-QJRS", "qty": 1}])
        mine = data_of(server, "GET", "/api/customer/notifications",
                       customer_token=token)
        assert mine["total"] >= 1
        assert any("受理" in n["message"] for n in mine["notifications"])
        # 通知也做归属过滤
        theirs = data_of(server, "GET", "/api/customer/notifications",
                         customer_token=other)
        assert theirs["total"] == 0

    def test_since增量拉取(self, server):
        token = data_of(server, "POST", "/api/customer/session")["customer_token"]
        data_of(server, "POST", "/api/customer/orders", customer_token=token,
                items=[{"code": "D-QJRS", "qty": 1}])
        first = data_of(server, "GET", "/api/customer/notifications",
                        customer_token=token)
        last_seq = first["notifications"][-1]["seq"]
        again = data_of(server, "GET", "/api/customer/notifications",
                        customer_token=token, since=last_seq)
        assert again["total"] == 0

    def test_环境报警不进顾客通知(self, server):
        """顾客只关心自己的单；燃气报警/遥测事件一概不给（避免骚扰，
        也避免把后厨内部状态暴露给顾客端）。"""
        token = data_of(server, "POST", "/api/customer/session")["customer_token"]
        server.state.emit("alarm", {"metric": "gas_level", "value": 0.9})
        data = data_of(server, "GET", "/api/customer/notifications",
                       customer_token=token)
        assert all(n["kind"] != "alarm" for n in data["notifications"])


# ----------------------------------------------------------------- 溯源
class TestTrace:
    def test_公开溯源查询含批次供应商与检测(self, server):
        code = "TC-DEMO-0001"   # 种子固定码
        data = data_of(server, "GET", "/api/customer/trace", code=code)
        assert data["code"] == code
        assert data["dish"] == "青椒肉丝"
        assert data["supplier"] == "鲜丰肉联厂"
        assert data["inspection"]
        assert data["qr_url"].endswith(f"code={code}")

    def test_不存在的码404(self, server):
        status, _ = call(server, "GET", "/api/customer/trace",
                         code="TC-NOPE-9999")
        assert status == 404

    def test_空码400(self, server):
        status, _ = call(server, "GET", "/api/customer/trace", code="")
        assert status == 400

    def test_PNG标签字节流(self, tmp_path):
        """server 层专门分支：label.png 返回 PNG 字节（匿名可扫）。
        这条要真 HTTP：`make_server` 不起 serve 线程，这里 start/stop 配对。"""
        import urllib.request

        server = make_server(tmp_path)
        server.start()
        try:
            url = (f"{server.url}/api/customer/trace/label.png"
                   f"?code=TC-DEMO-0001")
            with urllib.request.urlopen(url, timeout=5) as resp:
                raw = resp.read()
                assert resp.headers["Content-Type"] == "image/png"
        finally:
            server.stop()
        assert raw[:4] == b"\x89PNG"
        assert len(raw) > 200

    def test_缺code的PNG端点报错也走JSON(self, tmp_path):
        import json
        import urllib.error
        import urllib.request

        server = make_server(tmp_path)
        server.start()
        try:
            url = f"{server.url}/api/customer/trace/label.png"
            try:
                urllib.request.urlopen(url, timeout=5)
                raise AssertionError("应当 4xx")
            except urllib.error.HTTPError as exc:
                payload = json.loads(exc.read().decode("utf-8"))
                assert exc.code == 400
                assert payload["ok"] is False
        finally:
            server.stop()


# ----------------------------------------------------------------- 边界
class TestBoundary:
    def test_顾客令牌不能进员工接口(self, server):
        """customer_token 不是登录令牌：拿它访问 /api/orders 只会被当
        匿名请求拒掉（401），不存在「顾客令牌碰巧通过」的路径。"""
        token = data_of(server, "POST", "/api/customer/session")["customer_token"]
        status, _ = call(server, "GET", "/api/orders", token=token)
        assert status == 401

    def test_顾客看不到工位人员阈值(self, server):
        for path in ("/api/stations", "/api/staff", "/api/params"):
            status, _ = call(server, "GET", path)
            assert status == 401, path
