# -*- coding: utf-8 -*-
"""顾客域拆分后的服务级单测（档案 / 客诉 / 补偿）。

拆 `guest/service.py`（1533 行）为三个服务后，HTTP 层测试只能证明「接口没变」，
无法定位某个服务自己的分支。这里直接构造门面实例（`GuestService`），用最小
假 state 逐条覆盖三个服务原有的判定分支：

- 档案：标签白名单、画像缓存、统计聚合与时段口径
- 客诉：时效排序、SLA 超时、证据校验、幂等缓存、评分与回访前置条件
- 补偿：建议矩阵、订单快照上限、终审权限与证据前置
- 结构：三个服务各自独立成模块，门面只做组合（防止方法被搬回门面）
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from kitchen.domain import CST, InvalidTransition, NotFoundError
from kitchen.guest.complaint_service import ComplaintService
from kitchen.guest.compensation_service import CompensationService
from kitchen.guest.models import Complaint, ComplaintState, Evidence, GuestError
from kitchen.guest.profile_service import ProfileService
from kitchen.guest.service import GuestService
from kitchen.guest.service_base import GuestServiceBase


# ---------------------------------------------------------------- 最小假 state
class _Item:
    def __init__(self, id: int, dish_name: str, qty: int = 1,
                 amount: float = 0.0, state: str = "cooking",
                 urge_count: int = 0, finished: bool = False) -> None:
        self.id = id
        self.dish_name = dish_name
        self.qty = qty
        self.amount = amount
        self.state = state
        self.urge_count = urge_count
        self.finished = finished


class _Order:
    def __init__(self, id: int, guest_key: str, amount: float,
                 created_at: datetime, items: list[_Item],
                 order_no: str = "") -> None:
        self.id = id
        self.guest_key = guest_key
        self.amount = amount
        self.created_at = created_at
        self.items = items
        self.order_no = order_no or f"O{id:03d}"


class _Orders:
    def __init__(self, orders: list[_Order] | None = None) -> None:
        self._orders = list(orders or [])
        self.urged: list[int] = []

    def orders(self) -> list[_Order]:
        return list(self._orders)

    def order(self, order_id: int) -> _Order:
        for order in self._orders:
            if order.id == order_id:
                return order
        raise KeyError(order_id)

    def urge(self, item_id: int, *, actor: str, now: datetime) -> None:
        self.urged.append(item_id)
        for order in self._orders:
            for item in order.items:
                if item.id == item_id:
                    item.urge_count += 1


class _Customer:
    def __init__(self) -> None:
        self.tokens: dict[str, dict] = {}

    def issue(self, token: str, guest_key: str, *, order_ids: list[int] | None = None) -> None:
        self.tokens[token] = {
            "guest_key": guest_key, "customer_ref": f"ref-{guest_key}",
            "table_id": 3, "order_ids": list(order_ids or []),
        }

    def require_guest(self, token: str, guest_key: str) -> dict:
        found = self.tokens.get(str(token))
        if found is None or found["guest_key"] != str(guest_key):
            raise GuestError("桌台令牌无效或不属于该顾客")
        return found

    def order_ids_of(self, token: str) -> list[int]:
        return list(self.tokens.get(str(token), {}).get("order_ids", []))


class _Audit:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def record(self, **kwargs) -> None:
        self.rows.append(kwargs)


class _State:
    def __init__(self, orders: list[_Order] | None = None) -> None:
        self.orders = _Orders(orders)
        self.customer = _Customer()
        self.audit = _Audit()
        self.events: list[tuple[str, dict]] = []
        self.now = datetime(2026, 12, 28, 12, 0, tzinfo=CST)

    def to_datetime(self) -> datetime:
        return self.now

    def emit(self, topic: str, payload: dict) -> None:
        self.events.append((topic, payload))


@pytest.fixture()
def state() -> _State:
    return _State()


@pytest.fixture()
def guest(state: _State, tmp_path) -> GuestService:
    return GuestService(state, journal_path=tmp_path / "guest.jsonl")


def _complaint(**overrides) -> Complaint:
    base = dict(
        id=1, complaint_no="C1228-001", guest_key="g-1", customer_ref="ref-g-1",
        table_id=3, order_id=None, item_id=None, category="温度",
        text="菜凉了，麻烦看一下", wants_refund=False, amount=0.0,
        order_snapshot_amount=0.0, method="none", state=ComplaintState.SUBMITTED,
        version=1, created_at=datetime(2026, 12, 28, 12, 0, tzinfo=CST),
        updated_at=datetime(2026, 12, 28, 12, 0, tzinfo=CST),
    )
    base.update(overrides)
    return Complaint(**base)


# ---------------------------------------------------------------- 结构
class TestStructure:
    def test_三个服务各自独立成模块(self):
        for cls in (ComplaintService, CompensationService, ProfileService):
            assert cls.__module__ in {
                "kitchen.guest.complaint_service",
                "kitchen.guest.compensation_service",
                "kitchen.guest.profile_service",
            }
            assert issubclass(cls, GuestServiceBase)

    def test_门面只做组合且方法落在对应服务(self):
        assert GuestService.__mro__[1:5] == (
            ComplaintService, CompensationService, ProfileService, GuestServiceBase)
        # 关键方法必须仍由各自服务定义，避免后续改动把职责又搬回门面
        assert GuestService._view.__qualname__.startswith("ComplaintService.")
        assert GuestService.approve.__qualname__.startswith("CompensationService.")
        assert GuestService.portrait.__qualname__.startswith("ProfileService.")
        assert GuestService._persist.__qualname__.startswith("GuestServiceBase.")
        # 门面自己不再实现业务方法
        assert "__init__" not in GuestService.__dict__


# ---------------------------------------------------------------- 档案
class TestProfileService:
    def test_guest_key_为空或超长被拒(self, guest):
        with pytest.raises(GuestError):
            guest.bind("")
        with pytest.raises(GuestError):
            guest.bind("k" * 65)

    def test_标签只收白名单且可累积(self, guest):
        guest.bind("g-1", ["忌辣", "编的标签"])
        profile = guest.bind("g-1", ["免葱", "忌辣"])
        assert profile.tags == sorted({"忌辣", "免葱"})

    def test_未开桌查档案报不存在(self, guest):
        with pytest.raises(NotFoundError):
            guest.profile("g-none")

    def test_统计聚合_菜品按次数排序且只取前三(self, state, guest):
        state.orders._orders = [
            _Order(1, "g-1", 58.0, datetime(2026, 12, 28, 12, 10, tzinfo=CST), [
                _Item(11, "宫保鸡丁", qty=2, urge_count=1),
                _Item(12, "米饭", qty=1),
            ]),
            _Order(2, "g-1", 32.5, datetime(2026, 12, 28, 12, 40, tzinfo=CST), [
                _Item(21, "米饭", qty=2),
                _Item(22, "酸梅汤", qty=1),
                _Item(23, "拍黄瓜", qty=1),
            ]),
            _Order(3, "g-2", 99.0, datetime(2026, 12, 28, 12, 50, tzinfo=CST), [
                _Item(31, "水煮鱼", qty=1),
            ]),
        ]
        guest.bind("g-1", ["忌辣"])
        facts = guest.stats_of("g-1")
        assert facts["order_count"] == 2
        assert facts["top_dishes"][0] == "米饭"
        assert len(facts["top_dishes"]) == 3
        assert facts["urge_total"] == 1
        assert facts["total_amount"] == 90.5
        assert facts["daypart"] == "午餐"
        assert facts["tags"] == ["忌辣"]

    def test_时段口径_晚餐与平局(self, state, guest):
        state.orders._orders = [
            _Order(1, "g-1", 10.0, datetime(2026, 12, 28, 18, 10, tzinfo=CST), []),
        ]
        assert guest.stats_of("g-1")["daypart"] == "晚餐"
        state.orders._orders.append(
            _Order(2, "g-1", 10.0, datetime(2026, 12, 28, 11, 10, tzinfo=CST), []))
        assert guest.stats_of("g-1")["daypart"] == ""

    def test_画像先生成后走缓存并可强制刷新(self, guest):
        guest.bind("g-1")
        first = guest.portrait("g-1")
        assert first["cached"] is False and first["ai"]["mode"]
        cached = guest.portrait("g-1")
        assert cached["cached"] is True and "ai" not in cached
        refreshed = guest.portrait("g-1", refresh=True)
        assert refreshed["cached"] is False and refreshed["ai"]["mode"]

    def test_LLM调用审计定长两百(self, guest):
        guest.bind("g-1")
        for _ in range(205):
            guest.portrait("g-1", refresh=True)
        assert len(guest._llm_runs) == 200
        assert len(guest.llm_runs(10)) == 10


# ---------------------------------------------------------------- 客诉
class TestComplaintService:
    def test_列表按提交时间倒序(self, guest):
        early = _complaint(id=1, complaint_no="C1",
                           created_at=datetime(2026, 12, 28, 9, 0, tzinfo=CST))
        late = _complaint(id=2, complaint_no="C2", guest_key="g-2",
                          created_at=datetime(2026, 12, 28, 11, 0, tzinfo=CST))
        guest.save_complaint(early)
        guest.save_complaint(late)
        assert [c.complaint_no for c in guest.all_complaints()] == ["C2", "C1"]

    def test_时间戳缺失时排序不炸(self):
        broken = _complaint(id=1, created_at=None)
        normal = _complaint(id=2, complaint_no="C2")
        assert ComplaintService._timeliness_key(broken) == (0.0, -1)
        assert ComplaintService._timeliness_key(normal)[1] == -2

    def test_按顾客过滤与待办计数(self, guest):
        guest.save_complaint(_complaint(id=1, guest_key="g-1"))
        guest.save_complaint(_complaint(id=2, complaint_no="C2", guest_key="g-2",
                                        state=ComplaintState.APPROVED))
        assert [c.id for c in guest.complaints_of("g-1")] == [1]
        assert guest.pending_count == 1
        assert guest._unsettled_count("g-1") == 1
        assert guest._unsettled_count("g-2") == 0

    def test_SLA超时用真实墙钟(self, guest):
        stale = _complaint(updated_at=datetime.now(CST) - timedelta(minutes=40))
        fresh = _complaint(id=2, complaint_no="C2",
                           updated_at=datetime.now(CST))
        guest.save_complaint(stale)
        guest.save_complaint(fresh)
        assert guest.overdue() == ["C1228-001"]

    def test_证据类型白名单与条数上限(self, guest):
        with pytest.raises(GuestError):
            guest._build_evidences([{"kind": "video", "content": "x"}])
        rows = guest._build_evidences([
            {"kind": "text", "content": f"证据{i}"} for i in range(8)
        ])
        assert len(rows) == 5
        assert [r.id for r in rows] == [1, 2, 3, 4, 5]

    def test_图片证据必须走本站地址且空内容跳过(self, guest):
        with pytest.raises(GuestError):
            guest._build_evidences([{"kind": "photo", "url": "http://evil/x.png"}])
        skipped = guest._build_evidences([{"kind": "photo"}, {"kind": "text"}])
        assert skipped == []
        kept = guest._build_evidences([{"kind": "photo", "url": "/api/x.png"}])
        assert kept[0].content == "[图片证据]"

    def test_提交_文本过短与补偿方式非法(self, state, guest):
        state.customer.issue("tk", "g-1")
        with pytest.raises(GuestError):
            guest.submit(token="tk", guest_key="g-1", text="凉")
        with pytest.raises(GuestError):
            guest.submit(token="tk", guest_key="g-1", text="菜凉了麻烦看一下",
                         wants_refund=True, method="cash")

    def test_补偿必须关联订单(self, state, guest):
        state.customer.issue("tk", "g-1")
        with pytest.raises(GuestError):
            guest.submit(token="tk", guest_key="g-1", text="菜凉了麻烦看一下",
                         wants_refund=True, method="redo")

    def test_订单不属于当前桌台被拒(self, state, guest):
        state.customer.issue("tk", "g-1")
        state.orders._orders = [_Order(9, "g-1", 20.0, state.now, [
            _Item(91, "米饭")])]
        with pytest.raises(NotFoundError):
            guest.submit(token="tk", guest_key="g-1", text="菜凉了麻烦看一下",
                         order_id=9)

    def test_幂等键命中返回同一响应且拒改内容(self, state, guest):
        state.customer.issue("tk", "g-1")
        first = guest.submit(token="tk", guest_key="g-1",
                             text="等了很久还没上菜，请尽快处理",
                             client_event_id="evt-1")
        again = guest.submit(token="tk", guest_key="g-1",
                             text="等了很久还没上菜，请尽快处理",
                             client_event_id="evt-1")
        assert again == first
        with pytest.raises(GuestError):
            guest.submit(token="tk", guest_key="g-1",
                         text="换个说法再提交一次",
                         client_event_id="evt-1")

    def test_评分只收1到5且一单一次(self, state, guest):
        state.customer.issue("tk", "g-1")
        guest.save_complaint(_complaint(state=ComplaintState.AUTO_CLOSED))
        with pytest.raises(GuestError):
            guest.feedback(1, token="tk", guest_key="g-1", score=9)
        guest.feedback(1, token="tk", guest_key="g-1", score=5, comment="还行")
        with pytest.raises(GuestError):
            guest.feedback(1, token="tk", guest_key="g-1", score=4)

    def test_未结案工单不能评价(self, state, guest):
        state.customer.issue("tk", "g-1")
        guest.save_complaint(_complaint())
        with pytest.raises(InvalidTransition):
            guest.feedback(1, token="tk", guest_key="g-1", score=5)

    def test_没有待办回访任务不许回访(self, guest):
        guest.save_complaint(_complaint(state=ComplaintState.APPROVED))
        with pytest.raises(InvalidTransition):
            guest.followup(1, actor="admin", role="manager", note="已电话联系")

    def test_驳回必须填原因且原因码白名单(self, guest):
        guest.save_complaint(_complaint())
        with pytest.raises(GuestError):
            guest.reject(1, actor="admin", role="manager", reason="  ")
        with pytest.raises(GuestError):
            guest.reject(1, actor="admin", role="manager", reason="不合格",
                         reason_code="乱写")


# ---------------------------------------------------------------- 补偿
class TestCompensationService:
    def test_补偿建议读接管级别与订单快照(self, guest):
        plain = _complaint(state=ComplaintState.EVIDENCE_OK,
                           order_snapshot_amount=58.0)
        advice = guest.compensation_advice(plain)
        assert advice["tier"] and "suggest" in advice
        urgent = _complaint(
            state=ComplaintState.EVIDENCE_OK, wants_refund=True, amount=58.0,
            order_snapshot_amount=58.0,
            ai_suggestion={"handling": {"escalation": {"level": "human_now"}}})
        assert guest.compensation_advice(urgent)["tier"] != advice["tier"]

    def test_订单上限优先快照并回退金额(self, guest):
        assert guest._order_cap(_complaint(order_snapshot_amount=88.0)) == 88.0
        assert guest._order_cap(
            _complaint(order_snapshot_amount=0.0, amount=12.5)) == 12.5
        assert guest._order_cap(
            _complaint(order_snapshot_amount=0.0, amount=0.0)) == 0.0

    def test_终审只有经理(self, guest):
        guest.save_complaint(_complaint(state=ComplaintState.EVIDENCE_OK))
        with pytest.raises(GuestError):
            guest.approve(1, actor="lead01", role="lead")

    def test_证据未核实不能终审(self, guest):
        guest.save_complaint(_complaint(state=ComplaintState.SUBMITTED))
        with pytest.raises(InvalidTransition):
            guest.approve(1, actor="admin", role="manager")

    def test_核实后才能终审并出凭证(self, guest):
        guest.save_complaint(_complaint(
            state=ComplaintState.EVIDENCE_OK,
            evidences=[Evidence(id=1, kind="text", content="照片", verified=True,
                                verified_by="lead01")],
            order_snapshot_amount=58.0))
        row = guest.approve(1, actor="admin", role="manager", method="redo")
        assert row["state"] == ComplaintState.APPROVED
        assert row["voucher_no"].startswith("V")

    def test_已结案不能重复处理(self, guest):
        guest.save_complaint(_complaint(state=ComplaintState.APPROVED))
        with pytest.raises(InvalidTransition):
            guest.resolve(1, actor="admin", role="manager")

    def test_单人直通无证据时按订单快照补证(self, guest):
        # 运行时订单读不到（KeyError）→ 必须退回工单快照，而不是卡在「没有证据」
        guest.save_complaint(_complaint(
            state=ComplaintState.SUBMITTED, order_id=77,
            order_snapshot_amount=42.0))
        row = guest.resolve(1, actor="admin", role="manager", method="waive")
        assert row["state"] == ComplaintState.APPROVED
        assert row["evidences"][0]["kind"] == "order_item"
        assert "42.00" in row["evidences"][0]["content"]
