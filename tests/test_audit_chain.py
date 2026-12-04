# -*- coding: utf-8 -*-
"""审计哈希链：写入、校验、篡改检测与已知边界。

链的口径写在 `src/kitchen/api/audit.py` 模块文档里：能证明"内容与顺序未改动"，
不能证明"尾部没被截断"，也不能防"有写权限的人整体重算一遍"。测试按这个口径
写——不许把测试写成对"不可篡改"的断言。
"""
from __future__ import annotations

import json
import threading

from kitchen.api.audit import (
    GENESIS_HASH,
    AuditLog,
    chain_digest,
    verify_file,
    verify_rows,
)


def _rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


class Test写入链:
    def test_首条prev_hash为创世值(self, tmp_path):
        log = AuditLog(tmp_path / "audit.jsonl", clock=lambda: 1000.0)
        log.record(actor="张三", role="lead", action="param.save")
        row = _rows(tmp_path / "audit.jsonl")[0]
        assert row["prev_hash"] == GENESIS_HASH
        assert len(row["record_hash"]) == 64

    def test_后一条指向前一条摘要(self, tmp_path):
        log = AuditLog(tmp_path / "audit.jsonl", clock=lambda: 0.0)
        log.record(actor="a", role="lead", action="x")
        log.record(actor="b", role="lead", action="y")
        first, second = _rows(tmp_path / "audit.jsonl")
        assert second["prev_hash"] == first["record_hash"]

    def test_摘要覆盖记录体且排除哈希字段(self):
        row = {"id": 1, "actor": "a", "action": "x"}
        base = chain_digest(GENESIS_HASH, row)
        assert chain_digest(GENESIS_HASH, {**row, "prev_hash": GENESIS_HASH}) == base
        assert chain_digest(GENESIS_HASH, {**row, "actor": "b"}) != base

    def test_对外响应不含哈希字段(self, tmp_path):
        """接口形状不能变：前端与既有断言都按 to_payload 的键来。"""
        log = AuditLog(tmp_path / "audit.jsonl", clock=lambda: 0.0)
        entry = log.record(actor="a", role="lead", action="x")
        payload = entry.to_payload()
        assert "prev_hash" not in payload and "record_hash" not in payload

    def test_落盘失败不推进链头(self, tmp_path, monkeypatch):
        """写不进去时链头必须原地不动，否则磁盘链会自己断掉。"""
        log = AuditLog(tmp_path / "audit.jsonl", clock=lambda: 0.0)
        log.record(actor="a", role="lead", action="ok")
        persisted = _rows(tmp_path / "audit.jsonl")[0]["record_hash"]

        def boom(*_args, **_kwargs):
            raise OSError("disk full")

        monkeypatch.setattr("pathlib.Path.open", boom)
        log.record(actor="a", role="lead", action="lost")
        assert log.write_failures == 1
        assert log.snapshot()["chain_head"] == persisted

    def test_重启后链头接着走(self, tmp_path):
        path = tmp_path / "audit.jsonl"
        log = AuditLog(path, clock=lambda: 0.0)
        log.record(actor="a", role="lead", action="x")
        reloaded = AuditLog(path, clock=lambda: 0.0)
        reloaded.record(actor="b", role="lead", action="y")
        rows = _rows(path)
        assert rows[1]["prev_hash"] == rows[0]["record_hash"]
        assert verify_file(path)["ok"] is True

    def test_并发写入链不交叉(self, tmp_path):
        """多线程同时写审计：取号与取链头必须原子，否则两条抢同一个 prev_hash。"""
        path = tmp_path / "audit.jsonl"
        log = AuditLog(path, clock=lambda: 0.0)

        def worker(tag: str) -> None:
            for i in range(20):
                log.record(actor=tag, role="lead", action=f"{tag}.{i}")

        threads = [threading.Thread(target=worker, args=(f"t{n}",)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        result = verify_file(path)
        assert result["ok"] is True, result
        assert result["checked"] == 80


class Test篡改检测:
    def test_改内容被发现(self, tmp_path):
        path = tmp_path / "audit.jsonl"
        log = AuditLog(path, clock=lambda: 0.0)
        for i in range(3):
            log.record(actor="a", role="lead", action=f"a{i}")
        rows = _rows(path)
        rows[1]["after"] = {"level": 999}
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                        encoding="utf-8")
        result = verify_file(path)
        assert result["ok"] is False
        assert result["reason"] == "record_hash_mismatch"
        assert result["first_break_id"] == rows[1]["id"]

    def test_删中间一行被发现(self, tmp_path):
        path = tmp_path / "audit.jsonl"
        log = AuditLog(path, clock=lambda: 0.0)
        for i in range(3):
            log.record(actor="a", role="lead", action=f"a{i}")
        rows = _rows(path)
        del rows[1]
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                        encoding="utf-8")
        result = verify_file(path)
        assert result["ok"] is False
        assert result["reason"] == "id_gap"

    def test_整条链重算能通过(self, tmp_path):
        """链不防"有写权限的人整体重写"——这条测试把边界钉死，别在论文里吹过头。"""
        path = tmp_path / "audit.jsonl"
        log = AuditLog(path, clock=lambda: 0.0)
        for i in range(3):
            log.record(actor="a", role="lead", action=f"a{i}")
        rows = _rows(path)
        rows[1]["after"] = {"level": 999}
        prev = GENESIS_HASH
        for row in rows:
            row.pop("record_hash", None)
            row["prev_hash"] = prev
            row["record_hash"] = chain_digest(prev, row)
            prev = row["record_hash"]
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                        encoding="utf-8")
        assert verify_file(path)["ok"] is True

    def test_尾部截断链本身发现不了(self, tmp_path):
        """已知边界：删掉最后一行，链依然自洽。只能靠外部锚点。"""
        path = tmp_path / "audit.jsonl"
        log = AuditLog(path, clock=lambda: 0.0)
        for i in range(3):
            log.record(actor="a", role="lead", action=f"a{i}")
        rows = _rows(path)[:-1]
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                        encoding="utf-8")
        result = verify_file(path)
        assert result["ok"] is True
        assert result["checked"] == 2


class Test历史兼容:
    def test_无哈希历史行计入legacy不算失败(self, tmp_path):
        path = tmp_path / "audit.jsonl"
        path.write_text(
            json.dumps({"id": 1, "ts": 1.0, "actor": "old", "role": "lead",
                        "action": "legacy"}, ensure_ascii=False) + "\n",
            encoding="utf-8")
        log = AuditLog(path, clock=lambda: 2.0)
        log.record(actor="new", role="lead", action="chained")
        result = verify_file(path)
        assert result["ok"] is True
        assert result["legacy_prefix"] == 1
        assert result["checked"] == 1

    def test_坏行跳过不影响校验(self, tmp_path):
        path = tmp_path / "audit.jsonl"
        log = AuditLog(path, clock=lambda: 0.0)
        log.record(actor="a", role="lead", action="x")
        with path.open("a", encoding="utf-8") as handle:
            handle.write('{"id": 99, "ts": "半行')
        assert verify_file(path)["ok"] is True

    def test_文件不存在视为空链(self, tmp_path):
        result = verify_file(tmp_path / "none.jsonl")
        assert result["ok"] is True and result["checked"] == 0

    def test_空行列表通过(self):
        assert verify_rows([])["ok"] is True


class Test内存模式:
    def test_无落盘路径也能校验(self):
        log = AuditLog(clock=lambda: 0.0)
        for i in range(3):
            log.record(actor="a", role="lead", action=f"a{i}")
        result = log.verify()
        assert result["ok"] is True and result["checked"] == 3
