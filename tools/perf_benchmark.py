# -*- coding: utf-8 -*-
"""关键路径性能基准与新旧实现对测（2026-12-16 性能/减码实验）。

只读被测代码，不修改业务数据；所有临时状态写到系统/工程外临时目录并在结束时清理。
输出 JSON 含每一项的耗时、样本数与新旧实现对照。基线实现通过 `git show
<baseline-ref>:<路径>` 载入独立模块对象，保证对照的是同一份代码快照而不是记忆里的数字。

用法::

    python tools/perf_benchmark.py --output var/perf.json
    python tools/perf_benchmark.py --baseline-ref 6c740a8 --compare
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import types
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


def _median_ms(samples_s: list[float]) -> float:
    return round(statistics.median(samples_s) * 1000.0, 4)


def _run_repeat(fn, count: int) -> list[float]:
    samples = []
    for _ in range(count):
        start = time.perf_counter()
        fn()
        samples.append(time.perf_counter() - start)
    return samples


def _median_batch(fn, *, batch: int = 1000, rounds: int = 5) -> float:
    """批量计时后除以次数：亚微秒级操作逐次计时会包含 timer 自身开销与
    100ns 量化误差，只用它会把真实吞吐压低；基线旧实现是毫秒级，逐次计时
    的 timer 开销可忽略，故对照仍可沿用逐次口径。"""
    samples = []
    for _ in range(rounds):
        start = time.perf_counter()
        for _ in range(batch):
            fn()
        samples.append((time.perf_counter() - start) / batch)
    return statistics.median(samples)


def _load_git_module(ref: str, rel_path: str) -> types.ModuleType:
    """把基线提交里的单文件模块载入独立命名空间（只支持无相对 import 的模块）。"""
    source = subprocess.check_output(
        ["git", "show", f"{ref}:{rel_path}"], cwd=ROOT, text=True, encoding="utf-8",
    )
    name = f"_bench_baseline_{Path(rel_path).stem}"
    module = types.ModuleType(name)
    module.__file__ = rel_path
    sys.modules[name] = module
    exec(compile(source, rel_path, "exec"), module.__dict__)
    return module


# ---------------------------------------------------------------- 基准项
def bench_sqlseed(seed_path: Path, baseline_ref: str | None) -> dict:
    from kitchen import sqlseed

    sqlseed._cached_raw.cache_clear()
    sqlseed._cached_tables.cache_clear()
    start = time.perf_counter()
    sqlseed.read_inserts(seed_path)
    cold_first_ms = round((time.perf_counter() - start) * 1000.0, 4)

    # 冷解析：每轮先清缓存再计一次完整解析（不能用重复调用取中位，否则测到缓存）
    cold_new = []
    for _ in range(5):
        sqlseed._cached_raw.cache_clear()
        sqlseed._cached_tables.cache_clear()
        start = time.perf_counter()
        sqlseed.read_inserts(seed_path)
        cold_new.append(time.perf_counter() - start)
    # 预热缓存后测 read_table（运行期 14 次重复读表走的是这条路径）
    sqlseed.read_table(seed_path, "staff")
    warm_new = _run_repeat(lambda: sqlseed.read_table(seed_path, "staff"), 300)
    result = {
        "cold_parse_all_tables_ms": _median_ms(cold_new),
        "cold_first_call_ms": cold_first_ms,
        "warm_read_table_ms": round(statistics.median(warm_new) * 1000.0, 4),
        "warm_read_table_us": round(statistics.median(warm_new) * 1e6, 2),
        "samples": {"cold": 5, "warm": 300},
    }
    if baseline_ref:
        baseline = _load_git_module(baseline_ref, "src/kitchen/sqlseed.py")
        base_cold = _run_repeat(lambda: baseline.read_inserts(seed_path), 5)
        base_warm = _run_repeat(lambda: baseline.read_table(seed_path, "staff"), 100)
        result["baseline"] = {
            "cold_parse_all_tables_ms": _median_ms(base_cold),
            "read_table_each_call_ms": round(statistics.median(base_warm) * 1000.0, 4),
        }
        result["speedup"] = {
            "cold_parse_all_tables": round(
                _median_ms(base_cold) / max(result["cold_parse_all_tables_ms"], 1e-9), 2),
            "warm_read_table": round(
                statistics.median(base_warm) / max(statistics.median(warm_new), 1e-12), 2),
        }
    return result


def bench_qr(baseline_ref: str | None) -> dict:
    from kitchen.process import qr

    # 每轮都换一批全新内容：测的是冷编码（避免命中 encode 缓存造成虚高）
    batches = [
        [f"https://k.example.com/t/TC-DEMO-{round_id * 30 + i:04d}"
         f"?dish=1&batch=B-{round_id:02d}-{i:03d}"
         for i in range(30)]
        for round_id in range(5)
    ]
    url = batches[0][0]
    unique_samples = []
    for batch in batches:
        start = time.perf_counter()
        for item in batch:
            qr.encode(item)
        unique_samples.append(time.perf_counter() - start)
    qr.encode(url)
    repeat_median = _median_batch(lambda: qr.encode(url), batch=2000, rounds=5)
    code = qr.encode(url)
    qr.to_png(code, scale=4)
    png_median = _median_batch(lambda: qr.to_png(code, scale=4), batch=1000, rounds=5)
    result = {
        "encode_unique_30_ms_each": round(
            statistics.median(unique_samples) * 1000.0 / len(batches[0]), 4),
        "encode_repeat_ms_each": round(repeat_median * 1000.0, 6),
        "encode_repeat_us_each": round(repeat_median * 1e6, 3),
        "to_png_repeat_us_each": round(png_median * 1e6, 3),
        "samples": {"unique_rounds": 5, "repeat_batch": 2000, "png_batch": 1000,
                    "batch_rounds": 5},
    }
    if baseline_ref:
        baseline = _load_git_module(baseline_ref, "src/kitchen/process/qr.py")
        samples = []
        for batch in batches:
            start = time.perf_counter()
            for item in batch:
                baseline.encode(item)
            samples.append(time.perf_counter() - start)
        baseline.encode(url)  # 预热（旧实现无缓存，只是与新版计时对齐）
        base_code = baseline.encode(url)
        base_repeat = _run_repeat(lambda: baseline.encode(url), 200)
        base_png = _run_repeat(lambda: baseline.to_png(base_code, scale=4), 200)
        result["baseline"] = {
            "encode_unique_30_ms_each": round(
                statistics.median(samples) * 1000.0 / len(batches[0]), 4),
            "encode_repeat_ms_each": round(statistics.median(base_repeat) * 1000.0, 4),
            "to_png_repeat_ms_each": round(statistics.median(base_png) * 1000.0, 4),
        }
        result["speedup"] = {
            "encode_unique": round(
                result["baseline"]["encode_unique_30_ms_each"]
                / max(result["encode_unique_30_ms_each"], 1e-9), 2),
            "encode_repeat": round(
                statistics.median(base_repeat) / max(repeat_median, 1e-12), 1),
            "to_png_repeat": round(
                statistics.median(base_png) / max(png_median, 1e-12), 1),
        }
    return result


def _synthetic_audit_rows(rows: int) -> list[dict]:
    from kitchen.api.audit import GENESIS_HASH, chain_digest

    out = []
    prev = GENESIS_HASH
    for index in range(1, rows + 1):
        row = {
            "id": index, "ts": 1765800000.0 + index, "actor": "admin",
            "role": "manager", "action": "params.update", "target": f"row-{index}",
            "before": {"id": index, "upper_bound": 0.50},
            "after": {"id": index, "upper_bound": 0.55},
            "result": "ok", "detail": "benchmark synthetic row", "source": "bench",
            "prev_hash": prev,
        }
        row["record_hash"] = chain_digest(prev, row)
        prev = row["record_hash"]
        out.append(row)
    return out


def bench_audit(baseline_ref: str | None) -> dict:
    from kitchen.api.audit import verify_rows

    rows = _synthetic_audit_rows(500)
    assert verify_rows(rows)["ok"] is True
    new_samples = _run_repeat(lambda: verify_rows(rows), 30)
    result = {
        "rows": len(rows),
        "verify_ms": round(statistics.median(new_samples) * 1000.0, 4),
        "samples": 30,
    }
    if baseline_ref:
        baseline = _load_git_module(baseline_ref, "src/kitchen/api/audit.py")
        assert baseline.verify_rows(rows)["ok"] is True
        base_samples = _run_repeat(lambda: baseline.verify_rows(rows), 15)
        result["baseline"] = {"verify_ms": round(statistics.median(base_samples) * 1000.0, 4)}
        result["speedup"] = round(
            statistics.median(base_samples) / max(statistics.median(new_samples), 1e-12), 2)
    return result


def bench_startup() -> dict:
    from kitchen.api.accounts import AccountStore
    from kitchen.api.auth import TokenSigner
    from kitchen.api.server import create_server
    from kitchen.api.state import AppState, AppStateConfig

    signer = TokenSigner("benchmark-secret")
    # 方案 A（旧行为）：四个默认账号各推导一次 PBKDF2
    variants = {}
    start = time.perf_counter()
    for _ in range(4):
        signer.digest_password("kitchen2026", "kitchen-demo-salt")
    variants["accounts_pbkdf2_x4_ms"] = round((time.perf_counter() - start) * 1000.0, 2)
    start = time.perf_counter()
    signer.digest_password("kitchen2026", "kitchen-demo-salt")
    variants["accounts_pbkdf2_x1_ms"] = round((time.perf_counter() - start) * 1000.0, 2)
    start = time.perf_counter()
    AccountStore(signer)
    variants["accounts_constant_ms"] = round((time.perf_counter() - start) * 1000.0, 4)

    tmp_root = Path(tempfile.mkdtemp(prefix="kitchen-perf-startup-"))
    try:
        build_samples = []
        for index in range(5):
            base = tmp_root / f"run-{index}"
            start = time.perf_counter()
            state = AppState(
                config=AppStateConfig(
                    var_dir=(base / "var"), tick_interval=0.05, demo_enabled=True,
                ),
                online=True,
            )
            server = create_server(state, port=0, secret="benchmark-secret")
            build_samples.append(time.perf_counter() - start)
            server._httpd.server_close()
        variants["state_plus_server_ms"] = _median_ms(build_samples)
        variants["state_plus_server_samples"] = 5
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    return variants


def bench_api() -> dict:
    from kitchen.api.state import AppState, AppStateConfig

    tmp_root = Path(tempfile.mkdtemp(prefix="kitchen-perf-api-"))
    try:
        state = AppState(
            config=AppStateConfig(
                var_dir=(tmp_root / "var"), tick_interval=0.05, demo_enabled=True,
            ),
            online=True,
        )
        state.demo.seed_orders()
        from kitchen.api.server import create_server

        server = create_server(state, port=0, secret="benchmark-secret")
        token, session = server.login.login("admin", "kitchen2026", source="bench")
        paths = [
            "/api/overview", "/api/kpi", "/api/tickets", "/api/orders",
            "/api/batches", "/api/telemetry?points=60", "/api/audit", "/api/params",
        ]
        out = {}
        for raw in paths:
            path, _, query = raw.partition("?")
            data = {}
            if query:
                for pair in query.split("&"):
                    key, _, value = pair.partition("=")
                    data[key] = value
            status, payload = server.router.call("GET", path, data=data, session=session)
            assert status == 200, (raw, status, payload)
            samples = []
            for _ in range(3):
                start = time.perf_counter()
                for _ in range(100):
                    server.router.call("GET", path, data=data, session=session)
                samples.append((time.perf_counter() - start) / 100.0)
            out[raw] = {"ms_each": round(statistics.median(samples) * 1000.0, 4),
                        "samples_per_round": 100}
        server._httpd.server_close()
        return out
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def bench_login_once() -> dict:
    from kitchen.api.accounts import AccountStore, LoginService
    from kitchen.api.auth import TokenSigner

    signer = TokenSigner("benchmark-secret")
    store = AccountStore(signer)
    service = LoginService(signer, store)
    start = time.perf_counter()
    token, session = service.login("admin", "kitchen2026", source="bench")
    elapsed = (time.perf_counter() - start) * 1000.0
    return {"login_ms": round(elapsed, 2),
            "note": "PBKDF2 200000 轮校验，安全成本；不随优化降低轮数"}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def bench_server_cold(runs: int = 2) -> dict:
    samples = []
    for _ in range(runs):
        port = _free_port()
        tmp_root = Path(tempfile.mkdtemp(prefix="kitchen-perf-cold-"))
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        cmd = [
            sys.executable, "-m", "kitchen.api.server",
            "--port", str(port), "--demo", "--static", str(ROOT / "web" / "dist"),
            "--var", str(tmp_root / "var"),
            "--audit-anchor-path", str(tmp_root / "anchor.jsonl"),
        ]
        start = time.perf_counter()
        proc = subprocess.Popen(
            cmd, cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        ready = False
        try:
            deadline = time.perf_counter() + 30.0
            while time.perf_counter() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/health", timeout=0.3,
                    ) as resp:
                        if resp.status == 200:
                            ready = True
                            break
                except Exception:
                    time.sleep(0.02)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            shutil.rmtree(tmp_root, ignore_errors=True)
        samples.append((time.perf_counter() - start) * 1000.0 if ready else None)
    valid = [value for value in samples if value is not None]
    return {
        "runs_ms": [round(value, 1) if value else None for value in samples],
        "median_ms": round(statistics.median(valid), 1) if valid else None,
        "note": "冷启动含 Python 解释器与模块导入时间，进程内部分优化只占总耗时一部分",
    }


def bench_floors() -> dict:
    """物理下界探针：用来判断「10000× 是否可能」，不是被测优化项。

    这些值只说明「即使其余优化到 0 也绕不过的最低开销」：Python 进程启动、
    导入服务模块、Windows 新建目录、校验链的 SHA-256、文件变更检查。
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    spawn_samples = []
    for _ in range(5):
        start = time.perf_counter()
        subprocess.run([sys.executable, "-c", "pass"], env=env, cwd=ROOT,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        spawn_samples.append((time.perf_counter() - start) * 1000.0)
    import_samples = []
    for _ in range(5):
        start = time.perf_counter()
        subprocess.run([sys.executable, "-c", "import kitchen.api.server"], env=env,
                       cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        import_samples.append((time.perf_counter() - start) * 1000.0)

    tmp_root = Path(tempfile.mkdtemp(prefix="kitchen-perf-floor-"))
    try:
        dir_samples = []
        for index in range(10):
            start = time.perf_counter()
            os.mkdir(tmp_root / f"d{index}")
            dir_samples.append((time.perf_counter() - start) * 1000.0)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    from kitchen.api.audit import _canonical

    texts = [_canonical(row) for row in _synthetic_audit_rows(500)]
    import hashlib

    def hash_only() -> bytes:
        digest = hashlib.sha256()
        for text in texts:
            digest.update(text.encode("utf-8"))
        return digest.digest()

    hash_samples = []
    for _ in range(30):
        start = time.perf_counter()
        hash_only()
        hash_samples.append((time.perf_counter() - start) * 1000.0)

    seed = ROOT / "fixtures" / "seed_kitchen.sql"
    fd = os.open(seed, os.O_RDONLY)
    try:
        stat_samples = _run_repeat(lambda: os.stat(seed), 1000)
        fstat_samples = _run_repeat(lambda: os.fstat(fd), 1000)
    finally:
        os.close(fd)
    return {
        "python_spawn_ms": round(statistics.median(spawn_samples), 1),
        "python_import_server_ms": round(statistics.median(import_samples), 1),
        "new_dir_ms": round(statistics.median(dir_samples), 3),
        "sha256_500_rows_ms": round(statistics.median(hash_samples), 3),
        "os_stat_seed_us": round(statistics.median(stat_samples) * 1e6, 2),
        "os_fstat_seed_us": round(statistics.median(fstat_samples) * 1e6, 2),
        "note": "下界探针：目标 10000× 需在新耗时=基线/10000 以下才可能；这些最低开销"
                "本身已高于对应目标的，属物理不可达而非优化不足。",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="kitchen-system 性能基准")
    parser.add_argument("--baseline-ref", default="6c740a8",
                        help="基线提交（默认 6c740a8，即性能优化前最后提交）")
    parser.add_argument("--compare", action="store_true",
                        help="载入基线提交模块做新旧对测")
    parser.add_argument("--output", default="")
    parser.add_argument("--skip-cold", action="store_true")
    args = parser.parse_args(argv)
    baseline = args.baseline_ref if args.compare else None
    seed = ROOT / "fixtures" / "seed_kitchen.sql"
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "baseline_ref": baseline,
        "sqlseed": bench_sqlseed(seed, baseline),
        "qr": bench_qr(baseline),
        "audit_verify": bench_audit(baseline),
        "startup": bench_startup(),
        "api_get": bench_api(),
        "login": bench_login_once(),
        "floors": bench_floors(),
    }
    if not args.skip_cold:
        result["server_cold_start"] = bench_server_cold()
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"written {out}")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
