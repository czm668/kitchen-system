# -*- coding: utf-8 -*-
"""验证 phone 过采样数据集配置正确性（不训练、不加载权重）。

用 ultralytics 的数据集校验逻辑检查：
1. 类别顺序与 models.CLASSES 一致（改顺序 = 帽子认成手机）；
2. train/val/test 三集图片与标注齐全；
3. train 的 phone 实例数达到过采样目标（占比显著提升）；
4. val/test 与清分源 datasets/vcln 逐文件名/字节一致（冻结，未泄漏副本）。

需要训练环境 Python（见 tools/vision_repro.py）：
    D:/liulan1/毕设/.local/python311/python.exe tools/vision_phone_oversample_verify.py
纯静态部分不依赖 ultralytics，系统 Python 也能跑（自动降级）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from kitchen.vision.models import CLASSES                            # noqa: E402
from vision_phone_oversample import (                                 # noqa: E402
    DST, SRC, NEW_YAML, AUDIT, find_phone_images, parse_label_lines,
    scan_image_duplicates, _sha256,
)


def static_checks() -> dict:
    """不依赖 ultralytics 的静态校验。"""
    report: dict = {"checks": [], "ok": True}

    def check(name: str, cond: bool, detail: str = "") -> None:
        report["checks"].append({"name": name, "pass": bool(cond), "detail": detail})
        if not cond:
            report["ok"] = False

    # 1. yaml 类别顺序
    yaml_names: dict[int, str] = {}
    in_names = False
    for raw in NEW_YAML.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if line.strip() == "names:":
            in_names = True
            continue
        if in_names:
            if not line.startswith((" ", "\t")):
                break
            k, _, v = line.strip().partition(":")
            if k.strip().isdigit():
                yaml_names[int(k)] = v.strip()
    check("类别顺序与 CLASSES 一致",
          [yaml_names.get(i) for i in range(len(CLASSES))] == list(CLASSES),
          f"yaml={yaml_names}, code={list(enumerate(CLASSES))}")

    # 2. 三集计数 + 标注齐全
    for split in ("train", "val", "test"):
        imgs = {p.stem for p in (DST / "images" / split).iterdir()
                if p.suffix.lower() in (".jpg", ".jpeg", ".png")}
        lbls = {p.stem for p in (DST / "labels" / split).glob("*.txt")}
        check(f"{split} 图片与标注一一对应", imgs == lbls,
              f"images={len(imgs)}, labels={len(lbls)}, 差集={len(imgs ^ lbls)}")

    # 3. phone 放大目标
    if AUDIT.is_file():
        audit = json.loads(AUDIT.read_text(encoding="utf-8"))
        train_phone = find_phone_images(DST / "labels" / "train")
        check("train phone 图达过采样目标",
              len(train_phone) == audit["train_phone_images_total"],
              f"实测 {len(train_phone)} vs 目标 {audit['train_phone_images_total']}")
        check("train phone 占比 ≥2%",
              audit["train_phone_ratio"] >= 0.02,
              f"占比 {audit['train_phone_ratio']:.2%}")

    # 4. 源/目标图片字节都不能跨 split 重复（ train 内部重复允许 ）
    src_dups = scan_image_duplicates(SRC)
    dst_dups = scan_image_duplicates(DST)
    check("源数据集无跨 split 重复图片内容",
          not src_dups["cross_split_duplicates"],
          f"重复组 {len(src_dups['cross_split_duplicates'])}")
    check("目标数据集无跨 split 重复图片内容",
          not dst_dups["cross_split_duplicates"],
          f"重复组 {len(dst_dups['cross_split_duplicates'])}")

    # 5. val/test 文件名与字节都与原集一致（冻结，不允许同内容换名注入）
    for split in ("val", "test"):
        src_hashes = {
            p.stem: _sha256(p) for p in (SRC / "images" / split).iterdir()
            if p.suffix.lower() in (".jpg", ".jpeg", ".png")
        }
        dst_hashes = {
            p.stem: _sha256(p) for p in (DST / "images" / split).iterdir()
            if p.suffix.lower() in (".jpg", ".jpeg", ".png")
        }
        check(f"{split} 与原集文件集合一致（冻结）", src_hashes.keys() == dst_hashes.keys(),
              f"src={len(src_hashes)}, dst={len(dst_hashes)}, "
              f"差集={len(src_hashes.keys() ^ dst_hashes.keys())}")
        mismatch = sorted(
            stem for stem in src_hashes.keys() & dst_hashes.keys()
            if src_hashes[stem] != dst_hashes[stem]
        )
        check(f"{split} 与原集图片字节 SHA-256 一致", not mismatch,
              f"不一致 {len(mismatch)} 个：{mismatch[:3]}")
        src_labels = {
            p.stem: _sha256(p) for p in (SRC / "labels" / split).glob("*.txt")
        }
        dst_labels = {
            p.stem: _sha256(p) for p in (DST / "labels" / split).glob("*.txt")
        }
        check(f"{split} 与清分源标注字节 SHA-256 一致",
              src_labels.keys() == dst_labels.keys() and
              all(src_labels[stem] == dst_labels[stem] for stem in src_labels),
              f"src={len(src_labels)}, dst={len(dst_labels)}")

    # 6. test 无 phone 副本泄漏（文件名不应有 pos 前缀）
    leaked = [p.name for p in (DST / "images" / "test").iterdir() if p.name.startswith("pos")]
    check("test 无过采样副本泄漏", not leaked, f"泄漏 {len(leaked)} 个")

    return report


def ultralytics_checks() -> dict:
    """用 ultralytics 真实加载数据集（可选，仅训练环境）。"""
    try:
        from ultralytics import YOLO
        from ultralytics.data.utils import check_det_dataset
    except ImportError as exc:
        return {"available": False, "reason": str(exc)}

    data = check_det_dataset(str(NEW_YAML))
    out = {
        "available": True,
        "train": data.get("train"),
        "val": data.get("val"),
        "nc": data.get("nc"),
        "names": data.get("names"),
    }
    # 训练图数：check_det_dataset 返回的是路径，数一下
    train_path = Path(data["train"])
    out["train_count"] = len(list(train_path.glob("*.jpg"))) + len(list(train_path.glob("*.png")))
    out["names_match"] = out["names"] == dict(enumerate(CLASSES))
    return out


def main(argv: list[str] | None = None) -> int:
    rep = static_checks()
    print("== 静态校验 ==")
    for c in rep["checks"]:
        print(f"  {'PASS' if c['pass'] else 'FAIL'} {c['name']}" + (f"  [{c['detail']}]" if c["detail"] else ""))
    print(f"结论：{'PASS' if rep['ok'] else 'FAIL'}")

    ultr = ultralytics_checks()
    print("\n== ultralytics 加载校验 ==")
    if not ultr.get("available"):
        print(f"  ! 跳过（非训练环境）：{ultr.get('reason')}")
    else:
        for k in ("train_count", "nc", "names_match", "val"):
            print(f"  {k}: {ultr.get(k)}")
        if not ultr["names_match"]:
            rep["ok"] = False

    return 0 if rep["ok"] and (not ultr.get("available") or ultr.get("names_match")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
