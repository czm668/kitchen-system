# -*- coding: utf-8 -*-
"""运行时恢复：启动时把运行时状态恢复出来，并与业务库已提交事实对齐。

从 `api/state.py` 拆出（阶段 2 结构优化）。三段恢复流程（高水位对齐、快照/WAL
合并、库事实并回）原本都是 `AppState` 的方法，现在显式接收 `state`：
`AppState._recover_persisted_ids()/_restore_runtime()/_restore_runtime_locked()`
保留同名转发，调用点与锁序零变化。

唯一被改成纯函数的是库事实合并——它除了两处只读查询（菜品名/单价回填、顾客会话
档案）之外不碰任何运行时状态，因此改成显式传参：

- `dish_lookup`：`repo.dish(dish_id)`，查不到由调用方吞掉异常返回 None；
- `profiles`：`customer._profiles`，只读，用于补齐 `customer_ref` / `guest_key`。

**为什么需要它**：运行态快照是可延迟重建的缓存，业务库才是已提交事实源。
两者版本不一致时（快照落后、或库里已有 events 但快照还没合并），必须按订单
`version` 取高者，并按事件流重放订单/子项状态；否则重启后会出现「库里已出餐、
看板还显示在制」，或反过来把已撤销的单重新挂回队列。
"""
from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any, Callable, Mapping

from ..domain import parse_datetime
from ..process.models import OrderEvent
from ..process.orders import replay_events

if TYPE_CHECKING:  # 只用于类型标注，避免与 state 模块循环导入
    from .state import AppState

log = logging.getLogger("kitchen.api.runtime_restore")

__all__ = [
    "merge_db_order_runtime",
    "recover_persisted_ids",
    "restore_runtime",
    "restore_runtime_locked",
]


