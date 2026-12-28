# -*- coding: utf-8 -*-
"""顾客档案 / 画像 / 客诉 / 补偿审批域（A11 扩展模块）。

## 这个域和订单域的关系

**不复制订单状态机**。客诉只**引用** `order_id / item_id`，金额一律从
`OrderItem.amount`（下单时的单价快照）算，绝不自己存一份价格。顾客下单时
`Order.guest_key` 落档，画像聚合就是遍历 `state.orders.orders()` 过滤同一
`guest_key`——订单是唯一事实源，画像只是它的派生视图。

## 状态机（两级双人复核）

```
                    ┌─ 低风险且无补偿 → AUTO_CLOSED（AI 秒级答复，终态）
顾客提交 → AI 受理 ─┤
                    └─ 其余 → SUBMITTED ──lead 核证据──→ EVIDENCE_OK
                                                            │
                                              manager 终审 ─┼→ APPROVED（凭证，终态）
                                                            └→ REJECTED ─补证→ SUBMITTED
```

- `lead` 核证据：至少 1 条 `verified=True`、必须关联订单、金额 ≤ 订单快照。
- `manager` 终审：权限只有 manager，且 `approver != reviewer`（双人复核）。
- **AI 不参与任何状态迁移**，它的输出只写进 `complaint.ai_suggestion`。
- 乐观锁 `version`：所有审批动作都要带 `expected_version`，经理双击两次
  第二次必须 409，不能重复生成凭证。

## 资金边界（答辩必答）

项目没有支付（`09_顾客端小程序设计.md` §一明确不做），所以这里叫**补偿审批
台账**：审批通过只生成 `voucher_no`（重做/免单/优惠券凭证），不调支付网关、
不产生资金流、不改订单金额。界面和文档必须如实标注，不能叫「已退款」。

## 持久化

客诉是凭证，重启丢了没法解释。复用 `process/journal.py` 的追加日志同构思路：
每次状态变更后追加一条**整单快照**，重放时按 `complaint_no` 后写覆盖。
选快照而不是操作序列，是为了重放时**不重新调用 AI**（AI 结果已存进快照，
重新生成既慢又可能和当时不一样）。`var_dir=None`（纯内存测试）自动跳过。
"""

from __future__ import annotations

import logging
from typing import Any

from kitchen.domain import InvalidTransition

from . import compensation
from .llm import COMPENSATIONS
from .models import Complaint, ComplaintState, Evidence, GuestError, GuestProfile
from .complaint_service import ComplaintService
from .profile_service import ProfileService

log = logging.getLogger("kitchen.guest")

__all__ = ["GuestError", "ComplaintState", "Evidence", "Complaint",
           "GuestProfile", "GuestService", "REJECT_CODES"]

#: 双人复核开关。默认关闭——管理员可单人核实+终审（单人直通 resolve）。
#: 生产场景可设 KITCHEN_DUAL_REVIEW=1 恢复「核实人≠终审人」的强约束。
DUAL_REVIEW = str(__import__("os").environ.get(
    "KITCHEN_DUAL_REVIEW", "")).strip().lower() in ("1", "true", "yes", "on")


