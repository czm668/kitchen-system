# -*- coding: utf-8 -*-
"""P2 脱敏不变量：任意嵌套结构进审计后，敏感值明文不出现落盘内容里。

生成器只造合法结构：字典/列表任意嵌套，键名取 `_MASK_KEYS` 的大小写与组合
变体（`new_password` / `X-Authorization` / `mobileNo` / `userApikey` …）。每个
敏感值带唯一哨兵前缀，落盘文本里搜不到才算通过。
"""
from __future__ import annotations

import json

from framework import DEFAULT_CASES, DEFAULT_SEED, run_property
from kitchen.api.audit import MASK_TEXT, AuditLog

#: 与 audit._MASK_KEYS 同源的变体键名；刻意包含大小写、前缀、后缀与连字符。
_MASK_KEY_VARIANTS = (
    "password", "new_password", "PASSWORD", "user_password", "passwd", "pwd",
    "token", "api_token", "access_token", "secret", "client_secret",
    "authorization", "X-Authorization", "credential", "credential_data",
    "api_key", "apikey", "userApikey", "private_key", "openid", "open_id",
    "OPENID", "phone", "phone_number", "mobile", "mobileNo",
)

_BENIGN_KEYS = ("level", "zone", "metric", "note", "count", "label", "enabled")


def _token(rng) -> str:
    return "".join(rng.choice("0123456789abcdef") for _ in range(16))


def _build_node(rng, depth, token, counter, leaked):
    if depth <= 0 or rng.random() < 0.25:
        return rng.choice((rng.randint(-999, 999), "text", True, None))
    if rng.random() < 0.4:
        return [_build_node(rng, depth - 1, token, counter, leaked)
                for _ in range(rng.randint(0, 3))]
    node = {}
    for _ in range(rng.randint(1, 3)):
        if rng.random() < 0.5:
            key = rng.choice(_MASK_KEY_VARIANTS)
            sentinel = f"LEAK{token}-{counter[0]}"
            counter[0] += 1
            leaked.add(sentinel)
            node[key] = (sentinel if rng.random() < 0.5
                         else [sentinel, {key.lower(): sentinel}])
        else:
            node[rng.choice(_BENIGN_KEYS)] = _build_node(
                rng, depth - 1, token, counter, leaked)
    return node


def _generate(rng):
    token = _token(rng)
    counter = [0]
    leaked: set[str] = set()
    payload: dict = {
        "level": rng.randint(0, 3),
        "note": f"case-{token}",
    }
    # 顶层至少两个敏感键，确保 _mask 的字段级替换一定发生
    for _ in range(rng.randint(2, 3)):
        key = rng.choice(_MASK_KEY_VARIANTS)
        sentinel = f"LEAK{token}-{counter[0]}"
        counter[0] += 1
        leaked.add(sentinel)
        payload[key] = sentinel
    payload["nested"] = _build_node(rng, rng.randint(1, 4), token, counter, leaked)
    return token, payload, frozenset(leaked)


def test_P2_敏感值明文不落盘(tmp_path):
    def check(sample):
        token, payload, leaked = sample
        path = tmp_path / f"{token}.jsonl"
        log = AuditLog(path, clock=lambda: 1000.0)
        entry = log.record(
            actor="a", role="lead", action="param.save",
            before=payload, after={"nested": payload},
        )

        text = path.read_text(encoding="utf-8")
        for sentinel in leaked:
            assert sentinel not in text, f"敏感明文落盘：{sentinel}"
        assert MASK_TEXT in text, "至少应有一个字段被替换为 ***"

        # 内存对象同样脱敏：对外 payload 也不能带明文
        memory = json.dumps({"before": entry.before, "after": entry.after},
                            ensure_ascii=False)
        for sentinel in leaked:
            assert sentinel not in memory, f"内存审计对象仍含明文：{sentinel}"

    run_property("P2_脱敏_敏感值明文不落盘", _generate, check,
                 seed=DEFAULT_SEED, cases=DEFAULT_CASES)
