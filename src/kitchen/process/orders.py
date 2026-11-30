# -*- coding: utf-8 -*-
"""订单与状态机（A4-01）：`order_events` 是唯一事实源，`orders.state` 是物化结果。

## 四条不能省的设计

**1. 订单状态是算出来的**（`rollup_order`）。手改状态一定会漏：小程序退了凉菜、
TFT 又确认了热菜，两个入口各改各的，最终 `orders.state` 与 `order_items` 打架，
而甘特图、日报、大屏读的都是前者。

**2. 每次写状态都落一条 `order_events`**，`replay()` 能从事件流复原出完全一致的
当前状态。这条不是「为了审计好看」——断网补传（#17）时，服务端收到的就是
乱序事件，没有可重放的推进逻辑，补传只能按时间戳覆盖，一覆盖就会把后到的
「已出餐」冲成「制作中」。所以 `test_重放事件流得到同一状态` 是本模块的验收项。

**3. 幂等键 `(channel, client_event_id)`**。三端并发时同一动作会重复上送
（Web 重试、TFT 双击、MQTT QoS1 的至少一次投递）。重复事件必须**返回既有
结果且不推进状态**：否则「出餐」被投递两次，第二遍会因为 `ready→ready` 报
状态机违例，操作员看到红字以为失败，又点第三次。

**4. 乐观锁 `version`**。并发的两次写都通过校验后，后写的那次必须失败并提示
刷新。没有它，`READY → SERVED` 和 `READY → CANCELLED` 同时进来时，谁后落库谁
说了算，另一方的操作静默丢失。

## 沽清与退菜

- 沽清用 `dishes.sold_out` 独立字段（见 `repository.set_sold_out`），不动 `enabled`。
  下单时命中沽清菜整单拒绝，并**列出全部**沽清项——只报第一道，会让顾客改一轮
  再被拒一轮。
- 已 `cooking` 的项退菜要 `force=True`（组长操作），且必须带原因：
  「菜已下锅」与「还没派单」不是一个量级的决定，不给同一条路径。
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta

from kitchen.domain import (
    CST,
    DomainError,
    InvalidTransition,
    NotFoundError,
    StaleVersionError,
)

from .models import (
    ItemState,
    Order,
    OrderEvent,
    OrderItem,
    OrderState,
    rollup_order,
    require_transition,
)
from .repository import MemoryProcessRepository

log = logging.getLogger(__name__)

__all__ = [
    "OrderError", "SoldOutError", "OrderService", "DEFAULT_CHANNEL",
    "replay_events",
]

DEFAULT_CHANNEL = "tft"

#: 已开火的项不允许直接退：必须带 force + 原因
CANCELLABLE_WITHOUT_FORCE = frozenset({ItemState.PENDING, ItemState.DISPATCHED})


class OrderError(DomainError):
    """订单域的拒绝基类。"""


class SoldOutError(OrderError):
    """下单命中沽清菜品。`dishes` 给出全部命中项，便于一次改完。"""

    def __init__(self, dishes: Sequence[str]) -> None:
        self.dishes = tuple(dishes)
        super().__init__("以下菜品已沽清：" + "、".join(self.dishes))


class OrderIdempotencyConflict(OrderError):
    """同一幂等键被用于不同请求快照。"""


def replay_events(events: Iterable[OrderEvent]) -> dict[str, object]:
    """从事件流复原状态。

    只重放**子项**迁移，再由 `rollup_order` 推出订单状态。刻意不信任事件里
    记的 `to_state`（订单级事件也带了它）：事件流的价值在于「用同一条推进规则
    再算一遍能得到同一个结果」，直接采信事件里那个字符串，等于没验证。
    """
    items: dict[int, ItemState] = {}
    stations: dict[int, int | None] = {}
    urge_counts: dict[int, int] = {}
    for event in events:
        item_id = event.item_id
        if item_id is None:
            continue
        # 子项状态记在 `detail.item_to`：`from_state/to_state` 两列留给订单级
        # 迁移（表结构就是这么定义的）。催菜等事件也带 item_id，但没有
        # item_to，不能把订单级 to_state（如 queued）误当成子项状态。
        raw = event.detail.get("item_to")
        if raw is not None:
            target = ItemState(str(raw))
            if item_id in items and items[item_id] is not target:
                require_transition(items[item_id], target, what=f"订单子项 {item_id}")
            items[item_id] = target
            if "station_id" in event.detail:
                station = event.detail["station_id"]
                stations[item_id] = int(station) if station is not None else None
        if event.detail.get("action") == "urge" or "urge_count" in event.detail:
            urge_counts[item_id] = max(
                urge_counts.get(item_id, 0), int(event.detail.get("urge_count") or 0))
    return {
        "items": items,
        "stations": stations,
        "urge_counts": urge_counts,
        "state": rollup_order(list(items.values())) if items else OrderState.CREATED,
    }


_GENERATED_EVENT_DETAIL_KEYS = frozenset({
    "item_id", "dish", "item_from", "item_to", "station_id", "_event_seq",
})


def _business_detail(detail: dict | None) -> dict:
    return {key: value for key, value in (detail or {}).items()
            if key not in _GENERATED_EVENT_DETAIL_KEYS}


class OrderService:
    """订单写入与状态推进。**没有数据库**：写入落到内存列表，接口形状与 SQL 一致。"""

    def __init__(
        self,
        repo: MemoryProcessRepository,
        *,
        clock: Callable[[], datetime] | None = None,
        sink: Callable[[Order, OrderEvent], None] | None = None,
    ) -> None:
        self.repo = repo
        self._clock = clock or (lambda: datetime.now(CST))
        #: 每条事件落地后的旁路写器（A23）：订单/子项快照 UPSERT + 事件追加。
        #: 写失败在通用非严格路径记录告警；下单和显式状态推进使用 strict_sink，
        #: 回滚内存并保留可疑提交，待同一幂等键重试时核对数据库。
        self._sink = sink
        self._orders: dict[int, Order] = {}
        self._events: dict[int, list[OrderEvent]] = {}
        self._event_seq_floors: dict[int, int] = {}
        self._idem: dict[tuple[str, str], OrderEvent] = {}
        self._idem_snapshots: dict[tuple[str, str], str] = {}
        self._uncommitted: set[tuple[str, str]] = set()
        self._place_lock = threading.RLock()
        self.state_lock = threading.RLock()
        self._next_order = 1
        self._next_item = 1
        #: 出餐门禁由运行时装配注入（CookingBoard.blockers）。放在订单域而非
        #: API 层，保证通用 /state、专用 /cooking/serve 与其他内部入口都无法
        #: 绕过称重/CCP。纯领域单测未装配时保持原有状态机语义。
        self.ready_gate: Callable[[int], tuple[str, ...]] | None = None
        #: 子项进入制作终态时由运行时注入会话清理钩子。放在状态机内，
        #: 通用 /state、专用出餐与领域内部调用都走同一条关闭路径。
        self.on_terminal: Callable[[int], None] | None = None

    # ------------------------------------------------------------ 时间
    def now(self) -> datetime:
        return self._clock()

    def align_ids(self, order_id: int = 0, item_id: int = 0) -> None:
        """把自增游标推到「运行时库里已有最大主键」之后。

        订单是**内存态 + 写穿镜像**：进程启动时内存是空的、游标回到 1，而库里
        还留着上次运行的行。不先对齐，重启后新下的单会拿到 1、2、3 去 UPSERT，
        把历史订单整行覆盖掉——不报错、不留痕，只是数据悄悄没了（A24 实测：
        容器重启后 `orders` 表出现 id=1、2 的新行，而原 id=3 仍孤立存在）。
        只往前推，不会把游标改小。
        """
        self._next_order = max(self._next_order, int(order_id or 0) + 1)
        self._next_item = max(self._next_item, int(item_id or 0) + 1)

    # ------------------------------------------------------------ 读
    def _staged_order(self, order_id: int) -> Order:
        """内部暂存访问；仅提交/重试路径使用，业务读路径走 `order()`。"""
        found = self._orders.get(int(order_id))
        if found is None:
            raise NotFoundError(f"订单 {order_id} 不存在")
        return found

    def _placement_committed(self, order: Order) -> bool:
        """placement 提交后订单才进入业务读视图；后续动作的暂存不影响可见性。"""
        for event in self._events.get(order.id, ()):
            if event.detail.get("action") != "place":
                continue
            cache_key = (event.channel, event.client_event_id)
            return not (event.client_event_id and cache_key in self._uncommitted)
        # 兼容没有 placement 事件的历史运行态；它们按既有已提交数据处理。
        return True

    def order(self, order_id: int) -> Order:
        found = self._staged_order(int(order_id))
        if not self._placement_committed(found):
            raise NotFoundError(f"订单 {order_id} 不存在")
        return found

    def orders(self, *, state: OrderState | None = None) -> tuple[Order, ...]:
        items = [self._orders[key] for key in sorted(self._orders)
                 if self._placement_committed(self._orders[key])]
        if state is not None:
            items = [item for item in items if item.state is state]
        return tuple(items)

    def open_orders(self) -> tuple[Order, ...]:
        """未结束的订单：下单、排队、制作、已出餐待上桌。"""
        done = (OrderState.SERVED, OrderState.CANCELLED)
        return tuple(order for order in self.orders() if order.state not in done)

    def events(self, order_id: int) -> tuple[OrderEvent, ...]:
        order = self._orders.get(int(order_id))
        if order is None or not self._placement_committed(order):
            return ()
        return tuple(self._events.get(int(order_id), ()))

    def commit_customer_placements(self, customer_key: str) -> set[int]:
        """补交顾客未提交的 placement，返回已有持久化事实的订单 id。"""
        order_ids: set[int] = set()
        with self.state_lock:
            for order in self._orders.values():
                placements = [
                    event for event in self._events.get(order.id, ())
                    if event.detail.get("action") == "place"
                    and event.detail.get("customer_key") == customer_key
                ]
                if placements:
                    self._commit_pending_placement(order)
                    order_ids.add(order.id)
        return order_ids

    def _item(self, item_id: int) -> tuple[Order, OrderItem]:
        for order in self._orders.values():
            for item in order.items:
                if item.id == int(item_id):
                    return order, item
        raise NotFoundError(f"订单子项 {item_id} 不存在")

    def item(self, item_id: int) -> tuple[Order, OrderItem]:
        for order in self.orders():
            for item in order.items:
                if item.id == int(item_id):
                    return order, item
        raise NotFoundError(f"订单子项 {item_id} 不存在")

    # ------------------------------------------------------------ 写：下单
    def place_order(
        self,
        *,
        table_id: int | None = None,
        items: Sequence[tuple[str | int, int]] = (),
        source: str = "web",
        channel: str = DEFAULT_CHANNEL,
        client_event_id: str | None = None,
        customer_ref: str | None = None,
        guest_key: str | None = None,
        now: datetime | None = None,
        request_snapshot: str | None = None,
        request_event_key: str | None = None,
        customer_key: str | None = None,
    ) -> Order:
        """建单。`items` 是 `(菜品 id 或编码, 份数)`。

        价格、配方版本、SOP 都在这一刻**快照**下来：之后改配方不影响在做的单。
        `customer_ref` 只由顾客通道传入，是脱敏的会话编号（非账号）；
        员工建单留 None，这样看板能一眼区分「扫码单」和「手工单」。
        `request_snapshot` 供顾客通道校验恢复后的幂等结果；同键不同快照拒绝。
        """
        # 同一进程的重复 placement 必须串行，否则两个请求都会在缓存检查时
        # 落空并各建一单。锁覆盖持久化写完成，返回即代表幂等键已提交。
        with self._place_lock, self.state_lock:
            return self._place_order_locked(
                table_id=table_id, items=items, source=source, channel=channel,
                client_event_id=client_event_id, customer_ref=customer_ref,
                guest_key=guest_key, now=now, request_snapshot=request_snapshot,
                request_event_key=request_event_key, customer_key=customer_key,
            )

    def _place_order_locked(
        self, *, table_id: int | None, items: Sequence[tuple[str | int, int]],
        source: str, channel: str, client_event_id: str | None,
        customer_ref: str | None, guest_key: str | None, now: datetime | None,
        request_snapshot: str | None, request_event_key: str | None,
        customer_key: str | None,
    ) -> Order:
        moment = now or self.now()
        if client_event_id:
            cached = self._idem.get((channel, client_event_id))
            if cached is not None:
                if (request_snapshot is not None
                        and self._idem_snapshots.get((channel, client_event_id))
                        != request_snapshot):
                    raise OrderIdempotencyConflict("下单请求标识已用于其他购物车快照")
                if request_event_key is not None and (
                        cached.detail.get("action") != "place"
                        or cached.detail.get("customer_event_key") != request_event_key
                        or cached.detail.get("customer_key") != customer_key):
                    raise OrderIdempotencyConflict(
                        "下单请求标识已用于其他顾客会话，请重新确认")
                order = self._staged_order(cached.order_id)
                cache_key = (channel, client_event_id)
                if cache_key in self._uncommitted:
                    if self._sink is None:
                        raise OrderError("下单尚未提交落库，请先重试下单")
                    self._retry_uncommitted(order, cached)
                return order

        if not items:
            raise OrderError("订单至少要有一项")
        sold_out: list[str] = []
        resolved: list[tuple[int, int]] = []
        for ref, qty in items:
            dish = (self.repo.dish(ref) if isinstance(ref, int)
                    else self.repo.dish_by_code(str(ref)))
            if not dish.enabled:
                raise OrderError(f"菜品「{dish.name}」已停售")
            # 过期门禁：所有关联批次都过期 → 视同沽清，整单拒绝并列出。
            # 与顾客菜单口径一致（menu 也用 expired_batch_of），避免菜单隐藏了
            # 但直接调下单接口还能买到的绕过。
            expired = self.repo.expired_batch_of(dish.id, moment)
            if dish.sold_out or expired is not None:
                sold_out.append(dish.name)
                continue
            resolved.append((dish.id, max(1, int(qty))))
        if sold_out:
            raise SoldOutError(sold_out)

        order = Order(
            id=self._next_order,
            order_no=f"O{moment.strftime('%m%d')}-{self._next_order:03d}",
            table_id=table_id,
            source=source,
            state=OrderState.CREATED,
            version=0,
            created_at=moment,
            updated_at=moment,
            customer_ref=customer_ref,
            guest_key=guest_key,
        )
        self._next_order += 1

        for dish_id, qty in resolved:
            dish = self.repo.dish(dish_id)
            recipe = self.repo.recipe_for(dish_id)
            order.items.append(OrderItem(
                id=self._next_item,
                order_id=order.id,
                dish_id=dish_id,
                dish_name=dish.name,
                qty=qty,
                recipe_id=recipe.id if recipe else None,
                # 价格快照：客诉补偿金额以后只认这个值
                unit_price=float(getattr(dish, "price", 0.0) or 0.0),
            ))
            self._next_item += 1

        # 交期按最慢那道菜算，不按平均：一桌菜要一起上，
        # 按平均算出来的交期永远比实际差一两分钟，催菜提示会天天误报。
        lead_min = max(self.repo.estimate_minutes(item.dish_id) for item in order.items)
        order.promised_at = moment + timedelta(minutes=lead_min)
        order.state = rollup_order([item.state for item in order.items])

        self._orders[order.id] = order
        self._events[order.id] = []
        if client_event_id and request_snapshot is not None:
            self._idem_snapshots[(channel, client_event_id)] = request_snapshot
        try:
            self._record(order, OrderState.CREATED, OrderState.CREATED,
                         actor="system", channel=channel,
                         client_event_id=client_event_id, moment=moment,
                         detail={"action": "place", "lead_min": lead_min,
                                 "customer_ref": customer_ref,
                                 "guest_key": guest_key,
                                 "request_snapshot": request_snapshot,
                                 "customer_event_key": request_event_key,
                                 "customer_key": customer_key,
                                 "item_snapshots": [
                                     {"id": item.id, "dish_id": item.dish_id,
                                      "dish_name": item.dish_name, "qty": item.qty,
                                      "recipe_id": item.recipe_id,
                                      "unit_price": item.unit_price}
                                     for item in order.items
                                 ]},
                         strict_sink=True)
        except Exception:
            if not client_event_id:
                self._orders.pop(order.id, None)
                self._events.pop(order.id, None)
            raise
        log.info("下单 %s：%s", order.order_no, order.describe())
        return order

    # ------------------------------------------------------------ 写：子项迁移
    def move_item(
        self,
        item_id: int,
        target: ItemState,
        *,
        actor: str = "",
        channel: str = DEFAULT_CHANNEL,
        client_event_id: str | None = None,
        expected_version: int | None = None,
        station_id: int | None = None,
        detail: dict | None = None,
        now: datetime | None = None,
    ) -> Order:
        """推进一个子项的状态，并顺带把订单状态算出来。

        `expected_version` 给了就做乐观锁校验；`client_event_id` 给了就做幂等
        （重复的返回当前订单，不抛错——重试的客户端要的是「已知结果」）。
        """
        with self.state_lock:
            return self._move_item_locked(
                item_id, target, actor=actor, channel=channel,
                client_event_id=client_event_id, expected_version=expected_version,
                station_id=station_id, detail=detail, now=now,
            )

    def _move_item_locked(
        self,
        item_id: int,
        target: ItemState,
        *,
        actor: str,
        channel: str,
        client_event_id: str | None,
        expected_version: int | None,
        station_id: int | None,
        detail: dict | None,
        now: datetime | None,
    ) -> Order:
        order, item = self._item(item_id)
        self._commit_pending_placement(order)
        if client_event_id:
            cached = self._idem.get((channel, client_event_id))
            if cached is not None:
                cached_station = cached.detail.get("station_id")
                station_matches = cached_station == station_id or (
                    station_id is None
                    and target not in (ItemState.PENDING, ItemState.SERVED, ItemState.CANCELLED)
                )
                if (cached.order_id != order.id
                        or cached.detail.get("item_id") != item_id
                        or cached.detail.get("item_to") != target.value
                        or cached.actor != actor
                        or _business_detail(cached.detail) != _business_detail(detail)
                        or not station_matches):
                    raise OrderIdempotencyConflict(
                        "状态推进请求标识已用于其他订单子项、目标状态或工位，请重新确认")
                cache_key = (channel, client_event_id)
                if cache_key in self._uncommitted and self._sink is not None:
                    self._retry_uncommitted(order, cached)
                if (target in (ItemState.READY, ItemState.SERVED, ItemState.CANCELLED)
                        and item.state is target and self.on_terminal is not None):
                    self.on_terminal(item.id)
                return order
        if expected_version is not None and expected_version != order.version:
            raise StaleVersionError(
                f"订单 {order.order_no} 已被修改（本地 v{expected_version}，"
                f"当前 v{order.version}），请刷新后重试"
            )
        require_transition(item.state, target, what=f"「{item.dish_name}」")
        if target is ItemState.READY and self.ready_gate is not None:
            # 任何入口进入 ready 都必须通过同一套称重/CCP 门禁。served 只能由
            # ready 迁移，因此也间接受此门禁约束，不需要在会话关闭后重新称重。
            from .cooking import NotReadyError

            blockers = tuple(self.ready_gate(item_id))
            if blockers:
                raise NotReadyError(blockers)
        moment = now or self.now()
        before = order.state
        item_before = item.state
        station_before = item.station_id
        version_before = order.version
        updated_before = order.updated_at
        event_count_before = len(self._events.get(order.id, ()))
        item.state = target
        if station_id is not None:
            item.station_id = station_id
        elif target in (ItemState.PENDING, ItemState.SERVED, ItemState.CANCELLED):
            # 释放工位：退菜与上桌之后，这条单不再占灶
            item.station_id = None
        order.state = rollup_order([row.state for row in order.items])
        order.updated_at = moment
        extra = dict(detail or {})
        extra.update({
            "item_id": item.id,
            "dish": item.dish_name,
            "item_from": item_before.value,
            "item_to": target.value,
            "station_id": item.station_id,
        })
        try:
            self._record(order, before, order.state, actor=actor, channel=channel,
                         client_event_id=client_event_id, moment=moment, detail=extra,
                         strict_sink=True)
        except Exception:
            item.state = item_before
            item.station_id = station_before
            order.state = before
            order.updated_at = updated_before
            order.version = version_before
            if not client_event_id:
                events = self._events.get(order.id)
                if events is not None and len(events) > event_count_before:
                    del events[event_count_before:]
            raise
        if (target in (ItemState.READY, ItemState.SERVED, ItemState.CANCELLED)
                and self.on_terminal is not None):
            # 终态事件与版本必须先落盘：会话关闭会同步刷运行态快照，终态订单
            # 此刻就会被归档；反过来的话归档只含旧版本/旧事件，终态记录虽在
            # 内存与 SQLite 中，重启却会被活动快照过滤。state_lock 串行化关闭
            # 与 reset/ready 门禁，失败也不会留下「已取消但无终态事件」。
            self.on_terminal(item.id)
        return order

    def dispatch_item(self, item_id: int, station_id: int, **kwargs) -> Order:
        """派单：`pending → dispatched` 并绑工位。**不做占用**——占用在 `dispatch.py`。"""
        return self.move_item(item_id, ItemState.DISPATCHED, station_id=station_id, **kwargs)

    def start_cooking(self, item_id: int, **kwargs) -> Order:
        return self.move_item(item_id, ItemState.COOKING, **kwargs)

    def mark_ready(self, item_id: int, **kwargs) -> Order:
        return self.move_item(item_id, ItemState.READY, **kwargs)

    def serve(self, item_id: int, **kwargs) -> Order:
        return self.move_item(item_id, ItemState.SERVED, **kwargs)

    # ------------------------------------------------------------ 写：退菜
    def cancel_item(
        self,
        item_id: int,
        *,
        reason: str,
        actor: str = "",
        force: bool = False,
        channel: str = DEFAULT_CHANNEL,
        now: datetime | None = None,
    ) -> Order:
        """退菜。

        已开火的项（`cooking`）默认拒绝：锅里已经有菜了，「退」这个动作在厨房
        意味着报废，必须由组长 `force` 并写原因。不给同一条路径，是为了让
        「误点」与「真的退」在库里长得不一样——事后追责时这就是证据。
        """
        order, item = self.item(item_id)
        if item.state is ItemState.CANCELLED:
            return order
        if item.state not in CANCELLABLE_WITHOUT_FORCE and not force:
            raise OrderError(
                f"「{item.dish_name}」当前 {item.state.value}，退单需组长确认（force=True）"
            )
        if not str(reason).strip():
            raise OrderError("退单必须填写原因")
        return self.move_item(
            item_id, ItemState.CANCELLED, actor=actor, channel=channel, now=now,
            detail={"action": "cancel", "reason": reason.strip(), "force": bool(force)},
        )

    # ------------------------------------------------------------ 写：会话改桌 / 催菜 / 沽清
    def record_customer_table(
        self, order_id: int, *, table_id: int, customer_ref: str,
        customer_key: str, guest_key: str | None = None,
        actor: str = "customer", now: datetime | None = None,
    ) -> OrderEvent:
        """把会话改桌写入既有订单事件，使 DB-only 恢复不依赖 journal。"""
        with self.state_lock:
            order = self._staged_order(order_id)
            if isinstance(table_id, bool) or not isinstance(table_id, int) or not 1 <= table_id <= 999:
                raise OrderError("table_id 必须是 1–999 的整数")
            self._commit_pending_placement(order)
            moment = now or self.now()
            updated_before = order.updated_at
            version_before = order.version
            event_count_before = len(self._events.get(order.id, ()))
            table_events = [
                event for event in self._events.get(order.id, ())
                if event.detail.get("action") == "customer_table"
            ]
            previous_table_seq = max(
                (int(event.detail.get("_event_seq") or 0) for event in table_events),
                default=0,
            )
            event_id = f"customer-table:{order.id}:{previous_table_seq}:{table_id}"
            cache_key = ("customer", event_id)
            cached = self._idem.get(cache_key)
            if cached is not None:
                if (cached.order_id != order.id
                        or cached.detail.get("action") != "customer_table"
                        or cached.detail.get("table_id") != table_id
                        or cached.detail.get("customer_key") != customer_key):
                    raise OrderIdempotencyConflict("改桌请求标识已用于其他会话或桌号")
                if cache_key in self._uncommitted:
                    events = self._events.setdefault(order.id, [])
                    added = cached not in events
                    if added:
                        sequence = int(cached.detail.get("_event_seq") or 0)
                        events.append(cached)
                        events.sort(key=lambda row: int(row.detail.get("_event_seq") or 0))
                        order.updated_at = max(order.updated_at, cached.ts)
                        order.version += 1
                    try:
                        self._retry_uncommitted(order, cached)
                    except Exception:
                        if added:
                            events.remove(cached)
                            order.updated_at = updated_before
                            order.version = version_before
                        raise
                return cached
            order.updated_at = moment
            try:
                event = self._record(
                    order, order.state, order.state, actor=actor, channel="customer",
                    client_event_id=event_id, moment=moment, strict_sink=True,
                    detail={"action": "customer_table", "table_id": table_id,
                            "customer_ref": customer_ref, "customer_key": customer_key,
                            "guest_key": guest_key},
                )
                return event
            except Exception:
                events = self._events.get(order.id) or []
                event = events[-1] if len(events) > event_count_before else None
                try:
                    if event is None or self._sink is None:
                        raise
                    self._sink(order, event)
                except Exception:
                    order.updated_at = updated_before
                    order.version = version_before
                    if event is not None and event in events:
                        events.remove(event)
                    raise
                self._uncommitted.discard(cache_key)
                return event

    def urge(self, item_id: int, *, actor: str = "", now: datetime | None = None,
             channel: str = "web", client_event_id: str | None = None,
             expected_version: int | None = None) -> Order:
        """催菜。累加计数并落事件；派单排序按「催一次提前 3 分钟」生效。"""
        with self.state_lock:
            order, item = self._item(item_id)
            self._commit_pending_placement(order)
            if client_event_id:
                cached = self._idem.get((channel, client_event_id))
                if cached is not None:
                    if (cached.order_id != order.id
                            or cached.detail.get("action") != "urge"
                            or cached.detail.get("item_id") != item.id
                            or cached.actor != actor):
                        raise OrderIdempotencyConflict(
                            "催菜请求标识已用于其他订单子项或操作人")
                    cache_key = (channel, client_event_id)
                    if cache_key in self._uncommitted and self._sink is not None:
                        self._retry_uncommitted(order, cached)
                    return order
            if expected_version is not None and expected_version != order.version:
                raise StaleVersionError(
                    f"订单 {order.order_no} 已被修改（本地 v{expected_version}，"
                    f"当前 v{order.version}），请刷新后重试")
            if item.finished:
                raise OrderError(f"「{item.dish_name}」已结束，不能催菜")
            moment = now or self.now()
            before = order.state
            urge_before = item.urge_count
            updated_before = order.updated_at
            version_before = order.version
            event_count_before = len(self._events.get(order.id, ()))
            item.urge_count += 1
            order.updated_at = moment
            try:
                self._record(order, before, order.state, actor=actor, channel=channel,
                             client_event_id=client_event_id, moment=moment, detail={
                                 "action": "urge", "item_id": item.id,
                                 "urge_count": item.urge_count,
                             }, strict_sink=True)
            except Exception:
                item.urge_count = urge_before
                order.updated_at = updated_before
                order.version = version_before
                if not client_event_id:
                    events = self._events.get(order.id)
                    if events is not None and len(events) > event_count_before:
                        del events[event_count_before:]
                raise
            log.info("催菜：%s 第 %d 次", item.dish_name, item.urge_count)
            return order

    def mark_sold_out(self, dish_id: int, *, actor: str = "",
                      now: datetime | None = None) -> list[int]:
        """沽清，并**自动退掉还没派单的同一菜品**。

        已派单/已开火的不动：那些菜的材料已经配好、灶也占了，退掉只是把原料
        变成垃圾。返回被自动退掉的子项 id（调用方据此提示服务员去解释）。
        """
        dish = self.repo.set_sold_out(dish_id, True)
        moment = now or self.now()
        cancelled: list[int] = []
        for order in self.orders():
            for item in order.items:
                if item.dish_id != dish.id or item.state is not ItemState.PENDING:
                    continue
                self.move_item(
                    item.id, ItemState.CANCELLED, actor=actor, channel="web", now=moment,
                    detail={"action": "auto_cancel", "reason": f"「{dish.name}」已沽清"},
                )
                cancelled.append(item.id)
        if cancelled:
            log.info("沽清 %s：自动退掉 %d 项未派单子项", dish.name, len(cancelled))
        return cancelled

    # ------------------------------------------------------------ 重启恢复
    def export_runtime(self, order_ids: set[int] | None = None) -> dict:
        """导出已提交订单；未提交 placement 只保留在内部暂存中。"""
        selected = [
            order for order in self.orders()
            if order_ids is None or order.id in order_ids
        ]
        selected_ids = {order.id for order in selected}
        return {
            "next_order": self._next_order,
            "next_item": self._next_item,
            "orders": [
                {
                    "id": order.id, "order_no": order.order_no,
                    "table_id": order.table_id, "source": order.source,
                    "state": order.state.value, "version": order.version,
                    "promised_at": order.promised_at.isoformat() if order.promised_at else None,
                    "created_at": order.created_at.isoformat() if order.created_at else None,
                    "updated_at": order.updated_at.isoformat() if order.updated_at else None,
                    "customer_ref": order.customer_ref, "guest_key": order.guest_key,
                    "items": [
                        {"id": item.id, "order_id": item.order_id, "dish_id": item.dish_id,
                         "dish_name": item.dish_name, "qty": item.qty, "state": item.state.value,
                         "urge_count": item.urge_count, "station_id": item.station_id,
                         "note": item.note, "recipe_id": item.recipe_id,
                         "unit_price": item.unit_price}
                        for item in order.items
                    ],
                }
                for order in selected
            ],
            "events": [
                {"order_id": event.order_id, "from_state": event.from_state,
                 "to_state": event.to_state, "ts": event.ts.isoformat(),
                 "actor": event.actor, "channel": event.channel,
                 "client_event_id": event.client_event_id, "detail": event.detail}
                for order_id in sorted(selected_ids) for event in self._events.get(order_id, [])
            ],
            "idem": [
                {"channel": channel, "event_id": event_id, "order_id": event.order_id,
                  "request_snapshot": self._idem_snapshots.get((channel, event_id)),
                 "committed": (channel, event_id) not in self._uncommitted}
                for (channel, event_id), event in self._idem.items()
                if event.order_id in selected_ids
            ],
        }

    def restore_runtime(self, data: dict) -> None:
        from kitchen.domain import parse_datetime

        for row in data.get("orders") or []:
            missing_prices = [int(item["id"]) for item in row.get("items") or []
                              if item.get("unit_price") is None]
            if missing_prices:
                raise ValueError(
                    f"订单 {row['id']} 的子项 {missing_prices} 缺少历史单价快照，拒绝恢复")
            items = [OrderItem(
                id=int(item["id"]), order_id=int(item["order_id"]),
                dish_id=int(item["dish_id"]), dish_name=str(item.get("dish_name") or ""),
                qty=int(item.get("qty") or 1), state=ItemState(str(item.get("state") or "pending")),
                urge_count=int(item.get("urge_count") or 0),
                station_id=(int(item["station_id"]) if item.get("station_id") is not None else None),
                note=str(item.get("note") or ""),
                recipe_id=(int(item["recipe_id"]) if item.get("recipe_id") is not None else None),
                unit_price=float(item["unit_price"]),
            ) for item in row.get("items") or []]
            order = Order(
                id=int(row["id"]), order_no=str(row["order_no"]),
                table_id=row.get("table_id"), source=str(row.get("source") or "web"),
                state=OrderState(str(row.get("state") or "created")),
                version=int(row.get("version") or 0),
                promised_at=parse_datetime(row["promised_at"]) if row.get("promised_at") else None,
                created_at=parse_datetime(row["created_at"]) if row.get("created_at") else None,
                updated_at=parse_datetime(row["updated_at"]) if row.get("updated_at") else None,
                items=items, customer_ref=row.get("customer_ref"), guest_key=row.get("guest_key"),
            )
            self._orders[order.id] = order
        for row in data.get("events") or []:
            event = OrderEvent(
                order_id=int(row["order_id"]), from_state=str(row["from_state"]),
                to_state=str(row["to_state"]), ts=parse_datetime(row["ts"]),
                actor=str(row.get("actor") or ""), channel=str(row.get("channel") or "tft"),
                client_event_id=row.get("client_event_id"), detail=dict(row.get("detail") or {}),
            )
            self._events.setdefault(event.order_id, []).append(event)
        for row in data.get("idem") or []:
            event = next((event for event in reversed(self._events.get(int(row["order_id"]), []))
                          if event.client_event_id == row.get("event_id")
                          and event.channel == row.get("channel")), None)
            if event is not None:
                cache_key = (str(row["channel"]), str(row["event_id"]))
                self._idem[cache_key] = event
                snapshot = row.get("request_snapshot") or event.detail.get("request_snapshot")
                if snapshot:
                    self._idem_snapshots[cache_key] = str(snapshot)
                if row.get("committed", True) is False:
                    self._uncommitted.add(cache_key)
        committed_urge_counts: dict[int, int] = {}
        for order_id, events in self._events.items():
            self._event_seq_floors[order_id] = max(
                (int(event.detail.get("_event_seq") or 0) for event in events), default=0)
            for event in events:
                if event.client_event_id and (event.channel, event.client_event_id) in self._uncommitted:
                    continue
                if event.detail.get("action") != "urge":
                    continue
                item_id = int(event.detail["item_id"])
                committed_urge_counts[item_id] = max(
                    committed_urge_counts.get(item_id, 0),
                    int(event.detail.get("urge_count") or 0))
        for order in self._orders.values():
            for item in order.items:
                item.urge_count = max(item.urge_count, committed_urge_counts.get(item.id, 0))
        self.align_ids(int(data.get("next_order") or 0) - 1,
                       int(data.get("next_item") or 0) - 1)
        if self._orders:
            self.align_ids(max(self._orders), max(
                (item.id for order in self._orders.values() for item in order.items),
                default=0))

    def _commit_pending_placement(self, order: Order) -> None:
        """任何后续动作前先补交 placement，避免把未提交动作写进订单快照。"""
        for pending in self._events.get(order.id, ()):
            cache_key = (pending.channel, pending.client_event_id)
            if (pending.detail.get("action") == "place" and pending.client_event_id
                    and cache_key in self._uncommitted):
                if self._sink is None:
                    raise OrderError("下单尚未提交落库，请先重试下单")
                self._retry_uncommitted(order, pending)

    def _retry_uncommitted(self, order: Order, event: OrderEvent) -> None:
        """补写暂存事件；后续已提交的同类子项事件优先。"""
        events = self._events.get(order.id) or []
        event_index = next((index for index, row in enumerate(events) if row is event),
                           len(events) - 1)
        item_id = event.detail.get("item_id")
        target = event.detail.get("item_to")
        is_urge = event.detail.get("action") == "urge"
        superseded = item_id is not None and target is not None and any(
            later.detail.get("item_id") == item_id
            and later.detail.get("item_to") is not None
            and (later.channel, later.client_event_id) not in self._uncommitted
            for later in events[event_index + 1:]
        )
        cache_key = (event.channel, event.client_event_id)
        self._uncommitted.discard(cache_key)
        order_before = (order.state, order.updated_at, order.version)
        item_before = None
        item = None
        if not superseded and item_id is not None:
            _, item = self._item(int(item_id))
            item_before = (item.state, item.station_id, item.urge_count)
        try:
            if item is not None and target is not None:
                item.state = ItemState(str(target))
                item.station_id = event.detail.get("station_id")
                order.state = rollup_order([row.state for row in order.items])
            elif item is not None and is_urge:
                item.urge_count = max(
                    item.urge_count + 1, int(event.detail.get("urge_count") or 0))
            order.updated_at = max(order.updated_at, event.ts)
            order.version = max(order.version, len(events))
            if self._sink is not None:
                self._sink(order, event)
        except Exception:
            self._uncommitted.add(cache_key)
            order.state, order.updated_at, order.version = order_before
            if item is not None:
                item.state, item.station_id, item.urge_count = item_before
            raise

    # ------------------------------------------------------------ 内部
    def _record(
        self,
        order: Order,
        from_state: OrderState,
        to_state: OrderState,
        *,
        actor: str,
        channel: str,
        moment: datetime,
        client_event_id: str | None = None,
        detail: dict | None = None,
        strict_sink: bool = False,
    ) -> OrderEvent:
        """落一条 `order_events` 并推进版本号。

        版本号按**事件条数**递增，不按状态变化次数：同一状态下的催菜、称重
        留痕也要参与并发校验，否则「催菜」和「出餐」可以同时成功、谁也没发现
        对方存在。
        """
        # `from_state/to_state` 永远记**订单级**状态（表结构如此定义）；
        # 子项迁移附带在 `detail.item_from/item_to` 里，重放时按后者复原。
        event_detail = dict(detail or {})
        existing = self._events.get(order.id) or []
        sequence = max(
            [len(existing), self._event_seq_floors.get(order.id, 0)]
            + [int(row.detail.get("_event_seq") or 0) for row in existing]
        ) + 1
        self._event_seq_floors[order.id] = sequence
        event_detail.setdefault("_event_seq", sequence)
        event = OrderEvent(
            order_id=order.id,
            from_state=from_state.value,
            to_state=to_state.value,
            ts=moment,
            actor=actor,
            channel=channel,
            client_event_id=client_event_id,
            detail=event_detail,
        )
        self._events.setdefault(order.id, []).append(event)
        if client_event_id:
            self._idem[(channel, client_event_id)] = event
        order.version += 1
        if self._sink is not None:
            try:
                self._sink(order, event)
            except Exception:
                if strict_sink:
                    if client_event_id:
                        self._uncommitted.add((channel, client_event_id))
                    raise
                log.warning("订单落库旁路异常（订单 %s）", order.order_no, exc_info=True)
        elif client_event_id:
            self._uncommitted.discard((channel, client_event_id))
        return event
