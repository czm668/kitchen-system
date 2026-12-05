# -*- coding: utf-8 -*-
"""E1 审计哈希链离线测量（固化阶段 D 的临时脚本）。

只读 ``var/api/audit.jsonl``，复用 ``kitchen.api.audit.verify_rows /
verify_file / chain_digest``，不启动服务、不出网、不加依赖、不改任何运行时逻辑。

测量口径（与《论文实证清单_2026-12-04.md》E1 行一致）：

- 内容篡改：固定种子，从 204 条有哈希行中随机抽 100 行，各改一个非哈希字段，
  逐次调用 ``verify_rows``，统计判为 ``ok=false`` 的次数；
- 删中间行：固定种子，从 560 行中随机删 100 条非末行，逐次调用 ``verify_rows``；
- 校验耗时：同进程对完整文件调用 ``verify_file`` 200 次取单轮中位，重复若干轮
  （默认 5 轮）再取中位，作为**唯一耗时口径**；
- 线性度：以实际审计行为模板生成 100 / 500 / 1000 / 2000 / 5000 行连续 id 合成链，
  同进程调用 ``verify_rows``，每档每轮重复 5 次取中位，再跨轮取中位；
- ``legacy_prefix`` 占比：``legacy_prefix / (checked + legacy_prefix)``；
- 两个已知边界：删末行（尾部截断）链本身是否发现、整体重算后链是否仍 ``ok``。

输出 JSON 到 ``docs/``（默认 ``audit_chain_measurement_2026-12-05.json``）。
若计数类结果与参考值不一致，脚本会如实写入 ``comparison.differences``，不会
回写或修改任何文档。

用法::

    python tools/measure_audit_chain.py
    python tools/measure_audit_chain.py --audit-path var/api/audit.jsonl --print
"""
from __future__ import annotations

import argparse
import copy
import json
import random
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from kitchen.api.audit import (  # noqa: E402 - 先补 sys.path 再导入
    GENESIS_HASH,
    chain_digest,
    verify_file,
    verify_rows,
)

DEFAULT_AUDIT = ROOT / "var" / "api" / "audit.jsonl"
DEFAULT_OUTPUT = ROOT / "docs" / "audit_chain_measurement_2026-12-05.json"

#: 阶段 D 的固定随机种子（写入 24 号契约 / 论文实证清单）。
DEFAULT_SEED = 20261204
DEFAULT_TRIALS = 100
DEFAULT_TIMING_RUNS = 200
#: 跨轮重复次数。耗时类指标取 5 轮中位数的中位数，论文只引用这一个口径。
DEFAULT_RUNS = 5

#: 线性度扫描的行数档位与每档每轮重复次数（先取本轮中位，再跨轮取中位）。
LINEARITY_SIZES = (100, 500, 1000, 2000, 5000)
LINEARITY_REPEATS = 5

#: 计数类指标的参考值。只用于对比，不参与计算，也不允许脚本回写文档。
#: 耗时不设参考值：机器负载/磁盘缓存会变，论文只引用本脚本生成的唯一中位口径。
REFERENCE = {
    "total_rows": 560,
    "checked": 204,
    "legacy_prefix": 356,
    "content_tamper_detected": 100,
    "delete_middle_detected": 100,
}

HASH_KEYS = ("prev_hash", "record_hash")
#: 改 id 会先触发 id_gap，虽也算检出，但会掩盖“内容篡改”本身；
#: 因此内容篡改试次只改其余非哈希字段。
_CONTENT_EXCLUDE = HASH_KEYS + ("id",)


def load_rows(path: Path) -> list[dict[str, Any]]:
    """按运行时读取口径读 JSONL：空行与坏行跳过（与 verify_file 一致）。"""
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _has_hash(row: dict[str, Any]) -> bool:
    return bool(str(row.get("record_hash") or "") and str(row.get("prev_hash") or ""))


def _mutate_one_field(row: dict[str, Any], rng: random.Random) -> tuple[str, dict[str, Any]]:
    """随机改一个非哈希字段，返回 (字段名, 变异后的深拷贝)。"""
    candidates = sorted(key for key in row if key not in _CONTENT_EXCLUDE)
    if not candidates:
        raise ValueError("记录没有任何可改的非哈希字段")
    key = rng.choice(candidates)
    mutated = copy.deepcopy(row)
    original = mutated.get(key)
    if isinstance(original, str):
        mutated[key] = original + "【tamper】"
    elif isinstance(original, bool):
        mutated[key] = not original
    elif isinstance(original, (int, float)):
        mutated[key] = original + 1
    else:
        mutated[key] = "【tamper】"
    return key, mutated


