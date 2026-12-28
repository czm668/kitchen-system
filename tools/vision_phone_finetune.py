# -*- coding: utf-8 -*-
"""clean v4 phone 过采样微调 + 预声明判据评测（需 CUDA 训练环境）。

训练前发布判据（冻结，不得事后放宽）：

  C1 原 4 类 mAP50 均值 >= 0.90
  C2 uniform AP50      >= 0.60
  C3 phone   AP50      >= 0.30

训练数据来自 datasets/vpo（清分源 datasets/vcln 的 10× phone 过采样）；
评测只使用 datasets/vcln 的 val。实际加载 YOLO 前，源、vpo、clean val/test
都必须通过图片字节 SHA-256 跨 split 零重复门禁。无验证实例的类别 AP 标记为
不可解释，不能借 Ultralytics 的 0 占位值通过判据。

    PY="D:/liulan1/毕设/.local/python311/python.exe"
    "$PY" tools/vision_phone_finetune.py train --epochs 30
    "$PY" tools/vision_phone_finetune.py eval
    "$PY" tools/vision_phone_finetune.py publish

产物：runs/vision/kitchen-v4-clean/（best.pt + results.csv + verdict.json +
run_manifest.json）。publish 严格按 verdict 发布 v4 或回退 kitchen-v1。
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import math
import os
import platform
import shutil
import stat
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from kitchen.vision.models import CLASSES                            # noqa: E402
from vision_deduplicate import sha256_file                            # noqa: E402
from vision_assets import _reject_reparse_ancestors, validation_tree  # noqa: E402
from vision_phone_oversample import scan_image_duplicates              # noqa: E402

DATA_YAML = ROOT / "fixtures" / "vision_dataset_phone_os.yaml"
VAL_YAML = ROOT / "fixtures" / "vision_dataset_clean.yaml"
CLEAN_ROOT = ROOT / "datasets" / "vcln"
VPO_ROOT = ROOT / "datasets" / "vpo"
BASE_WEIGHTS = ROOT / "weights" / "kitchen.pt"
PUBLISHED_WEIGHTS = ROOT / "weights" / "kitchen-v4.pt"
ACTIVE_MANIFEST = ROOT / "src" / "kitchen" / "ai" / "active_vision_model.json"
GATE_AUDIT = ROOT / "var" / "vision_clean" / "train_gate.json"
RUN_DIR = ROOT / "runs" / "vision" / "kitchen-v4-clean"
BEST = RUN_DIR / "weights" / "best.pt"
VERDICT = RUN_DIR / "verdict.json"
RUN_MANIFEST = RUN_DIR / "run_manifest.json"
IMGSZ = 416
SEED = 2026
DETERMINISTIC = True
LR0 = 0.002
ORIG4 = tuple(i for i, name in enumerate(CLASSES) if name not in ("uniform", "phone"))
UNIFORM_ID = CLASSES.index("uniform")
PHONE_ID = CLASSES.index("phone")

CRITERIA = {
    "c1_orig4_mean_ap50_ge": 0.90,
    "c2_uniform_ap50_ge": 0.60,
    "c3_phone_ap50_ge": 0.30,
}
V3_BASELINE = {
    "orig4_mean_AP50": 0.92722, "uniform_AP50": 0.69597, "phone_AP50": 0.01053,
}

__all__ = [
    "CRITERIA", "judge", "ap50_array", "orig4_mean", "validate_training_data",
    "SEED", "DETERMINISTIC", "train", "eval_and_judge", "publish",
    "verify_current_clean_binding",
]


def _ensure_font_cache() -> None:
    """Windows 便携 Python 的 matplotlib/Ultralytics 字体缓存写到工程 var。"""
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


@contextmanager
def _project_cwd():
    previous = Path.cwd()
    os.chdir(ROOT)
    try:
        yield
    finally:
        os.chdir(previous)


def _values(value) -> list[float]:
    if hasattr(value, "tolist"):
        value = value.tolist()
    return [float(item) for item in value]


def ap50_array(result) -> list[float]:
    """从 ultralytics val 结果取每类 AP50（顺序=class id）。"""
    return _values(result.box.ap50)


def orig4_mean(ap: list[float]) -> float:
    return sum(ap[i] for i in ORIG4) / len(ORIG4)


def _sha256(path: Path) -> str:
    return sha256_file(path)


def _sha256_fd(fd: int) -> str:
    os.lseek(fd, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    while True:
        chunk = os.read(fd, 1 << 20)
        if not chunk:
            break
        digest.update(chunk)
    return digest.hexdigest()


def _open_regular(path: Path, label: str) -> int:
    _ensure_controlled_path(path, label)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    if not os.path.isfile(path) or not os.path.isfile(fd):
        os.close(fd)
        raise RuntimeError(f"{label} 不是普通文件")
    return fd


def _install_verified_copy(source_fd: int, destination: Path, expected: str) -> None:
    _ensure_controlled_path(destination, "发布目标")
    fd, temporary_name = tempfile.mkstemp(
        prefix=destination.name + ".", suffix=".install", dir=destination.parent)
    temporary = Path(temporary_name)
    try:
        os.lseek(source_fd, 0, os.SEEK_SET)
        with os.fdopen(fd, "wb") as out, os.fdopen(os.dup(source_fd), "rb") as src:
            shutil.copyfileobj(src, out, length=1 << 20)
            out.flush()
            os.fsync(out.fileno())
        check_fd = _open_regular(temporary, "发布私有暂存文件")
        try:
            if _sha256_fd(check_fd) != expected:
                raise RuntimeError("发布私有暂存字节哈希不符，拒绝替换")
        finally:
            os.close(check_fd)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return str(path.resolve())


def _ensure_controlled_path(path: Path, label: str) -> None:
    try:
        _reject_reparse_ancestors(path)
    except ValueError as exc:
        raise RuntimeError(f"{label}路径包含符号链接或目录联接点") from exc
    if not path.resolve().is_relative_to(ROOT.resolve()):
        raise RuntimeError(f"{label}路径不在工程受控目录")


def _atomic_copy(source: Path, destination: Path) -> None:
    _ensure_controlled_path(source, "复制源")
    _ensure_controlled_path(destination, "复制目标")
    destination.parent.mkdir(parents=True, exist_ok=True)
    _ensure_controlled_path(destination, "复制目标")
    fd, temporary_name = tempfile.mkstemp(
        prefix=destination.name + ".", suffix=".tmp", dir=destination.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as src:
            shutil.copyfileobj(src, out, length=1 << 20)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _atomic_write_text(destination: Path, text: str) -> None:
    _ensure_controlled_path(destination, "写入目标")
    destination.parent.mkdir(parents=True, exist_ok=True)
    _ensure_controlled_path(destination, "写入目标")
    fd, temporary_name = tempfile.mkstemp(
        prefix=destination.name + ".", suffix=".tmp", dir=destination.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
            out.write(text)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _disable_active_manifest(path: Path) -> None:
    blocked_dir = path.parent / "blocked-manifests"
    _ensure_controlled_path(blocked_dir, "停用 manifest 目录")
    blocked_dir.mkdir(parents=True, exist_ok=True)
    _ensure_controlled_path(blocked_dir, "停用 manifest 目录")
    fd, blocked_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".blocked", dir=blocked_dir)
    os.close(fd)
    blocked = Path(blocked_name)
    try:
        os.replace(path, blocked)
    except Exception:
        blocked.unlink(missing_ok=True)
        path.unlink(missing_ok=True)


def _stage_copy(source: Path, destination: Path) -> Path:
    _ensure_controlled_path(source, "暂存源")
    _ensure_controlled_path(destination, "暂存目标")
    destination.parent.mkdir(parents=True, exist_ok=True)
    _ensure_controlled_path(destination, "暂存目标")
    fd, temporary_name = tempfile.mkstemp(
        prefix=destination.name + ".", suffix=".tmp", dir=destination.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as src:
            shutil.copyfileobj(src, out, length=1 << 20)
        return temporary
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _stage_text(destination: Path, text: str) -> Path:
    _ensure_controlled_path(destination, "暂存目标")
    destination.parent.mkdir(parents=True, exist_ok=True)
    _ensure_controlled_path(destination, "暂存目标")
    fd, temporary_name = tempfile.mkstemp(
        prefix=destination.name + ".", suffix=".tmp", dir=destination.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
            out.write(text)
        return temporary
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _install_staged(staged: list[tuple[Path, Path]], *,
                    expected_hashes: dict[Path, str] | None = None) -> None:
    expected_hashes = expected_hashes or {}
    for temporary, expected in expected_hashes.items():
        fd = _open_regular(temporary, "发布暂存文件")
        try:
            actual = _sha256_fd(fd)
        finally:
            os.close(fd)
        if actual != expected:
            raise RuntimeError("发布安装前暂存字节哈希不符，拒绝发布")
    for _, temporary in staged:
        if temporary not in expected_hashes:
            raise RuntimeError("发布暂存文件缺少预期哈希，拒绝安装")
    backups: list[tuple[Path, Path | None]] = []
    installed: set[Path] = set()
    committed = False
    try:
        for destination, temporary in staged:
            _ensure_controlled_path(destination, "发布目标")
            _ensure_controlled_path(temporary, "发布暂存文件")
            backup: Path | None = None
            if destination.exists():
                fd, backup_name = tempfile.mkstemp(
                    prefix=destination.name + ".", suffix=".bak", dir=destination.parent)
                os.close(fd)
                backup = Path(backup_name)
                try:
                    shutil.copy2(destination, backup)
                except Exception:
                    backup.unlink(missing_ok=True)
                    raise
            backups.append((destination, backup))
        for destination, temporary in staged:
            expected = expected_hashes[temporary]
            source_fd = _open_regular(temporary, "发布暂存文件")
            try:
                if _sha256_fd(source_fd) != expected:
                    raise RuntimeError("发布替换前暂存字节哈希不符，拒绝发布")
                installed.add(destination)
                _install_verified_copy(source_fd, destination, expected)
            finally:
                os.close(source_fd)
            if _sha256(destination) != expected:
                raise RuntimeError("发布替换后目标字节哈希不符，已回滚")
        committed = True
    except Exception as original:
        rollback_errors: list[str] = []
        for destination, backup in reversed(backups):
            if destination in installed:
                try:
                    destination.unlink(missing_ok=True)
                except OSError as exc:
                    rollback_errors.append(f"{destination}: {exc}")
                if backup is not None:
                    try:
                        os.replace(backup, destination)
                    except OSError as exc:
                        rollback_errors.append(f"{destination}: {exc}")
            elif backup is not None:
                try:
                    backup.unlink(missing_ok=True)
                except OSError as exc:
                    rollback_errors.append(f"{destination}: {exc}")
        if rollback_errors:
            raise RuntimeError("发布失败且回滚失败：" + "；".join(rollback_errors)) from original
        raise
    finally:
        for _, temporary in staged:
            temporary.unlink(missing_ok=True)
        if committed:
            for _, backup in backups:
                if backup is not None:
                    try:
                        backup.unlink(missing_ok=True)
                    except OSError:
                        pass


def _package_versions() -> dict[str, str | None]:
    from importlib import metadata

    versions: dict[str, str | None] = {"python": platform.python_version()}
    for name in ("ultralytics", "torch", "numpy"):
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = None
    return versions


def _input_records() -> list[dict]:
    return [
        {"path": _rel(path), "sha256": _sha256(path)}
        for path in (BASE_WEIGHTS, DATA_YAML, VAL_YAML)
    ]


def _validation_record() -> dict:
    return {"root": _rel(CLEAN_ROOT), **validation_tree(CLEAN_ROOT)}


def _dataset_file_records(root: Path, splits: tuple[str, ...]) -> list[tuple[str, Path]]:
    _reject_reparse_ancestors(root)
    records: list[tuple[str, Path]] = []
    for split in splits:
        for kind in ("images", "labels"):
            directory = root / kind / split
            _reject_reparse_ancestors(directory)
            if not directory.is_dir():
                raise FileNotFoundError(f"缺少数据集目录：{directory}")
            for path in sorted(directory.rglob("*")):
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode) or bool(
                        getattr(info, "st_file_attributes", 0)
                        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                    raise ValueError(f"数据集包含符号链接或目录联接点：{path}")
                if path.is_file():
                    records.append((path.relative_to(root).as_posix(), path))
    return sorted(records)


def _split_file_hashes(root: Path, split: str) -> dict[str, str]:
    return {relative: _sha256(path)
            for relative, path in _dataset_file_records(root, (split,))}


def _dataset_tree_record(root: Path, splits: tuple[str, ...]) -> dict:
    records = _dataset_file_records(root, splits)
    digest = hashlib.sha256()
    for relative, path in records:
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(_sha256(path).encode("ascii"))
        digest.update(b"\n")
    return {"root": _rel(root), "file_count": len(records),
            "tree_sha256": digest.hexdigest()}


def _training_record() -> dict:
    args_yaml = RUN_DIR / "args.yaml"
    return {
        "dataset": _dataset_tree_record(VPO_ROOT, ("train", "val", "test")),
        "args_yaml": ({"path": _rel(args_yaml), "sha256": _sha256(args_yaml)}
                      if args_yaml.is_file() else None),
        "gate_audit": {"path": _rel(GATE_AUDIT), "sha256": _sha256(GATE_AUDIT)},
    }


def _output_records() -> list[dict]:
    paths = (BEST, RUN_DIR / "weights" / "last.pt", RUN_DIR / "results.csv", VERDICT)
    return [
        {"path": _rel(path), "sha256": _sha256(path)}
        for path in paths if path.is_file()
    ]


def _write_run_manifest(*, epochs: int, command: list[str]) -> dict:
    """独占创建 run manifest；存在即拒绝覆盖，保证历史 run 不可篡改。"""
    RUN_MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "vision-run-manifest-v1",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "command": command,
        "seed": SEED,
        "deterministic": DETERMINISTIC,
        "imgsz": IMGSZ,
        "epochs": epochs,
        "package_versions": _package_versions(),
        "inputs": _input_records(),
        "training": _training_record(),
        "outputs": _output_records(),
        "validation": _validation_record(),
        "data_gate": json.loads(GATE_AUDIT.read_text(encoding="utf-8")),
    }
    try:
        with RUN_MANIFEST.open("x", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
    except FileExistsError:
        raise RuntimeError(f"run manifest 已存在，禁止覆盖：{RUN_MANIFEST}") from None
    return payload


def judge(ap: list[float], *, class_instances: dict[str, int] | None = None) -> dict:
    """按预声明判据裁决；无真值实例的类别不得以 0 占位值获判通过。"""
    if len(ap) != len(CLASSES):
        raise ValueError(f"AP50 类数不一致：{len(ap)} != {len(CLASSES)}")
    instances = class_instances or {}
    interpretable = {
        name: int(instances.get(name, 1)) > 0 for name in CLASSES
    }
    raw = {name: float(ap[i]) for i, name in enumerate(CLASSES)}
    per_class = {
        name: (raw[name] if interpretable[name] else None) for name in CLASSES
    }
    orig4_ok = all(interpretable[CLASSES[i]] for i in ORIG4)
    o4 = orig4_mean(ap) if orig4_ok else None
    c1 = bool(orig4_ok and o4 >= CRITERIA["c1_orig4_mean_ap50_ge"])
    c2 = bool(interpretable["uniform"] and
              ap[UNIFORM_ID] >= CRITERIA["c2_uniform_ap50_ge"])
    c3 = bool(interpretable["phone"] and
              ap[PHONE_ID] >= CRITERIA["c3_phone_ap50_ge"])
    passed = c1 and c2 and c3
    return {
        "per_class_AP50": per_class,
        "raw_per_class_AP50_placeholders": raw,
        "uninterpretable_classes": [name for name in CLASSES if not interpretable[name]],
        "orig4_mean_AP50": round(o4, 5) if o4 is not None else None,
        "criteria": {
            "c1_orig4_ge_0.90": {
                "pass": c1, "value": round(o4, 5) if o4 is not None else None,
                "threshold": CRITERIA["c1_orig4_mean_ap50_ge"], "interpretable": orig4_ok,
            },
            "c2_uniform_ge_0.60": {
                "pass": c2, "value": raw["uniform"] if interpretable["uniform"] else None,
                "threshold": CRITERIA["c2_uniform_ap50_ge"],
                "interpretable": interpretable["uniform"],
            },
            "c3_phone_ge_0.30": {
                "pass": c3, "value": raw["phone"] if interpretable["phone"] else None,
                "threshold": CRITERIA["c3_phone_ap50_ge"],
                "interpretable": interpretable["phone"],
            },
        },
        "verdict": "PASS" if passed else "FAIL",
        "action": ("发布 clean v4、同步台账" if passed else
                   "留档 clean run、回退 kitchen-v1、退回数据补充方案"),
        "v3_baseline": V3_BASELINE,
    }


def _yaml_scalar(value: str, yaml_path: Path) -> str:
    text = value.strip()
    if not text:
        return ""
    if "\\" in text:
        raise ValueError(f"数据集 YAML 含不支持的转义标量：{yaml_path}")
    if text.startswith('"'):
        if len(text) < 2 or not text.endswith('"'):
            raise ValueError(f"数据集 YAML 含未闭合双引号：{yaml_path}")
        return text[1:-1]
    if text.startswith("'"):
        if len(text) < 2 or not text.endswith("'"):
            raise ValueError(f"数据集 YAML 含未闭合单引号：{yaml_path}")
        return text[1:-1].replace("''", "'")
    if "'" in text or '"' in text:
        raise ValueError(f"数据集 YAML 含不支持的裸引号标量：{yaml_path}")
    return text


def _yaml_settings(yaml_path: Path) -> dict[str, str]:
    settings: dict[str, str] = {}
    controlled = {"path", "train", "val", "test"}
    for raw in yaml_path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if (line.lstrip().startswith("?")
                or any(token in line for token in ("&", "*", "<<", "!", "{", "}", "[", "]"))):
            raise ValueError(f"数据集 YAML 含不支持的锚点、合并或流式语法：{yaml_path}")
        key, separator, value = line.strip().partition(":")
        key = _yaml_scalar(key, yaml_path) if separator else key.strip()
        if raw[:1].isspace():
            if separator and key in controlled:
                raise ValueError(f"数据集 YAML 含嵌套受控键 {key}：{yaml_path}")
            continue
        if not separator or key not in controlled:
            continue
        if key in settings:
            raise ValueError(f"数据集 YAML 含重复受控键 {key}：{yaml_path}")
        settings[key] = _yaml_scalar(value, yaml_path)
    return settings


def _yaml_path(yaml_path: Path) -> Path:
    """读取本项目生成的顶层 path 标量，不依赖第三方 YAML。"""
    settings = _yaml_settings(yaml_path)
    if "path" not in settings:
        raise ValueError(f"数据集 YAML 缺少 path：{yaml_path}")
    path = Path(settings["path"])
    return (path if path.is_absolute() else ROOT / path).resolve()


def _yaml_problems(yaml_path: Path, expected_root: Path) -> list[str]:
    settings = _yaml_settings(yaml_path)
    if "path" not in settings:
        return [f"缺少 path：{yaml_path}"]
    root = _yaml_path(yaml_path)
    if root != expected_root.resolve():
        return [f"path 未指向受控数据集 {expected_root}：{root}"]
    problems: list[str] = []
    for split in ("train", "val", "test"):
        value = settings.get(split)
        if not value:
            problems.append(f"缺少 {split}：{yaml_path}")
            continue
        relative = Path(value)
        actual = (relative if relative.is_absolute() else root / relative).resolve()
        expected = (expected_root / "images" / split).resolve()
        if actual != expected:
            problems.append(f"{split} 未指向 {expected}：{actual}")
    return problems


def _class_instance_counts(root: Path) -> dict:
    instances = {name: 0 for name in CLASSES}
    images = {name: 0 for name in CLASSES}
    labels = sorted((root / "labels" / "val").glob("*.txt"))
    for label in labels:
        present: set[int] = set()
        for line in label.read_text(encoding="utf-8").splitlines():
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            class_id = int(text.split()[0])
            if not 0 <= class_id < len(CLASSES):
                raise ValueError(f"标签类别越界：{label}")
            instances[CLASSES[class_id]] += 1
            present.add(class_id)
        for class_id in present:
            images[CLASSES[class_id]] += 1
    image_count = sum(path.is_file() and path.suffix.lower() in {".jpg", ".jpeg", ".png"}
                      for path in (root / "images" / "val").iterdir())
    return {"val_images": image_count, "instances": instances, "images": images}


def _val_test_hashes(root: Path) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for split in ("val", "test"):
        hashes: dict[str, list[str]] = {}
        directory = root / "images" / split
        if not directory.is_dir():
            raise FileNotFoundError(f"缺少 clean split：{directory}")
        for path in sorted(directory.iterdir()):
            if path.is_file() and path.suffix.lower() in {".jpg", ".jpeg", ".png"}:
                hashes.setdefault(sha256_file(path), []).append(path.name)
        result[split] = sorted(hashes)
    return result


def validate_training_data(*, data_yaml: Path | None = None,
                           val_yaml: Path | None = None,
                           clean_root: Path | None = None,
                           vpo_root: Path | None = None,
                           audit_path: Path | None = None) -> dict:
    """训练/评测前的全量字节门禁；失败写审计并拒绝加载 YOLO。"""
    data_yaml = Path(data_yaml or DATA_YAML)
    val_yaml = Path(val_yaml or VAL_YAML)
    clean_root = Path(clean_root or CLEAN_ROOT).resolve()
    vpo_root = Path(vpo_root or VPO_ROOT).resolve()
    audit_path = Path(audit_path or GATE_AUDIT)
    errors: list[str] = []
    try:
        errors.extend(f"训练 YAML {problem}" for problem in _yaml_problems(data_yaml, vpo_root))
    except (OSError, ValueError) as exc:
        errors.append(f"训练 YAML 校验失败：{exc}")
    try:
        errors.extend(f"评测 YAML {problem}" for problem in _yaml_problems(val_yaml, clean_root))
    except (OSError, ValueError) as exc:
        errors.append(f"评测 YAML 校验失败：{exc}")
    try:
        validation_tree(clean_root)
    except (OSError, ValueError) as exc:
        errors.append(f"clean val 内容校验失败：{exc}")

    scans: dict[str, dict] = {}
    for name, root in (("source_clean", clean_root), ("target_vpo", vpo_root)):
        try:
            scans[name] = scan_image_duplicates(root)
        except (OSError, ValueError) as exc:
            errors.append(f"{name} 扫描失败：{exc}")
            continue
        count = len(scans[name]["cross_split_duplicates"])
        if count:
            errors.append(f"{name} 跨 split 重复组={count}")

    val_test_cross: list[dict] = []
    try:
        hashes = _val_test_hashes(clean_root)
        overlap = sorted(set(hashes["val"]) & set(hashes["test"]))
        val_test_cross = [{"sha256": digest} for digest in overlap]
        if overlap:
            errors.append(f"clean val/test 同字节哈希={len(overlap)}")
    except (OSError, ValueError) as exc:
        errors.append(f"clean val/test 校验失败：{exc}")

    vpo_val_test_mismatches: list[str] = []
    vpo_val_test_match_clean: bool | None = None
    try:
        for split in ("val", "test"):
            if _split_file_hashes(clean_root, split) != _split_file_hashes(vpo_root, split):
                vpo_val_test_mismatches.append(split)
        vpo_val_test_match_clean = not vpo_val_test_mismatches
        if vpo_val_test_mismatches:
            errors.append(
                "vpo val/test 与 clean 逐文件不一致："
                + ", ".join(vpo_val_test_mismatches))
    except (OSError, ValueError) as exc:
        errors.append(f"vpo val/test 与 clean 校验失败：{exc}")

    payload = {
        "schema": "vision-clean-train-gate-v1",
        "ok": not errors,
        "errors": errors,
        "data_yaml": _rel(data_yaml),
        "val_yaml": _rel(val_yaml),
        "source_clean": _rel(clean_root),
        "target_vpo": _rel(vpo_root),
        "scans": {
            name: {
                "counts": scan["split_counts"],
                "cross_split_duplicates": scan["cross_split_duplicates"],
            }
            for name, scan in scans.items()
        },
        "clean_val_test_cross_split_duplicates": val_test_cross,
        "vpo_val_test_match_clean": vpo_val_test_match_clean,
        "vpo_val_test_mismatches": vpo_val_test_mismatches,
        "clean_val_class_instances": (
            _class_instance_counts(clean_root) if clean_root.is_dir() else None
        ),
    }
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    audit_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8", newline="\n")
    if errors:
        raise RuntimeError("清分/污染门禁拒绝训练或评测：" + "；".join(errors))
    return payload


def _evaluate(weights: Path) -> dict:
    from ultralytics import YOLO
    _ensure_font_cache()
    model = YOLO(str(weights))
    with _project_cwd():
        result = model.val(
            data=str(VAL_YAML), split="val", imgsz=IMGSZ, device=0,
            workers=0, verbose=False, plots=False, augment=False, cache=False,
            seed=SEED, deterministic=DETERMINISTIC,
            save_dir=str(ROOT / "var" / "vision-validation"),
        )
    box = result.box
    arrays = {
        "precision": _values(box.p),
        "recall": _values(box.r),
        "AP50": _values(box.ap50),
        "AP50-95": _values(box.ap),
    }
    for name, values in arrays.items():
        if len(values) != len(CLASSES):
            raise ValueError(f"{name} 类数不一致：{len(values)} != {len(CLASSES)}")
    fitness = getattr(box, "fitness", None)
    if callable(fitness):
        fitness = fitness()
    return {
        "mAP50": float(box.map50),
        "mAP50-95": float(box.map),
        "precision": float(box.mp),
        "recall": float(box.mr),
        "fitness": float(fitness) if fitness is not None else None,
        "per_class_AP50": arrays["AP50"],
        "per_class": {
            name: {
                "precision": arrays["precision"][i],
                "recall": arrays["recall"][i],
                "AP50": arrays["AP50"][i],
                "AP50-95": arrays["AP50-95"][i],
            }
            for i, name in enumerate(CLASSES)
        },
        "ap_class_index": _values(getattr(box, "ap_class_index", [])),
        "speed_ms": {key: float(value) for key, value in (result.speed or {}).items()},
    }


def _validate(weights: Path) -> list[float]:
    """兼容既有调用：只返回原始 AP50 数组。"""
    return _evaluate(weights)["per_class_AP50"]


def train(epochs: int, *, command: list[str] | None = None,
          resume: bool = False) -> dict:
    if RUN_MANIFEST.exists():
        raise RuntimeError(f"run manifest 已存在，禁止覆盖：{RUN_DIR / 'run_manifest.json'}")
    if epochs != 30:
        raise ValueError(f"clean v4 协议固定 epochs=30，收到 {epochs}")
    # 必须先于 ultralytics/YOLO 导入和模型初始化完成门禁。
    validate_training_data()
    if not BASE_WEIGHTS.is_file():
        raise FileNotFoundError(f"基线权重不存在：{BASE_WEIGHTS}")
    from ultralytics import YOLO
    _ensure_font_cache()
    if resume:
        checkpoint = RUN_DIR / "weights" / "last.pt"
        if not checkpoint.is_file():
            raise FileNotFoundError(f"续训检查点不存在：{checkpoint}")
        model = YOLO(str(checkpoint))
        with _project_cwd():
            model.train(resume=True)
    else:
        model = YOLO(str(BASE_WEIGHTS))
        # workers=0：避开 Windows 中文路径 spawn 的 MemoryError。
        with _project_cwd():
            model.train(
                data=str(DATA_YAML), epochs=epochs, imgsz=IMGSZ, lr0=LR0,
                batch=16, patience=8, workers=0, project=str(RUN_DIR.parent),
                name=RUN_DIR.name, device=0, verbose=False, plots=False,
                save=True, exist_ok=True, seed=SEED, deterministic=DETERMINISTIC,
            )
    result = eval_and_judge()
    _write_run_manifest(
        epochs=epochs,
        command=[str(item) for item in (command or sys.argv)],
    )
    return {**result, "run_manifest": _rel(RUN_MANIFEST),
            "run_manifest_sha256": _sha256(RUN_MANIFEST)}


def eval_and_judge() -> dict:
    if RUN_MANIFEST.exists():
        raise RuntimeError(f"run manifest 已存在，禁止覆盖评测产物：{RUN_MANIFEST}")
    validate_training_data()
    if not BEST.is_file():
        raise RuntimeError(f"best.pt 不存在，先 train：{BEST}")
    metrics = _evaluate(BEST)
    counts = _class_instance_counts(CLEAN_ROOT)
    verdict = judge(metrics["per_class_AP50"], class_instances=counts["instances"])
    verdict.update({
        "evaluation_dataset": {
            "val_yaml": _rel(VAL_YAML), "root": _rel(CLEAN_ROOT),
            "val_images": counts["val_images"], "class_instances": counts,
        },
        "overall": {key: metrics[key] for key in
                    ("mAP50", "mAP50-95", "precision", "recall", "fitness")},
        "per_class_metrics": metrics["per_class"],
        "ap_class_index": metrics["ap_class_index"],
        "speed_ms": metrics["speed_ms"],
        "weights_sha256": _sha256(BEST),
    })
    # test_class_instances 必须确实扫描 test，而非误用 val。
    test_instances = {name: 0 for name in CLASSES}
    for label in (CLEAN_ROOT / "labels" / "test").glob("*.txt"):
        for line in label.read_text(encoding="utf-8").splitlines():
            text = line.strip()
            if text and not text.startswith("#"):
                class_id = int(text.split()[0])
                test_instances[CLASSES[class_id]] += 1
    verdict["test_class_instances"] = test_instances
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    VERDICT.write_text(json.dumps(verdict, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8", newline="\n")
    return verdict


def _active_evaluation_path() -> Path:
    return ACTIVE_MANIFEST.parents[3] / "runs" / "vision" / "kitchen-v1-clean" / "evaluation.json"


def _active_evaluation_text(*, model: str, weights: Path, dataset_yaml: Path,
                            raw_metrics: dict, counts: dict,
                            weights_sha256: str) -> str:
    metrics = dict(raw_metrics)
    metrics.setdefault("per_class", {
        name: {"AP50": raw_metrics["per_class_AP50"][index]}
        for index, name in enumerate(CLASSES)
    })
    metrics.setdefault("ap_class_index", list(range(len(CLASSES))))
    payload = {
        "schema": "active-vision-evaluation-v1",
        "model": model,
        "weights": _rel(weights),
        "weights_sha256": weights_sha256,
        "dataset_yaml": _rel(dataset_yaml),
        "dataset_sha256": _sha256(dataset_yaml),
        "val_yaml": _rel(VAL_YAML),
        "val_sha256": _sha256(VAL_YAML),
        "val_split": "val",
        "metrics": metrics,
        "counts": counts,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _active_payload(*, model: str, weights: Path, dataset_yaml: Path,
                    metrics: dict, counts: dict, verdict: dict,
                    weights_sha256: str | None = None,
                    evaluation_text: str | None = None) -> dict:
    expected = {
        name: (metrics["per_class"][name]["AP50"] if counts["instances"][name] else None)
        for name in CLASSES
    }
    train_log = ROOT / "var" / "v4_clean_train_resume.log"
    if not train_log.is_file():
        train_log = ROOT / "var" / "v4_clean_train.log"
    payload = {
        "schema": "active-vision-model-v1",
        "model": model,
        "weights": _rel(weights),
        "weights_sha256": weights_sha256 or _sha256(weights),
        "dataset_yaml": _rel(dataset_yaml),
        "dataset_sha256": _sha256(dataset_yaml),
        "val_yaml": _rel(VAL_YAML),
        "val_sha256": _sha256(VAL_YAML),
        "val_split": "val",
        "imgsz": IMGSZ,
        "seed": SEED,
        "deterministic": DETERMINISTIC,
        "class_names": list(CLASSES),
        "expected_per_class_AP50": expected,
        "expected_orig4_mean_AP50": (
            sum(expected[CLASSES[i]] for i in ORIG4) / len(ORIG4)
            if all(expected[CLASSES[i]] is not None for i in ORIG4) else None
        ),
        "expected_mAP50": metrics["mAP50"],
        "expected_mAP50_95": metrics["mAP50-95"],
        "tolerance": 0.01,
        "run_dir": _rel(RUN_DIR),
        "run_manifest": _rel(RUN_MANIFEST),
        "run_manifest_sha256": _sha256(RUN_MANIFEST),
        "verdict": _rel(VERDICT),
        "verdict_sha256": _sha256(VERDICT),
        "train_log": _rel(train_log),
        "val_images": "datasets/vcln/images/val",
        "uninterpretable_classes": [name for name in CLASSES if not counts["instances"][name]],
        "val_class_instances": counts["instances"],
        "published_at": datetime.now(timezone.utc).isoformat(),
        "pr_png": None,
    }
    if model == "kitchen-v1":
        payload["fallback"] = {
            "reason": (
                "clean v4 仅 C3（phone AP50 < 0.30）未通过，C1/C2 通过；按失败协议撤销 v4 "
                "且不再重训（不降阈值、不补标注续训），污染 v4 已隔离，现役保持 kitchen-v1 + phone_aux"
            ),
            "failed_verdict": verdict["verdict"],
            "failed_criteria": verdict["criteria"],
            "decision": {
                "decided_at": datetime.now(timezone.utc).date().isoformat(),
                "scope": "kitchen-v4-clean",
                "outcome": "撤销，不再重训",
                "failed_criterion": "c3_phone_ge_0.30",
                "phone_AP50": (verdict.get("criteria") or {}).get(
                    "c3_phone_ge_0.30", {}).get("value"),
                "threshold": CRITERIA["c3_phone_ap50_ge"],
                "active_stack": ["kitchen-v1", "phone_aux:phone-coco-v1"],
                "weights_retained": True,
                "constraints": [
                    "C1/C2/C3 阈值冻结，不因演示需要下调",
                    "v4 不补标注续训、不再重跑 v4 变体",
                    "v4 数字只作问题证据，不得作为当前能力宣称",
                    "权重与裁决文件保留，不删除",
                ],
            },
        }
    if evaluation_text is not None:
        payload["evaluation"] = _rel(_active_evaluation_path())
        payload["evaluation_sha256"] = hashlib.sha256(
            evaluation_text.encode("utf-8")).hexdigest()
    return payload


def _verify_record_hashes(records: object, *, label: str) -> dict[str, str]:
    if not isinstance(records, list) or not records:
        raise RuntimeError(f"{label} 缺少哈希记录，拒绝发布")
    verified: dict[str, str] = {}
    root = ROOT.resolve()
    for record in records:
        if not isinstance(record, dict):
            raise RuntimeError(f"{label} 含畸形哈希记录，拒绝发布")
        relative = record.get("path")
        expected = record.get("sha256")
        if not isinstance(relative, str) or not isinstance(expected, str):
            raise RuntimeError(f"{label} 含缺失路径或哈希，拒绝发布")
        if relative in verified:
            raise RuntimeError(f"{label} 含重复路径：{relative}")
        path = (ROOT / relative).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise RuntimeError(f"{label} 指向工程外或缺失文件：{relative}")
        if _sha256(path) != expected:
            raise RuntimeError(f"{label} 哈希不匹配：{relative}")
        verified[relative] = expected
    return verified


def _verified_ap(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeError(f"{label} 不是有效数值，拒绝发布")
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise RuntimeError(f"{label} 不是有限的 AP 指标，拒绝发布")
    return number


def _verified_clean_verdict(counts: dict) -> dict:
    verdict = json.loads(VERDICT.read_text(encoding="utf-8"))
    run_manifest = json.loads(RUN_MANIFEST.read_text(encoding="utf-8"))
    if run_manifest.get("schema") != "vision-run-manifest-v1":
        raise RuntimeError("run manifest schema 不正确，拒绝发布")
    if run_manifest.get("validation") != _validation_record():
        raise RuntimeError("run manifest 与当前 clean val 内容哈希不一致，拒绝发布")
    inputs = _verify_record_hashes(run_manifest.get("inputs"), label="run manifest inputs")
    required_inputs = {_rel(path) for path in (BASE_WEIGHTS, DATA_YAML, VAL_YAML)}
    missing_inputs = sorted(required_inputs - inputs.keys())
    if missing_inputs:
        raise RuntimeError(f"run manifest 缺少必要输入：{', '.join(missing_inputs)}")
    training = run_manifest.get("training")
    if training is not None:
        if training != _training_record():
            raise RuntimeError("run manifest 与当前训练数据/参数哈希不一致，拒绝发布")
        if run_manifest.get("data_gate") != json.loads(GATE_AUDIT.read_text(encoding="utf-8")):
            raise RuntimeError("run manifest 与当前训练门禁审计不一致，拒绝发布")
    outputs = _verify_record_hashes(run_manifest.get("outputs"), label="run manifest outputs")
    for path in (BEST, VERDICT):
        relative = _rel(path)
        if relative not in outputs:
            raise RuntimeError(f"run manifest 缺少输出哈希：{relative}")
    if verdict.get("weights_sha256") != outputs[_rel(BEST)]:
        raise RuntimeError("verdict 与 best.pt 哈希不匹配，拒绝发布")
    try:
        ap = [_verified_ap(verdict["per_class_metrics"][name]["AP50"],
                           label=f"{name} AP50") for name in CLASSES]
    except (KeyError, TypeError) as exc:
        raise RuntimeError("verdict 缺少有效逐类 AP50，拒绝发布") from exc
    expected = judge(ap, class_instances=counts["instances"])
    for key in ("verdict", "criteria", "per_class_AP50", "orig4_mean_AP50",
                "uninterpretable_classes"):
        if verdict.get(key) != expected[key]:
            raise RuntimeError(f"verdict 的 {key} 与冻结判据重算不一致，拒绝发布")
    if expected["verdict"] == "PASS" and training is None:
        raise RuntimeError("PASS 发布缺少训练数据/参数哈希绑定，拒绝发布")
    if expected["verdict"] == "PASS" and (
            not isinstance(training.get("args_yaml"), dict)
            or not training["args_yaml"].get("path")
            or not training["args_yaml"].get("sha256")):
        raise RuntimeError("PASS 发布缺少训练参数 args.yaml 哈希绑定，拒绝发布")
    overall = verdict.get("overall")
    if not isinstance(overall, dict):
        raise RuntimeError("verdict 缺少 overall 指标，拒绝发布")
    interpretable_indices = [index for index, name in enumerate(CLASSES)
                             if counts["instances"][name] > 0]
    if not interpretable_indices:
        raise RuntimeError("verdict 没有可解释的验证类别，拒绝发布")
    if verdict.get("ap_class_index") != interpretable_indices:
        raise RuntimeError("verdict 的 ap_class_index 与有验证实例的类别不一致，拒绝发布")
    mean_ap50 = sum(ap[index] for index in interpretable_indices) / len(interpretable_indices)
    try:
        ap5095 = {
            name: _verified_ap(verdict["per_class_metrics"][name]["AP50-95"],
                               label=f"{name} AP50-95") for name in CLASSES
        }
        mean_ap5095 = sum(ap5095[CLASSES[index]] for index in interpretable_indices) / len(
            interpretable_indices)
        overall_ap50 = _verified_ap(overall["mAP50"], label="overall mAP50")
        overall_ap5095 = _verified_ap(overall["mAP50-95"], label="overall mAP50-95")
    except (KeyError, TypeError) as exc:
        raise RuntimeError("verdict 缺少有效 overall AP 指标，拒绝发布") from exc
    if (abs(overall_ap50 - mean_ap50) > 1e-6
            or abs(overall_ap5095 - mean_ap5095) > 1e-6):
        raise RuntimeError("verdict 的 overall AP 与逐类指标不一致，拒绝发布")
    return verdict


def _verified_quarantine_copy(source: Path, target: Path,
                             expected_hash: str) -> Path:
    _ensure_controlled_path(source, "污染权重")
    _ensure_controlled_path(target, "隔离权重")
    target.parent.mkdir(parents=True, exist_ok=True)
    _ensure_controlled_path(target, "隔离权重")
    staged = _stage_copy(source, target)
    try:
        if _sha256(staged) != expected_hash:
            raise RuntimeError("污染权重暂存字节与已校验哈希不符，拒绝隔离")
        if target.exists() and _sha256(target) == expected_hash:
            return target
        if target.exists():
            fd, temporary_name = tempfile.mkstemp(
                prefix=target.stem + "-", suffix=".pt", dir=target.parent)
            os.close(fd)
            target = Path(temporary_name)
        os.replace(staged, target)
        _ensure_controlled_path(target, "隔离权重")
        if _sha256(target) != expected_hash:
            raise RuntimeError("隔离权重最终哈希不符，拒绝发布")
        return target
    finally:
        staged.unlink(missing_ok=True)


def _quarantine_weight(source: Path, target: Path) -> Path:
    _ensure_controlled_path(source, "污染权重")
    old_hash = _sha256(source)
    target = _verified_quarantine_copy(source, target, old_hash)
    _ensure_controlled_path(target, "隔离权重")
    if _sha256(target) != old_hash:
        raise RuntimeError("隔离权重最终哈希不符，拒绝发布")
    source.unlink()
    return target


def _verified_quarantine(value: object, expected_hash: object, *,
                         quarantine_dir: Path, label: str) -> tuple[str, str]:
    _ensure_controlled_path(quarantine_dir, f"{label} 的隔离目录")
    if not isinstance(expected_hash, str) or len(expected_hash) != 64 or any(
            char not in "0123456789abcdef" for char in expected_hash.lower()):
        raise RuntimeError(f"{label} 缺少有效 SHA-256，拒绝发布")
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"{label} 缺少隔离权重路径，拒绝发布")
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise RuntimeError(f"{label} 的隔离权重路径不合法")
    target = ROOT / relative
    if target.is_symlink():
        raise RuntimeError(f"{label} 的隔离权重不能是符号链接")
    target = target.resolve()
    if target.parent != quarantine_dir.resolve() or not target.is_file():
        raise RuntimeError(f"{label} 的隔离权重不存在或不在受控目录")
    _ensure_controlled_path(target, f"{label} 的隔离权重")
    actual_hash = _sha256(target)
    if actual_hash != expected_hash.lower():
        raise RuntimeError(f"{label} 的隔离权重哈希不符")
    return _rel(target), actual_hash


def _recorded_quarantine(active_manifest: Path, publication_path: Path,
                         quarantine_dir: Path) -> tuple[str, str] | None:
    _ensure_controlled_path(quarantine_dir, "隔离目录")
    records: list[tuple[object, object, str]] = []
    if active_manifest.is_file():
        data = json.loads(active_manifest.read_text(encoding="utf-8"))
        fallback = data.get("fallback")
        if isinstance(fallback, dict):
            value = fallback.get("quarantined_contaminated_v4")
            expected_hash = fallback.get("quarantined_contaminated_v4_sha256")
            if value is not None or expected_hash is not None:
                records.append((value, expected_hash, "active manifest"))
    if publication_path.is_file():
        data = json.loads(publication_path.read_text(encoding="utf-8"))
        value = data.get("quarantined_contaminated_v4")
        expected_hash = data.get("quarantined_contaminated_v4_sha256")
        if value is not None or expected_hash is not None:
            records.append((value, expected_hash, "publication 记录"))

    verified: list[tuple[str, str]] = []
    for value, expected_hash, label in records:
        item = _verified_quarantine(
            value, expected_hash, quarantine_dir=quarantine_dir, label=label)
        if item not in verified:
            verified.append(item)
    if len(verified) > 1:
        raise RuntimeError("active manifest 与 publication 的隔离审计引用不一致")

    candidates: list[tuple[Path, str]] = []
    mismatched = False
    if quarantine_dir.is_dir():
        prefix = "kitchen-v4-contaminated-"
        for path in quarantine_dir.glob(prefix + "*.pt"):
            _ensure_controlled_path(path, "隔离权重")
            if path.is_symlink():
                raise RuntimeError("隔离目录含符号链接权重，拒绝发布")
            if not path.is_file():
                raise RuntimeError("隔离目录含非文件权重，拒绝发布")
            name = path.name[len(prefix):]
            hash_prefix = name.split("-", 1)[0].removesuffix(".pt")
            if len(hash_prefix) != 12 or any(
                    char not in "0123456789abcdef" for char in hash_prefix.lower()):
                raise RuntimeError(f"隔离权重文件名格式非法：{path.name}")
            actual_hash = _sha256(path)
            if not actual_hash.startswith(hash_prefix.lower()):
                mismatched = True
                continue
            candidates.append((path, actual_hash))
    if verified:
        if any(_rel(path) != verified[0][0] for path, _ in candidates):
            raise RuntimeError("发现多个隔离权重，无法确定唯一审计对象，拒绝发布")
        return verified[0]
    if mismatched:
        raise RuntimeError("隔离权重文件名与内容哈希不符，拒绝发布")
    if len(candidates) > 1:
        raise RuntimeError("发现多个隔离权重，无法确定唯一审计对象，拒绝发布")
    if not candidates:
        return None
    path, actual_hash = candidates[0]
    return _verified_quarantine(
        _rel(path), actual_hash, quarantine_dir=quarantine_dir, label="隔离目录")


_PUBLICATION_THREAD_LOCKS: dict[str, threading.Lock] = {}
_PUBLICATION_THREAD_LOCKS_GUARD = threading.Lock()


@contextmanager
def _publication_lock(path: Path):
    _ensure_controlled_path(path, "发布锁")
    path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_controlled_path(path, "发布锁")
    key = str(path.resolve())
    with _PUBLICATION_THREAD_LOCKS_GUARD:
        thread_lock = _PUBLICATION_THREAD_LOCKS.setdefault(key, threading.Lock())
    with thread_lock, path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    time.sleep(0.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _publish_unlocked() -> dict:
    """按 clean verdict 发布；FAIL 时评测 kitchen-v1 并回退，绝不放宽判据。"""
    validate_training_data()
    counts = _class_instance_counts(CLEAN_ROOT)
    verdict = _verified_clean_verdict(counts)
    quarantine_dir = ROOT / "var" / "vision-remediation" / "weights"
    publication_path = ROOT / "var" / "vision-remediation" / "publication.json"
    quarantined: str | None = None
    quarantine_hash: str | None = None
    evaluation_text: str | None = None
    if verdict["verdict"] == "PASS":
        if PUBLISHED_WEIGHTS.is_file():
            if PUBLISHED_WEIGHTS.is_symlink():
                raise RuntimeError("活性权重不能是符号链接")
            old_hash = _sha256(PUBLISHED_WEIGHTS)
            if old_hash != _sha256(BEST):
                quarantine_dir.mkdir(parents=True, exist_ok=True)
                if quarantine_dir.is_symlink():
                    raise RuntimeError("隔离目录不能是符号链接")
                target = quarantine_dir / f"kitchen-v4-contaminated-{old_hash[:12]}.pt"
                target = _verified_quarantine_copy(PUBLISHED_WEIGHTS, target, old_hash)
                quarantined = _rel(target)
                quarantine_hash = old_hash
        if quarantined is None:
            recovered = _recorded_quarantine(
                ACTIVE_MANIFEST, publication_path, quarantine_dir)
            if recovered is not None:
                quarantined, quarantine_hash = recovered

    if verdict["verdict"] == "PASS":
        model_name = "kitchen-v4"
        weights = PUBLISHED_WEIGHTS
        dataset_yaml = DATA_YAML
        weights_hash = verdict["weights_sha256"]
        metrics = {
            "mAP50": verdict["overall"]["mAP50"],
            "mAP50-95": verdict["overall"]["mAP50-95"],
            "per_class": verdict["per_class_metrics"],
        }
    elif verdict["verdict"] == "FAIL":
        model_name = "kitchen-v1"
        weights = BASE_WEIGHTS
        dataset_yaml = VAL_YAML
        weights_hash = _sha256(weights)
        pending_metrics = {
            "mAP50": None, "mAP50-95": None,
            "per_class": {name: {"AP50": None} for name in CLASSES},
        }
        pending = _active_payload(
            model=model_name, weights=weights, dataset_yaml=dataset_yaml,
            metrics=pending_metrics, counts=counts, verdict=verdict,
        )
        pending["fallback"]["reason"] = "clean v4 未通过冻结判据；基线指标复算未完成"
        fallback_errors: list[str] = []
        preserve_manifest = False
        if PUBLISHED_WEIGHTS.is_file() and PUBLISHED_WEIGHTS != BASE_WEIGHTS:
            try:
                quarantine_dir.mkdir(parents=True, exist_ok=True)
                old_hash = _sha256(PUBLISHED_WEIGHTS)
                target = quarantine_dir / (
                    f"kitchen-v4-contaminated-{old_hash[:12]}.pt")
                target = _quarantine_weight(PUBLISHED_WEIGHTS, target)
                quarantined = _rel(target)
                quarantine_hash = old_hash
                pending["fallback"]["quarantined_contaminated_v4"] = quarantined
                pending["fallback"]["quarantined_contaminated_v4_sha256"] = old_hash
            except Exception as exc:
                fallback_errors.append(f"污染权重隔离失败：{exc}")
                try:
                    recovered = _recorded_quarantine(
                        ACTIVE_MANIFEST, publication_path, quarantine_dir)
                except Exception as audit_exc:
                    fallback_errors.append(f"既有隔离审计恢复失败：{audit_exc}")
                    preserve_manifest = True
                else:
                    if recovered is not None:
                        quarantined, quarantine_hash = recovered
                        pending["fallback"]["quarantined_contaminated_v4"] = quarantined
                        pending["fallback"]["quarantined_contaminated_v4_sha256"] = (
                            quarantine_hash)
        else:
            try:
                recovered = _recorded_quarantine(
                    ACTIVE_MANIFEST, publication_path, quarantine_dir)
            except Exception as exc:
                raise RuntimeError(f"污染权重审计恢复失败：{exc}") from exc
            if recovered is not None:
                quarantined, quarantine_hash = recovered
                pending["fallback"]["quarantined_contaminated_v4"] = quarantined
                pending["fallback"]["quarantined_contaminated_v4_sha256"] = (
                    quarantine_hash)
        disable_manifest = preserve_manifest
        try:
            if not preserve_manifest:
                _atomic_write_text(
                    ACTIVE_MANIFEST,
                    json.dumps(pending, ensure_ascii=False, indent=2) + "\n")
        except Exception as exc:
            fallback_errors.append(f"pending manifest 写入失败：{exc}")
            disable_manifest = True
        finally:
            try:
                if (PUBLISHED_WEIGHTS.exists() and quarantined is not None
                        and quarantine_hash is not None
                        and _sha256(PUBLISHED_WEIGHTS) == quarantine_hash):
                    PUBLISHED_WEIGHTS.unlink()
            except Exception as exc:
                fallback_errors.append(f"污染权重删除失败：{exc}")
        if disable_manifest:
            try:
                _disable_active_manifest(ACTIVE_MANIFEST)
            except Exception as disable_exc:
                fallback_errors.append(f"旧 manifest 停用失败：{disable_exc}")
        if fallback_errors:
            raise RuntimeError("；".join(fallback_errors))
        raw_metrics = _evaluate(weights)
        metrics = dict(raw_metrics)
        metrics["per_class"] = {
            name: {"AP50": raw_metrics["per_class_AP50"][index]}
            for index, name in enumerate(CLASSES)
        }
        evaluation_text = _active_evaluation_text(
            model=model_name, weights=weights, dataset_yaml=dataset_yaml,
            raw_metrics=raw_metrics, counts=counts, weights_sha256=weights_hash)
    else:
        raise ValueError(f"非法 verdict：{verdict['verdict']}")

    payload = _active_payload(
        model=model_name, weights=weights, dataset_yaml=dataset_yaml,
        metrics=metrics, counts=counts, verdict=verdict, weights_sha256=weights_hash,
        evaluation_text=evaluation_text,
    )
    if model_name == "kitchen-v1" and quarantined is not None:
        payload["fallback"]["quarantined_contaminated_v4"] = quarantined
        payload["fallback"]["quarantined_contaminated_v4_sha256"] = quarantine_hash
    manifest_text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    publication = {
        "schema": "vision-clean-publication-v1",
        "published_at": payload["published_at"],
        "model": model_name,
        "active_manifest": _rel(ACTIVE_MANIFEST),
        "active_manifest_sha256": hashlib.sha256(manifest_text.encode("utf-8")).hexdigest(),
        "weights_sha256": payload["weights_sha256"],
        "quarantined_contaminated_v4": quarantined,
        "quarantined_contaminated_v4_sha256": quarantine_hash,
        "verdict": verdict["verdict"],
        "criteria": verdict["criteria"],
        "run_manifest": _rel(RUN_MANIFEST),
        "run_manifest_sha256": _sha256(RUN_MANIFEST),
    }
    publication_text = json.dumps(publication, ensure_ascii=False, indent=2) + "\n"
    staged: list[tuple[Path, Path]] = []
    staged_hashes: dict[Path, str] = {}
    try:
        if verdict["verdict"] == "PASS":
            staged_weight = _stage_copy(BEST, PUBLISHED_WEIGHTS)
            if _sha256(staged_weight) != weights_hash:
                staged_weight.unlink(missing_ok=True)
                raise RuntimeError("暂存权重与已评测字节不一致，拒绝发布")
            staged.append((PUBLISHED_WEIGHTS, staged_weight))
            staged_hashes[staged_weight] = weights_hash
        if evaluation_text is not None:
            evaluation_path = _active_evaluation_path()
            staged_evaluation = _stage_text(evaluation_path, evaluation_text)
            staged.append((evaluation_path, staged_evaluation))
            staged_hashes[staged_evaluation] = payload["evaluation_sha256"]
        staged_manifest = _stage_text(ACTIVE_MANIFEST, manifest_text)
        staged_publication = _stage_text(publication_path, publication_text)
        staged.append((ACTIVE_MANIFEST, staged_manifest))
        staged.append((publication_path, staged_publication))
        staged_hashes[staged_manifest] = hashlib.sha256(
            manifest_text.encode("utf-8")).hexdigest()
        staged_hashes[staged_publication] = hashlib.sha256(
            publication_text.encode("utf-8")).hexdigest()
        _install_staged(staged, expected_hashes=staged_hashes)
    except Exception:
        for _, temporary in staged:
            temporary.unlink(missing_ok=True)
        raise
    return publication


def publish() -> dict:
    with _publication_lock(ROOT / "var" / "vision-remediation" / "publish.lock"):
        return _publish_unlocked()


def verify_current_clean_binding() -> dict:
    validate_training_data()
    counts = _class_instance_counts(CLEAN_ROOT)
    verdict = _verified_clean_verdict(counts)
    from kitchen.ai.vision_manifest import load_active_manifest

    active = load_active_manifest(ACTIVE_MANIFEST)
    expected = {
        "run_manifest": _rel(RUN_MANIFEST),
        "run_manifest_sha256": _sha256(RUN_MANIFEST),
        "verdict": _rel(VERDICT),
        "verdict_sha256": _sha256(VERDICT),
    }
    for key, value in expected.items():
        if active.get(key) != value:
            raise RuntimeError(f"活性 manifest 的 {key} 与当前 clean run 不一致")
    if active["model"] == "kitchen-v1":
        if active.get("fallback", {}).get("failed_criteria") != verdict["criteria"]:
            raise RuntimeError("活性 manifest 的失败判据审计与当前 clean verdict 不一致")
    return {"verified": True, "model": active["model"],
            "clean_verdict": verdict["verdict"]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="clean v4 微调、评测与严格发布")
    sub = parser.add_subparsers(dest="command", required=True)
    train_cmd = sub.add_parser("train", help="清分门禁后训练 30 轮并评测")
    train_cmd.add_argument("--epochs", type=int, default=30)
    train_cmd.add_argument("--resume", action="store_true", help="从已有 last.pt 续训至 30 轮")
    eval_cmd = sub.add_parser("eval", help="门禁后对已有 best.pt 复算判据")
    eval_cmd.add_argument("--current-clean-binding", action="store_true",
                          help="只校验当前 clean run 与活性 manifest 绑定，不写评测产物")
    sub.add_parser("publish", help="PASS 发布 v4；FAIL 回退 kitchen-v1")
    sub.add_parser("criteria", help="打印冻结判据与 v3 基线")
    args = parser.parse_args(argv)
    if args.command == "criteria":
        print(json.dumps({"criteria": CRITERIA, "v3_baseline": V3_BASELINE,
                          "orig4_classes": [CLASSES[i] for i in ORIG4]},
                         ensure_ascii=False, indent=2))
        return 0
    try:
        if args.command == "train":
            result = train(args.epochs, resume=args.resume)
        elif args.command == "eval" and args.current_clean_binding:
            result = verify_current_clean_binding()
        elif args.command == "eval":
            result = eval_and_judge()
        else:
            result = publish()
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command == "eval" and args.current_clean_binding:
        return 0
    return 0 if result.get("verdict") in (None, "PASS") else 1


if __name__ == "__main__":
    raise SystemExit(main())
