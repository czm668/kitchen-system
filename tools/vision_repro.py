# -*- coding: utf-8 -*-
"""视觉模型「现场可复现」脚本（统一读取当前活性 manifest）。

## 它回答答辩的三个追问

1. **指标怎么复现？** —— `python tools/vision_repro.py baseline` 用训练环境
   （torch+cu124 的 python）按活性 manifest 的权重、clean val YAML、imgsz、seed
   重算，并逐类比对 expected_per_class_AP50。
2. **为什么不靠 TTA 提点？** —— `... tta` 作为测试时增强对照，负面结论同样可复现。
3. **模型是不是被悄悄换了？** —— 加载前校验 weights/训练集/clean val YAML 的 SHA-256，
   任一不一致直接失败，不拿错模型讲指标。

## 运行环境（重要）

**必须用带 CUDA 的训练环境**，不是系统默认 python（默认是 torch CPU 版）：

    PY="D:/liulan1/毕设/.local/python311/python.exe"
    cd 02_项目代码/kitchen                             # yaml 的 path 相对 cwd
    "$PY" tools/vision_repro.py baseline               # 或 tta

若本机字体缓存目录被拒（WinError 5），脚本会自动把 MPLCONFIGDIR 指到可写临时目录。

## 它不做什么

不改权重、不训练、不写指标单一源。只做「把已发生的事实当场再算一遍」，
活性口径统一读取 `src/kitchen/ai/active_vision_model.json`。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from kitchen.ai.vision_manifest import load_active_manifest  # noqa: E402
from tools.vision_assets import DATASET_ROOT, verify_extracted  # noqa: E402
from tools.vision_phone_finetune import _yaml_problems  # noqa: E402

CLEAN_VAL_YAML = ROOT / "fixtures" / "vision_dataset_clean.yaml"


def _ensure_font_cache() -> None:
    """Windows 便携 Python 可能无法使用系统 TEMP；预建工程内运行目录。"""
    if os.name != "nt":
        return
    for directory in (ROOT / ".local" / "vision-validation", ROOT / ".local" / "vision-tmp"):
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    local = ROOT / ".local" / "vision-tmp"
    try:
        local.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("TEMP", str(local))
        os.environ.setdefault("TMP", str(local))
    except OSError:
        pass
    cache = ROOT / "kitchen-mplconfig"
    try:
        cache.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("MPLCONFIGDIR", str(cache))
    except OSError:
        pass
    # Ultralytics 从 USER_CONFIG_DIR 找 Arial.ttf，找不到就联网（代理会 502）。
    # 有系统字体就复制过去，纯本地绕过网络。
    cfg = Path(os.environ.get("APPDATA", "")) / "Ultralytics"
    font = cfg / "Arial.ttf"
    system = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arial.ttf"
    if not font.exists() and system.exists():
        try:
            cfg.mkdir(parents=True, exist_ok=True)
            font.write_bytes(system.read_bytes())
        except OSError:
            pass


def _per_class_ap50(result, class_names: list[str]) -> dict[str, float]:
    ap = result.box.ap50
    if hasattr(ap, "tolist"):
        ap = ap.tolist()
    values = [float(v) for v in ap]
    if len(values) != len(class_names):
        raise ValueError(f"AP50 类数不一致：模型 {len(values)}，manifest {len(class_names)}")
    return {name: values[i] for i, name in enumerate(class_names)}


def _runtime_val_yaml() -> Path:
    default_root = ROOT / "datasets" / "vcln"
    if DATASET_ROOT.resolve() == default_root.resolve():
        return CLEAN_VAL_YAML
    target = ROOT / ".local" / "vision-validation" / "vision_dataset_clean.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    replaced = False
    for raw in CLEAN_VAL_YAML.read_text(encoding="utf-8").splitlines():
        if raw.startswith("path:"):
            lines.append("path: " + json.dumps(
                DATASET_ROOT.resolve().as_posix(), ensure_ascii=False))
            replaced = True
        else:
            lines.append(raw)
    if not replaced:
        raise ValueError(f"clean val YAML 缺少 path：{CLEAN_VAL_YAML}")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def _validate_clean_manifest(manifest: dict) -> None:
    if Path(manifest["val_path"]).resolve() != CLEAN_VAL_YAML.resolve():
        raise ValueError(f"活性 manifest 未绑定 clean val YAML：{manifest['val_path']}")
    if manifest.get("val_split") != "val":
        raise ValueError("视觉复现只允许 clean val split，不得评测 train/test")
    runtime_yaml = _runtime_val_yaml()
    problems = _yaml_problems(runtime_yaml, DATASET_ROOT)
    if problems:
        raise ValueError("clean val YAML 校验失败：" + "；".join(problems))
    verify_extracted()


def _validate(manifest: dict, *, augment: bool) -> dict:
    _validate_clean_manifest(manifest)
    _ensure_font_cache()
    from ultralytics import YOLO  # 惰性导入：无 torch 的环境 import 本文件不报错

    model = YOLO(str(manifest["weights_path"]))
    data_yaml = _runtime_val_yaml()
    kwargs = {
        "data": str(data_yaml),
        "split": str(manifest.get("val_split") or "val"),
        "imgsz": int(manifest["imgsz"]),
        "device": 0,
        "workers": 0,
        "verbose": False,
        "plots": False,
        "cache": False,
        "save_dir": str(ROOT / ".local" / "vision-validation"),
        "augment": augment,
        "seed": int(manifest["seed"]),
        "deterministic": bool(manifest.get("deterministic", True)),
    }
    previous = Path.cwd()
    try:
        os.chdir(ROOT)
        result = model.val(**kwargs)
    finally:
        os.chdir(previous)
    box = result.box
    return {
        "mAP50-95": float(box.map),
        "mAP50": float(box.map50),
        "precision": float(box.mp),
        "recall": float(box.mr),
        "per_class_AP50": _per_class_ap50(result, list(manifest["class_names"])),
    }


def _finite_metric(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须为有限数值")
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise ValueError(f"{label} 必须为 [0, 1] 内的有限数值")
    return number


def _exceeds_tolerance(actual: float, expected: float, tolerance: float) -> bool:
    difference = abs(actual - expected)
    return difference > tolerance and not math.isclose(
        difference, tolerance, rel_tol=1e-12, abs_tol=1e-12)


def compare_metrics(metrics: dict, manifest: dict) -> list[str]:
    """按 manifest 容差逐类比较 AP50，并核对总体 mAP50/mAP50-95。"""
    tolerance = _finite_metric(manifest.get("tolerance", 0.01), "tolerance")
    if tolerance > 0.1:
        raise ValueError("tolerance 超过允许上限 0.1")
    mismatches: list[str] = []
    actual_per_class = metrics.get("per_class_AP50") or {}
    if not isinstance(actual_per_class, dict):
        raise ValueError("per_class_AP50 必须为对象")
    for name, expected in manifest["expected_per_class_AP50"].items():
        actual = actual_per_class.get(name)
        if actual is None:
            mismatches.append(f"{name}: 缺少实测 AP50")
            continue
        actual = _finite_metric(actual, f"实测 {name}")
        if expected is None:
            # 无真值实例时 Ultralytics 返回 0 占位；只校验占位行为，不把它当 AP。
            if abs(actual) > 1e-12:
                mismatches.append(f"{name}: 无验证实例但出现非零 AP 占位 {actual}")
        else:
            expected = _finite_metric(expected, f"期望 {name}")
            if _exceeds_tolerance(actual, expected, tolerance):
                mismatches.append(
                    f"{name}: 实测 {actual:.5f} vs 期望 {expected:.5f}")
    for metric_key, manifest_key in (
        ("mAP50", "expected_mAP50"),
        ("mAP50-95", "expected_mAP50_95"),
    ):
        if manifest_key not in manifest:
            continue
        actual = _finite_metric(metrics.get(metric_key), f"实测 {metric_key}")
        expected = manifest[manifest_key]
        if expected is None:
            mismatches.append(f"{metric_key}: 活性指标尚未完成复算")
        else:
            expected = _finite_metric(expected, manifest_key)
            if _exceeds_tolerance(actual, expected, tolerance):
                mismatches.append(
                    f"{metric_key}: 实测 {actual:.5f} vs 期望 {expected:.5f}")
    return mismatches


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="视觉活性模型现场复现（需 CUDA 训练环境）",
        epilog=("统一读取 src/kitchen/ai/active_vision_model.json；"
                "哈希不一致或逐类 AP50 漂移均返回非零。"),
    )
    parser.add_argument("mode", choices=("baseline", "tta"),
                        help="baseline=常规推理复现；tta=测试时增强对照")
    args = parser.parse_args(argv)

    try:
        manifest = load_active_manifest()
        metrics = _validate(manifest, augment=(args.mode == "tta"))
    except ImportError as exc:
        print(f"需要带 ultralytics/torch 的训练环境（非系统默认 python）：{exc}",
              file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - 现场工具，任何失败都要给出可读信息
        print(f"复现失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    per_class = "  ".join(
        f"{name}={'N/A(无验证实例)' if manifest['expected_per_class_AP50'].get(name) is None else f'{value:.5f}'}"
        for name, value in metrics["per_class_AP50"].items())
    print(f"[{args.mode}] " + "  ".join(
        f"{k}={v:.5f}" for k, v in metrics.items() if k != "per_class_AP50"))
    print(f"[{args.mode}] per_class_AP50: {per_class}")
    if args.mode == "baseline":
        mismatches = compare_metrics(metrics, manifest)
        if mismatches:
            print("DRIFT：" + "；".join(mismatches))
            return 1
        print(f"PASS：逐类 AP50 与总体指标均在 ±{manifest.get('tolerance', 0.01)} 内")
        return 0
    print("TTA 对照：与 baseline 同口径比较，不把增强结果当发布模型。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
