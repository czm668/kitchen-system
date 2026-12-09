# -*- coding: utf-8 -*-
"""论文第 5 章图表一键重生成（A14）。

## 为什么写这个

训练/实验/BOM 的**原始数字**早就有，但论文里要的是中文标注、可重跑的图：
手工画一次，改一个数据就得重画一轮。本脚本只读固定输入、输出固定文件，
数据变了重跑一条命令即可，且每张图都带数据源标注，不凭空造数。

## 数据源（全部实码/实测文件，缺一即报错，不静默兜底）

| 输入 | 用途 |
|---|---|
| 活性 manifest 的 `run_dir/results.csv` | 当前 clean 实验训练曲线（loss / mAP） |
| 活性 manifest 的 `train_log` | 官方单次测速与设备信息（仅显式绑定活性模型/权重哈希时用于延迟） |
| 活性 manifest 的 `expected_per_class_AP50` | 当前发布模型逐类 AP50；缺类保持 null |
| 活性 manifest 的可选 `pr_png` | Ultralytics 原始 PR 曲线；未生成时明确跳过 |
| `05_系统记录/硬件采购BOM_立创导入版.xlsx` | 硬件成本构成（按「类别」汇总金额） |
| `05_系统记录/20261112_对比实验报告.md` | 三组对比实验的处置延迟 |
| 活性 manifest 的 val 图片 + `weights_path` | `--bench` 实测端到端单帧延迟分布 |

## 用法（工程根 02_项目代码/kitchen）

    python tools/paper_figures.py                       # 用已有数据重出全部图
    python tools/paper_figures.py --bench 200          # 先真跑 200 帧测延迟，再出图
    python tools/paper_figures.py --out 05_系统记录/论文图表_v2
    python tools/paper_figures.py --check              # 只校验数据源，不写文件

产出目录默认 `../../05_系统记录/论文图表_v4/`，同时写 `figures_manifest.json`
（源文件 sha256 + 生成时间 + 口径说明），改数据后可核对图是否过期。

## 诚实标注（别删）

- 总体与分项 AP50 统一取活性 manifest；失败 v4 训练曲线可保留，但其速度只有显式绑定当前 model 与 weights_sha256 后才能作为延迟参考。
- 延迟分布是本机训练/推理环境下的**演示估值**，换机器数值会变。
- BOM 是**估算单价**，不是采购发票；对比实验全部标注「仿真」。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # 02_项目代码/kitchen
PROJECT = ROOT.parent.parent                            # kitchen-system
sys.path.insert(0, str(ROOT / "src"))
from kitchen.ai.vision_manifest import load_active_manifest  # noqa: E402

ACTIVE = load_active_manifest(allow_missing_aux=True)
RUN = ROOT / ACTIVE["run_dir"] if not Path(ACTIVE["run_dir"]).is_absolute() else Path(ACTIVE["run_dir"])
WEIGHTS = ACTIVE["weights_path"]
VAL_IMAGES = ROOT / ACTIVE["val_images"] if not Path(ACTIVE["val_images"]).is_absolute() else Path(ACTIVE["val_images"])
TRAIN_LOG = ROOT / ACTIVE["train_log"] if not Path(ACTIVE["train_log"]).is_absolute() else Path(ACTIVE["train_log"])
RESULTS_CSV = RUN / "results.csv"
PR_PNG = (None if not ACTIVE.get("pr_png") else
          ROOT / ACTIVE["pr_png"] if not Path(ACTIVE["pr_png"]).is_absolute()
          else Path(ACTIVE["pr_png"]))
BOM_XLSX = PROJECT / "05_系统记录/硬件采购BOM_立创导入版.xlsx"
EXPERIMENT_MD = PROJECT / "05_系统记录/20261112_对比实验报告.md"
DEFAULT_OUT = PROJECT / "05_系统记录/论文图表_v4"

# matplotlib 默认缓存目录在本机不可写（AppData 权限），改到工程内
os.environ.setdefault("MPLCONFIGDIR", str(ROOT / ".local/mplcache"))
os.environ.setdefault("YOLO_CONFIG_DIR", str(ROOT / ".local/ultralytics"))
(ROOT / ".local/mplcache").mkdir(parents=True, exist_ok=True)

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager as fm
import numpy as np
from PIL import Image

FONT_CANDIDATES = [
    Path("C:/Windows/Fonts/msyh.ttc"),
    Path("C:/Windows/Fonts/simhei.ttf"),
]
FONT_PATH = next((p for p in FONT_CANDIDATES if p.exists()), None)
FP = fm.FontProperties(fname=str(FONT_PATH)) if FONT_PATH else fm.FontProperties()
plt.rcParams["axes.unicode_minus"] = False

CLASS_NAMES = ("all", "person", "hat", "mask", "uniform", "cigarette", "phone")
CLASS_ROW = re.compile(
    r"^\s*(all|person|hat|mask|uniform|cigarette|phone)\s+(\d+)\s+(\d+)\s+"
    r"([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*$"
)
SPEED_ROW = re.compile(
    r"Speed:\s*([\d.]+)ms preprocess,\s*([\d.]+)ms inference,\s*"
    r"([\d.]+)ms loss,\s*([\d.]+)ms postprocess", re.I
)
MODEL_BINDING_ROW = re.compile(
    r"(?<!\w)model\s*[=:]\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s,;]+))", re.I
)
WEIGHTS_SHA256_BINDING_ROW = re.compile(
    r"[\"']?weights_sha256[\"']?\s*[=:]\s*[\"']?([0-9a-fA-F]{64})", re.I
)
XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def require(path: Path) -> Path:
    if not path.exists():
        raise FileNotFoundError(f"数据源缺失：{path}")
    return path


def _display_path(path: Path) -> str:
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def parse_results() -> list[dict]:
    with require(RESULTS_CSV).open(encoding="utf-8-sig", newline="") as f:
        rows = [{k: (float(v) if k != "epoch" else int(v)) for k, v in r.items()}
                for r in csv.DictReader(f)]
    if len(rows) < 2:
        raise ValueError("results.csv 行数异常")
    return rows


def parse_train_log() -> dict:
    """从最终一次验证输出取分项 AP 与官方测速；进度条行不匹配，自动跳过。"""
    classes: dict[str, dict] = {}
    speed: dict[str, float] = {}
    equipment = ""
    log_model = None
    log_weights_sha256 = None
    text = require(TRAIN_LOG).read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        m = CLASS_ROW.match(line)
        if m:
            name = m.group(1)
            classes[name] = {
                "images": int(m.group(2)), "instances": int(m.group(3)),
                "P": float(m.group(4)), "R": float(m.group(5)),
                "mAP50": float(m.group(6)), "mAP50_95": float(m.group(7)),
            }  # 后出现的行覆盖前面（日志里含多轮验证，取最后一轮）
        m = SPEED_ROW.search(line)
        if m:
            speed = dict(zip(("preprocess", "inference", "loss", "postprocess"),
                             (float(x) for x in m.groups())))
        m = MODEL_BINDING_ROW.search(line)
        if m:
            binding = next(value for value in m.groups() if value is not None)
            log_model = binding.replace("\\", "/").rsplit("/", 1)[-1]
            if log_model.lower().endswith(".pt"):
                log_model = log_model[:-3]
        m = WEIGHTS_SHA256_BINDING_ROW.search(line)
        if m:
            log_weights_sha256 = m.group(1).lower()
        if "CUDA:0" in line and "Ultralytics" in line:
            equipment = line.strip()
    if "all" not in classes:
        raise ValueError("train.log 里找不到最终验证表")
    # 活性指标只认 manifest；训练日志仅提供速度、设备和样本数，避免回退时混用失败 v4 指标。
    classes["all"]["mAP50"] = (
        None if ACTIVE["expected_mAP50"] is None else float(ACTIVE["expected_mAP50"]))
    classes["all"]["mAP50_95"] = (
        None if ACTIVE["expected_mAP50_95"] is None else float(ACTIVE["expected_mAP50_95"]))
    for name, ap50 in ACTIVE["expected_per_class_AP50"].items():
        row = classes.setdefault(name, {"images": None, "instances": None,
                                        "P": None, "R": None, "mAP50_95": None})
        row["mAP50"] = None if ap50 is None else float(ap50)
        row["mAP50_95"] = None
    return {"classes": classes, "speed_ms": speed, "equipment": equipment,
            "model": log_model, "weights_sha256": log_weights_sha256,
            "per_class_source": ACTIVE["manifest_path"].name}


def _col_index(ref: str) -> int:
    letters = re.match(r"[A-Z]+", ref).group(0)
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def parse_bom() -> dict[str, float]:
    """纯标准库读 xlsx（本机无 openpyxl）；sheet1 的 B 列=类别，J 列=金额。"""
    path = require(BOM_XLSX)
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            shared = ["".join(t.text or "" for t in si.iter(XLSX_NS + "t"))
                      for si in root.findall(XLSX_NS + "si")]
        root = ET.fromstring(z.read("xl/worksheets/sheet1.xml"))
        totals: dict[str, float] = {}
        for row in root.findall(".//" + XLSX_NS + "row"):
            cells: dict[int, str] = {}
            for c in row.findall(XLSX_NS + "c"):
                v = c.find(XLSX_NS + "v")
                val = "" if v is None else (v.text or "")
                if c.get("t") == "s" and val.isdigit():
                    val = shared[int(val)]
                elif c.get("t") == "inlineStr":
                    val = "".join(t.text or "" for t in c.iter(XLSX_NS + "t"))
                cells[_col_index(c.get("r", "A1"))] = val
            category = cells.get(1, "").strip()
            amount = cells.get(9, "").strip()
            if not category or category == "类别" or not amount:
                continue
            try:
                value = float(amount)
            except ValueError:
                continue
            if value > 0:
                totals[category] = totals.get(category, 0.0) + value
    if not totals:
        raise ValueError("BOM 里没解析出任何金额")
    return totals


def parse_experiment() -> dict:
    text = require(EXPERIMENT_MD).read_text(encoding="utf-8")
    scenarios: list[tuple[str, float]] = []
    for line in text.splitlines():
        if "|" not in line:
            continue
        m = re.search(r"\*\*([\d.]+)\s*秒\*\*", line)
        if not m:
            continue
        label = line.split("|")[1].strip()
        label = re.sub(r"[（(].*", "", label).strip()
        label = re.sub(r"\s*[\d.]+\s*秒\s*$", "", label).strip()  # 场景名里别把「12 秒」带进标签
        if not label:
            continue
        scenarios.append((label, float(m.group(1))))
    false_alarm = None
    m = re.search(r"([\d.]+)\s*次\s*/\s*小时|误报.*?([\d.]+)\s*次", text)
    if m:
        false_alarm = float(m.group(1) or m.group(2))
    if not scenarios:
        raise ValueError("对比实验报告里没解析出延迟数据")
    return {"scenarios": scenarios, "false_alarm_per_hour": false_alarm}


def bench_latency(count: int, out: Path) -> dict:
    """真跑模型测端到端单帧延迟（含预处理/推理/后处理），不编造分布。"""
    import torch
    from ultralytics import YOLO

    weights = require(WEIGHTS)
    if not weights.is_file():
        raise FileNotFoundError(f"缺活性模型权重：{weights}")
    expected_hash = str(ACTIVE["weights_sha256"]).lower()
    if sha256(weights) != expected_hash:
        raise ValueError("活性模型权重哈希已漂移，拒绝测速")
    images = sorted(VAL_IMAGES.glob("*.jpg")) + sorted(VAL_IMAGES.glob("*.png"))
    if not images:
        raise FileNotFoundError(f"验证图片为空：{VAL_IMAGES}")
    images = images[:count]
    device = 0 if torch.cuda.is_available() else "cpu"
    device_name = torch.cuda.get_device_name(0) if device == 0 else "CPU"
    imgsz = int(ACTIVE["imgsz"])
    with tempfile.TemporaryDirectory(prefix="kitchen-latency-") as directory:
        staged = Path(directory) / weights.name
        shutil.copyfile(weights, staged)
        if sha256(staged) != expected_hash:
            raise ValueError("测速暂存权重哈希已漂移，拒绝测速")
        model = YOLO(str(staged))
        for p in images[:3]:  # 预热，避免首帧 CUDA 初始化混进分布
            model.predict(str(p), imgsz=imgsz, device=device, verbose=False)
        samples = []
        for p in images:
            t0 = time.perf_counter()
            model.predict(str(p), imgsz=imgsz, device=device, verbose=False)
            samples.append(round((time.perf_counter() - t0) * 1000, 3))
    record = {
        "mode": "measured",
        "model": ACTIVE["model"],
        "weights_sha256": expected_hash,
        "note": "端到端单帧耗时（预处理+推理+后处理，含 Python 调用开销）；演示估值，换机器需重测",
        "source": f"{_display_path(WEIGHTS)} + {_display_path(VAL_IMAGES)}",
        "device": device_name, "imgsz": imgsz, "count": len(samples),
        "measured_at": datetime.now().isoformat(timespec="seconds"),
        "samples_ms": samples,
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "latency_samples.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def _binding_matches_active(record: dict) -> bool:
    """只有 model 与 weights_sha256 同时显式匹配，才允许复用测速。"""
    expected_model = str(ACTIVE.get("model", "")).strip()
    expected_hash = str(ACTIVE.get("weights_sha256", "")).strip().lower()
    return bool(expected_model and expected_hash) and (
        str(record.get("model", "")).strip() == expected_model
        and str(record.get("weights_sha256", "")).strip().lower() == expected_hash
    )


def _missing_latency(reason: str) -> dict:
    return {
        "mode": "missing",
        "note": "缺少当前活性模型实测数据；未使用其他模型或权重哈希不匹配的测速记录",
        "reason": reason,
        "model": ACTIVE["model"],
        "weights_sha256": str(ACTIVE["weights_sha256"]).lower(),
        "source": "当前活性 manifest（model + weights_sha256）",
    }


def _valid_measured_samples(record: dict) -> bool:
    samples = record.get("samples_ms")
    if not isinstance(samples, list) or not samples or record.get("count") != len(samples):
        return False
    return all(
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(value) and value > 0
        for value in samples
    )


def load_latency(out: Path, log: dict) -> dict:
    path = out / "latency_samples.json"
    if path.exists():
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            return _missing_latency(f"latency_samples.json 无法读取：{exc}")
        if not isinstance(record, dict):
            return _missing_latency("latency_samples.json 内容不是对象")
        if record.get("mode") != "measured":
            return _missing_latency("latency_samples.json 不是 --bench 实测样本")
        if not _binding_matches_active(record):
            return _missing_latency(
                "latency_samples.json 的 model/weights_sha256 与当前活性模型不匹配")
        if not _valid_measured_samples(record):
            return _missing_latency("latency_samples.json 的实测样本为空或计数/数值异常")
        return record

    if not _binding_matches_active(log):
        return _missing_latency("训练日志未明确绑定当前活性 model 与 weights_sha256")
    speed = log.get("speed_ms")
    stages = ("preprocess", "inference", "loss", "postprocess")
    if not isinstance(speed, dict) or not all(
        isinstance(speed.get(name), (int, float)) and not isinstance(speed.get(name), bool)
        and math.isfinite(speed[name]) and speed[name] >= 0
        for name in stages
    ):
        return _missing_latency("训练日志缺少可用的同模型 Speed 测速")
    return {
        "mode": "reference",
        "note": "同模型单次测速参考，不是分布，禁止画成直方图",
        "source": f"{_display_path(TRAIN_LOG)} 的 Speed 行",
        "model": ACTIVE["model"],
        "weights_sha256": str(ACTIVE["weights_sha256"]).lower(),
        "speed_ms": speed,
        "equipment": log.get("equipment", ""),
    }


def _label(ax, title: str, xlabel: str, ylabel: str, footnote: str,
           x: float = 0.01) -> None:
    ax.set_title(title, fontproperties=FP, fontsize=14, pad=12)
    ax.set_xlabel(xlabel, fontproperties=FP, fontsize=11)
    ax.set_ylabel(ylabel, fontproperties=FP, fontsize=11)
    for t in list(ax.get_xticklabels()) + list(ax.get_yticklabels()):
        t.set_fontproperties(FP)
    ax.grid(alpha=0.3, linestyle="--")
    if footnote:
        ax.figure.text(x, 0.01, footnote, fontproperties=FP, fontsize=8, color="#666")


def fig_training(rows: list[dict], log: dict, out: Path, dpi: int) -> str:
    ep = [r["epoch"] for r in rows]
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 4.8))
    for key, label, style in [("train/box_loss", "训练 box", "-"),
                              ("train/cls_loss", "训练 cls", "-"),
                              ("train/dfl_loss", "训练 dfl", "-"),
                              ("val/box_loss", "验证 box", "--"),
                              ("val/cls_loss", "验证 cls", "--"),
                              ("val/dfl_loss", "验证 dfl", "--")]:
        ax1.plot(ep, [r[key] for r in rows], style, label=label, linewidth=1.6)
    ax1.legend(prop=FP, ncol=2, fontsize=9)
    epochs = ep[-1]
    _label(ax1, f"图 5-1 训练损失曲线（{epochs} epochs）", "训练轮次", "损失值", "")
    ax2.plot(ep, [r["metrics/mAP50(B)"] for r in rows], label="mAP50", linewidth=2)
    ax2.plot(ep, [r["metrics/mAP50-95(B)"] for r in rows], label="mAP50-95", linewidth=2)
    ax2.plot(ep, [r["metrics/precision(B)"] for r in rows], label="精确率 P", linewidth=1.2, alpha=0.7)
    ax2.plot(ep, [r["metrics/recall(B)"] for r in rows], label="召回率 R", linewidth=1.2, alpha=0.7)
    last = rows[-1]
    ax2.annotate(f"最终 {last['metrics/mAP50(B)']:.3f} / {last['metrics/mAP50-95(B)']:.3f}",
                 xy=(ep[-1], last["metrics/mAP50(B)"]), xytext=(-120, -28),
                 textcoords="offset points", fontproperties=FP, fontsize=9,
                 arrowprops=dict(arrowstyle="->", color="#555"))
    ax2.set_ylim(0, 1.05)
    ax2.legend(prop=FP, fontsize=9, loc="lower right")
    fallback = ACTIVE["model"] != "kitchen-v4"
    title = ("图 5-2 clean v4 验证集精度收敛（未通过的实验记录）" if fallback
             else "图 5-2 验证集精度收敛")
    _label(ax2, title, "训练轮次", "指标值", "")
    all_cls = log["classes"]["all"]
    active_map50 = ("未完成" if all_cls["mAP50"] is None
                    else f"{all_cls['mAP50']:.3f}")
    active_map5095 = ("未完成" if all_cls["mAP50_95"] is None
                      else f"{all_cls['mAP50_95']:.3f}")
    fig.text(0.5, 0.012,
             f"数据源：{_display_path(RESULTS_CSV)}（{epochs} epochs，"
             f"{all_cls.get('images', '?')} 图 / {all_cls.get('instances', '?')} 实例） · "
             f"活性 {ACTIVE['model']} mAP50={active_map50} / mAP50-95={active_map5095} · "
             "生成：tools/paper_figures.py",
             ha="center", fontproperties=FP, fontsize=8, color="#666")
    fig.tight_layout(rect=(0, 0.04, 1, 1))
    name = "01_训练曲线.png"
    fig.savefig(out / name, dpi=dpi)
    plt.close(fig)
    return name


def fig_ap(log: dict, out: Path, dpi: int) -> str | None:
    cls = log["classes"]
    omitted = [name for name in ACTIVE["class_names"] if cls[name]["mAP50"] is None]
    names = [name for name in ACTIVE["class_names"] if cls[name]["mAP50"] is not None]
    if not names:
        return None
    x = np.arange(len(names))
    w = 0.36
    has_95 = all(cls[n]["mAP50_95"] is not None for n in names)
    fig, ax = plt.subplots(figsize=(9.2, 5))
    b1 = ax.bar(x - w / 2 if has_95 else x,
                [cls[n]["mAP50"] for n in names], w if has_95 else 0.6,
                label="mAP50", color="#3b7dd8")
    if has_95:
        b2 = ax.bar(x + w / 2,
                    [cls[n]["mAP50_95"] for n in names], w,
                    label="mAP50-95", color="#e39a3b")
    else:
        b2 = []
    for bars in (b1, b2):
        for b in bars:
            ax.text(b.get_x() + b.get_width() / 2, b.get_height() + 0.012,
                    f"{b.get_height():.3f}", ha="center", fontproperties=FP, fontsize=9)
    ax.set_xticks(x)
    ax.set_xticklabels(names, fontproperties=FP)
    ax.set_ylim(0, 1.12)
    ax.legend(prop=FP)
    _label(ax, "图 5-3 各目标类别检测精度（分项 AP50）", "类别", "AP 值",
           f"数据源：{log['per_class_source']} 的 expected_per_class_AP50 · "
           f"缺类不补 0（未绘制：{', '.join(omitted) if omitted else '无'}）")
    fig.tight_layout(rect=(0, 0.05, 1, 1))
    name = "02_分项AP.png"
    fig.savefig(out / name, dpi=dpi)
    plt.close(fig)
    return name


def fig_pr(out: Path, dpi: int) -> str:
    """Ultralytics 原始 PR 曲线是真实数据，只补中文标题与出处，不重画曲线。"""
    if PR_PNG is None or not PR_PNG.is_file():
        raise FileNotFoundError("活性 manifest 未提供 PR 曲线，不能伪造")
    img = Image.open(require(PR_PNG)).convert("RGB")
    fig = plt.figure(figsize=(9.2, 7.2))
    ax = fig.add_axes((0.06, 0.14, 0.88, 0.76))
    ax.imshow(img)
    ax.axis("off")
    fig.text(0.5, 0.955, "图 5-4 精确率—召回率（PR）曲线", ha="center",
             fontproperties=FP, fontsize=15)
    fig.text(0.5, 0.075,
             "横轴：召回率 Recall ｜ 纵轴：精确率 Precision ｜ 曲线：各类别与总体 all\n"
             "原图由 Ultralytics 验证阶段生成，本脚本仅补中文标注与出处",
             ha="center", fontproperties=FP, fontsize=9, color="#555")
    fig.text(0.01, 0.01, f"数据源：{_display_path(PR_PNG)} · 生成：tools/paper_figures.py",
             fontproperties=FP, fontsize=8, color="#666")
    name = "03_PR曲线.png"
    fig.savefig(out / name, dpi=dpi)
    plt.close(fig)
    return name


def fig_latency(lat: dict, out: Path, dpi: int) -> str:
    fig, ax = plt.subplots(figsize=(8.4, 5))
    if lat["mode"] == "measured":
        s = np.array(lat["samples_ms"], dtype=float)
        ax.hist(s, bins=30, color="#3b7dd8", alpha=0.85, edgecolor="white")
        p50, p95 = np.percentile(s, [50, 95])
        ax.axvline(p50, color="#1f6f3b", linewidth=2, label=f"P50 {p50:.1f} ms")
        ax.axvline(p95, color="#c0392b", linewidth=2, label=f"P95 {p95:.1f} ms")
        pure = lat.get("reference_speed_ms", {}).get("inference")
        pure_note = (f"\nUltralytics 日志纯推理 {pure:.1f} ms，差值来自 Python/IO 开销"
                     if pure is not None else "")
        note = (f"实测 {lat['count']} 帧 · {lat['device']} · imgsz={lat.get('imgsz', ACTIVE['imgsz'])}\n"
                f"均值 {s.mean():.1f} ms / 最小 {s.min():.1f} / 最大 {s.max():.1f}\n"
                "含预处理+推理+后处理与 Python 调用开销；演示估值，换机器需重测"
                + pure_note)
        _label(ax, "图 5-5 单帧推理延迟分布（端到端）", "单帧耗时（ms）", "帧数",
               "数据源：latency_samples.json（--bench 真跑生成） · 生成：tools/paper_figures.py")
        ax.legend(prop=FP)
        ax.text(0.98, 0.95, note, transform=ax.transAxes, ha="right", va="top",
                fontproperties=FP, fontsize=9,
                bbox=dict(boxstyle="round", facecolor="white", alpha=0.9))
    elif lat["mode"] == "reference":
        # 只有显式绑定当前 model + weights_sha256 的日志才允许画成阶段耗时参考。
        sp = lat["speed_ms"]
        stages = [("预处理", sp.get("preprocess", 0)), ("推理", sp.get("inference", 0)),
                  ("损失", sp.get("loss", 0)), ("后处理", sp.get("postprocess", 0))]
        ax.bar([s[0] for s in stages], [s[1] for s in stages], color="#3b7dd8")
        for i, (_, v) in enumerate(stages):
            ax.text(i, v + 0.02, f"{v:.1f} ms", ha="center", fontproperties=FP, fontsize=9)
        ax.set_ylim(0, max(v for _, v in stages) * 1.5 + 0.1)
        _label(ax, "图 5-5 单帧推理各阶段耗时（同模型测速参考值）", "阶段", "耗时（ms）",
               f"数据源：{_display_path(TRAIN_LOG)} 的 Speed 行 · 生成：tools/paper_figures.py")
        ax.text(0.98, 0.95,
                "日志已明确绑定当前活性 model 与 weights_sha256：\n"
                "这是 Ultralytics 单次测速记录，不是分布，勿当作统计结果引用。",
                transform=ax.transAxes, ha="right", va="top", fontproperties=FP, fontsize=9,
                bbox=dict(boxstyle="round", facecolor="#fff6e5", alpha=0.95))
        for t in ax.get_xticklabels():
            t.set_fontproperties(FP)
    else:
        ax.axis("off")
        ax.set_title("图 5-5 单帧推理延迟（缺少当前活性模型实测数据）",
                     fontproperties=FP, fontsize=14, pad=12)
        ax.text(0.5, 0.58, "缺少当前活性模型实测数据", ha="center", va="center",
                fontproperties=FP, fontsize=18, color="#a33")
        ax.text(0.5, 0.43,
                "未使用失败 v4 或其他模型/权重哈希的延迟记录。\n"
                "请对当前活性模型执行 --bench 200 后重新生成。",
                ha="center", va="center", fontproperties=FP, fontsize=11, color="#555")
        fig.text(0.5, 0.01,
                 f"当前活性模型：{ACTIVE['model']} · 生成：tools/paper_figures.py",
                 ha="center", fontproperties=FP, fontsize=8, color="#666")
    fig.tight_layout(rect=(0, 0.05, 1, 1))
    name = "04_推理延迟.png"
    fig.savefig(out / name, dpi=dpi)
    plt.close(fig)
    return name


def fig_cost(bom: dict[str, float], out: Path, dpi: int) -> str:
    items = sorted(bom.items(), key=lambda kv: -kv[1])
    labels = [k for k, _ in items]
    values = [v for _, v in items]
    total = sum(values)
    fig, ax = plt.subplots(figsize=(8.6, 6))
    wedges, _, autotexts = ax.pie(
        values, labels=None, autopct=lambda p: f"{p:.1f}%" if p >= 3 else "",
        startangle=110, textprops={"fontproperties": FP, "fontsize": 9},
        colors=plt.cm.Set2(np.linspace(0, 1, len(items))))
    ax.legend(wedges, [f"{k}  {v:.2f} 元" for k, v in items],
              prop=FP, loc="center left", bbox_to_anchor=(1.0, 0.5), fontsize=9)
    ax.set_title(f"图 5-6 硬件成本构成（合计 {total:.2f} 元）", fontproperties=FP, fontsize=14)
    ax.text(0, -1.28, "数据源：05_系统记录/硬件采购BOM_立创导入版.xlsx（估算单价，非采购发票）\n"
            f"逐行求和 {total:.2f} 元；BOM 合计行写 257.70 元（差 2.00 元，待核对）\n"
            "演示估值；燃气阀为 5V 常闭电磁阀 + 继电器 CH1，答辩口径见设计文档 02",
            ha="center", fontproperties=FP, fontsize=8.5, color="#666")
    fig.subplots_adjust(right=0.72, bottom=0.16, top=0.9)
    name = "05_成本构成.png"
    fig.savefig(out / name, dpi=dpi)
    plt.close(fig)
    return name


def fig_experiment(exp: dict, out: Path, dpi: int) -> str:
    items = exp["scenarios"]
    labels = [k for k, _ in items]
    values = [v for _, v in items]
    fig, ax = plt.subplots(figsize=(9, 5))
    bars = ax.barh(labels, values, color="#3b7dd8")
    for b, v in zip(bars, values):
        ax.text(v + max(values) * 0.02, b.get_y() + b.get_height() / 2,
                f"{v:.1f} s", va="center", fontproperties=FP, fontsize=9)
    ax.invert_yaxis()
    for t in ax.get_yticklabels():
        t.set_fontproperties(FP)
    fa = exp.get("false_alarm_per_hour")
    note = "正常态误报 %s 次/h" % (f"{fa:.2f}" if fa is not None else "（报告未解析出）")
    ax.text(0.98, 0.05, note + " · 全部为仿真注入数据，非真机实测",
            transform=ax.transAxes, ha="right", fontproperties=FP, fontsize=9,
            bbox=dict(boxstyle="round", facecolor="#fff6e5", alpha=0.95))
    ax.set_xlim(0, max(values) * 1.25 + 0.5)
    _label(ax, "图 5-7 报警处置延迟对比实验", "发现→动作延迟（秒）", "场景",
           "数据源：05_系统记录/20261112_对比实验报告.md · 规则层含设计确认窗口（防误报，不是系统慢）")
    fig.tight_layout(rect=(0, 0.05, 1, 1))
    name = "06_对比实验.png"
    fig.savefig(out / name, dpi=dpi)
    plt.close(fig)
    return name


def _preserve_failed_backups(backups: dict[str, Path], out: Path) -> tuple[Path | None, list[str]]:
    remaining = [(name, path) for name, path in backups.items() if path.exists()]
    if not remaining:
        return None, []
    try:
        recovery = Path(tempfile.mkdtemp(prefix=".paper-figures-recovery-", dir=out))
    except OSError as exc:
        return None, [f"恢复目录创建失败：{exc}"]
    errors: list[str] = []
    for name, backup in remaining:
        destination = recovery / name
        try:
            os.replace(backup, destination)
        except OSError:
            try:
                shutil.copy2(backup, destination)
            except OSError as exc:
                errors.append(f"{name}: {exc}")
    return recovery, errors


def _install_figures(stage: Path, out: Path, outputs: list[str],
                     stale: set[str]) -> None:
    backups: dict[str, Path] = {}
    changed: list[str] = []
    committed = False
    marker = outputs[-1]
    try:
        for name in [*outputs, *sorted(stale)]:
            target = out / name
            if not target.exists():
                continue
            fd, backup_name = tempfile.mkstemp(
                prefix=name + ".", suffix=".bak", dir=stage)
            os.close(fd)
            backup = Path(backup_name)
            try:
                shutil.copy2(target, backup)
            except Exception:
                backup.unlink(missing_ok=True)
                raise
            backups[name] = backup
        for name in outputs[:-1]:
            os.replace(stage / name, out / name)
            changed.append(name)
        for name in sorted(stale):
            if name in backups:
                (out / name).unlink()
                changed.append(name)
        os.replace(stage / marker, out / marker)
        changed.append(marker)
        committed = True
    except Exception as original:
        rollback_errors: list[str] = []
        for name in reversed(changed):
            target = out / name
            backup = backups.get(name)
            try:
                if backup is None:
                    target.unlink(missing_ok=True)
                else:
                    os.replace(backup, target)
            except OSError as exc:
                rollback_errors.append(f"{name}: {exc}")
        if rollback_errors:
            recovery, recovery_errors = _preserve_failed_backups(backups, out)
            details = rollback_errors + recovery_errors
            location = f"；备份保留于 {recovery}" if recovery is not None else "；备份保留失败"
            raise RuntimeError(
                "论文图发布失败且回滚失败：" + "；".join(details) + location) from original
        raise
    finally:
        if committed:
            for backup in backups.values():
                try:
                    backup.unlink(missing_ok=True)
                except OSError:
                    pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="论文第 5 章图表一键重生成")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="产出目录")
    ap.add_argument("--bench", type=int, default=0, metavar="N",
                    help="先真跑 N 帧测端到端延迟，再出分布图")
    ap.add_argument("--dpi", type=int, default=160)
    ap.add_argument("--check", action="store_true", help="只校验数据源，不写文件")
    args = ap.parse_args(argv)
    out: Path = args.out.resolve()

    rows = parse_results()
    log = parse_train_log()
    bom = parse_bom()
    exp = parse_experiment()
    if PR_PNG is not None:
        require(PR_PNG)
    print(f"数据源校验通过：{len(rows)} epochs / {len(log['classes'])} 类指标 / "
          f"{len(bom)} 类成本 / {len(exp['scenarios'])} 组对比实验")
    if PR_PNG is None:
        print("提示：活性 manifest 的 pr_png 为空，跳过 PR 曲线图（不伪造）")
    if args.check:
        return 0

    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".paper-figures-", dir=out.parent) as temp:
        stage = Path(temp)
        generated_latency = args.bench > 0
        lat = (bench_latency(args.bench, stage) if generated_latency
               else load_latency(out, log))
        if _binding_matches_active(log) and log.get("speed_ms"):
            lat.setdefault("reference_speed_ms", log["speed_ms"])
        made = [
            fig_training(rows, log, stage, args.dpi),
            fig_latency(lat, stage, args.dpi),
            fig_cost(bom, stage, args.dpi),
            fig_experiment(exp, stage, args.dpi),
        ]
        skipped = []
        ap_name = fig_ap(log, stage, args.dpi)
        if ap_name is None:
            skipped.append("02_分项AP.png：活性 manifest 尚无已完成的逐类 AP50")
        else:
            made.append(ap_name)
        if PR_PNG is not None:
            made.append(fig_pr(stage, args.dpi))
        else:
            skipped.append("03_PR曲线.png：活性 manifest pr_png 为空")
        sources = [RESULTS_CSV, TRAIN_LOG, BOM_XLSX, EXPERIMENT_MD, ACTIVE["manifest_path"]]
        if PR_PNG is not None:
            sources.append(PR_PNG)
        source_records = [{"path": str(p), "sha256": sha256(p)} for p in sources]
        if lat["mode"] == "measured":
            latency_source = stage / "latency_samples.json" if generated_latency else out / "latency_samples.json"
            source_records.extend([
                {"path": str(WEIGHTS), "sha256": sha256(WEIGHTS)},
                {"path": str(out / "latency_samples.json"), "sha256": sha256(latency_source)},
            ])
        latency_disclaimer = (
            "延迟为当前活性模型同模型测速参考/演示机实测估值"
            if lat["mode"] in {"measured", "reference"}
            else "缺少当前活性模型实测数据，未使用其他模型延迟"
        )
        manifest = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "generator": "tools/paper_figures.py",
            "dpi": args.dpi,
            "figures": made,
            "skipped_figures": skipped,
            "active_model": ACTIVE["model"],
            "latency": {k: v for k, v in lat.items() if k != "samples_ms"},
            "sources": source_records,
            "disclaimer": f"仿真/估值数据；分项 AP 缺类不补 0，{latency_disclaimer}，BOM 为估算单价",
        }
        (stage / "figures_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        output_names = made + ["figures_manifest.json"]
        if generated_latency:
            output_names.insert(0, "latency_samples.json")
        known = {"01_训练曲线.png", "02_分项AP.png", "03_PR曲线.png",
                 "04_推理延迟.png", "05_成本构成.png", "06_对比实验.png"}
        stale = known - set(output_names)
        if (not generated_latency and lat["mode"] != "measured"
                and (out / "latency_samples.json").exists()):
            stale.add("latency_samples.json")
        _install_figures(stage, out, output_names, stale)
    for name in made:
        print(f"  ✓ {name}")
    for name in skipped:
        print(f"  - {name}")
    print(f"完成：{len(made)} 张图 + figures_manifest.json → {out}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # 缺数据源直接失败，不产出半套图
        print(f"失败：{exc}", file=sys.stderr)
        sys.exit(1)
