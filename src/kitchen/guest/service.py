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

from .complaint_service import ComplaintService
from .compensation_service import CompensationService, DUAL_REVIEW  # noqa: F401
from .models import (  # noqa: F401 - 常量随门面一并导出，外部按旧路径读
    AUTO_CLOSE_CATEGORIES, EVIDENCE_KINDS, REJECT_CODES, REJECT_SUPPLEMENT_DAYS,
    SLA_SEC, Complaint, ComplaintState, Evidence, GuestError, GuestProfile,
)
from .profile_service import ProfileService

__all__ = ["GuestError", "ComplaintState", "Evidence", "Complaint",
           "GuestProfile", "GuestService", "REJECT_CODES"]


class GuestService(ComplaintService, CompensationService, ProfileService):
    """顾客域门面：档案 / 客诉 / 补偿三个服务的组合入口（挂在 `AppState.guest`）。

    外部调用方（`api/state.py`、`api/guest_api.py`、`chat.py`）只认这个类，方法名
    与签名与原单类实现逐字一致——**拆的是文件与职责边界，不是接口**。

    三个服务共用同一个实例：`_profiles` / `_complaints` / `_idem` / 幂等锁都在
    `GuestServiceBase.__init__` 里建一次，所以 `ComplaintService._view()` 可以直接
    调 `self.compensation_advice()`。MRO 顺序为客诉 → 补偿 → 档案，无同名方法冲突。
    """
