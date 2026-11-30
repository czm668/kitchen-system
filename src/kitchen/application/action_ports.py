# -*- coding: utf-8 -*-
"""AI 执行层依赖的窄命令端口；由组合根绑定到既有业务通道。"""
from __future__ import annotations

from typing import Any, Protocol


class Actor(Protocol):
    @property
    def subject(self) -> str: ...

    @property
    def role(self) -> str: ...


class TicketCommandPort(Protocol):
    def acknowledge(self, ticket_id: str, *, actor: Actor,
                    source: str = "") -> dict[str, Any]: ...

    def close(self, ticket_id: str, *, actor: Actor, note: str,
              source: str = "") -> dict[str, Any]: ...


class GuestReviewPort(Protocol):
    def review(self, complaint_id: str, *, actor: Actor,
               evidence_ids: list[Any], note: str) -> dict[str, Any]: ...


class DishCommandPort(Protocol):
    def mark_sold_out(self, dish_id: int, *, actor: Actor,
                      source: str = "") -> dict[str, Any]: ...
