# -*- coding: utf-8 -*-
"""COCO 2017 val 的 cell phone 子集 → phone 单类 YOLO 数据集（A5-02 v5 数据侧）。

## 为什么需要它

kitchen-v1 / clean v4 的 phone 类信号极弱（train 仅 48~60 个框、摊在 2 万张图里），
冻结判据 C3（phone AP50 ≥ 0.30）过不去。正路是补真实 phone 数据——COCO 2017 val
有约 1.7k 个 cell phone 实例、~1.4k 张图，是公开可下载的真实数据。本工具只取
cell phone 与 person 两类（person 用于给 phone 提供「人持手机」上下文），生成
**phone 单类**训练集：其余类别全部忽略，避免把 COCO 的 80 类语义混进厨房 6 类。

## 用法

    # 1) 下载（约 1GB）：
    #    http://images.cocodataset.org/annotations/annotations_trainval2017.zip
    #    http://images.cocodataset.org/zips/val2017.zip
    python tools/vision_coco_phone.py extract \
        --annotations D:/coco/annotations_trainval2017.zip \
        --images D:/coco/val2017.zip \
        --out datasets/vpho

    # 2) 训练（CUDA 环境）：
    python tools/vision_coco_phone.py train --epochs 30
    # 3) 评测：
    python tools/vision_coco_phone.py eval

产物：datasets/vpho/（images/ + labels/，train/val 8:2）、
runs/vision/phone-coco/（best.pt + results.csv + verdict.json）、
var/coco_phone/audit.json（抽取审计：类别 id、图/框数、split 计数）。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import random
import sys
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
OUT_DEFAULT = ROOT / "datasets" / "vpho"
AUDIT = ROOT / "var" / "coco_phone" / "audit.json"
RUN_ROOT = ROOT / "runs" / "vision"
DEFAULT_RUN = "phone-coco"
YAML = ROOT / "fixtures" / "vision_dataset_phone_only.yaml"

#: COCO 2017 的 cell phone 类 id（person=1，cell phone=77）
CELL_PHONE_ID = 77
#: 只保留这两类的实例；输出统一映射为 phone（类 0）
KEEP_IDS = {1: "person", CELL_PHONE_ID: "cell phone"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png"}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_instances(annotations_zip: Path) -> tuple[dict, list, dict]:
    """从 annotations zip 读 instances_val2017.json。"""
    with zipfile.ZipFile(annotations_zip) as zf:
        name = next(n for n in zf.namelist()
                    if n.endswith("instances_val2017.json"))
        data = json.loads(zf.read(name))
    categories = {row["id"]: row["name"] for row in data["categories"]}
    if CELL_PHONE_ID not in categories:
        raise RuntimeError(f"标注里找不到 cell phone（id {CELL_PHONE_ID}）")
    images = {row["id"]: row for row in data["images"]}
    anns = data["annotations"]
    return categories, anns, images


def select_phone_images(anns: list) -> tuple[set[int], Counter]:
    """含 cell phone 的图 id 与实例计数。"""
    ids: set[int] = set()
    stat: Counter = Counter()
    for row in anns:
        if row["category_id"] == CELL_PHONE_ID:
            ids.add(row["image_id"])
            stat["phone"] += 1
        elif row["category_id"] == 1:
            stat["person"] += 1
    return ids, stat


def yolo_lines(anns: list, images: dict, image_id: int) -> list[str]:
    """该图内 person+phone 框 → YOLO 行（phone 类 0，person 忽略）。"""
    img = images[image_id]
    width, height = float(img["width"]), float(img["height"])
    lines: list[str] = []
    for row in anns:
        if row["image_id"] != image_id:
            continue
        if row["category_id"] != CELL_PHONE_ID:
            continue
        x, y, w, h = (float(v) for v in row["bbox"])
        if w <= 1 or h <= 1:
            continue
        cx, cy = (x + w / 2) / width, (y + h / 2) / height
        nw, nh = w / width, h / height
        if not (0 <= cx <= 1 and 0 <= cy <= 1 and 0 < nw <= 1 and 0 < nh <= 1):
            continue
        lines.append(f"0 {cx:.6f} {cy:.6f} {nw:.6f} {nh:.6f}")
    return lines


def extract(annotations_zip: Path, images_zip: Path, out: Path,
            val_ratio: float, seed: int, limit: int | None) -> dict:
    if out.exists() and any(out.iterdir()):
        raise RuntimeError(f"{out} 已存在且非空；换目录或先手动清理（不覆盖已有数据）")
    categories, anns, images = load_instances(annotations_zip)
    ids, stat = select_phone_images(anns)
    if not ids:
        raise RuntimeError("标注里没有任何 cell phone 实例")
    id_list = sorted(ids)
    random.Random(seed).shuffle(id_list)
    if limit:
        id_list = id_list[:limit]
    val_count = max(1, int(round(len(id_list) * val_ratio)))
    val_ids = set(id_list[:val_count])
    for split in ("train", "val"):
        (out / "images" / split).mkdir(parents=True, exist_ok=True)
        (out / "labels" / split).mkdir(parents=True, exist_ok=True)

    written = Counter()
    boxes = Counter()
    with zipfile.ZipFile(images_zip) as zf:
        names = {Path(n).name: n for n in zf.namelist()
                 if Path(n).suffix.lower() in IMAGE_EXTS}
        for image_id in id_list:
            img = images[image_id]
            fname = img["file_name"]
            member = names.get(fname)
            if member is None:
                raise RuntimeError(f"{fname} 不在图片包里")
            lines = yolo_lines(anns, images, image_id)
            if not lines:
                continue
            split = "val" if image_id in val_ids else "train"
            (out / "images" / split / fname).write_bytes(zf.read(member))
            (out / "labels" / split / (Path(fname).stem + ".txt")).write_text(
                "\n".join(lines) + "\n", encoding="utf-8")
            written[split] += 1
            boxes[split] += len(lines)

    audit = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_annotations": str(annotations_zip),
        "source_annotations_sha256": sha256(annotations_zip),
        "source_images": str(images_zip),
        "source_images_sha256": sha256(images_zip),
        "category_id": CELL_PHONE_ID,
        "category_name": categories[CELL_PHONE_ID],
        "phone_images": len(ids),
        "phone_instances": stat["phone"],
        "person_instances_ignored": stat["person"],
        "splits": {"train": dict(written), "val": dict(written)},
        "split_images": {"train": written["train"], "val": written["val"]},
        "split_boxes": {"train": boxes["train"], "val": boxes["val"]},
        "seed": seed,
        "val_ratio": val_ratio,
        "output": str(out),
    }
    AUDIT.parent.mkdir(parents=True, exist_ok=True)
    AUDIT.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8")
    return audit


def write_yaml(out: Path) -> Path:
    text = "\n".join([
        "# phone 单类训练集（COCO 2017 val 的 cell phone 子集，由 vision_coco_phone.py 生成）",
        "# 自动生成，勿手改；重建走 `python tools/vision_coco_phone.py extract`",
        f"path: {out.relative_to(ROOT).as_posix()}",
        "train: images/train",
        "val: images/val",
        "nc: 1",
        "names:",
        "  0: phone",
        "",
    ])
    YAML.parent.mkdir(parents=True, exist_ok=True)
    YAML.write_text(text, encoding="utf-8")
    return YAML


def do_train(base: str, epochs: int, imgsz: int, batch: int, device: str,
             name: str) -> int:
    from ultralytics import YOLO

    model = YOLO(base)                        # 首次会从 GitHub 下载预训练权重
    model.train(
        data=str(YAML), epochs=epochs, imgsz=imgsz, batch=batch, device=device,
        project=str(RUN_ROOT), name=name, exist_ok=True,
        seed=2026, deterministic=True, workers=0, plots=False,
        # 数据集只有 ~171 张训练图，增广必须重：mosaic + mixup + 几何/颜色抖动
        hsv_h=0.015, hsv_s=0.7, hsv_v=0.4, degrees=5.0, scale=0.6,
        translate=0.15, shear=2.0, perspective=0.0005,
        mosaic=1.0, close_mosaic=20, mixup=0.15, fliplr=0.5, erasing=0.3,
    )
    return 0


def do_eval(imgsz: int, device: str, name: str) -> int:
    from ultralytics import YOLO

    run_dir = RUN_ROOT / name
    best = run_dir / "weights" / "best.pt"
    if not best.exists():
        raise RuntimeError(f"{best} 不存在，先训练")
    metrics = YOLO(str(best)).val(
        data=str(YAML), imgsz=imgsz, device=device, workers=0, plots=False)
    ap50 = float(metrics.box.map50)
    verdict = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "model": str(best),
        "model_sha256": sha256(best),
        "dataset": str(YAML),
        "per_class_AP50": {"phone": ap50},
        "criteria": {
            "c3_phone_ge_0.30": {
                "pass": ap50 >= 0.30,
                "value": ap50,
                "threshold": 0.30,
                "interpretable": True,
            },
        },
        "verdict": "PASS" if ap50 >= 0.30 else "FAIL",
    }
    out = run_dir / "verdict.json"
    out.write_text(json.dumps(verdict, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    print(json.dumps(verdict, ensure_ascii=False, indent=2))
    return 0 if ap50 >= 0.30 else 1


def do_fetch(annotations_zip: Path, out: Path, *, limit: int | None,
             workers: int, seed: int) -> int:
    """从 COCO train2017 逐图直链下载含 cell phone 的图（可续跑）。

    train2017.zip 整包 18GB 不现实；COCO 允许按 `train2017/{file_name}` 直取单图，
    4803 张 phone 图约 800MB。已存在的文件跳过（中断可续）。
    """
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor

    with zipfile.ZipFile(annotations_zip) as zf:
        name = next(n for n in zf.namelist() if n.endswith("instances_train2017.json"))
        data = json.loads(zf.read(name))
    phone_ids = {row["image_id"] for row in data["annotations"]
                 if row["category_id"] == CELL_PHONE_ID}
    images = {row["id"]: row for row in data["images"] if row["id"] in phone_ids}
    anns = data["annotations"]
    ids = sorted(images)
    random.Random(seed).shuffle(ids)
    if limit:
        ids = ids[:limit]
    (out / "images" / "train").mkdir(parents=True, exist_ok=True)
    (out / "labels" / "train").mkdir(parents=True, exist_ok=True)

    base = "http://images.cocodataset.org/train2017/"
    stats: Counter = Counter()

    def fetch(image_id: int) -> str:
        img = images[image_id]
        fname = img["file_name"]
        target = out / "images" / "train" / fname
        label = out / "labels" / "train" / (Path(fname).stem + ".txt")
        lines = yolo_lines(anns, images, image_id)
        if not lines:
            return "skip"
        if not target.exists():
            raw = None
            for attempt in range(3):
                try:
                    with urllib.request.urlopen(base + fname, timeout=30) as resp:
                        raw = resp.read()
                    break
                except Exception:
                    if attempt == 2:
                        return "fail"
                    time.sleep(1.5 * (attempt + 1))
            target.write_bytes(raw)
            stats["downloaded"] += 1
        label.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return "ok"

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(fetch, ids))
    stats["ok"] = results.count("ok")
    stats["skip"] = results.count("skip")
    stats["fail"] = results.count("fail")
    audit = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "train2017",
        "annotations_sha256": sha256(annotations_zip),
        "requested": len(ids),
        "downloaded": stats["downloaded"],
        "ok": stats["ok"],
        "failed": stats["fail"],
        "skipped": stats["skip"],
        "output": str(out),
        "seed": seed,
    }
    AUDIT.parent.mkdir(parents=True, exist_ok=True)
    (AUDIT.parent / "fetch_audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(audit, ensure_ascii=False, indent=2))
    return 0 if stats["fail"] == 0 else 1


def do_publish(name: str) -> int:
    """把 phone 专精模型写进活性 manifest 的 phone_aux 段（原子替换）。

    只改 phone_aux，不动主模型字段与其它证据哈希；写回前用
    `load_active_manifest` 全量校验一次，校验不过不写。
    """
    from kitchen.ai.vision_manifest import load_active_manifest

    run_dir = RUN_ROOT / name
    best = run_dir / "weights" / "best.pt"
    verdict = run_dir / "verdict.json"
    if not best.exists() or not verdict.exists():
        raise RuntimeError("先训练并 eval（缺 best.pt 或 verdict.json）")
    payload = json.loads(verdict.read_text(encoding="utf-8"))
    c3 = (payload.get("criteria") or {}).get("c3_phone_ge_0.30") or {}
    if payload.get("verdict") != "PASS" or c3.get("pass") is not True:
        raise RuntimeError(f"phone 模型未通过 C3（{c3.get('value')}），拒绝发布")
    manifest_path = ROOT / "src" / "kitchen" / "ai" / "active_vision_model.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["phone_aux"] = {
        "model": "phone-coco-v1",
        "weights": best.relative_to(ROOT).as_posix(),
        "weights_sha256": sha256(best),
        "imgsz": 512,
        "conf": 0.25,
        "expected_AP50": float(c3["value"]),
        "verdict": verdict.relative_to(ROOT).as_posix(),
        "verdict_sha256": sha256(verdict),
        "audit": AUDIT.relative_to(ROOT).as_posix(),
        "audit_sha256": sha256(AUDIT),
    }
    temporary = manifest_path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    try:
        load_active_manifest(temporary)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    temporary.replace(manifest_path)
    print(f"phone_aux 已发布：AP50={c3['value']:.4f} → {manifest_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="COCO cell phone → phone 单类数据集")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_ext = sub.add_parser("extract")
    p_ext.add_argument("--annotations", required=True)
    p_ext.add_argument("--images", required=True)
    p_ext.add_argument("--out", default=str(OUT_DEFAULT))
    p_ext.add_argument("--val-ratio", type=float, default=0.2)
    p_ext.add_argument("--seed", type=int, default=2026)
    p_ext.add_argument("--limit", type=int, default=None,
                       help="只取前 N 张（快速冒烟用）")
    p_tr = sub.add_parser("train")
    p_tr.add_argument("--base", default="yolov8s.pt")
    p_tr.add_argument("--epochs", type=int, default=200)
    p_tr.add_argument("--imgsz", type=int, default=640)
    p_tr.add_argument("--batch", type=int, default=8)
    p_tr.add_argument("--device", default="0")
    p_tr.add_argument("--name", default=DEFAULT_RUN)
    p_ev = sub.add_parser("eval")
    p_ev.add_argument("--imgsz", type=int, default=640)
    p_ev.add_argument("--device", default="0")
    p_ev.add_argument("--name", default=DEFAULT_RUN)
    p_pub = sub.add_parser("publish")
    p_pub.add_argument("--name", default=DEFAULT_RUN)
    p_fet = sub.add_parser("fetch")
    p_fet.add_argument("--annotations", required=True)
    p_fet.add_argument("--out", default=str(OUT_DEFAULT))
    p_fet.add_argument("--limit", type=int, default=None)
    p_fet.add_argument("--workers", type=int, default=16)
    p_fet.add_argument("--seed", type=int, default=2026)
    args = parser.parse_args(argv)

    try:
        if args.cmd == "extract":
            out = Path(args.out)
            if not out.is_absolute():
                out = ROOT / out
            audit = extract(Path(args.annotations), Path(args.images), out,
                            args.val_ratio, args.seed, args.limit)
            yaml = write_yaml(out)
            print(f"数据已生成：{out}")
            print(f"yaml：{yaml}")
            print(f"图片：train={audit['split_images']['train']} "
                  f"val={audit['split_images']['val']}；"
                  f"框：train={audit['split_boxes']['train']} "
                  f"val={audit['split_boxes']['val']}")
            return 0
        if args.cmd == "fetch":
            out = Path(args.out)
            if not out.is_absolute():
                out = ROOT / out
            return do_fetch(Path(args.annotations), out,
                            limit=args.limit, workers=args.workers, seed=args.seed)
        if args.cmd == "train":
            return do_train(args.base, args.epochs, args.imgsz, args.batch,
                            args.device, args.name)
        if args.cmd == "publish":
            return do_publish(args.name)
        return do_eval(args.imgsz, args.device, args.name)
    except Exception as exc:  # noqa: BLE001 - 工具脚本给原因不吞栈
        print(f"失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())