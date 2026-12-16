# -*- coding: utf-8 -*-
"""审计日志：谁、什么时候、对什么、从什么改成什么、结果如何。

## 为什么审计必须单列一个模块

答辩和现场复盘都会问同一个问题：「你凭什么说这个阈值没人改过？」。答不上来
就意味着「合规系统」这个说法站不住。所以凡是**写操作**（改阈值、复位联锁、
关工单、复核、改配方）都必须留痕，且要记**改前改后**——只记「谁改了什么」
在出事故时没用，看不出到底从多少改到了多少。

## 三条硬口径

1. **审计写失败不能阻断业务**。审计是旁路：磁盘满、权限错都不该让「关燃气阀」
   失败。所以 `record()` 捕获异常后记 `write_failures` 计数并继续，由快照把
   这个计数报给运维——**不能静默**，静默等于没有审计。
2. **失败的操作也要记**。被拒的复位请求（`InterlockBlocked`）比成功的那次更
   值得留痕：它证明有人试过强行复位。
3. **口令一律不进审计**。`_MASK_KEYS` 做字段级脱敏，宁可多脱不可漏。

## 哈希链（防篡改留痕）

每条落盘记录带 `prev_hash` + `record_hash`：
`record_hash = sha256(prev_hash | 规范化记录体)`，首条 `prev_hash` 为全 0。
改掉任何一行的内容、或删掉中间一行，`verify()` 都会在断点处报错并给出记录 id。

**能证明什么**：记录内容与顺序自写入后未被改动（前提是攻击者没有把整条链
重算一遍——链本身不防"有写权限的人整体重写"）。
**不能证明什么**：
- 尾部截断（删掉最后一行）链本身发现不了，需要外部锚点（定期把链头摘要另存）。
- 链改造之前的历史行没有哈希字段，`verify()` 计入 `legacy_prefix`，如实报出。
- 落盘失败的那条记录只在内存里，链头**不推进**，磁盘链保持连续。

论文与答辩材料里只能按上面三句表述，不许写成"防删改"或"不可篡改"。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

log = logging.getLogger("kitchen.api.audit")

__all__ = [
    "AuditEntry", "AuditLog", "MASK_TEXT",
    "GENESIS_HASH", "chain_digest", "verify_rows", "verify_file",
]

MASK_TEXT = "***"

#: 创世记录的 prev_hash。全 0 便于一眼看出「这是链头」，也避免与真实摘要混淆。
GENESIS_HASH = "0" * 64

#: 参与哈希计算时必须排除的键——哈希不能把自己算进去。
_HASH_KEYS = ("prev_hash", "record_hash")

#: 这些键不落审计原文。用子串匹配覆盖 `new_password` / `api_token` 等变体；
#: review_lint 的 RL003 会锁住基础键，并检查审计里的敏感字面量键。
_MASK_KEYS = (
    "password", "passwd", "pwd", "token", "secret", "authorization",
    "credential", "api_key", "apikey", "private_key", "openid", "open_id",
    "phone", "mobile",
)


def _mask(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: (MASK_TEXT if any(bad in str(key).lower() for bad in _MASK_KEYS)
                  else _mask(item))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_mask(item) for item in value]
    return value


# ------------------------------------------------------------ 哈希链
def _all_string_keys(value: Any) -> bool:
    """递归检查所有 dict 键是否都是字符串（JSON 往返不会改变键的情况下）。"""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, nested in item.items():
                if not isinstance(key, str):
                    return False
                if isinstance(nested, (dict, list, tuple)):
                    stack.append(nested)
        elif isinstance(item, (list, tuple)):
            for nested in item:
                if isinstance(nested, (dict, list, tuple)):
                    stack.append(nested)
    return True


def _canonical(row: dict[str, Any]) -> str:
    """把一行记录规范化成**唯一**的字节串。

    内存里的 tuple / 浮点与磁盘上读回来的形态必须完全一致，否则校验侧重算的
    摘要会与写入侧不同——链会自己判自己篡改。历史上这里先 `json.loads(
    json.dumps(row))` 再序列化一次，每行要跑两遍编码 + 一遍解码；审计行由
    JSON 原生类型构成时 `json.dumps` 本身就会把 tuple 输出为数组、把浮点写成
    同一格式，单次序列化结果完全相同。只有出现非字符串键（如 int 键，排序
    语义会变）时才走原来的往返路径。
    `sort_keys` 保证键序无关，`separators` 去掉多余空白。
    """
    if _all_string_keys(row):
        return json.dumps(row, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
    normalized = json.loads(json.dumps(row, ensure_ascii=False))
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def chain_digest(prev_hash: str, row: dict[str, Any]) -> str:
    """`record_hash = sha256(prev_hash | 规范化记录体)`。

    记录体**不含** `prev_hash` / `record_hash` 自身。
    """
    body = {key: value for key, value in row.items() if key not in _HASH_KEYS}
    material = f"{prev_hash}|{_canonical(body)}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def verify_rows(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """逐行重算摘要，返回链完整性结论。

    - `legacy_prefix`：链改造之前写入、**没有哈希字段**的历史行数。这些行无法
      校验，不算失败，但会如实报出来——不报就等于假装历史也被保护了。
    - `id_gap`：记录 id 不连续，说明中间有行被删掉（哪怕哈希全对）。
    - 尾部截断（删掉最后一行）**无法**由链本身发现，需要外部锚点（定期把链头
      摘要另存/打印）。这一点不许在论文里说成"防删改"。
    """
    prev = GENESIS_HASH
    checked = 0
    legacy = 0
    last_id = 0
    for row in rows:
        rec = str(row.get("record_hash") or "")
        prv = str(row.get("prev_hash") or "")
        row_id = row.get("id")
        if not rec or not prv:
            legacy += 1
            if isinstance(row_id, int):
                last_id = max(last_id, row_id)
            continue
        if isinstance(row_id, int):
            if last_id and row_id != last_id + 1:
                return {"ok": False, "checked": checked, "legacy_prefix": legacy,
                        "first_break_id": row_id, "reason": "id_gap"}
            last_id = row_id
        if prv != prev:
            return {"ok": False, "checked": checked, "legacy_prefix": legacy,
                    "first_break_id": row_id, "reason": "prev_hash_mismatch"}
        if chain_digest(prv, row) != rec:
            return {"ok": False, "checked": checked, "legacy_prefix": legacy,
                    "first_break_id": row_id, "reason": "record_hash_mismatch"}
        prev = rec
        checked += 1
    return {"ok": True, "checked": checked, "legacy_prefix": legacy,
            "first_break_id": None, "reason": "", "head": prev}


def verify_file(path: str | Path) -> dict[str, Any]:
    """校验磁盘上的 JSONL（坏行跳过，与运行时读取口径一致）。"""
    target = Path(path)
    if not target.exists():
        return {"ok": True, "checked": 0, "legacy_prefix": 0,
                "first_break_id": None, "reason": "", "head": GENESIS_HASH,
                "missing": True}
    rows: list[dict[str, Any]] = []
    for line in target.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return verify_rows(rows)


@dataclass
class AuditEntry:
    """一条审计记录。`before`/`after` 只放**变化的那几个字段**，不整份对象。"""

    id: int
    ts: float
    actor: str
    role: str
    action: str
    target: str = ""
    before: dict[str, Any] = field(default_factory=dict)
    after: dict[str, Any] = field(default_factory=dict)
    result: str = "ok"
    detail: str = ""
    source: str = ""
    #: 哈希链字段。空串 = 链改造之前的历史记录（无法校验，见 verify_rows）。
    prev_hash: str = ""
    record_hash: str = ""

    def to_payload(self) -> dict[str, Any]:
        """对外响应体。**不含**哈希字段——接口形状不变，前端与既有断言不受影响。"""
        body: dict[str, Any] = {
            "id": self.id,
            "ts": round(self.ts, 3),
            "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.ts)),
            "actor": self.actor,
            "role": self.role,
            "action": self.action,
            "result": self.result,
        }
        if self.target:
            body["target"] = self.target
        if self.before:
            body["before"] = self.before
        if self.after:
            body["after"] = self.after
        if self.detail:
            body["detail"] = self.detail
        if self.source:
            body["source"] = self.source
        return body

    def describe(self) -> str:
        delta = ""
        if self.before or self.after:
            keys = sorted(set(self.before) | set(self.after))
            delta = "；".join(
                f"{key}: {self.before.get(key, '-')} → {self.after.get(key, '-')}"
                for key in keys
            )
        tail = f"（{delta}）" if delta else ""
        return f"[{self.result}] {self.actor}({self.role}) {self.action} {self.target}{tail}"


class AuditLog:
    """有界环形日志 + 可选 JSONL 落盘。

    容量默认 2000 条：一天几百次写操作够用，又不至于把内存吃穿。落盘用
    **追加 + 单行 JSON**，崩溃时最多丢最后半行（读取侧逐行解析跳过坏行）。
    """

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        capacity: int = 2000,
        clock: Any = None,
        sql_sink: Any = None,
    ) -> None:
        if capacity < 1:
            raise ValueError("capacity 至少为 1")
        self.path = Path(path) if path is not None else None
        self.capacity = int(capacity)
        self._clock = clock or time.time
        #: SQL 双写旁路（A23）：JSONL 仍是权威留痕，audit_logs 表供跨重启
        #: SQL 查询与库体检。写失败在写器内计数，不影响内存主路径。
        self._sql_sink = sql_sink
        self._entries: deque[AuditEntry] = deque(maxlen=self.capacity)
        self._next_id = 1
        #: 链头摘要：上一条**已落盘**记录的 record_hash。
        #: 落盘失败时不推进——否则磁盘上会出现断链，校验侧看起来像被篡改。
        self._head = GENESIS_HASH
        #: 取号 + 取链头 + 落盘必须原子：服务是多线程的，两个请求同时写审计
        #: 会让两条记录抢同一个 prev_hash，链当场断掉。
        self._lock = threading.RLock()
        self.write_failures = 0
        self.dropped = 0
        if self.path is not None:
            self._load()

    # ------------------------------------------------------------ 读
    def _load(self) -> None:
        """重启后把历史读回来，否则「上次是谁改的」重启一次就查不到。"""
        if self.path is None or not self.path.exists():
            return
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            log.warning("审计日志读取失败：%s", exc)
            return
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue  # 崩溃留下的半行，跳过
            try:
                entry = AuditEntry(
                    id=int(row["id"]), ts=float(row["ts"]),
                    actor=str(row["actor"]), role=str(row["role"]),
                    action=str(row["action"]),
                    target=str(row.get("target") or ""),
                    before=dict(row.get("before") or {}),
                    after=dict(row.get("after") or {}),
                    result=str(row.get("result") or "ok"),
                    detail=str(row.get("detail") or ""),
                    source=str(row.get("source") or ""),
                    prev_hash=str(row.get("prev_hash") or ""),
                    record_hash=str(row.get("record_hash") or ""),
                )
            except (KeyError, TypeError, ValueError):
                continue
            self._entries.append(entry)
            self._next_id = max(self._next_id, entry.id + 1)
            if entry.record_hash:
                self._head = entry.record_hash

    # ------------------------------------------------------------ 写
    def record(
        self,
        *,
        actor: str,
        role: str,
        action: str,
        target: str = "",
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
        result: str = "ok",
        detail: str = "",
        source: str = "",
    ) -> AuditEntry:
        with self._lock:
            entry = AuditEntry(
                id=self._next_id,
                ts=float(self._clock()),
                actor=str(actor or "anonymous"),
                role=str(role or "-"),
                action=str(action),
                target=str(target),
                before=_mask(dict(before or {})),
                after=_mask(dict(after or {})),
                result=str(result),
                detail=str(detail),
                source=str(source),
                prev_hash=self._head,
            )
            row = self._row_of(entry)
            entry.record_hash = chain_digest(self._head, row)
            row["prev_hash"] = entry.prev_hash
            row["record_hash"] = entry.record_hash
            self._next_id += 1
            if len(self._entries) == self.capacity:
                self.dropped += 1
            self._entries.append(entry)
            if self._append_row(row):
                self._head = entry.record_hash
            if self._sql_sink is not None:
                try:
                    self._sql_sink(entry)
                except Exception:  # pragma: no cover - 写器内已吞错，双保险
                    log.warning("审计 SQL 双写异常（#%d）", entry.id, exc_info=True)
            return entry

    @staticmethod
    def _row_of(entry: AuditEntry) -> dict[str, Any]:
        """落盘行 = 对外 payload + 恒定存在的四个键。哈希就建在这一行上。"""
        row = dict(entry.to_payload())
        row.setdefault("before", entry.before)
        row.setdefault("after", entry.after)
        row.setdefault("detail", entry.detail)
        row.setdefault("source", entry.source)
        return row

    def _append_row(self, row: dict[str, Any]) -> bool:
        """追加落盘，返回是否真的落盘了。

        **任何异常都吞掉并计数**——审计不能拖垮业务。返回 False 时调用方
        不得推进链头。
        """
        if self.path is None:
            return True  # 没有落盘需求（纯内存），链照常推进
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            return True
        except OSError as exc:
            self.write_failures += 1
            log.warning("审计落盘失败（不影响业务）：%s", exc)
            return False

    def verify(self) -> dict[str, Any]:
        """校验链完整性。有落盘文件就校验磁盘（权威），否则校验内存里的行。"""
        if self.path is not None:
            return verify_file(self.path)
        rows = []
        for entry in self._entries:
            row = self._row_of(entry)
            row["prev_hash"] = entry.prev_hash
            row["record_hash"] = entry.record_hash
            rows.append(row)
        return verify_rows(rows)

    # ------------------------------------------------------------ 查
    def entries(self) -> tuple[AuditEntry, ...]:
        return tuple(self._entries)

    def tail(self, limit: int = 50) -> tuple[AuditEntry, ...]:
        if limit <= 0:
            return ()
        return tuple(list(self._entries)[-limit:])

    def filter(
        self,
        *,
        actor: str | None = None,
        action: str | None = None,
        result: str | None = None,
        since: float | None = None,
        limit: int = 200,
    ) -> tuple[AuditEntry, ...]:
        out = []
        for entry in self._entries:
            if actor and entry.actor != actor:
                continue
            if action and entry.action != action:
                continue
            if result and entry.result != result:
                continue
            if since is not None and entry.ts < since:
                continue
            out.append(entry)
        return tuple(out[-limit:] if limit > 0 else out)

    def snapshot(self) -> dict[str, Any]:
        return {
            "count": len(self._entries),
            "capacity": self.capacity,
            "dropped": self.dropped,
            "write_failures": self.write_failures,
            "next_id": self._next_id,
            "path": str(self.path) if self.path else "",
            #: 链头摘要：拿它做外部锚点（另存/打印），才能发现尾部截断。
            "chain_head": self._head,
        }

    def recent_texts(self, limit: int = 20) -> Iterable[str]:
        return (entry.describe() for entry in self.tail(limit))
