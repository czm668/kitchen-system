# -*- coding: utf-8 -*-
"""AI 事实采集的只读窄端口。"""
from __future__ import annotations

from typing import Any, Iterable, Mapping, Protocol

__all__ = ["AnomalyFactsPort", "DispatchFactsPort"]


class DispatchFactsPort(Protocol):
    def queue_items(self, *, limit: int) -> Iterable[Mapping[str, Any]]: ...

    def order_due_at(self, item_id: int) -> Any | None: ...

    def dish_station_kind(self, dish_id: int) -> str: ...

    def idle_stations(self, kind: str) -> Iterable[Mapping[str, Any]]: ...

    def now_epoch(self) -> float: ...


class AnomalyFactsPort(Protocol):
    def telemetry_series(
        self, metrics: tuple[str, ...], *, points: int,
    ) -> Mapping[str, list[dict[str, float]]]: ...

    def open_tickets(self, *, limit: int) -> Iterable[Mapping[str, Any]]: ...

    def on_duty_staff(self, *, limit: int) -> Iterable[Mapping[str, Any]]: ...