def measure_content_tamper(rows: list[dict[str, Any]], rng: random.Random,
                           trials: int) -> dict[str, Any]:
    hashed = [index for index, row in enumerate(rows) if _has_hash(row)]
    if not hashed:
        return {"trials": 0, "detected": 0, "detection_rate": 0.0,
                "sampled_rows": 0, "failures": []}
    detected = 0
    failures: list[dict[str, Any]] = []
    for trial in range(trials):
        index = rng.choice(hashed)
        field, mutated = _mutate_one_field(rows[index], rng)
        candidate = list(rows)
        candidate[index] = mutated
        result = verify_rows(candidate)
        if not result["ok"]:
            detected += 1
        else:
            failures.append({"trial": trial, "row_index": index,
                             "row_id": rows[index].get("id"), "field": field})
    return {
        "trials": trials,
        "detected": detected,
        "detection_rate": round(detected / trials, 4) if trials else 0.0,
        "sampled_rows": len(hashed),
        "failures": failures[:10],
    }


def measure_delete_middle(rows: list[dict[str, Any]], rng: random.Random,
                          trials: int) -> dict[str, Any]:
    """从有哈希的链上行里删中间行。

    不能从整份文件随机删：前 356 行是链改造前的 ``legacy_prefix`` 历史，
    本来就没有哈希字段，删掉它们无法由链发现（这是 E1 已知边界，不是缺陷）。
    「删中间行」测量的是哈希链上中间行的删除检出，因此只从有哈希行中抽样，
    并排除整份文件的末行（尾部截断另测）。
    """
    hashed = [index for index, row in enumerate(rows) if _has_hash(row)]
    candidates = hashed[:-1] if hashed else []          # 排除末行
    detected = 0
    failures: list[dict[str, Any]] = []
    if not candidates:
        return {"trials": 0, "detected": 0, "detection_rate": 0.0,
                "sampled_rows": 0, "scope": "hashed_rows_excluding_last",
                "failures": []}
    for trial in range(trials):
        index = rng.choice(candidates)
        candidate = rows[:index] + rows[index + 1:]
        result = verify_rows(candidate)
        if not result["ok"]:
            detected += 1
        else:
            failures.append({"trial": trial, "row_index": index,
                             "row_id": rows[index].get("id")})
    return {
        "trials": trials,
        "detected": detected,
        "detection_rate": round(detected / trials, 4) if trials else 0.0,
        "sampled_rows": len(candidates),
        "scope": "hashed_rows_excluding_last",
        "failures": failures[:10],
    }


