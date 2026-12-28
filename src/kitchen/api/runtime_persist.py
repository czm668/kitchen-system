# -*- coding: utf-8 -*-
"""运行时持久化：快照延迟刷盘、订单归档收口、事件游标与事件流。

从 `api/state.py` 拆出（阶段 2 结构优化）。函数都显式接收 `state`，语句与
加锁顺序逐行照搬；`AppState._persist_runtime()/emit()/events()` 等保留同名
转发，调用点零变化。

## 锁序（改动必须保持）

所有写路径统一 **先 `orders.state_lock`，再 `_runtime_lock`**。反过来会在
「提交订单」与「刷快照」并发时自锁；只有一把锁的地方也要按这个顺序取。

## 三条落盘纪律

1. 事件游标先落盘再曝光（`persist_event_seq`），断电后序号不回退、不复用；
2. 订单归档先序列化后追加，短写即失败，失败截回追加前长度；
3. 快照写入走 `临时文件 + fsync + os.replace`，失败保留旧快照并保留 dirty
   待下一轮重试——半份快照比旧快照更危险。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

from ..process.journal import append_journal
from .runtime_archive import append_records

if TYPE_CHECKING:  # 只用于类型标注，避免与 state 模块循环导入
    from .state import AppState

log = logging.getLogger("kitchen.api.runtime_persist")

__all__ = [
    "archive_closed_orders",
    "emit",
    "emit_event",
    "events",
    "flush_runtime",
    "flush_runtime_locked",
    "journal_config",
    "load_event_seq",
    "persist_event_seq",
    "persist_order",
    "persist_runtime",
    "schedule_runtime_flush",
]


def persist_runtime(state: AppState, *, sync: bool = False) -> None:
    """Coalesce telemetry/event snapshots; order commits and stop stay synchronous."""
    with state.orders.state_lock, state._runtime_lock:
        if state._runtime_path is None or state._restoring_runtime:
            return
        state._runtime_dirty = True
        if not sync:
            state._schedule_runtime_flush()
            return
        state._flush_runtime_locked()

def schedule_runtime_flush(state: AppState) -> None:
    if state._runtime_timer is not None or state._runtime_stopped:
        return
    state._runtime_timer = threading.Timer(
        state._runtime_flush_interval, state._flush_runtime)
    state._runtime_timer.daemon = True
    state._runtime_timer.start()

def flush_runtime(state: AppState) -> None:
    with state.orders.state_lock, state._runtime_lock:
        state._runtime_timer = None
        if state._runtime_path is None or state._restoring_runtime:
            return
        try:
            state._flush_runtime_locked()
        except Exception:
            # Timer 线程不能因一次磁盘故障静默死亡；dirty 保留待下轮重试。
            log.warning("运行态延迟刷盘失败", exc_info=True)

def flush_runtime_locked(state: AppState) -> None:
    if not state._runtime_dirty:
        return
    all_orders = state.orders.orders()
    if state._runtime_archive_path is not None:
        closing_ids = {
            order.id for order in all_orders
            if order.state.value in {"served", "cancelled"}
            and order.id not in state._archived_order_ids
        }
        changed_archived_ids = state._archived_orders_dirty & {
            order.id for order in all_orders
        }
        archive_ids = closing_ids | changed_archived_ids
        if archive_ids:
            state._archive_closed_orders(state.orders.export_runtime(archive_ids))
            state._archived_orders_dirty.difference_update(changed_archived_ids)
    active_ids = {
        order.id for order in all_orders
        if order.id not in state._archived_order_ids
    }
    orders_runtime = state.orders.export_runtime(active_ids)
    data = {
        "event_seq": state._event_seq,
        "orders": orders_runtime,
        "cooking": state.cooking.export_runtime(),
        "occupancy": state.board.export_runtime(),
        "interlocks": state.controller.export_runtime(),
        "customers": [
            {"token_sha256": key, "orders": sorted(order_ids)}
            for key, order_ids in state.customer._orders.items()
        ],
    }
    temporary = state._runtime_path.with_suffix(".tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, default=str)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(state._runtime_path)
        state._fsync_directory(state._runtime_path.parent)
    except Exception:
        state._runtime_dirty = True
        log.warning("运行态快照写入失败（保留旧快照）", exc_info=True)
        raise
    # 规则闩锁跟随运行态刷盘节奏落盘：只在闩锁真正变化时写（引擎脏标记），
    # 否则互锁快照里的规则源会在重启后变成孤儿（见 _reconcile_rule_sources_locked）。
    if state._rules_latch_path is not None:
        try:
            state.runtime.engine.persist_if_dirty(str(state._rules_latch_path))
        except Exception:  # noqa: BLE001 - 闩锁落盘失败不拖垮运行态刷盘
            log.warning("规则闩锁状态落盘失败（下轮刷盘重试）", exc_info=True)
    state._runtime_dirty = False

def archive_closed_orders(state: AppState, orders_runtime: dict) -> None:
    """已完成订单移到追加式归档，主快照不再随历史体积增长。"""
    if state._runtime_archive_path is None:
        return
    closed = [row for row in orders_runtime.get("orders", [])
              if str(row.get("state")) in {"served", "cancelled"}]
    if not closed:
        return
    closed_ids = {int(row["id"]) for row in closed}
    records = [{
        "order": row,
        "event_seq": state._event_seq,
        "events": [event for event in orders_runtime.get("events", [])
                   if int(event["order_id"]) == int(row["id"])],
        "idem": [item for item in orders_runtime.get("idem", [])
                 if int(item["order_id"]) == int(row["id"])],
    } for row in closed]
    state._runtime_archive_path.parent.mkdir(parents=True, exist_ok=True)
    append_records(state._runtime_archive_path, records)
    state._archived_order_ids.update(closed_ids)
    for order_id in closed_ids:
        state._archived_order_revisions[order_id] = (
            state._archived_order_revisions.get(order_id, 0) + 1)


def load_event_seq(state: AppState) -> int:
    if state._event_seq_path is None or not state._event_seq_path.exists():
        return 0
    value = int(state._event_seq_path.read_text(encoding="utf-8").strip())
    if value < 0:
        raise ValueError("事件游标不能为负数")
    return value

def emit_event(state: AppState, kind: str, body: dict[str, Any]) -> dict[str, Any]:
    with state.orders.state_lock, state._runtime_lock:
        next_seq = state._event_seq + 1
        state._persist_event_seq(next_seq)
        state._event_seq = next_seq
        row = {
            "seq": state._event_seq,
            "kind": kind,
            "ts": round(state.wall_epoch(), 3),
            "time": state.to_datetime().strftime("%H:%M:%S"),
            **body,
        }
        state._events.append(row)
        state._persist_runtime()
    if state.recorder is not None:
        state.recorder.record_event(kind, row, state.to_datetime())
    return row

def emit(state: AppState, kind: str, body: Mapping[str, Any] | None = None,
         **extra: Any) -> dict[str, Any]:
    """给写接口用：业务事件也走同一条流，前端只订阅一个端点。

    同时接受「一个字典」和「关键字」两种写法：调用方有的地方手里已经有
    现成的 payload，非要它再拆成 kwargs 只是多一次手抄。
    """
    merged = dict(body or {})
    merged.update(extra)
    return state._emit(kind, merged)

def persist_order(state: AppState, order: Any, event: Any) -> None:
    """原子提交订单与事件；运行态 JSON 只是可延迟重建的缓存。"""
    if state.recorder is None:
        if order.id in state._archived_order_ids:
            state._archived_orders_dirty.add(order.id)
        archive_revision = state._archived_order_revisions.get(order.id, 0)
        try:
            state._persist_runtime(sync=True)
        except Exception:
            if state._archived_order_revisions.get(order.id, 0) == archive_revision:
                raise
            log.exception("订单归档已提交，但运行态快照写入失败（保留待重试）")
        return
    if not state.recorder.persist_order_with_event(order, event):
        raise OSError("订单与事件提交落库失败")
    if order.id in state._archived_order_ids:
        state._archived_orders_dirty.add(order.id)
    try:
        state._persist_runtime(sync=True)
    except Exception:
        # 数据库已提交：再抛错会让幂等重试重复插入事件。保留 dirty，由后续
        # 定时刷盘或 stop() 重试，不能把已提交事务伪装成失败。
        log.exception("订单已落库，但运行态快照写入失败（保留待重试）")

def journal_config(state: AppState, record: dict[str, Any]) -> bool:
    """配置写操作落盘（跨重启重放）。写失败返回 False，由调用方提示。"""
    return append_journal(state._journal_path, record)

def events(state: AppState, since: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
    """无游标取最近 N 条；有游标按 seq 升序取首批，避免积压跳号。"""
    with state._lock:
        if since is None:
            rows = list(state._events)
            return rows[-limit:] if limit > 0 else rows
        rows = [row for row in state._events if row["seq"] > int(since)]
        return rows[:limit] if limit > 0 else rows
