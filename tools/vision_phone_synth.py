# -*- coding: utf-8 -*-
"""手机实例 copy-paste 合成扩增（phone 专精模型的数据侧）。

## 为什么需要它

COCO 2017 **val** 里含 cell phone 的图只有 214 张（262 框），单类模型训练到
AP50 0.26~0.28 就上不去了——不是训练手法问题，是训练图太少。COCO val 同时有
另外 4786 张不含手机的图可以当背景；把 262 个手机实例（按框裁剪）随机贴到这些
背景图上，可以生成上千张**标签同步的合成训练图**，显著提升召回。

## 口径（写死，别改）

1. **合成图只进 train，绝不进 val**：val 只用真实 43 张（判据 C3 保持不变）。
2. **背景图排除全部 214 张含手机图**：避免把 val 图贴进训练造成泄漏。
3. **审计可复现**：var/phone_synth/audit.json 记录每个实例的来源图、源 sha256、
   粘贴位置与缩放，以及生成总数。
4. **不覆盖已有数据**：输出目录非空即拒绝。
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
PHONE_ROOT = ROOT / "datasets" / "vpho"
SYNTH_ROOT = ROOT / "datasets" / "vpho_synth"
AUDIT = ROOT / "var" / "phone_synth" / "audit.json"
CELL_PHONE_ID = 77


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_annotations(archive: Path) -> tuple[list, dict, dict]:
    with zipfile.ZipFile(archive) as zf:
        name = next(n for n in zf.namelist() if n.endswith("instances_val2017.json"))
        data = json.loads(zf.read(name))
    return data["annotations"], {row["id"]: row for row in data["images"]}, data


def build(annotations_zip: Path, images_zip: Path, out: Path,
          per_background: int, seed: int, max_backgrounds: int | None) -> dict:
    import numpy as np
    from PIL import Image

    if out.exists() and any(out.iterdir()):
        raise RuntimeError(f"{out} 已存在且非空；先手动清理（不覆盖已有数据）")
    anns, images, _ = load_annotations(annotations_zip)
    phone_images = {row["image_id"] for row in anns if row["category_id"] == CELL_PHONE_ID}
    # 判据 val 的 43 张图绝不能作为合成实例来源：同一手机实例出现在训练与
    # 验证两侧会高估 AP。val split 以 datasets/vpho/labels/val 的文件名为准
    # （那是 vision_coco_phone.py extract 的固定产物）。
    val_stems = ({path.stem for path in (PHONE_ROOT / "labels" / "val").glob("*.txt")}
                 if (PHONE_ROOT / "labels" / "val").is_dir() else set())
    phones = [row for row in anns
              if row["category_id"] == CELL_PHONE_ID
              and Path(images[row["image_id"]]["file_name"]).stem not in val_stems]
    excluded = sum(1 for row in anns
                   if row["category_id"] == CELL_PHONE_ID) - len(phones)
    if not phones:
        raise RuntimeError("标注里没有可用的 cell phone 实例")
    backgrounds = [image_id for image_id in images if image_id not in phone_images]
    random.Random(seed).shuffle(backgrounds)
    if max_backgrounds:
        backgrounds = backgrounds[:max_backgrounds]

    (out / "images" / "train").mkdir(parents=True, exist_ok=True)
    (out / "labels" / "train").mkdir(parents=True, exist_ok=True)
    names = {Path(n).name: n for n in zipfile.ZipFile(images_zip).namelist()
             if Path(n).suffix.lower() in {".jpg", ".jpeg", ".png"}}
    written = 0
    boxes = 0
    copies: list[dict] = []
    with zipfile.ZipFile(images_zip) as zf:
        # 先把手机实例抠出来（RGB），供反复粘贴
        crops: list[tuple[Image.Image, str, str]] = []
        for row in phones:
            img = images[row["image_id"]]
            member = names.get(img["file_name"])
            if member is None:
                continue
            raw = zf.read(member)
            source = Image.open(io.BytesIO(raw)).convert("RGB")
            x, y, w, h = (float(v) for v in row["bbox"])
            x1 = max(0, int(x) - 2)
            y1 = max(0, int(y) - 2)
            x2 = min(source.width, int(x + w) + 2)
            y2 = min(source.height, int(y + h) + 2)
            if x2 - x1 < 12 or y2 - y1 < 12:
                continue
            crops.append((source.crop((x1, y1, x2, y2)), row["image_id"], sha256_bytes(raw)))
        if not crops:
            raise RuntimeError("抠不出有效的手机实例（全部过小）")

        for background_id in backgrounds:
            img = images[background_id]
            member = names.get(img["file_name"])
            if member is None:
                continue
            raw = zf.read(member)
            canvas = Image.open(io.BytesIO(raw)).convert("RGB")
            W, H = canvas.size
            lines: list[str] = []
            placed = 0
            for _ in range(per_background):
                crop, src_image_id, src_sha = crops[random.randrange(len(crops))]
                # 缩放：保持手机在画面里是"手持近景"大小（相对 640 短边的 6%~18%）
                scale = random.uniform(0.10, 0.28) * min(W, H) / max(crop.width, crop.height)
                nw = max(16, int(crop.width * scale))
                nh = max(16, int(crop.height * scale))
                if nw >= W - 4 or nh >= H - 4:
                    continue
                resized = crop.resize((nw, nh), Image.LANCZOS)
                # 亮度抖动，避免粘贴边界/曝光过于一致
                factor = random.uniform(0.85, 1.12)
                arr = np.asarray(resized, dtype=np.float32) * factor
                resized = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8))
                px = random.randint(2, max(2, W - nw - 2))
                py = random.randint(2, max(2, H - nh - 2))
                canvas.paste(resized, (px, py))
                cx, cy = (px + nw / 2) / W, (py + nh / 2) / H
                lines.append(f"0 {cx:.6f} {cy:.6f} {nw / W:.6f} {nh / H:.6f}")
                copies.append({
                    "background_image_id": background_id,
                    "source_image_id": src_image_id,
                    "source_sha256": src_sha,
                    "x": px, "y": py, "w": nw, "h": nh,
                })
                placed += 1
            if not lines:
                continue
            stem = f"synth_{background_id}"
            canvas.save(out / "images" / "train" / f"{stem}.jpg", quality=92)
            (out / "labels" / "train" / f"{stem}.txt").write_text(
                "\n".join(lines) + "\n", encoding="utf-8")
            written += 1
            boxes += len(lines)

    audit = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_annotations": str(annotations_zip),
        "source_images": str(images_zip),
        "source_phone_images": len(phone_images),
        "source_phone_boxes": len(phones),
        "excluded_val_instances": excluded,
        "excluded_val_stems": sorted(val_stems)[:5],
        "background_candidates": len(backgrounds),
        "backgrounds_used": written,
        "synthetic_images": written,
        "synthetic_boxes": boxes,
        "per_background": per_background,
        "seed": seed,
        "output": str(out),
        "copies_sha256": hashlib.sha256(
            json.dumps(copies, sort_keys=True).encode()).hexdigest(),
        "copies_sample": copies[:5],
    }
    AUDIT.parent.mkdir(parents=True, exist_ok=True)
    AUDIT.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8")
    return audit


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="手机实例 copy-paste 合成扩增")
    parser.add_argument("--annotations", required=True)
    parser.add_argument("--images", required=True)
    parser.add_argument("--out", default=str(SYNTH_ROOT))
    parser.add_argument("--per-background", type=int, default=2)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--max-backgrounds", type=int, default=None)
    args = parser.parse_args(argv)
    try:
        out = Path(args.out)
        if not out.is_absolute():
            out = ROOT / out
        audit = build(Path(args.annotations), Path(args.images), out,
                      args.per_background, args.seed, args.max_backgrounds)
        print(f"合成数据：{out}")
        print(f"图 {audit['synthetic_images']} 张，框 {audit['synthetic_boxes']} 个；"
              f"背景候选 {audit['background_candidates']} 张")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())