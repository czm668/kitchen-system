# -*- coding: utf-8 -*-
"""性质测试：把「没写下来的规矩」变成可执行断言（成立→锁定；不成立→留最小反例）。

用固定随机种子的批量生成替代第三方性质测试库，保证离线环境（只依赖 pytest）
也能复现；若将来引入 Hypothesis，这些用例可作为最小反例回归集。
"""
from __future__ import annotations

import json
import logging
import random
from datetime import date

import pytest

from kitchen.api.accounts import (
    _DEFAULT_DIGEST, _DEFAULT_SALT, AccountStore, DEFAULT_PASSWORD, warn_default_password,
)
from kitchen.api.audit import GENESIS_HASH, _canonical, chain_digest, verify_rows
from kitchen.api.auth import TokenSigner
from kitchen.process.qr import QrCode, QrError, encode as qr_encode, to_png as qr_png
from kitchen.process.trace import supplier_qualifications, supplier_qualifications_text
from kitchen.sqlseed import cell_value, cells, split_rows, strip_comments


# ================================================================ SQL 种子解析
def test_性质_SQL单引号双写往返():
    """规矩：SQL 字面量里的 `''` 表示一个单引号，解析结果必须与 MySQL 一致。

    这是本轮用反例找到的真实 bug：旧实现 `cell_value("'O''Brien'")` 返回
    `O''Brien`，而 MySQL 执行种子存的是 `O'Brien`，端库与库内值悄悄分叉。
    """
    rng = random.Random(20261216)
    alphabet = "ab'(),- 中文\t\n\\"
    samples = ["", "O'Brien", "a,b", "x--y", "(1,2)", "'", "''", "青椒'肉丝"]
    samples += ["".join(rng.choice(alphabet) for _ in range(rng.randint(0, 18)))
                for _ in range(120)]
    for text in samples:
        literal = "'" + text.replace("'", "''") + "'"
        assert cell_value(literal) == text, repr(text)
        # 行切分与单元格切分在含引号/逗号/括号/-- 的值面前都不能切坏
        body = "(" + literal + ", " + literal + ")"
        assert len(split_rows(body + "," + body)) == 2
        parts = cells(body)
        assert len(parts) == 2
        assert [cell_value(part) for part in parts] == [text, text]


def test_性质_注释只删除引号外的双横线():
    """规矩：`--` 只有在单引号外才是注释（含转义引号时也不能提前结束引号态）。"""
    assert strip_comments("SELECT '--not-comment'; -- comment") == (
        "SELECT '--not-comment'; ")
    assert strip_comments("SELECT 'it''s -- still string'; -- tail") == (
        "SELECT 'it''s -- still string'; ")
    assert strip_comments("SELECT 'a''b' -- c") == "SELECT 'a''b' "
    assert strip_comments("SELECT 1 -- c\nSELECT 2") == "SELECT 1 \nSELECT 2"


def test_性质_种子读取结果可变但不污染缓存(tmp_path):
    """规矩：缓存返回副本——调用方改返回行不能影响后续任何一次读取。"""
    seed = tmp_path / "seed.sql"
    seed.write_text(
        "INSERT INTO t (id, name) VALUES (1, 'a'), (2, 'b');\n", encoding="utf-8"
    )
    from kitchen.sqlseed import read_table

    rows = read_table(seed, "t")
    rows[0]["name"] = "被调用方改掉"
    assert read_table(seed, "t")[0]["name"] == "a"


def test_性质_种子文件变化后缓存自动失效(tmp_path):
    seed = tmp_path / "seed.sql"
    seed.write_text("INSERT INTO t (id, name) VALUES (1, 'a');\n", encoding="utf-8")
    from kitchen.sqlseed import read_table

    assert read_table(seed, "t") == [{"id": "1", "name": "a"}]
    seed.write_text("INSERT INTO t (id, name) VALUES (1, 'changed');\n", encoding="utf-8")
    assert read_table(seed, "t") == [{"id": "1", "name": "changed"}]


# ================================================================ 审计哈希链
def _chain(count: int) -> list[dict]:
    rows: list[dict] = []
    prev = GENESIS_HASH
    for index in range(1, count + 1):
        row = {
            "id": index, "ts": 1765800000.0 + index, "actor": "admin",
            "role": "manager", "action": "params.update", "target": f"row-{index}",
            "before": {"id": index, "upper": 0.50},
            "after": {"id": index, "upper": 0.55},
            "result": "ok", "detail": "合成链", "source": "property",
            "prev_hash": prev,
        }
        row["record_hash"] = chain_digest(prev, row)
        prev = row["record_hash"]
        rows.append(row)
    return rows


def test_性质_审计链任一字段篡改都被发现_中间删除报id_gap():
    rows = _chain(12)
    assert verify_rows(rows)["ok"] is True
    for index in (0, 5, 11):
        for field in ("actor", "action", "target", "result", "detail", "ts"):
            tampered = [dict(row) for row in rows]
            tampered[index][field] = f"{tampered[index][field]}-改"
            result = verify_rows(tampered)
            assert result["ok"] is False, (index, field)
            assert result["first_break_id"] == tampered[index]["id"]
    deleted_middle = rows[:4] + rows[5:]
    result = verify_rows(deleted_middle)
    assert result["ok"] is False and result["reason"] == "id_gap"
    # prev_hash 被改：即使有人顺手按被改的 prev_hash 重算了 record_hash，
    # 也要在前一条链头比对这一步就报 prev_hash_mismatch（而不是笼统的摘要不符）
    broken_link = [dict(row) for row in rows]
    broken_link[5]["prev_hash"] = "f" * 64
    broken_link[5]["record_hash"] = chain_digest("f" * 64, broken_link[5])
    result = verify_rows(broken_link)
    assert result["ok"] is False and result["reason"] == "prev_hash_mismatch"
    assert result["first_break_id"] == broken_link[5]["id"]


