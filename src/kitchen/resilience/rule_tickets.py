# -*- coding: utf-8 -*-
"""规则告警工单：把 `Verdict.ticket` 落成**可处置、可留痕**的工单。

## 为什么单独一块，不塞进 SensorHealthMonitor

传感器故障工单的时间轴是**单调秒**（判定窗口量真实采样节奏，演示加速不能压
它），规则告警的时间轴是**墙钟**（`wall_epoch`，与业务域一致）。两者混在一个
类里，迟早出现「一张单超时 50 年」或「刚开就升级」。各存各的，视图层合流。

## 两条红线

1. **内存是事实源，库是写穿镜像**——与订单、传感器工单同口径；写库失败只
   计数不抛，绝不让告警判定因此失败。
2. **规则恢复不自动关单**。泄漏回正常不等于整改完成；恢复只打 `recovered_at`，
   工单仍要人工关——这一条是为了让「谁复核」留痕（食安闭环的最后一环）。

## 去重

键为 `(rule_id, metric, ticket_type)`：同一次事故存续期间只开一张。规则引擎
的闩锁会按冷却周期重复上报，不去重会把值班表刷满（与 `_settle_tickets` 同
口径）。恢复后再次触发可以开新单——那是新事故。
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

log = logging.getLogger("kitchen.resilience.rule_tickets")

__all__ = ["RuleTicket", "RuleTicketBoard", "RULE_TICKET_TYPE", "DEFAULT_SLA_SEC"]

#: 落 `work_orders.type` 的统一类型；具体告警种类放 `rectification.ticket_type`。
RULE_TICKET_TYPE = "rule_alarm"
#: 默认处置时限：30 分钟。与传感器工单同量级，够值班组长到场。
DEFAULT_SLA_SEC = 1800.0

WORK_ORDER_PREFIXES = ("WO-RL", "WO-SF", "WO-DI", "WO-RD")


def work_order_high_water(prefix: str, order_numbers=(), *, recorder: Any = None) -> int:
    """Recover the greatest numeric suffix, including closed/gapped legacy rows."""
    highest = 0
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
    for raw in order_numbers:
        match = pattern.fullmatch(str(raw or "").strip())
        if match:
            highest = max(highest, int(match.group(1)))
    if recorder is not None:
        with recorder._lock:
            rows = recorder.conn.query(
                "SELECT order_no FROM work_orders WHERE order_no LIKE ?",
                [f"{prefix}-%"],
            )
        for row in rows:
            match = pattern.fullmatch(str(row[0] or "").strip())
            if match:
                highest = max(highest, int(match.group(1)))
    return highest


@dataclass
class RuleTicket:
    id: int
    rule_id: str
    metric: str
    ticket_type: str
    level: int
    message: str
    opened_at: float
    due_at: float
    state: str = "open"          # open / acknowledged / closed
    reviewer: str = ""
    acknowledged_at: float | None = None
    closed_at: float | None = None
    #: 规则回到正常（仍待人工复核关单）
    recovered_at: float | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def order_no(self) -> str:
        return f"WO-RL-{self.id:04d}"

    @property
    def open(self) -> bool:
        return self.state != "closed"

    def is_overdue(self, wall_epoch: float) -> bool:
        """未接单且过 SLA 才算超时；已在处置中的单不该继续催。"""
        return self.state == "open" and wall_epoch >= self.due_at

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id, "order_no": self.order_no,
            "type": self.ticket_type, "metric": self.metric,
            "rule_id": self.rule_id, "level": self.level,
            "message": self.message, "state": self.state,
            "reviewer": self.reviewer,
            "opened_at": round(self.opened_at, 3),
            "due_at": round(self.due_at, 3),
            "acknowledged_at": None if self.acknowledged_at is None else round(self.acknowledged_at, 3),
            "closed_at": None if self.closed_at is None else round(self.closed_at, 3),
            "recovered_at": None if self.recovered_at is None else round(self.recovered_at, 3),
            "recovered": self.recovered_at is not None,
            "notes": list(self.notes),
        }


class RuleTicketBoard:
    """规则告警工单的内存台账（线程安全）。"""

    def __init__(
        self,
        *,
        clock=time.time,
        sla_seconds: float = DEFAULT_SLA_SEC,
        recorder: Any = None,
    ) -> None:
        self._clock = clock
        self.sla_seconds = float(sla_seconds)
        #: 业务落库写器（同 health/disinfection/retention）：None = 纯内存。
        self.recorder = recorder
        self._lock = threading.Lock()
        self._tickets: dict[int, RuleTicket] = {}
        self._active: dict[tuple[str, str, str], int] = {}
        #: 上一次降级指纹 `(severity, tuple(sorted(unavailable)))`。
        #: `sync_degrade` 靠它判断「状态变化才动单」。
        self._degrade_fingerprint: tuple[str, tuple[str, ...]] | None = None
        self._next_id = 1

    def recover_high_water(self, order_numbers=()) -> int:
        with self._lock:
            self._next_id = max(self._next_id, work_order_high_water(
                "WO-RL", order_numbers, recorder=self.recorder) + 1)
            return self._next_id

    # ---------------------------------------------------------------- 开单
    def open(
        self,
        *,
        rule_id: str,
        metric: str,
        ticket_type: str,
        level: int = 1,
        message: str = "",
        wall_epoch: float | None = None,
    ) -> RuleTicket | None:
        """开单。同一 `(rule_id, metric, type)` 已有未关单时返回 None（不重复开）。"""
        kind = str(ticket_type or "").strip()
        if not kind:
            return None
        moment = float(self._clock() if wall_epoch is None else wall_epoch)
        key = (str(rule_id), str(metric), kind)
        with self._lock:
            existing = self._active.get(key)
            if existing is not None:
                ticket = self._tickets.get(existing)
                if ticket is not None and ticket.open:
                    return None
                self._active.pop(key, None)
            ticket = RuleTicket(
                id=self._next_id, rule_id=str(rule_id), metric=str(metric),
                ticket_type=kind, level=int(level), message=str(message or ""),
                opened_at=moment, due_at=moment + self.sla_seconds,
            )
            self._next_id += 1
            self._tickets[ticket.id] = ticket
            self._active[key] = ticket.id
        self._persist(ticket)
        return ticket

    def recover(self, rule_id: str, metric: str, *, wall_epoch: float | None = None) -> int:
        """规则回到正常：打 `recovered_at`，**不改 state**（仍需人工复核）。"""
        moment = float(self._clock() if wall_epoch is None else wall_epoch)
        changed: list[RuleTicket] = []
        with self._lock:
            for ticket in self._tickets.values():
                if (ticket.open and ticket.rule_id == str(rule_id)
                        and ticket.metric == str(metric)
                        and ticket.recovered_at is None):
                    ticket.recovered_at = moment
                    changed.append(ticket)
        self._persist_many(changed)
        return len(changed)

    def sync_degrade(
        self,
        *,
        severity: str,
        headline: str,
        unavailable: Iterable[str] = (),
        wall_epoch: float | None = None,
    ) -> RuleTicket | None:
        """能力降级 → 独立工单（`ticket_type='capability_degraded'`）。

        降级横幅（`resilience/degrade.py`）只负责「告诉现场现在不能干什么」，
        没有工单载体——安全能力降级（视觉断、配置滞后）在待办里不可见，
        没人接单、没人复核、SLA 悬空。这一层把降级状态落成可处置的工单，
        规则只有一条：**状态变化才动单**。每秒都在算降级报告，如果每次都
        开单，值班表会被同一条降级刷满。

        - 指纹 `(severity, unavailable)` 与上次相同 → 什么都不做；
        - 指纹变化且仍降级 → 旧单打 `recovered_at`（能力清单变了，旧的
          处置范围已过期），开新单列当前不可用项；
        - 恢复 normal → 旧单打 `recovered_at`，**不自动关**——恢复只说明
          能力回来了，处置是否完成要人复核（与规则告警红线同口径）。
        """
        moment = float(self._clock() if wall_epoch is None else wall_epoch)
        fingerprint = (str(severity), tuple(sorted(str(item) for item in unavailable)))
        with self._lock:
            previous = self._degrade_fingerprint
            self._degrade_fingerprint = fingerprint
        degraded = fingerprint[0] != "normal" and bool(fingerprint[1])
        if previous == fingerprint:
            return None     # 同一状态存续：不开新单、不打标记
        self.recover("capability", "degrade", wall_epoch=moment)
        # 旧单已打 recovered（能力清单变了，旧处置范围过期），把它从活跃
        # 映射里放走，否则 open() 的同键去重会挡住新状态的新单。
        if degraded:
            with self._lock:
                self._active.pop(("capability", "degrade", "capability_degraded"),
                                 None)
        if not degraded:
            return None
        names = "、".join(fingerprint[1])
        ticket = self.open(
            rule_id="capability", metric="degrade",
            ticket_type="capability_degraded", level=2,
            message=f"{headline}：{names} 暂不可用", wall_epoch=moment,
        )
        log.warning("能力降级工单：%s", ticket.message if ticket else "（去重未开单）")
        return ticket

    # ---------------------------------------------------------------- 处置
    def ack(self, ticket_id: int, reviewer: str, *, wall_epoch: float | None = None) -> RuleTicket:
        moment = float(self._clock() if wall_epoch is None else wall_epoch)
        with self._lock:
            ticket = self._require(ticket_id)
            if ticket.state == "closed":
                raise ValueError(f"工单 {ticket.order_no} 已关闭，不能再接单")
            ticket.state = "acknowledged"
            ticket.reviewer = str(reviewer or "")
            ticket.acknowledged_at = moment
        self._persist(ticket)
        return ticket

    def close(
        self, ticket_id: int, *, reviewer: str = "", note: str = "",
        wall_epoch: float | None = None,
    ) -> RuleTicket:
        moment = float(self._clock() if wall_epoch is None else wall_epoch)
        with self._lock:
            ticket = self._require(ticket_id)
            if ticket.state == "closed":
                return ticket
            ticket.state = "closed"
            ticket.closed_at = moment
            if reviewer:
                ticket.reviewer = str(reviewer)
            if note:
                ticket.notes.append(str(note))
        self._persist(ticket)
        return ticket

    def annotate(self, ticket_id: int, note: str, *, wall_epoch: float | None = None) -> RuleTicket:
        """追加一条备注并写穿落库（不改状态）。调用方用于留痕（如未接单关单）。"""
        with self._lock:
            ticket = self._require(ticket_id)
            ticket.notes.append(str(note))
        self._persist(ticket)
        return ticket

    def ticket(self, ticket_id: int) -> RuleTicket | None:
        with self._lock:
            return self._tickets.get(int(ticket_id))

    def tickets(self, *, open_only: bool = False) -> tuple[RuleTicket, ...]:
        with self._lock:
            items = tuple(self._tickets.values())
        return tuple(t for t in items if t.open) if open_only else items

    def open_count(self) -> int:
        with self._lock:
            return sum(1 for t in self._tickets.values() if t.open)

    # ---------------------------------------------------------------- 内部
    def _require(self, ticket_id: int) -> RuleTicket:
        ticket = self._tickets.get(int(ticket_id))
        if ticket is None:
            raise KeyError(f"规则工单 #{ticket_id} 不存在")
        return ticket

    def _snapshot(self) -> list[RuleTicket]:
        with self._lock:
            return list(self._tickets.values())

    def _persist(self, ticket: RuleTicket) -> None:
        self._persist_many([ticket])

    def _persist_many(self, items: list[RuleTicket]) -> None:
        rec = self.recorder
        if rec is None or not items:
            return
        for ticket in items:
            try:
                rec.upsert_work_order(
                    order_no=ticket.order_no,
                    type=RULE_TICKET_TYPE,
                    state=ticket.state,
                    ref_type="rule",
                    ref_id=_int_or_none(ticket.rule_id),
                    due_at=datetime.fromtimestamp(ticket.due_at),
                    rectification=ticket.to_payload(),
                    created_at=datetime.fromtimestamp(ticket.opened_at),
                    closed_at=None if ticket.closed_at is None else datetime.fromtimestamp(ticket.closed_at),
                )
            except Exception:  # noqa: BLE001 - 落库是旁路，失败只记日志、不拖垮告警
                log.warning("规则工单落库失败：%s", ticket.order_no, exc_info=True)


def _int_or_none(value: str) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None