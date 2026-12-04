# -*- coding: utf-8 -*-
"""把 AI 窄命令端口临时绑定到既有 API handler。"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterable, Mapping

from ..process.models import ItemState
from .actions import dispatch
from .guest_api import GUEST_ACTIONS

if TYPE_CHECKING:
    from ..application.action_ports import Actor


class ApiTicketCommands:
    def __init__(self, state: Any) -> None:
        self._state = state

    def acknowledge(self, ticket_id: str, *, actor: Actor,
                    source: str = "") -> dict[str, Any]:
        return dispatch("ticket.ack", self._state, actor,
                        {"ticket_id": ticket_id}, {"source": source})

    def close(self, ticket_id: str, *, actor: Actor, note: str,
              source: str = "") -> dict[str, Any]:
        return dispatch("ticket.close", self._state, actor,
                        {"ticket_id": ticket_id}, {"note": note, "source": source})


class ApiGuestReview:
    def __init__(self, state: Any) -> None:
        self._state = state

    def review(self, complaint_id: str, *, actor: Actor,
               evidence_ids: list[Any], note: str) -> dict[str, Any]:
        return GUEST_ACTIONS["review"](
            self._state, actor, {"complaint_id": complaint_id},
            {"evidence_ids": evidence_ids, "note": note},
        )


class ApiDishCommands:
    def __init__(self, state: Any) -> None:
        self._state = state

    def mark_sold_out(self, dish_id: int, *, actor: Actor,
                      source: str = "") -> dict[str, Any]:
        return dispatch("dish.soldout", self._state, actor,
                        {"dish_id": str(dish_id)},
                        {"sold_out": True, "source": source})


class ApiDispatchFacts:
    def __init__(self, state: Any) -> None:
        self._state = state

    def queue_items(self, *, limit: int) -> Iterable[Mapping[str, Any]]:
        board = getattr(self._state, "board", None)
        if board is None or not hasattr(board, "queue"):
            return ()

        def rows():
            for item in board.queue():
                yield {
                    "id": item.id,
                    "dish_id": item.dish_id,
                    "dish_name": item.dish_name,
                    "qty": item.qty,
                    "urge_count": item.urge_count,
                }

        return rows()

    def order_due_at(self, item_id: int) -> Any | None:
        orders = getattr(self._state, "orders", None)
        if orders is None or not hasattr(orders, "item"):
            return None
        order, _item = orders.item(int(item_id))
        return order.due_at

    def dish_station_kind(self, dish_id: int) -> str:
        repo = getattr(self._state, "repo", None)
        if repo is None or not hasattr(repo, "dish"):
            return "stove"
        return str(getattr(repo.dish(int(dish_id)), "station_kind", "stove"))

    def idle_stations(self, kind: str) -> Iterable[Mapping[str, Any]]:
        board = getattr(self._state, "board", None)
        if board is None or not hasattr(board, "idle_stations"):
            return ()

        def rows():
            for station in board.idle_stations(kind):
                yield {"id": station.id, "code": station.code,
                       "pending_load": self._station_load(station.id)}

        return rows()

    def _station_load(self, station_id: int) -> int:
        """该工位已派待上灶的子项数——候选排序用它均衡，避免全堆到 ST1。"""
        orders = getattr(self._state, "orders", None)
        if orders is None or not hasattr(orders, "orders"):
            return 0
        try:
            return sum(1 for order in orders.orders()
                       for item in order.items
                       if item.state is ItemState.DISPATCHED
                       and item.station_id == int(station_id))
        except Exception:  # pragma: no cover - 读视图异常不能挡住派单
            return 0

    def now_epoch(self) -> float:
        return float(self._state.wall_epoch())


class ApiAnomalyFacts:
    def __init__(self, state: Any) -> None:
        self._state = state

    def telemetry_series(
        self, metrics: tuple[str, ...], *, points: int,
    ) -> Mapping[str, list[dict[str, float]]]:
        ring = getattr(self._state, "telemetry", None)
        if ring is None or not hasattr(ring, "series"):
            return {}
        return dict(ring.series(metrics, points=points) or {})

    def open_tickets(self, *, limit: int) -> Iterable[Mapping[str, Any]]:
        board = getattr(self._state, "rule_tickets", None)
        if board is None or not hasattr(board, "tickets"):
            return ()

        def rows():
            for ticket in list(board.tickets(open_only=True))[:limit]:
                row = (ticket.to_payload() if hasattr(ticket, "to_payload")
                       else dict(getattr(ticket, "__dict__", {})))
                yield {
                    "id": int(row.get("id") or 0),
                    "order_no": str(row.get("order_no") or ""),
                    "rule_id": str(row.get("rule_id") or ""),
                    "metric": str(row.get("metric") or ""),
                    "level": int(row.get("level") or 0),
                    "message": str(row.get("message") or "")[:200],
                    "state": str(row.get("state") or ""),
                    "opened_at": row.get("opened_at"),
                    "evidence_id": f"ticket_{row.get('id')}",
                    "evidence_order_no": row.get("order_no"),
                    "evidence_rule_id": row.get("rule_id"),
                    "evidence_metric": row.get("metric"),
                    "evidence_message": row.get("message"),
                }

        return rows()

    def on_duty_staff(self, *, limit: int) -> Iterable[Mapping[str, Any]]:
        duty = getattr(self._state, "duty", None)
        if duty is None or not hasattr(duty, "on_duty"):
            return ()
        presence = {}
        if hasattr(duty, "snapshot"):
            presence = dict(duty.snapshot().get("on_duty") or {})
        repo = getattr(self._state, "staff_repo", None)

        def rows():
            for sid in list(duty.on_duty())[:limit]:
                row = presence.get(str(sid)) or {}
                person = (repo.staff(int(sid))
                          if repo is not None and hasattr(repo, "staff") else None)
                yield {
                    "staff_id": int(sid),
                    "name": str(getattr(person, "name", "") or f"员工#{sid}"),
                    "station_id": row.get("station_id"),
                    "evidence_id": f"staff_{sid}",
                    "evidence_staff_id": sid,
                }

        return rows()
