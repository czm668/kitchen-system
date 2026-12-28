# -*- coding: utf-8 -*-
"""三个顾客服务的共享底座：状态持有、journal 持久化/重放、乐观锁与轨迹。

**组合方式**：`GuestService`（`guest/service.py`）同时继承档案 / 客诉 / 补偿三个
服务，三者共用同一个实例与同一份内存态（`_profiles` / `_complaints` / `_idem`），
所以服务之间可以直接 `self.xxx()` 互调。**不要单独实例化某一个服务**：它拿不到
兄弟服务的方法，跨域调用会在运行时 AttributeError。
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

from kitchen.domain import StaleVersionError
from kitchen.process.journal import append_journal

from .llm import LLMProvider, RuleProvider
from .models import _SUBMIT_LOCK_STRIPES, Complaint, GuestProfile

log = logging.getLogger("kitchen.guest")


class GuestServiceBase:
    """挂在 `AppState.guest`，单实例。所有写操作都过 `_persist()`。"""

    def __init__(self, state, *, provider: LLMProvider | None = None,
                 journal_path: Path | None = None) -> None:
        self.state = state
        self.provider: LLMProvider = provider or RuleProvider()
        self._journal_path = journal_path
        self._profiles: dict[str, GuestProfile] = {}
        self._complaints: dict[int, Complaint] = {}
        self._llm_runs: list[dict[str, Any]] = []
        self._next_id = 1
        self._next_evidence = 1
        # (guest_key, client_event_id) → (请求快照, 原始响应)，随工单 journal 重放。
        self._idem: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
        # 锁覆盖缓存 claim → AI/动作 → ID 分配 → journal/事件/审计 → 写回缓存。
        self._submit_locks = tuple(threading.Lock()
                                   for _ in range(_SUBMIT_LOCK_STRIPES))
        self._applied, self._skipped = self._replay()
        # 对话式客服引擎：能直接办的（催菜/查单/问菜单）当场办，真投诉才建单
        from .chat import ChatService
        self.chat = ChatService(self)

    # ------------------------------------------------------------ 持久化
    def _persist(self, op: str, data: dict[str, Any]) -> bool:
        ok = append_journal(self._journal_path, {"op": op, "data": data})
        if not ok:
            log.warning("guest journal 写入失败：%s（内存态已生效）", op)
        return ok

    def save_profile(self, profile: GuestProfile) -> None:
        self._profiles[profile.guest_key] = profile
        self._persist("profile", profile.to_dict())

    def save_complaint(self, complaint: Complaint, *,
                        client_event_id: str = "",
                        request_snapshot: str = "",
                        submit_payload: dict[str, Any] | None = None) -> None:
        self._complaints[complaint.id] = complaint
        row = complaint.to_dict()
        # 幂等元数据与工单同条落盘，避免“工单已恢复但事件号丢失”的半持久化。
        if client_event_id:
            row.update(client_event_id=client_event_id,
                       request_snapshot=request_snapshot,
                       submit_payload=dict(submit_payload or {}))
        self._persist("complaint", row)

    def _replay(self) -> tuple[int, int]:
        """整单快照按序覆盖：后写覆盖先写，天然幂等，不重放 AI 调用。"""
        if self._journal_path is None or not self._journal_path.exists():
            return (0, 0)
        applied = skipped = 0
        by_no: dict[str, dict[str, Any]] = {}
        profiles: dict[str, dict[str, Any]] = {}
        idem_rows: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
        for line in self._journal_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                op, data = record.get("op"), record.get("data")
                if not isinstance(data, dict):
                    raise ValueError("data 不是对象")
                if op == "complaint":
                    by_no[str(data["complaint_no"])] = data
                    event_id = str(data.get("client_event_id") or "").strip()
                    request_snapshot = data.get("request_snapshot")
                    submit_payload = data.get("submit_payload")
                    if (event_id and isinstance(request_snapshot, str)
                            and isinstance(submit_payload, dict)):
                        idem_rows[(str(data["guest_key"]), event_id)] = (
                            request_snapshot, dict(submit_payload))
                elif op == "profile":
                    profiles[str(data["guest_key"])] = data
                else:
                    raise ValueError(f"未知 op {op}")
                applied += 1
            except (ValueError, KeyError, TypeError, OSError):
                skipped += 1
        for key, row in profiles.items():
            try:
                self._profiles[key] = GuestProfile.from_dict(row)
            except (ValueError, KeyError, TypeError):
                skipped += 1
        for row in by_no.values():
            try:
                item = Complaint.from_dict(row)
                self._complaints[item.id] = item
                self._next_id = max(self._next_id, item.id + 1)
                for ev in item.evidences:
                    self._next_evidence = max(self._next_evidence, ev.id + 1)
            except (ValueError, KeyError, TypeError):
                skipped += 1
        self._idem.update(idem_rows)
        return (applied, skipped)

    @property
    def journal_stats(self) -> dict[str, int]:
        return {"applied": self._applied, "skipped": self._skipped}

    def _guard_version(self, complaint: Complaint,
                       expected_version: int | None) -> None:
        if expected_version is not None and int(expected_version) != complaint.version:
            raise StaleVersionError(
                f"客诉 {complaint.complaint_no} 已被修改（本地 v{expected_version}，"
                f"当前 v{complaint.version}），请刷新后重试")

    def _record(self, complaint: Complaint, action: str, *, actor: str,
                detail: dict[str, Any] | None = None) -> None:
        complaint.history.append({
            "action": action, "actor": actor, "version": complaint.version,
            "time": self.state.to_datetime().isoformat(timespec="seconds"),
            "state": complaint.state, **(detail or {}),
        })
