# -*- coding: utf-8 -*-
"""派单应用服务。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from ..process.models import Order, OrderItem
    from ..process.orders import OrderService


class AuditRecorder(Protocol):
    def record(self, **kwargs: Any) -> Any:
        ...


class EventPublisher(Protocol):
    def emit(self, kind: str, payload: dict[str, Any]) -> Any:
        ...


@dataclass(frozen=True)
class DispatchCommand:
    item_id: int
    station_id: int
    actor: str
    role: str
    channel: str = "web"
    client_event_id: str | None = None
    expected_version: int | None = None
    source: str = ""


class DispatchOrderService:
    def __init__(
        self,
        orders: OrderService,
        *,
        audit: AuditRecorder,
        events: EventPublisher,
    ) -> None:
        self._orders = orders
        self._audit = audit
        self._events = events

    def dispatch(self, command: DispatchCommand) -> tuple[Order, OrderItem]:
        if command.station_id <= 0:
            raise ValueError("dispatch 需要 station_id")

        detail_source = command.source.strip()
        self._orders.item(command.item_id)
        order = self._orders.dispatch_item(
            command.item_id,
            command.station_id,
            actor=command.actor,
            channel=command.channel,
            client_event_id=command.client_event_id,
            expected_version=command.expected_version,
            detail={"source": detail_source} if detail_source else None,
        )
        item = self._orders.item(command.item_id)[1]
        self._audit.record(
            actor=command.actor,
            role=command.role,
            action="order.dispatch",
            target=f"item#{command.item_id}",
            before={"state": "pending"},
            after={"state": item.state.value, "station_id": command.station_id},
            source=command.source,
        )
        self._events.emit("order", {
            "item_id": command.item_id,
            "station_id": command.station_id,
            "state": item.state.value,
            "by": command.actor,
        })
        return order, item