def test_性质_哈希链发现不了尾部截断_最小反例即删末行():
    """反例边界：删中间行会被 id_gap 抓住，删最后一行链本身仍判 ok。

    规矩因此不是「哈希链能发现所有删除」，而是「链只证明自上次锚定后的
    链头摘要；尾部截断必须靠外部锚点」。最小反例：两条链删最后一条。
    """
    rows = _chain(2)
    assert verify_rows(rows[:-1])["ok"] is True


def test_性质_规范化对键序无关且与非字符串键兼容():
    base = {"b": 1, "a": {"y": [1, 2], "x": "中文"}, "c": None}
    reversed_order = {"c": None, "a": {"x": "中文", "y": (1, 2)}, "b": 1}
    assert _canonical(base) == _canonical(reversed_order)
    # 非字符串键：单次 dumps 的排序语义会变，必须沿用往返归一化保持旧口径
    mixed = {10: "x", 2: "y"}
    expected = json.dumps(json.loads(json.dumps(mixed, ensure_ascii=False)),
                          ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert _canonical(mixed) == expected


# ================================================================ 供应商资质
def test_性质_供应商资质归一化幂等且文本可往返():
    samples = [
        None, "", "  ", "营业执照", "营业执照,食品生产许可证",
        "营业执照，食品生产许可证", '["营业执照", "营业执照", "健康证"]',
        ["营业执照", "食品经营许可证"], ("A", "B", "A"), '[]',
        "[]", '["a", "b"]',
    ]
    expected = [
        ("营业执照,食品生产许可证", ["营业执照", "食品生产许可证"]),
        ("营业执照，食品生产许可证", ["营业执照", "食品生产许可证"]),
        ('["营业执照", "营业执照", "健康证"]', ["营业执照", "健康证"]),
        (["营业执照", "食品经营许可证"], ["营业执照", "食品经营许可证"]),
        (("A", "B", "A"), ["A", "B"]),
        ('["a", "b"]', ["a", "b"]),
    ]
    for value in samples:
        once = supplier_qualifications(value)
        assert supplier_qualifications(once) == once, value
        for raw, want in expected:
            if raw == value:
                assert once == want, (value, once)
                break
        text = supplier_qualifications_text(value)
        if once:
            assert json.loads(text) == once
            assert supplier_qualifications(text) == once
        else:
            assert text is None


# ================================================================ 二维码
def test_性质_二维码确定性与矩阵尺寸():
    for text in ["a", "TC-DEMO-0001", "https://k.example.com/t/TC-DEMO-0001",
                 "青椒肉丝 B-DEMO-001 鲜丰肉联厂"]:
        code = qr_encode(text)
        again = qr_encode(text)
        assert code is again  # 缓存返回同一不可变对象
        assert code.size == code.version * 4 + 17
        assert len(code.modules) == code.size
        assert all(len(row) == code.size for row in code.modules)
        assert qr_encode(text, mask=0) is qr_encode(text, mask=0)
        assert qr_encode(text, mask=0) is not qr_encode(text, mask=1)
        # PNG 缓存挂在不可变 QrCode 实例上：同对象同参数命中，不同参数/不同
        # 对象（即使内容相等）输出仍逐字节一致，缓存不能串码。
        png = qr_png(code, scale=3, quiet=4)
        assert qr_png(code, scale=3, quiet=4) is png
        assert qr_png(code, scale=2, quiet=4) != png
        clone = QrCode(version=code.version, mask=code.mask, size=code.size,
                       modules=code.modules)
        assert qr_png(clone, scale=3, quiet=4) == png


def test_性质_二维码空内容与超长内容被拒绝且不污染缓存():
    with pytest.raises(QrError):
        qr_encode("")
    with pytest.raises(QrError):
        qr_encode("x" * 214)
    with pytest.raises(QrError):
        qr_encode("ok", mask=9)
    with pytest.raises(QrError):
        qr_encode("ok", version=11)
    assert qr_encode("ok").size >= 21
    with pytest.raises(QrError):
        qr_png(qr_encode("ok"), scale=0)      # 非法 scale 不得被缓存绕过


# ================================================================ 默认账号摘要
def test_默认演示账号摘要常量与PBKDF2算法一致(caplog):
    """优化只省重复推导，不改变摘要：常量必须等于 200000 轮 PBKDF2 输出。

    默认口令告警改由启动入口调用 `warn_default_password()` 打一次：构造账号表
    本身必须安静（否则批量建 store 会重复刷日志并拖慢启动）。
    """
    expected = TokenSigner("verify").digest_password(DEFAULT_PASSWORD, _DEFAULT_SALT)
    assert expected == _DEFAULT_DIGEST
    store = AccountStore(TokenSigner("verify"))
    for subject in ("admin", "lead01", "chef01", "guest"):
        account = store.accounts[subject]
        assert account.digest == _DEFAULT_DIGEST and account.salt == _DEFAULT_SALT
    assert store.check("admin", DEFAULT_PASSWORD) is not None
    assert store.check("admin", DEFAULT_PASSWORD + "x") is None
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="kitchen.api.accounts"):
        AccountStore(TokenSigner("verify"))
    assert not caplog.records, "构造默认账号表不应同步刷告警"
    with caplog.at_level(logging.WARNING, logger="kitchen.api.accounts"):
        warn_default_password()
    assert any("演示默认口令" in rec.getMessage() for rec in caplog.records)