def merge_db_order_runtime(
    database: dict,
    snapshot: dict,
    *,
    dish_lookup: Callable[[Any], Any] | None = None,
    profiles: Mapping[str, dict] | None = None,
) -> dict:
    """数据库是已提交事实源；按版本合并，并按事件流重放订单/子项状态。"""
    profile_map = profiles if profiles is not None else {}
    data = dict(snapshot)
    payload = snapshot.get("orders") or {}
    current = {int(row["id"]): row for row in payload.get("orders") or []}
    events_by_order: dict[int, list[dict]] = {}
    for event in payload.get("events") or []:
        events_by_order.setdefault(int(event["order_id"]), []).append(event)
    db_orders = {int(row["id"]): row for row in database.get("orders") or []}
    db_events: dict[int, list[dict]] = {}
    placements: dict[int, dict] = {}
    for event in database.get("events") or []:
        order_id = int(event["order_id"])
        db_events.setdefault(order_id, []).append(event)
        if (event.get("detail") or {}).get("action") == "place":
            placements[order_id] = event["detail"]
    db_idem = {
        (str(row.get("channel") or ""), str(row.get("event_id") or "")): row
        for row in database.get("idem") or []
    }
    snapshot_idem = {
        (str(row.get("channel") or ""), str(row.get("event_id") or "")): row
        for row in payload.get("idem") or []
    }
    tentative_keys = {key for key, row in snapshot_idem.items()
                      if row.get("committed", True) is False}
    db_event_keys = {
        (str(event.get("channel") or "tft"), str(event.get("client_event_id") or ""))
        for event in database.get("events") or [] if event.get("client_event_id")
    }
    selected_db: set[int] = set()
    for order_id, row in db_orders.items():
        old = current.get(order_id)
        if old is not None and int(old.get("version") or 0) > int(row.get("version") or 0):
            continue
        placement = placements.get(order_id) or {}
        snapshots = {int(item["id"]): item for item in placement.get("item_snapshots") or []}
        events = [OrderEvent(
            order_id=order_id,
            from_state=str(event.get("from_state") or ""),
            to_state=str(event.get("to_state") or ""),
            ts=parse_datetime(event.get("ts")),
            actor=str(event.get("actor") or ""),
            channel=str(event.get("channel") or "tft"),
            client_event_id=event.get("client_event_id"),
            detail=dict(event.get("detail") or {}),
        ) for event in db_events.get(order_id, [])]
        replayed = replay_events(events)
        if events:
            row["state"] = replayed["state"].value
            row["version"] = max(int(row.get("version") or 0), len(events))
        for item in row.get("items") or []:
            item_state = replayed["items"].get(int(item["id"]))
            if item_state is not None:
                item["state"] = item_state.value
            if int(item["id"]) in replayed["stations"]:
                item["station_id"] = replayed["stations"][int(item["id"])]
            saved = snapshots.get(int(item["id"]), {})
            try:
                dish = dish_lookup(int(item["dish_id"])) if dish_lookup else None
            except Exception:
                dish = None
            item.setdefault("dish_name", saved.get("dish_name") or getattr(dish, "name", ""))
            item.setdefault("recipe_id", saved.get("recipe_id"))
            item.setdefault("unit_price", saved.get("unit_price", getattr(dish, "price", 0.0)))
            item.setdefault("note", "")
        profile = profile_map.get(str(placement.get("customer_key") or "")) or {}
        if row.get("customer_ref") is None:
            row["customer_ref"] = placement.get("customer_ref") or profile.get("customer_ref")
        if row.get("guest_key") is None:
            row["guest_key"] = placement.get("guest_key") or profile.get("guest_key")
        if old is not None:
            for key in ("customer_ref", "guest_key"):
                if row.get(key) is None:
                    row[key] = old.get(key)
        current[order_id] = row
        selected_db.add(order_id)
        if int(row.get("version") or 0) >= int((old or {}).get("version") or 0):
            merged_events = list(db_events.get(order_id, []))
            db_event_by_key = {
                (str(event.get("channel") or "tft"),
                 str(event.get("client_event_id") or "")): event
                for event in merged_events if event.get("client_event_id")
            }
            snapshot_events = events_by_order.get(order_id, [])

            def event_signature(row: dict) -> tuple:
                detail = dict(row.get("detail") or {})
                detail.pop("_event_seq", None)
                return (
                    int(row["order_id"]), str(row.get("from_state") or ""),
                    str(row.get("to_state") or ""), str(row.get("actor") or ""),
                    str(row.get("channel") or "tft"),
                    str(row.get("client_event_id") or ""),
                    parse_datetime(row.get("ts")).replace(microsecond=0),
                    json.dumps(detail, ensure_ascii=False, sort_keys=True, default=str),
                )

            db_matches: dict[int, dict] = {}
            matched_db_ids: set[int] = set()
            for snapshot_index, snapshot_event in enumerate(snapshot_events):
                key = (str(snapshot_event.get("channel") or "tft"),
                       str(snapshot_event.get("client_event_id") or ""))
                matched = db_event_by_key.get(key) if snapshot_event.get("client_event_id") else None
                if matched is None:
                    signature = event_signature(snapshot_event)
                    matched = next((row for row in merged_events
                                    if id(row) not in matched_db_ids
                                    and event_signature(row) == signature), None)
                if matched is not None:
                    db_matches[snapshot_index] = matched
                    matched_db_ids.add(id(matched))
            snapshot_to_merged = dict(db_matches)

            for index, event in enumerate(snapshot_events):
                key = (str(event.get("channel") or "tft"),
                       str(event.get("client_event_id") or ""))
                if (not event.get("client_event_id") or key not in tentative_keys
                        or key in db_event_keys):
                    continue
                sequence = (event.get("detail") or {}).get("_event_seq")
                position = None
                if sequence is not None:
                    position = next((
                        index for index, existing in enumerate(merged_events)
                        if (existing.get("detail") or {}).get("_event_seq") is not None
                        and int((existing.get("detail") or {})["_event_seq"]) > int(sequence)
                    ), None)
                if position is None:
                    later = next((db_matches[later_index]
                                  for later_index in range(index + 1, len(snapshot_events))
                                  if later_index in db_matches), None)
                    previous = next((snapshot_to_merged[previous_index]
                                     for previous_index in range(index - 1, -1, -1)
                                     if previous_index in snapshot_to_merged), None)
                    if later is not None:
                        position = next(i for i, row in enumerate(merged_events) if row is later)
                    else:
                        event_time = parse_datetime(event.get("ts")).replace(microsecond=0)
                        position = next((
                            i for i, row in enumerate(merged_events)
                            if parse_datetime(row.get("ts")).replace(microsecond=0) >= event_time
                        ), len(merged_events))
                        if previous is not None:
                            previous_position = next(
                                i for i, row in enumerate(merged_events) if row is previous)
                            position = max(position, previous_position + 1)
                merged_events.insert(position, event)
                snapshot_to_merged[index] = event
            events_by_order[order_id] = merged_events
            if len(merged_events) != len(db_events.get(order_id, [])):
                replayed = replay_events([
                    OrderEvent(
                        order_id=order_id, from_state=str(event.get("from_state") or ""),
                        to_state=str(event.get("to_state") or ""),
                        ts=parse_datetime(event.get("ts")),
                        actor=str(event.get("actor") or ""),
                        channel=str(event.get("channel") or "tft"),
                        client_event_id=event.get("client_event_id"),
                        detail=dict(event.get("detail") or {}),
                    ) for event in merged_events
                ])
                row["state"] = replayed["state"].value
                row["version"] = max(int(row.get("version") or 0), len(merged_events))
                for item in row.get("items") or []:
                    item_state = replayed["items"].get(int(item["id"]))
                    if item_state is not None:
                        item["state"] = item_state.value
                    if int(item["id"]) in replayed["stations"]:
                        item["station_id"] = replayed["stations"][int(item["id"])]
    merged_idem = {key: row for key, row in snapshot_idem.items()
                   if int(row["order_id"]) not in selected_db or key in tentative_keys}
    merged_idem.update(db_idem)
    data["orders"] = {
        **payload,
        "orders": [current[key] for key in sorted(current)],
        "events": [event for key in sorted(events_by_order) for event in events_by_order[key]],
        "idem": list(merged_idem.values()),
    }
    data["orders"]["next_order"] = max(int(payload.get("next_order") or 0),
                                       int(database.get("next_order") or 0))
    data["orders"]["next_item"] = max(int(payload.get("next_item") or 0),
                                      int(database.get("next_item") or 0))
    data["next_order"] = data["orders"]["next_order"]
    data["next_item"] = data["orders"]["next_item"]
    return data


