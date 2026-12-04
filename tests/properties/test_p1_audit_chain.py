# -*- coding: utf-8 -*-
"""P1 审计链不变量（属性测试，补强 `test_audit_chain.py` 的 16 例举例测试）。

不变量：

1. 任意写入序列后 `verify()` 必为 ok；
2. 任意单行的内容字段被改 → 必须失败（`record_hash_mismatch`）；
3. 删除任意非末行（首行或中间行）→ 必须失败（`id_gap` 或 `prev_hash_mismatch`）。

尾部截断链本身发现不了，是源码文档写明的已知边界，因此不作为属性断言——
把测试写成「删末行也失败」等于对实现提了它不承诺的事。
"""
from __future__ import annotations

import json

from framework import AUDIT_CASES, DEFAULT_SEED, run_property
from kitchen.api.audit import AuditLog, verify_file

_ACTORS = ("张三", "李四", "tft", "web", "system")
_ACTIONS = ("param.save", "interlock.reset", "order.move", "ticket.close")
_RESULTS = ("ok", "fail", "blocked")
_FIELDS = ("actor", "role", "action", "target", "result", "detail")


def _token(rng) -> str:
    return "".join(rng.choice("0123456789abcdef") for _ in range(16))


def _generate_writes(rng):
    writes = [
        {
            "actor": rng.choice(_ACTORS),
            "role": rng.choice(("lead", "manager", "staff")),
            "action": rng.choice(_ACTIONS),
            "target": f"T{rng.randint(1, 999)}",
            "result": rng.choice(_RESULTS),
            "detail": f"d{rng.randint(0, 9999)}",
        }
        for _ in range(rng.randint(1, 8))
    ]
    return _token(rng), writes


def _generate_tamper(rng):
    token, writes = _generate_writes(rng)
    index = rng.randrange(len(writes))
    field = rng.choice(_FIELDS)
    replacement = f"{writes[index][field]}·tampered{rng.randint(0, 999)}"
    return token, writes, index, field, replacement


def _generate_delete(rng):
    token, writes = _generate_writes(rng)
    while len(writes) < 2:
        writes.append(dict(writes[0]))
    index = rng.randrange(len(writes) - 1)  # 只删非末行：末行截断是已知边界
    return token, writes, index


def _write(path, writes) -> AuditLog:
    log = AuditLog(path, clock=lambda: 1000.0)
    for row in writes:
        log.record(**row)
    return log


def _read(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _rewrite(path, rows) -> None:
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )


def test_P1_任意写入序列后verify为ok(tmp_path):
    def check(sample):
        token, writes = sample
        log = _write(tmp_path / f"{token}.jsonl", writes)
        result = log.verify()
        assert result["ok"] is True, result
        assert result["checked"] == len(writes), (result, len(writes))
        assert result["legacy_prefix"] == 0, result

    run_property("P1_审计链_任意写入序列后verify为ok", _generate_writes, check,
                 seed=DEFAULT_SEED, cases=AUDIT_CASES)


def test_P1_单行内容改动必失败(tmp_path):
    def check(sample):
        token, writes, index, field, replacement = sample
        path = tmp_path / f"{token}.jsonl"
        _write(path, writes)
        rows = _read(path)
        original = rows[index][field]
        assert replacement != original
        rows[index][field] = replacement
        _rewrite(path, rows)

        result = verify_file(path)
        assert result["ok"] is False, (field, replacement, result)
        assert result["reason"] == "record_hash_mismatch", result
        assert result["first_break_id"] == rows[index]["id"], result

    run_property("P1_审计链_单行内容改动必失败", _generate_tamper, check,
                 seed=DEFAULT_SEED, cases=AUDIT_CASES)


def test_P1_删除非末行必失败(tmp_path):
    def check(sample):
        token, writes, index = sample
        path = tmp_path / f"{token}.jsonl"
        _write(path, writes)
        rows = _read(path)
        del rows[index]
        _rewrite(path, rows)

        result = verify_file(path)
        assert result["ok"] is False, result
        assert result["reason"] in ("id_gap", "prev_hash_mismatch"), result
        # 断点必须落在被删位置之后的第一行，不能是别处
        assert result["first_break_id"] == rows[index]["id"], result

    run_property("P1_审计链_删除非末行必失败", _generate_delete, check,
                 seed=DEFAULT_SEED, cases=AUDIT_CASES)
