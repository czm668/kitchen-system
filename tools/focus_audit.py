#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""焦点环可辨性量化分析（供人工判读提供客观数据，不代替用户判定）

对每个带焦点截图输出：
  1. 焦点环颜色、像素厚度、与被控元素边缘的间隙（gap）
  2. 焦点环 vs 页面背景 / vs 元素自身填充的 WCAG 对比度
  3. 20px 高斯模糊后：焦点环区域与周围背景的亮度差 / 梯度能量（是否仍形成"可定位的块"）
  4. 判定所需的人工判读问题清单

用法:
  python tools/focus_audit.py --src docs/ui-probe/focus-shots \
      --src docs/ui-probe/focus-shots-dark [--out docs/ui-probe/focus-audit.json]
"""
import argparse
import json
import math
from pathlib import Path

try:
    from PIL import Image, ImageFilter
except ImportError:  # pragma: no cover
    raise SystemExit("需要 Pillow: python -m pip install pillow")


# ---------- 色彩工具 ----------

def srgb_to_lin(c: float) -> float:
    c = c / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def rel_luminance(rgb) -> float:
    r, g, b = (srgb_to_lin(v) for v in rgb[:3])
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a, b) -> float:
    """WCAG 2.x 对比度，(L1+0.05)/(L2+0.05)"""
    la, lb = rel_luminance(a), rel_luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def hx(rgb) -> str:
    return "#%02x%02x%02x" % tuple(int(v) for v in rgb[:3])


def mean_luma(region) -> float:
    n = len(region)
    if n == 0:
        return 0.0
    return sum(rel_luminance(p) for p in region) / n


# ---------- 焦点环定位 ----------

def find_ring(img, rect, probe_color, tol=40):
    """精确定位焦点环。

    不用"全图搜同色像素"（会被同色文字污染），改为沿元素四边向外
    做垂直/水平扫描：焦点环 outline-offset 2px 意味着环带落在
    元素边界外 2~4px 处，只在该窄带内命中才计数。
    """
    px = img.load()
    x0, y0, w, h = rect["x"], rect["y"], rect["w"], rect["h"]
    midx = x0 + w // 2
    midy = y0 + h // 2

    def near(p, c):
        return (abs(p[0] - c[0]) <= tol and abs(p[1] - c[1]) <= tol
                and abs(p[2] - c[2]) <= tol)

    def scan_vertical(x, y_from, y_to, step):
        """从元素边界向外扫描，返回连续命中带（起止 y 与厚度）"""
        run = []
        for y in range(y_from, y_to, step):
            if 0 <= y < img.height and near(px[x, y], probe_color):
                run.append(y)
            else:
                if run:
                    break
        return run

    def scan_horizontal(y, x_from, x_to, step):
        run = []
        for x in range(x_from, x_to, step):
            if 0 <= x < img.width and near(px[x, y], probe_color):
                run.append(x)
            else:
                if run:
                    break
        return run

    # 上边：元素顶边向上
    top = scan_vertical(midx, y0 - 1, max(0, y0 - 14), -1)
    # 下边：元素底边向下
    bottom = scan_vertical(midx, y0 + h, min(img.height, y0 + h + 14), +1)
    # 左边：元素左边向左
    left = scan_horizontal(midy, x0 - 1, max(0, x0 - 14), -1)
    # 右边：元素右边向右
    right = scan_horizontal(midy, x0 + w, min(img.width, x0 + w + 14), +1)

    sides = {"top": top, "bottom": bottom, "left": left, "right": right}
    found = {k: v for k, v in sides.items() if v}
    if not found:
        return None

    # 厚度与间隙（以上边为主基准）
    thickness = len(top) if top else (len(left) if left else 0)
    gap = None
    if top:
        gap = y0 - top[0] - thickness
    elif left:
        gap = x0 - left[0] - thickness

    # 环的外框（用于模糊后分析）
    xs, ys = [], []
    for k, v in found.items():
        if k in ("top", "bottom"):
            xs.extend([midx - 30, midx + 30])
            ys.extend(v)
        else:
            xs.extend(v)
            ys.extend([midy - 10, midy + 10])

    return {
        "sides_found": sorted(found.keys()),
        "sides_missing": sorted(set(sides.keys()) - set(found.keys())),
        "thickness_px": thickness,
        "gap_to_element_px": gap,
        "bbox": [min(xs), min(ys), max(xs), max(ys)],
        "ring_pixels": {k: len(v) for k, v in sides.items()},
    }


def gradient_energy(region_w, region_h, getter):
    """Sobel 简化版：相邻像素亮度差绝对值的均值，衡量边缘感"""
    tot, cnt = 0.0, 0
    for y in range(1, region_h - 1):
        for x in range(1, region_w - 1):
            a = rel_luminance(getter(x, y))
            b = rel_luminance(getter(x + 1, y))
            c = rel_luminance(getter(x, y + 1))
            tot += abs(a - b) + abs(a - c)
            cnt += 2
    return tot / cnt if cnt else 0.0


def edge_profile(img, rect, probe_color, tol=40, find_by_color=True, ring_index=None):
    """沿焦点环上边做垂直亮度剖面：测"环带"与"环外背景"的可感知落差。

    焦点环只有 2px 粗，整块区域平均亮度会把它稀释掉。真正决定
    "模糊后还能不能看出焦点位置"的是：垂直方向上，环带亮度与
    两侧背景亮度的最大落差（peak-to-trough）。

    find_by_color=True ：按颜色定位环带（原图用）
    find_by_color=False：用原图已定位的环带行号（模糊后用，环色已扩散）
    """
    px = img.load()
    x0, y0, w, h = rect["x"], rect["y"], rect["w"], rect["h"]
    midx = x0 + w // 2
    top = max(0, y0 - 22)
    bot = min(img.height, y0 + 8)
    prof = []
    for y in range(top, bot):
        prof.append((y, px[midx, y], round(rel_luminance(px[midx, y]), 4)))
    if not prof:
        return None
    lums = [p[2] for p in prof]

    best = None
    if find_by_color:
        for i, (y, rgb, _) in enumerate(prof):
            if (abs(rgb[0] - probe_color[0]) <= tol and abs(rgb[1] - probe_color[1]) <= tol
                    and abs(rgb[2] - probe_color[2]) <= tol):
                best = i
                break
    elif ring_index is not None:
        # 复用原图定位到的行号（模糊不改变几何位置）
        best = ring_index
    if best is None or not (0 <= best < len(lums)):
        return None
    ring_l = lums[best]
    outer = lums[:max(0, best - 1)]
    inner = lums[min(len(lums) - 1, best + 3):]
    outer_max = max(outer) if outer else ring_l
    inner_max = max(inner) if inner else ring_l
    trough = min(outer_max, inner_max)
    return {
        "profile": prof,
        "ring_index": best,
        "ring_luma": ring_l,
        "outer_bg_luma": round(outer_max, 4),
        "inner_luma": round(inner_max, 4),
        "peak_to_trough": round(abs(ring_l - trough), 4),
        "outer_ring_luma_ratio": round(ring_l / outer_max, 3) if outer_max else None,
    }


def blur_source_attribution(img, blurred, rect, ring_y):
    """判定 blur20 后仍看得见的"块"来自焦点环，还是来自元素自身填充。

    做法：模糊后沿垂直方向取三个亮度
      ring 行（焦点环带）、环外 13px（页面背景）、环内 9px（元素自身填充）
    如果"元素填充 vs 背景"的落差 > "环带 vs 背景"的落差，
    说明模糊后主导视觉的是元素填充，焦点环的贡献被稀释。
    这是判断"焦点环是否会被控件自身外观掩盖"的客观依据。
    """
    bpx = blurred.load()
    midx = rect["x"] + rect["w"] // 2

    def at(y):
        if 0 <= y < blurred.height:
            return rel_luminance(bpx[midx, y])
        return None

    ring_l = at(ring_y)
    outer_l = at(ring_y - 13)
    inner_l = at(ring_y + 9)
    if None in (ring_l, outer_l, inner_l):
        return None
    return {
        "blur_ring_row_luma": round(ring_l, 4),
        "blur_page_bg_luma": round(outer_l, 4),
        "blur_element_fill_luma": round(inner_l, 4),
        "ring_vs_bg_delta": round(ring_l - outer_l, 4),
        "element_fill_vs_bg_delta": round(inner_l - outer_l, 4),
        "dominant_source": ("element_fill" if abs(inner_l - outer_l) > abs(ring_l - outer_l)
                            else "focus_ring"),
    }


def audit_one(png: Path, meta: dict, blur_radius=20):
    img = Image.open(png).convert("RGB")
    px = img.load()
    rect = meta["rect"]
    x0, y0, w, h = rect["x"], rect["y"], rect["w"], rect["h"]

    # 焦点环主色：元素上方搜索带内出现最多的饱和色
    probe = (15, 94, 140) if meta.get("theme", "light") == "light" else (127, 194, 226)
    ring = find_ring(img, rect, probe)
    if not ring:
        return {"file": png.name, "error": "未定位到焦点环像素",
                "focused_element": {"tag": meta.get("tag"), "cls": meta.get("cls"),
                                    "text": (meta.get("text") or "")[:30], "rect": rect},
                "outline_computed": meta.get("outline")}

    blurred = img.filter(ImageFilter.GaussianBlur(blur_radius))
    prof_orig = edge_profile(img, rect, probe)
    prof_blur = (None if not prof_orig else
                 edge_profile(blurred, rect, probe, find_by_color=False,
                              ring_index=prof_orig["ring_index"]))

    # 页面背景取焦点环外侧 8~14px 处
    bx0, by0, bx1, by1 = ring["bbox"]
    oy = max(0, by0 - 12)
    bg_region = [px[x, y] for y in range(oy, max(oy + 1, by0 - 4))
                 for x in range(bx0 + 10, min(img.width, bx1 - 10))]
    # 元素自身填充：元素内部中心区域
    in_region = [px[x, y] for y in range(y0 + 6, min(img.height, y0 + h - 6))
                 for x in range(x0 + 8, min(img.width, x0 + w - 8))]
    ring_region = [px[x, y] for y in range(by0, by1 + 1) for x in range(bx0, bx1 + 1)]

    bg = bg_region[len(bg_region) // 2] if bg_region else (0, 0, 0)
    fill = in_region[len(in_region) // 2] if in_region else (0, 0, 0)
    ring_col = ring_region[len(ring_region) // 2] if ring_region else (0, 0, 0)

    # 模糊后：焦点环区域 vs 外围背景（用平均亮度做标量对比）
    blurred = img.filter(ImageFilter.GaussianBlur(blur_radius))
    bpx = blurred.load()
    pad = blur_radius
    ring_blur = [bpx[x, y] for y in range(max(0, by0 - pad), min(img.height, by1 + pad + 1))
                 for x in range(max(0, bx0 - pad), min(img.width, bx1 + pad + 1))]
    bg_blur = [bpx[x, y] for y in range(max(0, by0 - pad * 3), max(1, by0 - pad * 2))
               for x in range(bx0 + 10, min(img.width, bx1 - 10))]
    ring_luma = mean_luma(ring_blur)
    bg_luma = mean_luma(bg_blur)
    # 模糊后环区域 vs 背景的对比度（用标量亮度构造等比灰）
    def _gray(v):
        c = int(round(max(0.0, min(1.0, v)) * 255))
        return (c, c, c)
    # 模糊后环区域的梯度能量（是否还保留"块状边缘"）
    gw = min(img.width, bx1 + pad) - max(0, bx0 - pad)
    gh = min(img.height, by1 + pad) - max(0, by0 - pad)
    gx0, gy0 = max(0, bx0 - pad), max(0, by0 - pad)
    grad = gradient_energy(gw, gh, lambda x, y: bpx[gx0 + x, gy0 + y])

    # 遮挡检测：焦点元素中心位置实际渲染的是谁（tabbar 会盖住底部元素）
    occluded_by = None
    if w > 0 and h > 0:
        cx, cy = x0 + w // 2, y0 + h // 2
        if 0 <= cx < img.width and 0 <= cy < img.height:
            # 与焦点元素中心像素对比：不同说明被别的层覆盖
            center_px = px[cx, cy]
            if center_px != fill:
                # 用四角采样判断覆盖程度
                samples = [px[x0 + 2, y0 + 2], px[x0 + w - 3, y0 + 2],
                           px[x0 + 2, y0 + h - 3], px[x0 + w - 3, y0 + h - 3]]
                match = sum(1 for s in samples if s == fill)
                if match < 3:
                    occluded_by = {"center_pixel": hx(center_px),
                                   "corner_match_ratio": f"{match}/4",
                                   "note": "焦点元素区域被其他层覆盖（疑似固定底栏遮挡）"}

    return {
        "file": png.name,
        "focused_element": {"tag": meta.get("tag"), "cls": meta.get("cls"),
                            "text": (meta.get("text") or "")[:30], "rect": rect},
        "outline_computed": meta.get("outline"),
        "focusVisible": meta.get("focusVisible"),
        "ring_color": hx(ring_col),
        "ring_sides_found": ring.get("sides_found"),
        "ring_sides_missing": ring.get("sides_missing"),
        "ring_thickness_px": ring["thickness_px"],
        "gap_ring_to_element_px": ring["gap_to_element_px"],
        "element_fill_color": hx(fill),
        "page_bg_color": hx(bg),
        "occlusion": occluded_by,
        "contrast_ring_vs_page_bg": round(contrast_ratio(ring_col, bg), 2),
        "contrast_ring_vs_element_fill": round(contrast_ratio(ring_col, fill), 2),
        "contrast_element_fill_vs_page_bg": round(contrast_ratio(fill, bg), 2),
        "blur20_ring_vs_page_bg_contrast": round(contrast_ratio(_gray(ring_luma), _gray(bg_luma)), 2),
        "blur20_ring_gradient_energy": round(grad, 6),
        "blur20_ring_mean_luma": round(ring_luma, 4),
        "blur20_bg_mean_luma": round(bg_luma, 4),
        "edge_profile_original": prof_orig,
        "edge_profile_blur20": (None if not prof_blur else {
            "profile": prof_blur["profile"],
            "ring_luma": prof_blur["ring_luma"],
            "outer_bg_luma": prof_blur["outer_bg_luma"],
            "inner_luma": prof_blur["inner_luma"],
            "peak_to_trough": prof_blur["peak_to_trough"],
        }),
        "blur20_source_attribution": (
            None if not prof_orig else
            blur_source_attribution(img, blurred, rect,
                                    prof_orig["profile"][prof_orig["ring_index"]][0])),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", action="append", required=True, help="带焦点截图目录（可多次）")
    ap.add_argument("--out", default="")
    ap.add_argument("--blur", type=int, default=20)
    args = ap.parse_args()

    results = []
    for d in args.src:
        d = Path(d)
        theme = "dark" if "dark" in d.name else "light"
        for meta_path in sorted(d.glob("*.focus.json")):
            png = meta_path.with_name(meta_path.name.replace(".focus.json", ".png"))
            if not png.exists():
                continue
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["theme"] = theme
            r = audit_one(png, meta, args.blur)
            r["dir"] = d.name
            results.append(r)

    # 输出
    for r in results:
        print(f"\n=== {r.get('dir')}/{r['file']} ===")
        if "error" in r:
            print("  ERROR:", r["error"])
            continue
        fe = r["focused_element"]
        print(f"  焦点元素      : <{fe['tag']} class=\"{fe['cls']}\"> {fe['text']}")
        print(f"  outline 计算值 : {r['outline_computed']}   focusVisible={r['focusVisible']}")
        print(f"  焦点环颜色    : {r['ring_color']}   厚度={r['ring_thickness_px']}px"
              f"   与元素间隙={r['gap_ring_to_element_px']}px")
        print(f"  元素填充色    : {r['element_fill_color']}    页面背景={r['page_bg_color']}")
        print(f"  对比度        : 环 vs 页面背景 = {r['contrast_ring_vs_page_bg']}:1"
              f"   环 vs 元素填充 = {r['contrast_ring_vs_element_fill']}:1"
              f"   元素 vs 背景 = {r['contrast_element_fill_vs_page_bg']}:1")
        print(f"  blur20 后     : 环区 vs 背景对比 = {r['blur20_ring_vs_page_bg_contrast']}:1"
              f"   梯度能量 = {r['blur20_ring_gradient_energy']}")
        po = r.get("edge_profile_original")
        pb = r.get("edge_profile_blur20")
        if po:
            print(f"  垂直剖面(原图): 环亮度={po['ring_luma']}  外侧={po['outer_bg_luma']}"
                  f"  内侧={po['inner_luma']}  落差={po['peak_to_trough']}")
        if pb:
            print(f"  垂直剖面(blur20): 环亮度={pb['ring_luma']}  外侧={pb['outer_bg_luma']}"
                  f"  落差={pb['peak_to_trough']}   <-- 模糊后仍可感知的边缘落差")
        sa = r.get("blur20_source_attribution")
        if sa:
            print(f"  blur20 归因      : 环带 vs 背景 = {sa['ring_vs_bg_delta']:+.4f}"
                  f"   元素填充 vs 背景 = {sa['element_fill_vs_bg_delta']:+.4f}"
                  f"   -> 主导可见块 = {sa['dominant_source']}")

    if args.out:
        Path(args.out).write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[写入] {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
