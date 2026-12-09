# -*- coding: utf-8 -*-
"""备份恢复演练（DR drill）：证明备份可恢复且数据逐表一致。

备份没演练过 = 不可信。本脚本造一个含数据的样例 var/ 与 runtime.db，调用
`tools/backup.py` 真实备份，再解包恢复到独立目录，逐表比对内容指纹与 var 文件
集合一致，并报告 RTO（备份+恢复耗时）/ RPO（快照时刻）。

用法::

    python tools/dr_drill.py              # 默认在临时目录演练，不污染仓库
    python tools/dr_drill.py --workdir D:/tmp/dr   # 指定工作目录

退出码：0 = 恢复一致（PASS），1 = 失败。
"""
from __future__ import annotations

import argparse
import hashlib
import sqlite3
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backup as backup_mod  # noqa: E402


def _build_sample(var_dir: Path, db_path: Path) -> None:
    var_dir.mkdir(parents=True, exist_ok=True)
    (var_dir / "audit_chain_anchor.jsonl").write_text('{"seq": 1}\n', encoding="utf-8")
    (var_dir / "runtime_rules_latch.json").write_text("[]", encoding="utf-8")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE sensor_readings(id INTEGER PRIMARY KEY, t REAL, gas REAL)")
        conn.execute("CREATE TABLE orders(id INTEGER PRIMARY KEY, state TEXT)")
        conn.executemany(
            "INSERT INTO sensor_readings(t, gas) VALUES(?, ?)",
            [(1.0, 0.1), (2.0, 0.2), (3.0, 0.3)])
        conn.executemany("INSERT INTO orders(state) VALUES(?)", [("created",), ("served",)])
        conn.commit()
    finally:
        conn.close()


def _fingerprint(db_path: Path) -> dict[str, str]:
    """逐表内容指纹：表名 -> "Nrows/<sha256 前16位>"。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        result: dict[str, str] = {}
        for name in tables:
            rows = conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()
            digest = hashlib.sha256(repr(rows).encode("utf-8")).hexdigest()[:16]
            result[name] = f"{len(rows)}rows/{digest}"
        return result
    finally:
        conn.close()


def _var_files(var_dir: Path) -> list[str]:
    return sorted(p.relative_to(var_dir).as_posix() for p in var_dir.rglob("*") if p.is_file())


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="备份恢复演练（DR drill）")
    parser.add_argument("--workdir", default=None, help="演练工作目录（默认临时目录）")
    args = parser.parse_args(argv[1:])

    work = Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp(prefix="dr_drill_"))
    var_dir = work / "var"
    db_path = var_dir / "runtime.db"
    out_dir = work / "backups"
    restore_dir = work / "restore"

    _build_sample(var_dir, db_path)
    before = _fingerprint(db_path)
    files_before = _var_files(var_dir)

    t0 = time.perf_counter()
    code = backup_mod.main(["--var", str(var_dir), "--db", str(db_path),
                            "--out", str(out_dir), "--keep", "1"])
    if code != 0:
        print(f"FAIL: 备份失败 code={code}")
        return 1
    archives = sorted(out_dir.glob("kitchen_backup_*.zip"))
    if not archives:
        print("FAIL: 未生成备份归档")
        return 1
    archive = archives[-1]

    restore_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as handle:
        handle.extractall(restore_dir)
    restored_db = restore_dir / "db" / db_path.name
    if not restored_db.is_file():
        print(f"FAIL: 恢复后缺 db/{db_path.name}")
        return 1
    t1 = time.perf_counter()

    after = _fingerprint(restored_db)
    files_after = _var_files(restore_dir / "var")
    rto_ms = (t1 - t0) * 1000

    print(f"备份归档: {archive.name} ({archive.stat().st_size / 1024:.1f} KB)")
    print(f"RTO(备份+恢复): {rto_ms:.0f} ms；RPO: 快照时刻={time.strftime('%H:%M:%S')}，无数据延迟")
    print(f"DB 指纹(前): {before}")
    print(f"DB 指纹(后): {after}")
    print(f"var 文件数: 前={len(files_before)} 后={len(files_after)}")

    ok = True
    if before != after:
        print("FAIL: 恢复后 DB 内容与备份前不一致")
        ok = False
    if files_before != files_after:
        print("FAIL: var 文件集合不一致")
        ok = False
    if ok:
        print("PASS: 备份可恢复且数据逐表一致")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))