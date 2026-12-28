# -*- coding: utf-8 -*-
"""运行时恢复：把业务库里已提交的订单事实按版本并回运行时快照。

从 `api/state.py` 拆出（阶段 2 结构优化）。这个函数原本是 `AppState` 的方法，
但除了两处只读查询（菜品名/单价回填、顾客会话档案）之外不碰任何运行时状态，
因此改成显式传参的纯函数：

- `dish_lookup`：`repo.dish(dish_id)`，查不到由调用方吞掉异常返回 None；
- `profiles`：`customer._profiles`，只读，用于补齐 `customer_ref` / `guest_key`。

**为什么需要它**：运行态快照是可延迟重建的缓存，业务库才是已提交事实源。
两者版本不一致时（快照落后、或库里已有 events 但快照还没合并），必须按订单
`version` 取高者，并按事件流重放订单/子项状态；否则重启后会出现「库里已出餐、
看板还显示在制」，或反过来把已撤销的单重新挂回队列。
"""
from __future__ import annotations

import json
from typing import Any, Callable, Mapping

from ..domain import parse_datetime
from ..process.models import OrderEvent
from ..process.orders import replay_events

__all__ = ["merge_db_order_runtime"]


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
