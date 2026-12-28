# -*- coding: utf-8 -*-
"""运行时归档：已完成订单的追加式 JSONL 归档，以及与快照的版本合并。

从 `api/state.py` 拆出（阶段 2 结构优化）：这里只做**文件 IO 与纯数据合并**，
不持有任何运行时状态。`AppState` 保留同名 `_xxx` 方法转发，调用点、加锁顺序
与初始化次序零变化。

## 为什么归档要单独一个文件

已完成订单（served/cancelled）留在主快照里，快照会随营业时长线性增长：跑一天
几千单，重启时要解析几十 MB JSON，且每次延迟刷盘都要整份重写。改成追加式
JSONL 后，历史只写一次，主快照只装「还在流转的单」，体积与在制单量相关而
不是与总单量相关。

## 三条不能省的落盘纪律

1. **先序列化再追加**：第 N 条 JSON 序列化失败时，前 N-1 条不能已经进文件，
   否则就是「半次提交」；
2. **短写即失败**：`write()` 返回值小于 payload 长度说明磁盘满了，必须当错误；
3. **失败回滚到追加前长度**：`flush`/`fsync` 失败时把文件截回 `prior_length`，
   并有目录 fsync，避免崩溃后留下撕裂的尾部——尾部撕裂由
   `repair_archive_tail` 兜底，但能当场修就不要留给下次启动。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from ..domain import parse_datetime

log = logging.getLogger("kitchen.api.runtime_archive")

__all__ = [
    "append_records",
    "fsync_directory",
    "load_archive",
    "merge_sources",
    "parse_archive_line",
    "repair_archive_tail",
    "truncate_archive",
]


def fsync_directory(path: Path) -> None:
    """目录项落盘；Windows 不支持对目录 open，直接跳过。"""
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def parse_archive_line(line: str) -> tuple[int, dict[str, Any]]:
    """解析一条完整归档记录，校验后续合并代码依赖的字段。"""
    row = json.loads(line)
    if not isinstance(row, dict):
        raise TypeError("归档行不是对象")
    order = row["order"]
    if not isinstance(order, dict):
        raise TypeError("归档 order 不是对象")

    def exact_int(value: Any, field: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"归档 {field} 必须是整数")
        return value

    order_id = exact_int(order["id"], "order.id")
    events = row.get("events", [])
    idem = row.get("idem", [])
    if not isinstance(events, list) or not isinstance(idem, list):
        raise TypeError("归档 events/idem 必须是数组")
    for event in events:
        if not isinstance(event, dict):
            raise TypeError("归档 events 必须逐项为对象")
        if exact_int(event["order_id"], "event.order_id") != order_id:
            raise ValueError("归档 event 的 order_id 与父订单不一致")
        if not isinstance(event["from_state"], str) or not event["from_state"].strip():
            raise ValueError("归档 event 缺少 from_state")
        if not isinstance(event["to_state"], str) or not event["to_state"].strip():
            raise ValueError("归档 event 缺少 to_state")
        parse_datetime(str(event["ts"]))
        detail = event.get("detail")
        if detail is not None and not isinstance(detail, dict):
            raise TypeError("归档 event 的 detail 必须是对象")
        if isinstance(detail, dict):
            for field in ("_event_seq", "item_id", "station_id", "urge_count"):
                if field in detail and detail[field] is not None:
                    exact_int(detail[field], f"event.detail.{field}")
    for item in idem:
        if not isinstance(item, dict):
            raise TypeError("归档 idem 必须逐项为对象")
        if exact_int(item["order_id"], "idem.order_id") != order_id:
            raise ValueError("归档 idem 的 order_id 与父订单不一致")
        if not isinstance(item.get("channel"), str) or not item["channel"].strip():
            raise ValueError("归档 idem 缺少 channel")
        if not isinstance(item.get("event_id"), str) or not item["event_id"].strip():
            raise ValueError("归档 idem 缺少 event_id")
        if "committed" in item and not isinstance(item["committed"], bool):
            raise TypeError("归档 idem 的 committed 必须是布尔值")
    event_seq = exact_int(row.get("event_seq", 0), "event_seq")
    if event_seq < 0:
        raise ValueError("归档 event_seq 不能为负数")
    return order_id, {
        "order": order, "events": events, "idem": idem, "event_seq": event_seq,
    }


def load_archive(path: Path | None) -> tuple[dict[str, Any], set[int]]:
    """读取追加式已完成订单归档；无换行结尾的崩溃残留不算已提交记录。

    返回 `(合并用载荷, 已归档订单号集合)`——后者供 `AppState` 判断某单是否
    已经出主快照，函数本身不改调用方任何状态。
    """
    empty: dict[str, Any] = {"orders": [], "events": [], "idem": [], "event_seq": 0}
    if path is None or not path.exists():
        return empty, set()
    orders: dict[int, dict] = {}
    events: dict[int, list[dict]] = {}
    idem: dict[int, list[dict]] = {}
    event_seq = 0
    lines = path.read_bytes().splitlines(keepends=True)
    for line_no, raw in enumerate(lines, 1):
        if not raw.endswith(b"\n"):
            log.warning("发现未写完的订单归档行 %d，忽略其余后缀", line_no)
            break
        try:
            line = raw.decode("utf-8")
            if not line.strip():
                continue
            order_id, row = parse_archive_line(line)
        except (UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            log.warning("发现损坏的订单归档行 %d，忽略其余后缀：%s", line_no, exc)
            break
        orders[order_id] = row["order"]
        events[order_id] = row["events"]
        idem[order_id] = row["idem"]
        event_seq = max(event_seq, row["event_seq"])
    return {
        "orders": list(orders.values()),
        "events": [event for rows in events.values() for event in rows],
        "idem": [row for rows in idem.values() for row in rows],
        "event_seq": event_seq,
    }, set(orders)


def truncate_archive(path: Path | None, length: int) -> None:
    if path is None:
        return
    with path.open("r+b") as stream:
        stream.truncate(length)
        stream.flush()
        os.fsync(stream.fileno())
    fsync_directory(path.parent)


def repair_archive_tail(path: Path | None) -> int:
    """截到最后一个完整有效 JSONL 记录，保留前缀并返回可追加的字节边界。"""
    if path is None or not path.exists():
        return 0
    data = path.read_bytes()
    valid_end = 0
    for raw in data.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            break
        try:
            line = raw.decode("utf-8")
            if not line.strip():
                valid_end += len(raw)
                continue
            parse_archive_line(line)
        except (UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            break
        valid_end += len(raw)
    if valid_end != len(data):
        log.warning("修复订单归档 torn tail：保留 %d/%d 字节", valid_end, len(data))
        truncate_archive(path, valid_end)
    return valid_end


def merge_sources(archived: dict, snapshot: dict) -> dict:
    """按订单版本合并归档与快照，避免替换快照前崩溃时旧状态回退。"""
    snapshot_orders_payload = snapshot.get("orders") or {}
    snapshot_orders = {
        int(row["id"]): row for row in snapshot_orders_payload.get("orders") or []
    }
    archived_orders = {
        int(row["id"]): row for row in archived.get("orders", [])
    }
    merged_orders = {**archived_orders, **snapshot_orders}
    for order_id in archived_orders.keys() & snapshot_orders.keys():
        archived_row = archived_orders[order_id]
        snapshot_row = snapshot_orders[order_id]
        if (int(archived_row.get("version") or 0), str(archived_row.get("updated_at") or "")) > (
                int(snapshot_row.get("version") or 0), str(snapshot_row.get("updated_at") or "")):
            merged_orders[order_id] = archived_row
    snapshot_ids = set(snapshot_orders)
    archived_ids = set(archived_orders)
    newer_archived_ids = {
        order_id for order_id in archived_ids & snapshot_ids
        if merged_orders[order_id] is archived_orders[order_id]
    }
    excluded_snapshot_ids = newer_archived_ids
    data = dict(snapshot)
    data["event_seq"] = max(
        int(snapshot.get("event_seq") or 0), int(archived.get("event_seq") or 0))
    data["orders"] = {
        **snapshot_orders_payload,
        "orders": [merged_orders[key] for key in sorted(merged_orders)],
        "events": [
            row for row in archived.get("events", [])
            if int(row.get("order_id")) not in snapshot_ids
            or int(row.get("order_id")) in newer_archived_ids
        ] + [
            row for row in snapshot_orders_payload.get("events", [])
            if int(row.get("order_id")) not in excluded_snapshot_ids
        ],
        "idem": [
            row for row in archived.get("idem", [])
            if int(row.get("order_id")) not in snapshot_ids
            or int(row.get("order_id")) in newer_archived_ids
        ] + [
            row for row in snapshot_orders_payload.get("idem", [])
            if int(row.get("order_id")) not in excluded_snapshot_ids
        ],
    }
    return data


def append_records(path: Path, records: list[dict]) -> None:
    """把一批已完成订单记录追加到归档文件，失败回滚到追加前长度。

    调用方已完成「哪些单该归档」的判定；这里只负责序列化与落盘。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # 先完成序列化，避免第 N 条 JSON 失败时前 N-1 条已成为半次提交。
    payload = b"".join(
        (json.dumps(record, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        for record in records
    )
    prior_length = repair_archive_tail(path)
    try:
        with path.open("ab") as stream:
            written = stream.write(payload)
            if written != len(payload):
                raise OSError(f"订单归档短写：{written}/{len(payload)} 字节")
            stream.flush()
            os.fsync(stream.fileno())
        fsync_directory(path.parent)
    except Exception:  # noqa: BLE001 - 写、flush、fsync 任一失败都回滚本次追加
        try:
            truncate_archive(path, prior_length)
        except Exception:  # noqa: BLE001 - 保留原始写错误，另行暴露回滚失败
            log.exception("订单归档部分写入回滚失败（目标长度 %d）", prior_length)
        raise
