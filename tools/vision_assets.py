# -*- coding: utf-8 -*-
"""v4 权重与验证集的受控交付：分块校验、安全导入、内容树复核。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = Path(os.environ.get(
    "KITCHEN_VISION_PACKAGE_DIR", str(ROOT / "assets" / "vision-v4"))).resolve()
PACKAGE_MANIFEST = PACKAGE_DIR / "package.json"
DATASET_ROOT = Path(os.environ.get(
    "KITCHEN_VISION_DATASET_ROOT", str(ROOT / "datasets" / "vcln"))).resolve()
VAL_PREFIXES = ("datasets/vision/images/val/", "datasets/vision/labels/val/")
#: 归档内保留 datasets/vision 逻辑前缀；导入目标由 --root 指定，默认 clean 短目录。
CHUNK_SIZE = 64 * 1024 * 1024


def _lp(path: Path | str) -> str:
    value = str(Path(path).absolute())
    if os.name == "nt" and not value.startswith("\\\\"):
        value = "\\\\?\\" + value
    return value


def _is_reparse_point(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _reject_reparse_ancestors(path: Path) -> None:
    current = path.absolute()
    for candidate in (current, *current.parents):
        if _is_reparse_point(candidate):
            raise ValueError(f"验证集路径包含符号链接或目录联接点：{candidate}")


def sha256_file(path: Path | str) -> str:
    digest = hashlib.sha256()
    with open(_lp(path), "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_digest(paths: list[tuple[str, Path]]) -> str:
    digest = hashlib.sha256()
    for relative, path in sorted(paths):
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(sha256_file(path).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _load_package(path: Path | str = PACKAGE_MANIFEST) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    required = {
        "schema", "model", "archive_name", "archive_bytes", "archive_sha256",
        "chunk_bytes", "chunks", "file_count", "unpacked_bytes", "tree_sha256",
        "val_images", "val_labels", "val_instances",
    }
    missing = sorted(required - data.keys())
    if missing:
        raise ValueError(f"验证集包清单缺字段：{', '.join(missing)}")
    if data["schema"] != "vision-validation-package-v1":
        raise ValueError("不支持的验证集包 schema")
    if not re.fullmatch(r"[0-9a-f]{64}", str(data["archive_sha256"])):
        raise ValueError("archive_sha256 格式错误")
    archive_name = data["archive_name"]
    if (not isinstance(archive_name, str) or not archive_name.endswith(".zip")
            or Path(archive_name).name != archive_name or "/" in archive_name
            or "\\" in archive_name or ":" in archive_name):
        raise ValueError("archive_name 必须为不含路径的 ZIP 文件名")
    if not re.fullmatch(r"[0-9a-f]{64}", str(data["tree_sha256"])):
        raise ValueError("tree_sha256 格式错误")
    if type(data["chunk_bytes"]) is not int or data["chunk_bytes"] <= 0:
        raise ValueError("chunk_bytes 必须为正整数")
    if not isinstance(data["chunks"], list) or not data["chunks"]:
        raise ValueError("验证集包缺少分块")
    return data


def _chunk_paths(data: dict, package_dir: Path | str = PACKAGE_DIR) -> list[Path]:
    package_dir = Path(package_dir)
    paths: list[Path] = []
    for index, chunk in enumerate(data["chunks"], 1):
        name = chunk.get("name")
        expected_name = f"val-{index:04d}.bin"
        if name != expected_name:
            raise ValueError(f"分块顺序或名称错误：期望 {expected_name}，实际 {name}")
        if not re.fullmatch(r"[0-9a-f]{64}", str(chunk.get("sha256", ""))):
            raise ValueError(f"分块 SHA-256 格式错误：{name}")
        paths.append(package_dir / name)
    return paths


def _verify_chunks(data: dict, package_dir: Path | str = PACKAGE_DIR) -> list[Path]:
    paths = _chunk_paths(data, package_dir)
    total = 0
    for path, chunk in zip(paths, data["chunks"], strict=True):
        if not path.is_file():
            raise FileNotFoundError(f"验证集分块不存在：{path}")
        size = path.stat().st_size
        if size != int(chunk["bytes"]):
            raise ValueError(f"验证集分块大小不符：{path.name}")
        if sha256_file(path) != chunk["sha256"]:
            raise ValueError(f"验证集分块 SHA-256 不符：{path.name}")
        total += size
    if total != int(data["archive_bytes"]):
        raise ValueError("验证集分块合计大小与清单不符")
    return paths


def _assemble(data: dict, destination: Path, package_dir: Path | str = PACKAGE_DIR) -> None:
    paths = _verify_chunks(data, package_dir)
    fd, temporary_name = tempfile.mkstemp(
        prefix=destination.name + ".", suffix=".tmp", dir=destination.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        with temporary.open("wb") as out:
            for path in paths:
                with path.open("rb") as fh:
                    shutil.copyfileobj(fh, out, length=1 << 20)
        if temporary.stat().st_size != int(data["archive_bytes"]):
            raise ValueError("重组归档大小与清单不符")
        if sha256_file(temporary) != data["archive_sha256"]:
            raise ValueError("重组归档 SHA-256 与清单不符")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _safe_member(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name:
        raise ValueError(f"归档包含不安全路径：{name}")
    if not name.startswith(VAL_PREFIXES) or name.endswith("/"):
        raise ValueError(f"归档包含验证集以外内容：{name}")
    return path


def _extract(archive: Path, destination: Path, data: dict, *,
             strip_datasets_prefix: bool = False) -> None:
    total = 0
    count = 0
    seen: set[str] = set()
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            relative = _safe_member(info.filename)
            if info.filename in seen:
                raise ValueError(f"归档包含重复文件：{info.filename}")
            seen.add(info.filename)
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ValueError(f"归档包含符号链接：{info.filename}")
            total += info.file_size
            if total > int(data["unpacked_bytes"]):
                raise ValueError("归档解压大小超过受控清单")
            target = destination.joinpath(*relative.parts[1 if strip_datasets_prefix else 0:])
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as source, open(_lp(target), "wb") as out:
                shutil.copyfileobj(source, out, length=1 << 20)
            count += 1
    if count != int(data["file_count"]):
        raise ValueError(f"验证集文件数不符：期望 {data['file_count']}，实际 {count}")
    if total != int(data["unpacked_bytes"]):
        raise ValueError("验证集解压总大小与清单不符")


def _dataset_files(root: Path = DATASET_ROOT) -> list[tuple[str, Path]]:
    _reject_reparse_ancestors(root)
    files: list[tuple[str, Path]] = []
    for prefix in VAL_PREFIXES:
        directory = root
        for part in Path(prefix).parts[-2:]:
            directory = directory / part
            if _is_reparse_point(directory):
                raise ValueError(f"验证集包含符号链接或目录联接点：{directory}")
        if not directory.is_dir():
            raise FileNotFoundError(f"验证集目录不存在：{directory}")
        for path in sorted(directory.rglob("*")):
            if _is_reparse_point(path):
                raise ValueError(f"验证集包含符号链接或目录联接点：{path}")
            if path.is_file():
                files.append((prefix + path.relative_to(directory).as_posix(), path))
    return sorted(files)


def validation_tree(root: Path = DATASET_ROOT) -> dict:
    files = _dataset_files(root)
    return {"file_count": len(files), "tree_sha256": _tree_digest(files)}


def verify_extracted(package: dict | None = None, root: Path = DATASET_ROOT) -> dict:
    data = package or _load_package()
    files = _dataset_files(root)
    if len(files) != int(data["file_count"]):
        raise ValueError(
            f"验证集文件数不符：期望 {data['file_count']}，实际 {len(files)}")
    if _tree_digest(files) != data["tree_sha256"]:
        raise ValueError("验证集内容树 SHA-256 与受控清单不符")
    image_count = sum(name.startswith(VAL_PREFIXES[0]) for name, _ in files)
    label_count = sum(name.startswith(VAL_PREFIXES[1]) for name, _ in files)
    if image_count != int(data["val_images"]) or label_count != int(data["val_labels"]):
        raise ValueError("验证集图像或标注数量与受控清单不符")
    return {"file_count": len(files), "tree_sha256": data["tree_sha256"]}


def verify_archive(package: dict | None = None, package_dir: Path | str = PACKAGE_DIR) -> dict:
    data = package or _load_package()
    with tempfile.TemporaryDirectory(prefix="kitchen-vision-verify-") as temp:
        archive = Path(temp) / data["archive_name"]
        _assemble(data, archive, package_dir)
        with zipfile.ZipFile(archive) as zf:
            bad = zf.testzip()
            if bad is not None:
                raise ValueError(f"验证集归档 CRC 校验失败：{bad}")
            seen: set[str] = set()
            for info in zf.infolist():
                _safe_member(info.filename)
                if info.filename in seen:
                    raise ValueError(f"验证集归档包含重复文件：{info.filename}")
                seen.add(info.filename)
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise ValueError(f"验证集归档包含符号链接：{info.filename}")
    return {"archive_bytes": data["archive_bytes"], "archive_sha256": data["archive_sha256"]}


def import_validation(*, package_dir: Path | str = PACKAGE_DIR,
                      root: Path = DATASET_ROOT) -> dict:
    data = _load_package(Path(package_dir) / "package.json")
    _reject_reparse_ancestors(root)
    try:
        return verify_extracted(data, root)
    except (FileNotFoundError, ValueError):
        pass
    if root.exists() or _is_reparse_point(root) or any(
            (root / Path(prefix).relative_to("datasets/vision")).exists()
            for prefix in VAL_PREFIXES):
        raise ValueError("验证集已存在但校验失败；请手动移走旧目录后重新导入")
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".v4-", dir=root.parent.parent) as temp:
        temp_root = Path(temp)
        archive = temp_root / data["archive_name"]
        _assemble(data, archive, package_dir)
        staging = temp_root / "vision"
        _extract(archive, temp_root, data, strip_datasets_prefix=True)
        verify_extracted(data, staging)
        _reject_reparse_ancestors(root)
        # Windows 上目标目录被杀毒/索引短暂占用时 os.replace 会抛 WinError 5
        # （PermissionError），全量 CI 偶发失败即出于此。与 state.py 的
        # _persist_event_seq 同口径：最多 5 次、退避 0.02/0.04/0.08/0.1/0.1，
        # 总 0.24s；只捕 PermissionError，耗尽仍抛原异常，不吞错。
        delay = 0.02
        for attempt in range(5):
            try:
                os.replace(staging, root)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 0.1)
    return verify_extracted(data, root)


def pack_validation(*, output: Path = PACKAGE_DIR, root: Path = DATASET_ROOT,
                    chunk_bytes: int = CHUNK_SIZE, model: str = "kitchen-v4") -> dict:
    if chunk_bytes <= 0:
        raise ValueError("chunk_bytes 必须为正整数")
    if output.resolve() == PACKAGE_DIR.resolve() and root.resolve() != DATASET_ROOT.resolve():
        raise ValueError("仓库 clean 验证包只能从 datasets/vcln 生成")
    files = _dataset_files(root)
    if not files:
        raise ValueError("没有可打包的验证集")
    output.mkdir(parents=True, exist_ok=True)
    archive = output / "vision-v4-val.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
        for relative, path in files:
            # 固定时间戳/权限/顺序，保证同一 clean val 重复 pack 字节一致。
            info = zipfile.ZipInfo(relative, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            info.external_attr = 0o100644 << 16
            with open(_lp(path), "rb") as source:
                zf.writestr(info, source.read())
    archive_bytes = archive.stat().st_size
    archive_hash = sha256_file(archive)
    chunks = []
    with archive.open("rb") as source:
        index = 0
        while True:
            chunk = source.read(chunk_bytes)
            if not chunk:
                break
            index += 1
            name = f"val-{index:04d}.bin"
            target = output / name
            with open(_lp(target), "wb") as fh:
                fh.write(chunk)
            chunks.append({"name": name, "bytes": len(chunk), "sha256": sha256_file(target)})
    for old in output.glob("val-*.bin"):
        if old.name not in {chunk["name"] for chunk in chunks}:
            old.unlink()
    label_instances = 0
    for relative, path in files:
        if relative.startswith(VAL_PREFIXES[1]):
            with path.open(encoding="utf-8") as fh:
                label_instances += sum(1 for line in fh if line.strip())
    data = {
        "schema": "vision-validation-package-v1",
        "model": model,
        "archive_name": archive.name,
        "archive_bytes": archive_bytes,
        "archive_sha256": archive_hash,
        "chunk_bytes": chunk_bytes,
        "chunks": chunks,
        "file_count": len(files),
        "unpacked_bytes": sum(path.stat().st_size for _, path in files),
        "tree_sha256": _tree_digest(files),
        "val_images": sum(name.startswith(VAL_PREFIXES[0]) for name, _ in files),
        "val_labels": sum(name.startswith(VAL_PREFIXES[1]) for name, _ in files),
        "val_instances": label_instances,
        "source": "datasets/vcln clean val（SHA-256 清分，test > val > train）；归档逻辑前缀保持 datasets/vision",
    }
    (output / "package.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    archive.unlink()
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="kitchen-v4 clean val 受控交付工具")
    sub = parser.add_subparsers(dest="command", required=True)
    verify_cmd = sub.add_parser("verify", help="校验分块归档；可选复核已导入内容树")
    import_cmd = sub.add_parser("import", help="从分块归档导入 clean val")
    pack_cmd = sub.add_parser("pack", help="从 datasets/vcln 重建受控分块归档")
    for command in (verify_cmd, import_cmd, pack_cmd):
        command.add_argument("--root", type=Path, default=DATASET_ROOT,
                             help="clean val 根目录（默认 datasets/vcln）")
    pack_cmd.add_argument("--chunk-bytes", type=int, default=CHUNK_SIZE)
    args = parser.parse_args(argv)

    try:
        if args.command == "pack":
            if args.root.resolve() != DATASET_ROOT.resolve():
                raise ValueError("clean 验证包只能从 datasets/vcln 生成")
            data = pack_validation(root=args.root, chunk_bytes=args.chunk_bytes,
                                   model="kitchen-v4")
            print(f"已生成 {len(data['chunks'])} 个分块，archive_sha256={data['archive_sha256']}")
            return 0
        archive = verify_archive()
        print(f"归档校验通过：{archive['archive_bytes']} bytes，sha256={archive['archive_sha256']}")
        if args.command == "import":
            result = import_validation(root=args.root)
            print(f"验证集导入通过：{result['file_count']} files，tree_sha256={result['tree_sha256']}")
        else:
            try:
                result = verify_extracted(root=args.root)
            except FileNotFoundError:
                print("验证集尚未导入；执行 python tools/vision_assets.py import")
            else:
                print(f"内容树校验通过：{result['file_count']} files，sha256={result['tree_sha256']}")
        return 0
    except Exception as exc:  # noqa: BLE001 - 命令行工具需给出可读失败原因
        print(f"视觉资产校验失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