def recover_persisted_ids(state: AppState) -> None:
    """Align all producers before the server starts accepting requests."""
    if state.recorder is None:
        state.rule_tickets.recover_high_water(
            row.order_no for row in state.rule_tickets.tickets())
        state.health.recover_high_water(
            f"WO-SF-{row.id:04d}" for row in state.health.tickets())
        state.disinfection.recover_high_water(
            row.order_no for row in state.disinfection.tickets)
        state.retention.recover_high_water(
            row.order_no for row in state.retention.tasks)
        return
    try:
        with state.recorder._lock:
            row = state.recorder.conn.query(
                "SELECT COALESCE(MAX(id), 0) FROM station_occupancy", [])[0]
        state.board.recover_high_water(int(row[0] or 0))
    except Exception as exc:
        raise RuntimeError("工位占用 ID 高水位恢复失败，拒绝启动") from exc
    try:
        order_id, item_id = state.recorder.order_id_bounds()
        state.orders.align_ids(order_id, item_id)
    except Exception as exc:
        raise RuntimeError("订单 ID 高水位恢复失败，拒绝启动") from exc
    state.rule_tickets.recover_high_water()
    state.health.recover_high_water()
    state.disinfection.recover_high_water()
    state.retention.recover_high_water()

def restore_runtime(state: AppState) -> None:
    # 与所有运行时写路径保持一致：先订单状态锁，再运行时锁。
    with state.orders.state_lock, state._runtime_lock:
        state._restore_runtime_locked()

def restore_runtime_locked(state: AppState) -> None:
    if state._runtime_path is None and state.recorder is None:
        return
    snapshot_exists = bool(state._runtime_path and state._runtime_path.exists())
    archive_exists = bool(state._runtime_archive_path and state._runtime_archive_path.exists())
    cursor_exists = bool(state._event_seq_path and state._event_seq_path.exists())
    journal_exists = bool(
        state._interlock_journal_path and state._interlock_journal_path.exists())
    if (not snapshot_exists and not archive_exists and not cursor_exists
            and not journal_exists and state.recorder is None):
        return
    replayed = 0
    try:
        archived = state._load_runtime_archive()
        snapshot = (json.loads(state._runtime_path.read_text(encoding="utf-8"))
                    if snapshot_exists else {})
        data = state._merge_runtime_sources(archived, snapshot)
        if state.recorder is not None:
            data = state._merge_db_order_runtime(state.recorder.order_runtime(), data)
        cursor_seq = state._load_event_seq()
        state._restoring_runtime = True
        state.orders.restore_runtime(data.get("orders") or {})
        state.controller.restore_runtime(data.get("interlocks") or {})
        replayed = state.controller.replay_trip_intents()
        state._restore_rules_latch_locked()
        state.cooking.restore_runtime(data.get("cooking") or [])
        state.board.restore_runtime(data.get("occupancy") or [])
        state._event_seq = max(
            state._event_seq, int(data.get("event_seq") or 0), cursor_seq)
        for row in data.get("customers") or []:
            key = str(row.get("token_sha256") or "")
            if len(key) == 64:
                state.customer._orders[key] = {
                    int(order_id) for order_id in row.get("orders") or []
                    if int(order_id) in state.orders._orders
                }
        restored_profiles: dict[str, tuple[tuple, dict[str, Any]]] = {}
        for order in sorted(state.orders.orders(), key=lambda row: row.id):
            for event in state.orders.events(order.id):
                detail = event.detail
                customer_key = str(detail.get("customer_key") or "")
                if len(customer_key) != 64:
                    continue
                state.customer._orders.setdefault(customer_key, set()).add(order.id)
                action = detail.get("action")
                if action not in {"place", "customer_table"}:
                    continue
                profile = {
                    "table_id": (detail.get("table_id") if action == "customer_table"
                                 else order.table_id),
                    "customer_ref": detail.get("customer_ref"),
                    "guest_key": detail.get("guest_key"),
                }
                rank = (order.id, int(detail.get("_event_seq") or 0))
                previous = restored_profiles.get(customer_key)
                if previous is None or rank >= previous[0]:
                    restored_profiles[customer_key] = (rank, profile)
        for customer_key, (_, profile) in restored_profiles.items():
            # 有订单后，改桌与下单都先写 DB；DB 会话事实必须覆盖可能更旧的 journal。
            state.customer._profiles[customer_key] = profile
        log.info("运行态恢复：%d 单 / %d 道在制工序 / 事件游标 %d",
                 len(state.orders.orders()), len(state.cooking.export_runtime()), state._event_seq)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        log.error("运行态恢复失败，拒绝按不完整状态启动：%s", exc)
        raise
    finally:
        state._restoring_runtime = False
    if replayed:
        # WAL 已回放但快照仍是旧 revision；立即收口，避免下次重启重复回放。
        state._persist_runtime(sync=True)