def _recompute_chain(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按当前内容整体重算哈希链（模拟“有写权限者整体重写”）。"""
    out: list[dict[str, Any]] = []
    prev = GENESIS_HASH
    for row in rows:
        new_row = copy.deepcopy(row)
        if _has_hash(row):
            body = {key: value for key, value in row.items() if key not in HASH_KEYS}
            new_row["prev_hash"] = prev
            new_row["record_hash"] = chain_digest(prev, body)
            prev = new_row["record_hash"]
        out.append(new_row)
    return out


def measure_timing(path: Path, runs: int) -> dict[str, Any]:
    samples: list[float] = []
    for _ in range(runs):
        started = time.perf_counter()
        verify_file(path)
        samples.append((time.perf_counter() - started) * 1000.0)
    return {
        "runs": runs,
        "median_ms": round(statistics.median(samples), 3),
        "min_ms": round(min(samples), 3),
        "mean_ms": round(statistics.fmean(samples), 3),
        "max_ms": round(max(samples), 3),
    }


def _linearity_template(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """取实际审计行的中位长度行作模板，避免用极端大/小行影响线性度。"""
    hashed = [row for row in rows if _has_hash(row)]
    if not hashed:
        return None
    ordered = sorted(hashed, key=lambda row: len(json.dumps(row, ensure_ascii=False)))
    return ordered[len(ordered) // 2]


def _build_linearity_chain(template: dict[str, Any], size: int) -> list[dict[str, Any]]:
    """按模板生成 size 行、id 连续、哈希链自洽的合成链。"""
    chain: list[dict[str, Any]] = []
    prev = GENESIS_HASH
    for index in range(size):
        row = copy.deepcopy(template)
        row["id"] = index + 1
        row["prev_hash"] = prev
        row["record_hash"] = chain_digest(prev, row)
        prev = row["record_hash"]
        chain.append(row)
    return chain


def measure_linearity(rows: list[dict[str, Any]], *,
                      sizes: tuple[int, ...] = LINEARITY_SIZES,
                      repeats: int = LINEARITY_REPEATS) -> dict[str, Any]:
    """扫描不同行数下的链校验耗时，每档重复多次取中位。"""
    template = _linearity_template(rows)
    if template is None:
        return {"enabled": False, "reason": "audit.jsonl 无带哈希行，无法构造线性度样本",
                "sizes": []}
    results: list[dict[str, Any]] = []
    for size in sizes:
        chain = _build_linearity_chain(template, size)
        verify_rows(chain)                    # 预热，不计入样本
        samples: list[float] = []
        ok = True
        for _ in range(repeats):
            started = time.perf_counter()
            result = verify_rows(chain)
            samples.append((time.perf_counter() - started) * 1000.0)
            ok = ok and bool(result.get("ok"))
        results.append({
            "rows": size,
            "repeats": repeats,
            "ok": ok,
            "median_ms": round(statistics.median(samples), 3),
            "min_ms": round(min(samples), 3),
            "mean_ms": round(statistics.fmean(samples), 3),
            "max_ms": round(max(samples), 3),
            "samples_ms": [round(sample, 3) for sample in samples],
        })
    return {
        "enabled": True,
        "method": ("以实际审计中位长度行为模板，生成 id 连续的合成链，"
                   "同进程调用 verify_rows，每档预热 1 次后每轮重复 5 次取中位，"
                   "再跨轮取中位"),
        "template_row_id": template.get("id"),
        "template_payload_bytes": len(json.dumps(template, ensure_ascii=False)),
        "sizes": results,
        "note": ("耗时随机器负载 / 磁盘缓存变化；论文只引用本文件跨轮取中位后的"
                 "唯一口径，不并列首轮临时脚本数字。"),
    }


def build_report(rows: list[dict[str, Any]], path: Path, *, seed: int,
                 trials: int, timing_runs: int, runs: int = DEFAULT_RUNS) -> dict[str, Any]:
    baseline = verify_file(path)
    total_rows = len(rows)
    checked = int(baseline.get("checked") or 0)
    legacy = int(baseline.get("legacy_prefix") or 0)
    denominator = checked + legacy
    legacy_ratio = (legacy / denominator) if denominator else 0.0

    rng = random.Random(seed)
    content = measure_content_tamper(rows, rng, trials)
    delete = measure_delete_middle(rows, rng, trials)

    tail_result = verify_rows(rows[:-1]) if rows else {"ok": True}
    recomputed_result = verify_rows(_recompute_chain(rows)) if rows else {"ok": True}
    # 计数类指标确定性，单轮测量即可；耗时类指标跨轮取中位，作为论文唯一口径。
    timing_repeats = [measure_timing(path, timing_runs) for _ in range(runs)]
    timing_medians = [item["median_ms"] for item in timing_repeats]
    timing = {
        "runs": runs * timing_runs,
        "repeat": runs,
        "runs_per_repeat": timing_runs,
        "median_ms": round(statistics.median(timing_medians), 3),
        "per_repeat_median_ms": timing_medians,
        "min_ms": round(min(timing_medians), 3),
        "mean_ms": round(statistics.fmean(timing_medians), 3),
        "max_ms": round(max(timing_medians), 3),
    }

    linearity_repeats = [measure_linearity(rows) for _ in range(runs)]
    linearity = linearity_repeats[0]
    if linearity.get("enabled") and runs > 1:
        for index, item in enumerate(linearity["sizes"]):
            per_round = [report["sizes"][index]["median_ms"]
                         for report in linearity_repeats]
            item["repeats"] = runs * LINEARITY_REPEATS
            item["repeats_per_round"] = LINEARITY_REPEATS
            item["median_ms"] = round(statistics.median(per_round), 3)
            item["per_round_median_ms"] = per_round
            item["samples_ms"] = [
                sample
                for report in linearity_repeats
                for sample in report["sizes"][index]["samples_ms"]
            ]
        linearity["rounds"] = runs

    differences: list[str] = []
    if total_rows != REFERENCE["total_rows"]:
        differences.append(f"总行数 {total_rows} != 参考 {REFERENCE['total_rows']}")
    if checked != REFERENCE["checked"]:
        differences.append(f"已校验链上行 {checked} != 参考 {REFERENCE['checked']}")
    if legacy != REFERENCE["legacy_prefix"]:
        differences.append(f"legacy_prefix {legacy} != 参考 {REFERENCE['legacy_prefix']}")
    if content["detected"] != REFERENCE["content_tamper_detected"]:
        differences.append(
            f"内容篡改检出 {content['detected']}/{content['trials']} != 参考 "
            f"{REFERENCE['content_tamper_detected']}/{content['trials']}")
    if delete["detected"] != REFERENCE["delete_middle_detected"]:
        differences.append(
            f"删中间行检出 {delete['detected']}/{delete['trials']} != 参考 "
            f"{REFERENCE['delete_middle_detected']}/{delete['trials']}")

    return {
        "schema": "audit-chain-measurement-v1",
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "offline": True,
        "source": str(path),
        "config": {
            "seed": seed,
            "trials": trials,
            "timing_runs": timing_runs,
            "runs": runs,
            "content_exclude_fields": list(_CONTENT_EXCLUDE),
        },
        "baseline": {
            "ok": bool(baseline.get("ok")),
            "checked": checked,
            "legacy_prefix": legacy,
            "total_rows": total_rows,
            "head": str(baseline.get("head") or ""),
        },
        "content_tamper": content,
        "delete_middle": delete,
        "legacy_prefix": {
            "legacy_prefix": legacy,
            "checked": checked,
            "total_rows": total_rows,
            "ratio": round(legacy_ratio, 4),
            "percent": round(legacy_ratio * 100.0, 2),
            "formula": "legacy_prefix / (checked + legacy_prefix)",
        },
        "timing": timing,
        "linearity": linearity,
        "boundaries": {
            "tail_truncation_detected": not bool(tail_result.get("ok")),
            "tail_truncation_reason": (
                "删末行后链本身仍 ok=true：尾部截断无法由链自身发现，需外部锚点"
                if tail_result.get("ok") else "删末行被检出"),
            "full_recompute_detected": not bool(recomputed_result.get("ok")),
            "full_recompute_reason": (
                "整体重算后 verify_rows 仍 ok=true：链不防有写权限者整体重写"
                if recomputed_result.get("ok") else "整体重算被检出"),
        },
        "aggregation": {
            "runs": runs,
            "method": "耗时类指标：每轮独立测量取中位，再对轮中位数取中位（5 次取中位）",
            "applies_to": ["timing.median_ms", "linearity.sizes[].median_ms"],
            "count_metrics": "计数类指标确定性，单轮测量即可，不参与跨轮取中位",
        },
        "comparison": {
            "reference": REFERENCE,
            "median_ms_observed": timing["median_ms"],
            "differences": differences,
            "timing_note": (
                "校验耗时随机器负载/磁盘缓存变化，不作为数据漂移判据；"
                "唯一口径为本文件 timing.median_ms 与 linearity.sizes[].median_ms，"
                "由 python tools/measure_audit_chain.py（--runs 5）复现；"
                "计数类指标（总行数、链上行、legacy_prefix、两个检出数）与参考不一致"
                "才记为差异。"),
        },
        "notes": [
            "只证明「记录内容与顺序自写入后未被改动可校验」，不证明「不可篡改 / 防删改」。",
            "legacy_prefix 行是链改造前的历史记录，无法校验，如实计入分母。",
            "删中间行只从有哈希的链上行中抽样；删 legacy_prefix 行本就无法由链发现，属已知边界。",
            "本脚本只读既有 audit.jsonl，不改运行时逻辑、不新增接口/迁移/表。",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="E1 审计哈希链离线测量（零三方依赖）")
    parser.add_argument("--audit-path", type=Path, default=DEFAULT_AUDIT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--trials", type=int, default=DEFAULT_TRIALS)
    parser.add_argument("--timing-runs", type=int, default=DEFAULT_TIMING_RUNS)
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS,
                        help="跨轮重复次数，耗时类指标取轮中位数的中位数（默认 5）")
    parser.add_argument("--print", action="store_true", help="把报告打印到 stdout")
    args = parser.parse_args(argv)

    path = args.audit_path
    if not path.exists():
        print(f"审计文件不存在：{path}")
        return 2
    try:
        rows = load_rows(path)
    except OSError as exc:
        print(f"读取失败：{exc}")
        return 2
    if not rows:
        print(f"审计文件没有可校验记录：{path}")
        return 2

    report = build_report(
        rows, path, seed=args.seed,
        trials=max(1, int(args.trials)),
        timing_runs=max(1, int(args.timing_runs)),
        runs=max(1, int(args.runs)),
    )
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(payload, encoding="utf-8")
    if args.print:
        sys.stdout.write(payload)

    content = report["content_tamper"]
    delete = report["delete_middle"]
    timing = report["timing"]
    legacy = report["legacy_prefix"]
    print(
        f"audit_chain: rows={report['baseline']['total_rows']} "
        f"checked={report['baseline']['checked']} "
        f"legacy_prefix={legacy['legacy_prefix']} ({legacy['percent']}%) "
        f"内容篡改={content['detected']}/{content['trials']} "
        f"删中间行={delete['detected']}/{delete['trials']} "
        f"中位={timing['median_ms']}ms（{timing['repeat']} 轮取中位）→ {args.output}")
    linearity = report.get("linearity") or {}
    if linearity.get("enabled"):
        pairs = "、".join(f"{item['rows']}→{item['median_ms']}ms"
                         for item in linearity["sizes"])
        print(f"linearity: {pairs}")
    if report["comparison"]["differences"]:
        print("与参考值的差异：")
        for item in report["comparison"]["differences"]:
            print(f"  - {item}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
