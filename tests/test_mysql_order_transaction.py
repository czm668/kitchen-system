# -*- coding: utf-8 -*-
"""MySQL 订单事务回归：用内存 fake-MySQL 验证读取不会提前撤销未提交写入。"""
from __future__ import annotations

import re
import sqlite3
import threading
from dataclasses import replace
from datetime import datetime

import pytest

from kitchen.process.models import Order, OrderEvent, OrderItem, OrderState
from kitchen.process.orders import OrderIdempotencyConflict
from kitchen.storage.backend import RuntimeDB
from kitchen.storage.business import BusinessRecorderMixin

TS = datetime(2026, 11, 15, 11, 30, 0)


# ---------------------------------------------------------------- fake MySQL
# 用 SQLite 保存确定性数据并模拟 autocommit=False 的 commit/rollback；游标只负责
# 把 RuntimeDB 生成的 MySQL 占位符与 UPSERT/IGNORE 语法翻译成 SQLite 等价语句。
_UPSERT = re.compile(
    r"^INSERT INTO (?P<table>`[^`]+`) \((?P<columns>.*?)\) "
    r"VALUES \((?P<values>.*?)\) AS new ON DUPLICATE KEY UPDATE "
    r"(?P<updates>.*)$",
    re.DOTALL | re.IGNORECASE,
)


def _mysql_sql_to_sqlite(sql: str) -> str:
    sql = re.sub(r"%s", "?", sql)
    if re.match(r"^INSERT IGNORE\b", sql, re.IGNORECASE):
        return re.sub(r"^INSERT IGNORE\b", "INSERT OR IGNORE", sql,
                      count=1, flags=re.IGNORECASE)
    match = _UPSERT.match(sql)
    if match is None:
        return sql
    pairs = re.findall(r"`([^`]+)`\s*=\s*new\.`([^`]+)`", match["updates"])
    if not pairs:  # fake 只支持本回归用到的 MySQL 行别名 UPSERT
        raise AssertionError(f"无法翻译 UPSERT: {sql}")
    conflict = pairs[0][0]
    sets = ", ".join(f"`{left}` = excluded.`{right}`" for left, right in pairs)
    return (
        f"INSERT INTO {match['table']} ({match['columns']}) "
        f"VALUES ({match['values']}) ON CONFLICT (`{conflict}`) "
        f"DO UPDATE SET {sets}"
    )


class _FakeMySQLCursor:
    def __init__(self, raw: "_FakeMySQL") -> None:
        self.raw = raw
        self.cursor = raw.connection.cursor()

    def execute(self, sql: str, args=()) -> None:
        self.cursor.execute(_mysql_sql_to_sqlite(sql), args)

    def executemany(self, sql: str, rows) -> None:
        self.cursor.executemany(_mysql_sql_to_sqlite(sql), list(rows))

    def fetchall(self):
        return self.cursor.fetchall()

    def close(self) -> None:
        self.cursor.close()


class _FakeMySQL:
    def __init__(self) -> None:
        self.connection = sqlite3.connect(":memory:")
        self.connection.executescript("""
            CREATE TABLE tx_values (id INTEGER PRIMARY KEY, value INTEGER NOT NULL);
            INSERT INTO tx_values (id, value) VALUES (1, 10);
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                order_no TEXT NOT NULL,
                table_id INTEGER,
                source TEXT NOT NULL,
                state TEXT NOT NULL,
                version INTEGER NOT NULL,
                promised_at TEXT,
                created_at TEXT,
                updated_at TEXT
            );
            CREATE TABLE order_items (
                id INTEGER PRIMARY KEY,
                order_id INTEGER NOT NULL,
                dish_id INTEGER NOT NULL,
                qty INTEGER NOT NULL,
                state TEXT NOT NULL,
                urge_count INTEGER NOT NULL,
                station_id INTEGER,
                note TEXT,
                created_at TEXT
            );
            CREATE TABLE order_events (
                id INTEGER PRIMARY KEY,
                order_id INTEGER NOT NULL,
                from_state TEXT,
                to_state TEXT NOT NULL,
                actor TEXT,
                channel TEXT,
                client_event_id TEXT,
                detail TEXT,
                ts TEXT NOT NULL,
                UNIQUE (channel, client_event_id)
            );
        """)
        self.connection.commit()
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self) -> _FakeMySQLCursor:
        return _FakeMySQLCursor(self)

    def commit(self) -> None:
        self.connection.commit()
        self.commits += 1

    def rollback(self) -> None:
        self.connection.rollback()
        self.rollbacks += 1

    def close(self) -> None:
        self.connection.close()
        self.closed = True


def _mysql_db() -> tuple[_FakeMySQL, RuntimeDB]:
    raw = _FakeMySQL()
    return raw, RuntimeDB(
        raw, dialect="mysql", display="fake-mysql", errors=(sqlite3.Error,),
    )


