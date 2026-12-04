# -*- coding: utf-8 -*-
"""模糊 20px 焦点测试素材生成器（只生成素材，不做通过/失败判定）。

## 这项测试测什么

「模糊 20px」是一个**人工焦点可见性**测试：把 375px 首屏截图做 20px 半径高斯模糊，
模拟「视线涣散 / 注意力不在焦点上」的状态，然后判断**焦点环是否还能被一眼认出来**。

判据（由用户判定，低模型不得自行判通过）：
  1. 模糊后仍能看出「有一个被框住的东西」，而不是均匀糊成一片；
  2. 焦点框相对周围背景**更亮 / 更有边界**，不与邻近元素混在一起；
  3. 焦点框能唯一指向一个可操作目标，不会误认成另一个控件的边框。

注意：20px 高斯会把 2px 的焦点环细线本身糊淡，所以判据是「还能定位到焦点在哪」，
      不是「还能看清 2px 线」。

## 用法

    python tools/blur_focus.py --src docs/ui-probe/focus-shots --out docs/ui-probe/focus-shots

对目录内每张 PNG 生成同名 `-blur20.png`（纯模糊）与 `-pair.png`（左原图右模糊）。
"""
from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
RADIUS = 20


def make_blur(src: Path, dst: Path, radius: int = RADIUS) -> None:
    img = Image.open(src).convert("RGB")
    blurred = img.filter(ImageFilter.GaussianBlur(radius=radius))
    blurred.save(dst)


def make_pair(src: Path, dst: Path, radius: int = RADIUS) -> None:
    """左原图 / 右模糊，中间 2px 分隔线，方便并排比对。"""
    img = Image.open(src).convert("RGB")
    blurred = img.filter(ImageFilter.GaussianBlur(radius=radius))
    gap = 2
    pair = Image.new("RGB", (img.width * 2 + gap, img.height), (255, 0, 255))
    pair.paste(img, (0, 0))
    pair.paste(blurred, (img.width + gap, 0))
    pair.save(dst)


def main() -> int:
    ap = argparse.ArgumentParser(description="生成模糊 20px 焦点测试素材")
    ap.add_argument("--src", default="docs/ui-probe/focus-shots")
    ap.add_argument("--out", default="docs/ui-probe/focus-shots")
    ap.add_argument("--radius", type=int, default=RADIUS)
    args = ap.parse_args()

    src_dir = (ROOT / args.src).resolve()
    out_dir = (ROOT / args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if not src_dir.is_dir():
        print(f"[FAIL] 源目录不存在：{src_dir}")
        return 1

    pngs = sorted(p for p in src_dir.glob("*.png") if "-blur" not in p.name and "-pair" not in p.name)
    if not pngs:
        print(f"[FAIL] {src_dir} 下没有 PNG")
        return 1
    for p in pngs:
        blur_path = out_dir / f"{p.stem}-blur{args.radius}.png"
        pair_path = out_dir / f"{p.stem}-pair.png"
        make_blur(p, blur_path, args.radius)
        make_pair(p, pair_path, args.radius)
        print(f"  {p.name} -> {blur_path.name} / {pair_path.name}")
    print(f"[done] 共 {len(pngs)} 张；判定由用户做，低模型不判通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
