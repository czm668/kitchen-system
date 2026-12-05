# -*- coding: utf-8 -*-
"""A10 审计链外部锚点（运行时侧）。

E1 的已知边界：删末行（尾部截断）后哈希链自身仍 ``ok=true``。本模块把
``AuditLog.snapshot()["chain_head"]``、记录数与审计文件 SHA256 写到**审计文件之外**
的独立 JSONL，并可周期性重锚；``check_anchor`` 用于后来比对。

边界（答辩时按此表述）：

- 只证明「当前链头与最近一次锚点不一致」→ 有改动待查；不证明谁改的。
- 锚点文件本身不防改写；生产须把 ``record_once`` 的 ``AUDIT_ANCHOR`` 日志行
  收进异机 / 集中日志，本地 JSONL 只是便捷副本。
- 不新增接口 / 迁移 / 表，不引入三方依赖；默认关闭，由服务入口显式开启。
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def capture_audit(audit: Any) -> dict[str, Any]:
    """从 AuditLog 实例取一份可落盘的锚点快照（不修改审计日志）。"""
    snap = audit.snapshot()
    state: dict[str, Any] = {
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "chain_head": str(snap.get("chain_head") or ""),
        "count": int(snap.get("count") or 0),
        "capacity": int(snap.get("capacity") or 0),
        "dropped": int(snap.get("dropped") or 0),
        "next_id": int(snap.get("next_id") or 0),
    }
    path = getattr(audit, "path", None)
    if path is not None and Path(path).is_file():
        state["audit_path"] = str(path)
        state["audit_sha256"] = _sha256(Path(path))
    return state


def append_anchor(path: Path, state: dict[str, Any]) -> None:
    """追加一条锚点记录；目录不存在时创建。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n")


def load_anchors(path: Path) -> list[dict[str, Any]]:
    """读取锚点 JSONL；空行与半行按审计文件同口径跳过。"""
    path = Path(path)
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and "chain_head" in row:
            out.append(row)
    return out


def check_anchor(current: dict[str, Any], anchors: list[dict[str, Any]]) -> list[str]:
    """与最新锚点比对；返回待查项，空列表表示一致。"""
    if not anchors:
        return ["锚点文件里没有可用记录：请先记录一条锚点"]
    latest = anchors[-1]
    issues: list[str] = []
    if current["chain_head"] != latest.get("chain_head"):
        issues.append(
            f"链头不一致：锚点 {str(latest.get('chain_head'))[:16]}… "
            f"当前 {current['chain_head'][:16]}…")
    before = int(latest.get("count") or 0)
    now = int(current.get("count") or 0)
    if now < before:
        issues.append(f"记录数回退：锚点 {before} → 当前 {now}（尾部截断特征）")
    elif now > before:
        issues.append(
            f"链头未变但记录数增加：锚点 {before} → 当前 {now}"
            "（有变化未重新锚定，需确认是否正常追加）")
    return issues


class AuditAnchor:
    """周期性锚点记录器：启停跟随 AppState，不占 HTTP 接口。"""

    def __init__(self, audit: Any, path: Path, *, interval_sec: float = 300.0,
                 log_line: bool = True) -> None:
        self.audit = audit
        self.path = Path(path)
        self.interval = max(1.0, float(interval_sec))
        self.log_line = bool(log_line)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def record_once(self) -> dict[str, Any]:
        """记录一条锚点，并把结构化行打到日志（供集中日志收集）。"""
        state = capture_audit(self.audit)
        append_anchor(self.path, state)
        if self.log_line:
            log.info("AUDIT_ANCHOR %s",
                     json.dumps(state, ensure_ascii=False, sort_keys=True))
        return state

    def start(self) -> None:
        """幂等启动；启动即锚定一次，失败只告警，不阻断服务。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        try:
            self.record_once()
        except OSError as exc:
            log.warning("审计锚点首次写入失败（下轮重试）：%s", exc)
        self._thread = threading.Thread(
            target=self._loop, name="kitchen-audit-anchor", daemon=True,
        )
        self._thread.start()

    def stop(self, *, timeout: float = 3.0) -> None:
        """停止周期线程；已写入的锚点不回滚。"""
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.record_once()
            except OSError as exc:
                log.warning("审计锚点写入失败（下轮重试）：%s", exc)
            except Exception:  # noqa: BLE001 - 后台线程异常不兜住会静默死掉，锚点将永久停更
                log.exception("审计锚点记录异常（下一轮继续）")
