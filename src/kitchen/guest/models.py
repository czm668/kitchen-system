# -*- coding: utf-8 -*-
"""顾客域的领域模型与共享口径（原 `guest/service.py` 头部）。

从 `service.py` 原样切出：数据类、状态常量、SLA 与证据类型口径。拆成三个服务
（档案 / 客诉 / 补偿）后这些是三者共同依赖，且**没有任何行为**，所以单独成模块，
避免服务之间互相 import。域的整体说明（状态机、资金边界、持久化策略）见
`guest/service.py` 的门面文档。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

from kitchen.domain import DomainError

__all__ = ["GuestError", "ComplaintState", "Evidence", "Complaint",
           "GuestProfile", "REJECT_CODES", "REJECT_SUPPLEMENT_DAYS", "SLA_SEC",
           "AUTO_CLOSE_CATEGORIES", "EVIDENCE_KINDS"]

#: 驳回原因码 → (对客说明模板, 顾客下一步该做什么)。
#: `{days}` 由 `REJECT_SUPPLEMENT_DAYS` 填。**内部口径一概不进模板**：
#: 金额上限、双人复核、审计留痕这些只写进 `reject_reason` 给管理端看。
#: 驳回原因码 → (对客说明模板, 顾客下一步该做什么)。
#: `{days}` 由 `REJECT_SUPPLEMENT_DAYS` 填。**内部口径一概不进模板**：
#: 金额上限、双人复核、审计留痕这些只写进 `reject_reason` 给管理端看。
REJECT_CODES: dict[str, dict[str, str]] = {
    "evidence_missing": {
        "label": "缺少证据",
        "customer": "这条反馈还需要一点现场凭证才能核实。麻烦您拍一张菜品或小票照片，"
                    "在 {days} 天内从「我的工单」补充提交，我会接着跟。",
        "next": "补充现场照片或小票",
    },
    "evidence_unclear": {
        "label": "证据无法辨认",
        "customer": "您上传的照片我这边看不清关键细节。方便重新拍一张吗？"
                    "把出问题的菜拍全，{days} 天内补上就行。",
        "next": "重拍清晰照片",
    },
    "amount_exceeded": {
        "label": "诉求金额超出本单范围",
        "customer": "您提的补偿金额超出了这一单的实际消费。我按本单金额重新给您申请一版方案，"
                    "您看是否接受；有疑问可以直接回复我。",
        "next": "确认按订单金额调整方案",
    },
    "duplicate": {
        "label": "重复提交",
        "customer": "这个问题您之前已经反馈过，工单还在处理中，我先不重复开单，"
                    "避免耽误您的时间。进度可以在「我的工单」看到。",
        "next": "查看已有工单进度",
    },
    "not_eligible": {
        "label": "不符合补偿条件",
        "customer": "这条反馈我们核实后，暂时不满足补偿条件。具体原因我请值班同事"
                    "当面跟您说明，您也可以继续回复我。",
        "next": "等待门店当面说明",
    },
    "other": {
        "label": "其他",
        "customer": "这条反馈需要再核实一下，我请值班同事跟进，{days} 天内给您答复。",
        "next": "等待门店跟进",
    },
}

#: 驳回后允许补证的天数（对客承诺口径，不是系统硬限制）。
#: 驳回后允许补证的天数（对客承诺口径，不是系统硬限制）。
REJECT_SUPPLEMENT_DAYS = 7

#: 客诉 SLA（真实秒，不受演示 time_scale 影响——演示加速不该让工单瞬间超时）
#: 客诉 SLA（真实秒，不受演示 time_scale 影响——演示加速不该让工单瞬间超时）
SLA_SEC = 30 * 60
#: 自动结案允许的分类：涉及食安/异物/服务态度一律转人工
#: 自动结案允许的分类：涉及食安/异物/服务态度一律转人工
AUTO_CLOSE_CATEGORIES = ("上菜慢", "温度", "其他")
EVIDENCE_KINDS = ("photo", "text", "order_item", "log")
#: 客诉提交按幂等键分条串行；固定条带避免为每个事件号永久保留锁对象。

#: 客诉提交按幂等键分条串行；固定条带避免为每个事件号永久保留锁对象。
_SUBMIT_LOCK_STRIPES = 64


class GuestError(DomainError):
    """顾客服务域的可预期拒绝（400）。"""


class ComplaintState:
    SUBMITTED = "submitted"
    EVIDENCE_OK = "evidence_ok"
    APPROVED = "approved"
    REJECTED = "rejected"
    AUTO_CLOSED = "auto_closed"
    TERMINAL = frozenset({APPROVED, AUTO_CLOSED})


@dataclass
class Evidence:
    id: int
    kind: str
    content: str
    url: str = ""
    verified: bool = False
    verified_by: str = ""
    verified_at: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dict(id=self.id, kind=self.kind, content=self.content,
                    url=self.url, verified=self.verified,
                    verified_by=self.verified_by, verified_at=self.verified_at,
                    note=self.note)

    @classmethod
    def from_dict(cls, row: Mapping[str, Any]) -> "Evidence":
        return cls(id=int(row["id"]), kind=str(row["kind"]),
                   content=str(row.get("content") or ""),
                   url=str(row.get("url") or ""),
                   verified=bool(row.get("verified")),
                   verified_by=str(row.get("verified_by") or ""),
                   verified_at=str(row.get("verified_at") or ""),
                   note=str(row.get("note") or ""))


@dataclass
class Complaint:
    id: int
    complaint_no: str
    guest_key: str
    customer_ref: str
    table_id: int | None
    order_id: int | None
    item_id: int | None
    category: str
    text: str
    wants_refund: bool
    amount: float
    #: 下单时的订单/子项价格快照，随工单一起落盘。资金护栏以此为准，
    #: 绝不读运行时 OrderService——订单只写库、启动不回读，服务重启后查不到，
    #: 旧实现把「查不到」兜底成 cap=0，导致每笔带补偿的工单都被判「超额」。
    order_snapshot_amount: float
    method: str
    state: str
    version: int
    created_at: datetime
    updated_at: datetime
    evidences: list[Evidence] = field(default_factory=list)
    ai_suggestion: dict[str, Any] = field(default_factory=dict)
    reviewer: str = ""
    approver: str = ""
    reviewed_at: str = ""
    decided_at: str = ""
    reject_reason: str = ""
    #: 驳回原因码（见 `REJECT_CODES`），用于对客话术与统计，不直接给顾客看。
    reject_code: str = ""
    #: 对客可见的驳回说明。**内部口径（金额上限/双人复核/审计）绝不出现在这里。**
    customer_reason: str = ""
    voucher_no: str = ""
    #: 结案回访（CSAT）：score 1–5，0 表示未评价。一单只评一次。
    feedback_score: int = 0
    feedback_comment: str = ""
    feedback_at: str = ""
    #: 低分当日回访闭环：1–2 分自动建 pending 任务，店长/经理记 who/when/note 后 done。
    #: 空串表示无需回访（高分或未评），`pending`/`done` 见 followup.FOLLOWUP_STATES。
    followup_state: str = ""
    followup_due: str = ""          # 当日 23:59:59 截止（ISO 秒串）
    followup_by: str = ""
    followup_at: str = ""
    followup_note: str = ""
    #: 超时后才完成的回访。S-2：late 此前只进 history/事件/审计，
    #: 看板看不到「补做」的比例，故落库为字段供及时率口径统计。
    followup_late: bool = False
    history: list[dict[str, Any]] = field(default_factory=list)

    @property
    def terminal(self) -> bool:
        return self.state in ComplaintState.TERMINAL

    @property
    def verified_count(self) -> int:
        return sum(1 for row in self.evidences if row.verified)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "complaint_no": self.complaint_no,
            "guest_key": self.guest_key, "customer_ref": self.customer_ref,
            "table_id": self.table_id, "order_id": self.order_id,
            "item_id": self.item_id, "category": self.category,
            "text": self.text, "wants_refund": self.wants_refund,
            "amount": self.amount,
            "order_snapshot_amount": self.order_snapshot_amount,
            "method": self.method, "state": self.state,
            "version": self.version,
            "created_at": self.created_at.isoformat(timespec="seconds"),
            "updated_at": self.updated_at.isoformat(timespec="seconds"),
            "evidences": [row.to_dict() for row in self.evidences],
            "ai_suggestion": dict(self.ai_suggestion),
            "reviewer": self.reviewer, "approver": self.approver,
            "reviewed_at": self.reviewed_at, "decided_at": self.decided_at,
            "reject_reason": self.reject_reason,
            "reject_code": self.reject_code,
            "customer_reason": self.customer_reason,
            "voucher_no": self.voucher_no,
            "feedback_score": self.feedback_score,
            "feedback_comment": self.feedback_comment,
            "feedback_at": self.feedback_at,
            "followup_state": self.followup_state,
            "followup_due": self.followup_due,
            "followup_by": self.followup_by,
            "followup_at": self.followup_at,
            "followup_note": self.followup_note,
            "followup_late": self.followup_late,
            "history": list(self.history),
        }

    @classmethod
    def from_dict(cls, row: Mapping[str, Any]) -> "Complaint":
        return cls(
            id=int(row["id"]), complaint_no=str(row["complaint_no"]),
            guest_key=str(row["guest_key"]),
            customer_ref=str(row.get("customer_ref") or ""),
            table_id=row.get("table_id"), order_id=row.get("order_id"),
            item_id=row.get("item_id"), category=str(row["category"]),
            text=str(row["text"]), wants_refund=bool(row["wants_refund"]),
            amount=float(row.get("amount") or 0),
            # 兼容改造前落盘的旧工单：那时没有独立快照字段，amount 本身就是快照
            order_snapshot_amount=float(
                row.get("order_snapshot_amount")
                if row.get("order_snapshot_amount") is not None
                else (row.get("amount") or 0)),
            method=str(row.get("method") or "none"), state=str(row["state"]),
            version=int(row.get("version") or 0),
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            evidences=[Evidence.from_dict(x) for x in row.get("evidences") or ()],
            ai_suggestion=dict(row.get("ai_suggestion") or {}),
            reviewer=str(row.get("reviewer") or ""),
            approver=str(row.get("approver") or ""),
            reviewed_at=str(row.get("reviewed_at") or ""),
            decided_at=str(row.get("decided_at") or ""),
            reject_reason=str(row.get("reject_reason") or ""),
            reject_code=str(row.get("reject_code") or ""),
            customer_reason=str(row.get("customer_reason") or ""),
            voucher_no=str(row.get("voucher_no") or ""),
            feedback_score=int(row.get("feedback_score") or 0),
            feedback_comment=str(row.get("feedback_comment") or ""),
            feedback_at=str(row.get("feedback_at") or ""),
            # 兼容改造前落盘的工单：那时没有回访字段，旧低分单不当成欠回访
            followup_state=str(row.get("followup_state") or ""),
            followup_due=str(row.get("followup_due") or ""),
            followup_by=str(row.get("followup_by") or ""),
            followup_at=str(row.get("followup_at") or ""),
            followup_note=str(row.get("followup_note") or ""),
            # 兼容改造前落盘的工单：那时没有 late 字段
            followup_late=bool(row.get("followup_late") or False),
            history=[dict(x) for x in row.get("history") or ()],
        )


@dataclass
class GuestProfile:
    guest_key: str
    tags: list[str] = field(default_factory=list)
    openid: str | None = None          # 生产接微信登录后由服务端绑定
    created_at: str = ""
    portrait: str = ""
    portrait_mode: str = ""
    portrait_updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dict(guest_key=self.guest_key, tags=list(self.tags),
                    openid=self.openid, created_at=self.created_at,
                    portrait=self.portrait, portrait_mode=self.portrait_mode,
                    portrait_updated_at=self.portrait_updated_at)

    @classmethod
    def from_dict(cls, row: Mapping[str, Any]) -> "GuestProfile":
        return cls(guest_key=str(row["guest_key"]),
                   tags=[str(t) for t in row.get("tags") or ()],
                   openid=row.get("openid"),
                   created_at=str(row.get("created_at") or ""),
                   portrait=str(row.get("portrait") or ""),
                   portrait_mode=str(row.get("portrait_mode") or ""),
                   portrait_updated_at=str(row.get("portrait_updated_at") or ""))