class _OrderRecorder(BusinessRecorderMixin):
    def __init__(self) -> None:
        self.raw = _FakeMySQL()
        self.conn = RuntimeDB(
            self.raw, dialect="mysql", display="fake-mysql",
            errors=(sqlite3.Error,),
        )
        self._lock = threading.Lock()
        self.write_failures = 0
        self.business_writes = 0


def _order() -> Order:
    return Order(
        id=7, order_no="MYSQL-7", source="web", state=OrderState.CREATED,
        version=0, created_at=TS, updated_at=TS,
        items=[OrderItem(id=17, order_id=7, dish_id=11, qty=1)],
    )


def _event() -> OrderEvent:
    return OrderEvent(
        order_id=7, from_state="", to_state="created", ts=TS,
        actor="cashier", channel="web", client_event_id="evt-mysql-1",
        detail={"request_snapshot": {"dish_id": 11, "qty": 1}},
    )


# ---------------------------------------------------------------- 后端事务原语
def test_mysql_transaction_query_keeps_update_insert_visible_until_commit():
    raw, db = _mysql_db()
    with db.transaction():
        db.execute("UPDATE tx_values SET value = ? WHERE id = ?", (11, 1))
        db.execute("INSERT INTO tx_values (id, value) VALUES (?, ?)", (2, 20))
        assert db.query_in_transaction(
            "SELECT id, value FROM tx_values ORDER BY id"
        ) == [(1, 11), (2, 20)]
        assert raw.commits == 0 and raw.rollbacks == 0

    assert raw.commits == 1 and raw.rollbacks == 0
    assert db.query("SELECT id, value FROM tx_values ORDER BY id") == [
        (1, 11), (2, 20),
    ]


def test_mysql_standalone_query_still_rolls_back_pending_writes():
    raw, db = _mysql_db()
    db.execute("INSERT INTO tx_values (id, value) VALUES (?, ?)", (2, 20))
    assert db.query("SELECT value FROM tx_values WHERE id = ?", (2,)) == [(20,)]
    assert raw.commits == 0 and raw.rollbacks == 1
    # 独立 SELECT 的收尾回滚仍丢弃调用方尚未提交的写入。
    assert db.query("SELECT value FROM tx_values WHERE id = ?", (2,)) == []
    assert db.query("SELECT value FROM tx_values WHERE id = ?", (1,)) == [(10,)]


# ---------------------------------------------------------------- 订单 + 事件
def test_mysql_order_upsert_and_event_insert_survive_idempotency_read():
    rec = _OrderRecorder()
    assert rec.persist_order_with_event(_order(), _event()) is True
    assert rec.raw.commits == 1 and rec.raw.rollbacks == 0
    assert rec.conn.query(
        "SELECT state, version FROM orders WHERE id = ?", (7,)
    ) == [("created", 0)]
    assert rec.conn.query(
        "SELECT dish_id, qty FROM order_items WHERE order_id = ?", (7,)
    ) == [(11, 1)]
    assert rec.conn.query(
        "SELECT client_event_id FROM order_events WHERE order_id = ?", (7,)
    ) == [("evt-mysql-1",)]


def test_mysql_same_event_retry_is_idempotent_and_commits_order_update():
    rec = _OrderRecorder()
    order, event = _order(), _event()
    assert rec.persist_order_with_event(order, event) is True
    commits, rollbacks = rec.raw.commits, rec.raw.rollbacks

    updated = replace(order, state=OrderState.QUEUED, version=1)
    assert rec.persist_order_with_event(updated, event) is True
    assert rec.raw.commits == commits + 1
    assert rec.raw.rollbacks == rollbacks
    assert rec.conn.query(
        "SELECT state, version FROM orders WHERE id = ?", (7,)
    ) == [("queued", 1)]
    assert rec.conn.query("SELECT COUNT(*) FROM order_events") == [(1,)]


def test_mysql_conflicting_event_rolls_back_order_update_and_keeps_original():
    rec = _OrderRecorder()
    order, event = _order(), _event()
    assert rec.persist_order_with_event(order, event) is True
    commits, rollbacks = rec.raw.commits, rec.raw.rollbacks

    updated = replace(order, state=OrderState.QUEUED, version=1)
    conflicting = replace(event, detail={"request_snapshot": {"dish_id": 11, "qty": 2}})
    with pytest.raises(OrderIdempotencyConflict, match="不同事件"):
        rec.persist_order_with_event(updated, conflicting)

    assert rec.raw.commits == commits
    assert rec.raw.rollbacks == rollbacks + 1
    assert rec.conn.query(
        "SELECT state, version FROM orders WHERE id = ?", (7,)
    ) == [("created", 0)]
    assert rec.conn.query("SELECT COUNT(*) FROM order_events") == [(1,)]
    assert rec.conn.query(
        "SELECT detail FROM order_events WHERE channel = ? AND client_event_id = ?",
        ("web", "evt-mysql-1"),
    ) == [('{"request_snapshot": {"dish_id": 11, "qty": 1}}',)]