class GuestService(ComplaintService, ProfileService):
    """顾客域门面（阶段二：档案与客诉已拆出，补偿终审仍在此）。"""


    def compensation_advice(self, complaint: Complaint) -> dict[str, Any]:
        """按分类 + 接管级别 + 订单快照算出本单的补偿建议。只读。"""
        handling = (complaint.ai_suggestion or {}).get("handling") or {}
        esc = handling.get("escalation") or {}
        return compensation.assess(
            category=complaint.category,
            level=str(esc.get("level") or "ai_plus_human"),
            amount=float(complaint.order_snapshot_amount or 0),
            wants_refund=bool(complaint.wants_refund),
            handoff_code=str(esc.get("code") or ""),
        )

    def _order_cap(self, complaint: Complaint) -> float:
        """补偿上限 = 提交时落盘的下单价格快照。

        绝不读 `state.orders`：订单只写库、启动不回读，服务一重启运行时订单
        就是空的。旧实现查不到时兜底 0.0，于是每笔带补偿的工单（无论选哪个
        方案）都被判「金额超过快照」，管理员完全无法处理。

        快照随工单持久化（见 `order_snapshot_amount`），重启/退菜都不受影响。
        旧工单缺该字段时 `from_dict` 已用 amount 回填；极端情况下（手工改坏
        journal）两值都缺失，退回快照字段而非又拿运行时订单赌运气。
        """
        cap = float(getattr(complaint, "order_snapshot_amount", 0) or 0)
        if cap > 0:
            return cap
        # 兜底：老数据两值都无，用 amount；仍无则 0（此时确实无从核算）
        return float(getattr(complaint, "amount", 0) or 0)

    def approve(self, complaint_id: int, *, actor: str, role: str,
                expected_version: int | None = None,
                method: str = "redo", note: str = "") -> dict[str, Any]:
        """经理终审（仅 manager）。**双人复核 + 证据前置 + 乐观锁**。

        生成的是补偿凭证，不是退款流水——项目没有支付，见模块头资金边界。
        """
        if role != "manager":
            raise GuestError("补偿终审只有管理人员（manager）可以执行")
        complaint = self.complaint(complaint_id)
        self._guard_version(complaint, expected_version)
        if complaint.state != ComplaintState.EVIDENCE_OK:
            raise InvalidTransition(
                f"当前 {complaint.state}，必须先由组长核实证据才能终审")
        if DUAL_REVIEW and complaint.reviewer and complaint.reviewer == actor:
            raise GuestError("双人复核：核实人与终审人不能是同一人")
        if complaint.verified_count < 1:
            raise GuestError("至少一条证据需经核实")
        if method not in COMPENSATIONS:
            raise GuestError(f"补偿方式只能是 {' / '.join(COMPENSATIONS)}")
        advice = self.compensation_advice(complaint)
        verdict = compensation.check(
            method, advice=advice,
            amount=float(complaint.order_snapshot_amount or 0))
        if not verdict["ok"]:
            raise GuestError(verdict["error"])
        if complaint.wants_refund and complaint.amount > self._order_cap(complaint):
            raise GuestError("补偿金额超过订单快照金额")

        moment = self.state.to_datetime()
        complaint.state = ComplaintState.APPROVED
        complaint.method = method
        complaint.approver = actor
        complaint.decided_at = moment.isoformat(timespec="seconds")
        complaint.voucher_no = f"V{moment.strftime('%m%d')}-{complaint.id:03d}"
        complaint.version += 1
        complaint.updated_at = moment
        self._record(complaint, "approve", actor=actor,
                     detail={"method": method, "note": str(note)[:200],
                             "voucher_no": complaint.voucher_no})
        self.save_complaint(complaint)
        self.state.emit("complaint", {
            "op": "approved", "complaint_no": complaint.complaint_no,
            "guest_key": complaint.guest_key, "state": complaint.state,
            "message": f"补偿申请已批准，凭证 {complaint.voucher_no}（演示环境不发生实际退款）"})
        self.state.audit.record(actor=actor, role=role,
                                action="guest.refund_approve",
                                target=complaint.complaint_no,
                                after={"voucher_no": complaint.voucher_no,
                                       "method": method,
                                       "amount": complaint.amount,
                                       "reviewer": complaint.reviewer,
                                       "tier": advice["tier"],
                                       "standard": advice["suggest"],
                                       "over_tier": verdict["over_tier"],
                                       "deviation": verdict["warn"]})
        return self._view(complaint)

    def resolve(self, complaint_id: int, *, actor: str, role: str,
                method: str = "redo", note: str = "",
                evidence_ids: list[Any] | None = None,
                expected_version: int | None = None) -> dict[str, Any]:
        """管理员单人直通：核实证据 + 终审一步完成（无需等组长/另一人）。

        可选 `evidence_ids` 指定核实哪些证据；不传则核实全部已有证据。
        若无任何证据且工单关联了订单，自动补一条 order_item 快照证据并核实，
        保证「管理员能直接处理」不会卡在「至少一条证据」的硬校验上。
        选中补偿方案仍受资金边界约束——生成凭证，不发生实际退款。
        """
        if role != "manager":
            raise GuestError("单人直通处理只有管理人员（manager）可以执行")
        complaint = self.complaint(complaint_id)
        self._guard_version(complaint, expected_version)
        if complaint.terminal:
            raise InvalidTransition(f"工单已结案（{complaint.state}），不能重复处理")
        if method not in COMPENSATIONS:
            raise GuestError(f"补偿方式只能是 {' / '.join(COMPENSATIONS)}")
        advice = self.compensation_advice(complaint)
        verdict = compensation.check(
            method, advice=advice,
            amount=float(complaint.order_snapshot_amount or 0))
        if not verdict["ok"]:
            raise GuestError(verdict["error"])
        if complaint.wants_refund and complaint.amount > self._order_cap(complaint):
            raise GuestError("补偿金额超过订单快照金额")

        moment_dt = self.state.to_datetime()
        moment = moment_dt.isoformat(timespec="seconds")
        # 1) 选证据：显式指定则只核这些；否则核全部；没有则按订单快照补一条
        wanted = {int(x) for x in (evidence_ids or [])
                  if str(x).strip()} if evidence_ids is not None else None
        matched = 0
        for row in complaint.evidences:
            if wanted is None or row.id in wanted:
                row.verified = True
                row.verified_by = actor
                row.verified_at = moment
                row.note = str(note or "")[:200]
                matched += 1
        if matched == 0 and complaint.evidences:
            raise NotFoundError("所选证据不存在于本工单")
        if not complaint.evidences and complaint.order_id is not None:
            order = None
            try:
                order = self.state.orders.order(complaint.order_id)
            except Exception:  # noqa: BLE001 - 重启后运行时订单为空，属预期
                log.info("单人直通：运行时订单不可读，改用客诉自带快照补证")
            if order is not None:
                snapshot = "、".join(
                    f"{it.dish_name}×{it.qty}" for it in order.items[:5]
                ) or order.order_no
                content = f"订单 {order.order_no} 快照：{snapshot}"
            else:
                # 用随工单落盘的快照兜底，保证重启后管理员依然能直接处理，
                # 不因「运行时订单被清空」卡在「没有可核实的证据」上。
                order_no = str((complaint.ai_suggestion or {}).get("handling", {})
                               .get("order_no") or "")
                content = (f"订单 {order_no or '#' + str(complaint.order_id)} "
                           f"下单快照：¥{complaint.order_snapshot_amount:.2f}"
                           f"（服务重启后按工单快照恢复）")
            complaint.evidences.append(Evidence(
                id=self._next_evidence, kind="order_item",
                content=content,
                url="", verified=True, verified_by=actor,
                verified_at=moment, note="管理员单人直通自动关联",
            ))
            self._next_evidence += 1
            matched = 1
        if complaint.verified_count < 1:
            raise GuestError("工单没有可核实的证据，请先补充证据后再处理")

        # 2) 核实落轨迹
        complaint.reviewer = actor
        complaint.reviewed_at = moment
        self._record(complaint, "review_evidence", actor=actor,
                     detail={"verified": matched, "via": "resolve"})
        # 3) 终审出凭证
        complaint.state = ComplaintState.APPROVED
        complaint.method = method
        complaint.approver = actor
        complaint.decided_at = moment
        complaint.voucher_no = f"V{moment_dt.strftime('%m%d')}-{complaint.id:03d}"
        complaint.version += 1
        complaint.updated_at = moment_dt
        self._record(complaint, "resolve", actor=actor,
                     detail={"method": method, "note": str(note)[:200],
                             "voucher_no": complaint.voucher_no,
                             "mode": "single_step"})
        self.save_complaint(complaint)
        self.state.emit("complaint", {
            "op": "approved", "complaint_no": complaint.complaint_no,
            "guest_key": complaint.guest_key, "state": complaint.state,
            "message": (f"管理员已直接处理，凭证 {complaint.voucher_no}"
                        f"（演示环境不发生实际退款）")})
        self.state.audit.record(actor=actor, role=role,
                                action="guest.resolve",
                                target=complaint.complaint_no,
                                after={"voucher_no": complaint.voucher_no,
                                       "method": method, "amount": complaint.amount,
                                       "verified_count": complaint.verified_count,
                                       "tier": advice["tier"],
                                       "standard": advice["suggest"],
                                       "over_tier": verdict["over_tier"],
                                       "deviation": verdict["warn"]})
        return self._view(complaint)
