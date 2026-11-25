# -*- coding: utf-8 -*-
"""v4 phone 过采样微调 + 预声明判据评测（需 CUDA 训练环境）。

## 训练前预声明的发布判据（不可事后修改）

v2/v3 两次留档的教训：phone 学不动时若事后放宽阈值就是「事后挑数」。
所以本脚本把判据**写在常量里**，训练前即固定：

  C1 原 4 类 mAP50 均值 >= 0.90   （v3 基线 0.927，允许 ≤2.7pp 回退）
  C2 uniform AP50      >= 0.60   （v3 已达 0.696，允许小幅回退）
  C3 phone   AP50      >= 0.30   （v2/v3 为 0.0/0.01，这是要攻克的门槛）

三条全过才发 v4；任一条不过则留档、保留 v1 为生产权重、退回 B 方案。

## 口径

- 从 `weights/kitchen.pt` 微调（不碰 v1），imgsz=416、lr0=0.002 与 v2/v3 一致；
- 训练数据 = `fixtures/vision_dataset_phone_os.yaml`（phone 过采样 10×）；
- 评测 val = 该 yaml 的 val（与原集逐文件一致，v3 口径 3528 图）；
- 每类 AP50 从 `result.box.ap50`（6 元素数组，顺序=class id）读取。

## 运行

    PY="D:/liulan1/毕设/.local/python311/python.exe"
    "$PY" tools/vision_phone_finetune.py train --epochs 30
    "$PY" tools/vision_phone_finetune.py eval     # 对已训练 best.pt 复算判据
    "$PY" tools/vision_phone_finetune.py criteria # 只打印预声明判据

产物：`runs/vision/kitchen-v4-phone/`（best.pt + results.json + verdict.json）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kitchen.vision.models import CLASSES                            # noqa: E402

DATA_YAML = ROOT / "fixtures" / "vision_dataset_phone_os.yaml"
BASE_WEIGHTS = ROOT / "weights" / "kitchen.pt"
RUN_DIR = ROOT / "runs" / "vision" / "kitchen-v4-phone"
BEST = RUN_DIR / "weights" / "best.pt"
VERDICT = RUN_DIR / "verdict.json"
IMGSZ = 416
LR0 = 0.002
ORIG4 = tuple(i for i, c in enumerate(CLASSES) if c not in ("uniform", "phone"))
UNIFORM_ID = CLASSES.index("uniform")
PHONE_ID = CLASSES.index("phone")

# ---- 训练前预声明判据（冻结，改这里等于事后挑数，答辩需说明理由）
CRITERIA = {
    "c1_orig4_mean_ap50_ge": 0.90,
    "c2_uniform_ap50_ge": 0.60,
    "c3_phone_ap50_ge": 0.30,
}
V3_BASELINE = {
    "orig4_mean_AP50": 0.92722, "uniform_AP50": 0.69597, "phone_AP50": 0.01053,
}

__all__ = ["CRITERIA", "judge", "ap50_array", "orig4_mean"]


def _ensure_font_cache() -> None:
    """把 matplotlib/Ultralytics 缓存指到项目内可写目录。

    Windows 上 %LOCALAPPDATA%\\Temp 常被拒（WinError 5），matplotlib 每次启动
    都失败重试并临时建目录，拖慢启动；这里固定到工程 var/ 下，避免重复踩坑。
    """
    if os.name != "nt":
        return
    cache = ROOT / "var" / ".mplconfig"
    try:
        cache.mkdir(parents=True, exist_ok=True)
        os.environ["MPLCONFIGDIR"] = str(cache)
    except OSError:
        pass
    cfg = Path(os.environ.get("APPDATA", "")) / "Ultralytics"
    font = cfg / "Arial.ttf"
    system = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arial.ttf"
    if not font.exists() and system.exists():
        try:
            cfg.mkdir(parents=True, exist_ok=True)
            font.write_bytes(system.read_bytes())
        except OSError:
            pass


def ap50_array(result) -> list[float]:
    """从 ultralytics val 结果取每类 AP50（6 元素，顺序=class id）。"""
    ap = result.box.ap50
    if hasattr(ap, "tolist"):
        ap = ap.tolist()
    return [float(v) for v in ap]


def orig4_mean(ap: list[float]) -> float:
    return sum(ap[i] for i in ORIG4) / len(ORIG4)


def judge(ap: list[float]) -> dict:
    """按预声明判据裁决。纯函数，可被单测直接覆盖。"""
    per_class = {name: ap[i] for i, name in enumerate(CLASSES)}
    o4 = orig4_mean(ap)
    c1 = o4 >= CRITERIA["c1_orig4_mean_ap50_ge"]
    c2 = ap[UNIFORM_ID] >= CRITERIA["c2_uniform_ap50_ge"]
    c3 = ap[PHONE_ID] >= CRITERIA["c3_phone_ap50_ge"]
    passed = c1 and c2 and c3
    return {
        "per_class_AP50": per_class,
        "orig4_mean_AP50": round(o4, 5),
        "criteria": {
            "c1_orig4_ge_0.90": {"pass": c1, "value": round(o4, 5),
                                  "threshold": CRITERIA["c1_orig4_mean_ap50_ge"]},
            "c2_uniform_ge_0.60": {"pass": c2, "value": round(ap[UNIFORM_ID], 5),
                                    "threshold": CRITERIA["c2_uniform_ap50_ge"]},
            "c3_phone_ge_0.30": {"pass": c3, "value": round(ap[PHONE_ID], 5),
                                  "threshold": CRITERIA["c3_phone_ap50_ge"]},
        },
        "verdict": "PASS" if passed else "FAIL",
        "action": ("发布 v4、同步台账" if passed else
                   "留档 runs/vision/kitchen-v4-phone、保留 v1、退回 B 方案"),
        "v3_baseline": V3_BASELINE,
    }


def _validate(weights: Path) -> list[float]:
    from ultralytics import YOLO
    _ensure_font_cache()
    model = YOLO(str(weights))
    result = model.val(
        data=str(DATA_YAML), split="val", imgsz=IMGSZ, device=0,
        workers=0,  # 同 train：避开 Windows 中文路径 spawn 的 MemoryError
        verbose=False, plots=False, augment=False,
    )
    return ap50_array(result)


def train(epochs: int) -> dict:
    from ultralytics import YOLO
    _ensure_font_cache()
    if not DATA_YAML.is_file():
        raise RuntimeError(f"数据集 yaml 不存在，先跑 build：{DATA_YAML}")
    if not BASE_WEIGHTS.is_file():
        raise RuntimeError(f"基线权重不存在：{BASE_WEIGHTS}")
    model = YOLO(str(BASE_WEIGHTS))
    # workers=0：Windows 下 DataLoader 默认用 spawn 起子进程，子进程会重新
    # import 本脚本；工程路径含中文（毕设），spawn 里路径被 mangle 成乱码后
    # zipimport 触发 MemoryError，训练在第 1 轮后永久卡死（实测空耗 8 小时）。
    # 单进程读数据虽略慢，但稳定可完成——毕设场景可靠性 >> 极限吞吐。
    model.train(
        data=str(DATA_YAML), epochs=epochs, imgsz=IMGSZ, lr0=LR0,
        batch=16, patience=8, workers=0, project=str(RUN_DIR.parent),
        name=RUN_DIR.name, device=0, verbose=False, plots=False,
        save=True, exist_ok=True,
    )
    return eval_and_judge()


def eval_and_judge() -> dict:
    if not BEST.is_file():
        raise RuntimeError(f"best.pt 不存在，先 train：{BEST}")
    ap = _validate(BEST)
    v = judge(ap)
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    VERDICT.write_text(json.dumps(v, ensure_ascii=False, indent=2), encoding="utf-8")
    return v


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="v4 phone 过采样微调与判据评测")
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("train", help="从 kitchen.pt 微调并评测")
    t.add_argument("--epochs", type=int, default=15)
    sub.add_parser("eval", help="对已有 best.pt 复算判据")
    sub.add_parser("criteria", help="打印预声明判据与 v3 基线")
    args = ap.parse_args(argv)

    if args.cmd == "criteria":
        print(json.dumps({"criteria": CRITERIA, "v3_baseline": V3_BASELINE,
                          "orig4_classes": [CLASSES[i] for i in ORIG4]},
                         ensure_ascii=False, indent=2))
        return 0
    try:
        result = train(args.epochs) if args.cmd == "train" else eval_and_judge()
    except RuntimeError as exc:
        print(f"✗ {exc}"); return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
