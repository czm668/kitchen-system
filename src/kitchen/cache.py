# -*- coding: utf-8 -*-
"""在线点评的短时缓存（P2-1）。

日报 / 合规日报的「点评」来自在线模型，实测约 1 秒/次（网络往返为主）。
同一份数据 120 秒内反复打开页面没必要重复请求；**确定性数字照常实时算**，
这里只缓存点评文字，避免账目/结论被缓存掩盖。

只缓存**成功且通过护栏**的结果：降级或模型输出不合规都不缓存——否则网络
恢复后用户还会看到旧的兜底文字，把「已降级」误当「在线」。
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

__all__ = ["cached_comment", "clear_cache", "failure_reason", "note_failure"]

#: 短 TTL：日报不是实时盘口，2 分钟内复用足够，又不会让数据变更久不可见。
TTL_SEC = 120.0
#: 上限只是防止长时间运行把内存撑大；命中率不高时按最早时间淘汰。
MAX_ITEMS = 64

#: 失败短缓存：断网时在线超时 12s，连点两次日报会等 24s。记住失败原因
#: 30s，命中直接降级并复用原原因（不改变对外展示的 degraded_reason）。
FAIL_TTL_SEC = 30.0
_MAX_FAILURES = 64

_cache: dict[str, tuple[float, str]] = {}
_failures: dict[str, tuple[float, str]] = {}
_lock = threading.Lock()


def _token(key: str, facts: Any) -> str:
    return key + ":" + json.dumps(
        facts, sort_keys=True, ensure_ascii=False, default=str)


def cached_comment(
    key: str,
    facts: Any,
    compute: Callable[[], str],
    *,
    ttl: float = TTL_SEC,
) -> str:
    """同 `key + facts` 在 TTL 内命中缓存，否则执行 `compute` 并缓存。"""
    token = _token(key, facts)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(token)
        if hit is not None and now - hit[0] < ttl:
            return hit[1]
    text = compute()
    with _lock:
        _cache[token] = (now, text)
        if len(_cache) > MAX_ITEMS:
            keep = sorted(_cache.items(), key=lambda item: item[1][0])[-MAX_ITEMS:]
            _cache.clear()
            _cache.update(dict(keep))
    return text


def note_failure(
    key: str, facts: Any, exc: BaseException, *, ttl: float = FAIL_TTL_SEC,
) -> str:
    """记住一次在线失败，返回与原先一致的 `degraded_reason` 文本。"""
    token = _token(key, facts)
    reason = f"{type(exc).__name__}: {str(exc)[:60]}"
    with _lock:
        _failures[token] = (time.monotonic() + ttl, reason)
        if len(_failures) > _MAX_FAILURES:
            _failures.clear()
    return reason


def failure_reason(key: str, facts: Any) -> str | None:
    """TTL 内返回上次失败原因；过期返回 None（允许重试）。"""
    token = _token(key, facts)
    now = time.monotonic()
    with _lock:
        item = _failures.get(token)
        if item is None:
            return None
        until, reason = item
        if now >= until:
            _failures.pop(token, None)
            return None
        return reason


def clear_cache() -> None:
    """测试/配置切换时清空（provider 从 rule 切 live 后不该吃旧结果）。"""
    with _lock:
        _cache.clear()
        _failures.clear()