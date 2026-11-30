# -*- coding: utf-8 -*-
"""交付安全与完整性自检（打包 / 答辩投屏前跑一遍）。

CI 已有九关在守「代码质量」，但缺一关回答：**这份目录能不能安全交出去**。
三个真实风险，靠记性守不住：

1. **凭据被误提交**：`.env`、私钥、真实 API key 一旦进 Git 历史，删文件也删不掉；
   答辩投屏目录若带着 `.env`，等于当场公开数据库口令。
2. **交付物不全**：`web/dist` 没构建、迁移缺失，评审照着 README 跑会直接失败。
3. **未备案地址当生产配置**：小程序 `BASE_URL` 还指 `http://裸IP`，正式发布必被打回。

不追求全量静态分析（那是 ruff / security_scan 的事），只守三条硬底线：
**不泄漏凭据、不交半成品、不把测试地址当生产配置**。
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

__all__ = ["audit", "main"]

#: 缺了就**不能算交付包**的路径。
_REQUIRED = (
    ("README.md", "FAIL"),
    ("docs/requirements.json", "FAIL"),
    ("docs/功能证据矩阵.md", "FAIL"),
    ("migrations", "FAIL"),
    ("miniapp/app.json", "FAIL"),
    ("deploy/docker-compose.1g.yml", "FAIL"),
    ("web/dist/index.html", "WARN"),
    ("firmware", "WARN"),
)

#: 命中的已跟踪文件视为凭据泄漏。`*.example` 是模板，允许入库。
_SECRET_FILE = re.compile(
    r"(^|/)(?:\.env|id_rsa[^/]*|secrets\.h|[^/]+\.(?:pem|key|p12|pfx))$", re.IGNORECASE)

#: 源码里的真实凭据形态（示例/占位符不会命中）。
_SECRET_CONTENT = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{30,}\b"),
)


def _tracked_files() -> list[str] | None:
    """git 跟踪的文件；不在 git 仓库（或 git 不可用）时返回 None。"""
    try:
        proc = subprocess.run(
            ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.splitlines() if proc.returncode == 0 else None


def _check_required(fails: list[str], warns: list[str]) -> None:
    for rel, level in _REQUIRED:
        if (ROOT / rel).exists():
            continue
        msg = f"缺交付物：{rel}"
        (fails if level == "FAIL" else warns).append(msg)


def _check_secrets(fails: list[str], warns: list[str]) -> None:
    tracked = _tracked_files()
    if tracked is None:
        warns.append("不在 git 工作区（或 git 不可用）：跳过「凭据是否被跟踪」检查")
    else:
        for rel in tracked:
            if rel.endswith(".example"):
                continue
            if _SECRET_FILE.search(rel):
                fails.append(f"凭据文件被 git 跟踪：{rel}（移出版本库并轮换密钥）")

    for sub in ("src", "tools", "miniapp", "web/src", "firmware"):
        base = ROOT / sub
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix not in (
                    ".py", ".js", ".ts", ".vue", ".ino", ".h", ".cpp", ".c"):
                continue
            if "__pycache__" in path.parts:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for pattern in _SECRET_CONTENT:
                if pattern.search(text):
                    fails.append(f"源码含疑似真实凭据：{path.relative_to(ROOT)}")
                    break

    for rel in (".env", "deploy/.env"):
        if (ROOT / rel).is_file():
            warns.append(f"{rel} 存在：可正常运行，但**不要**拷进交付包 / 投屏目录")
    firmware_secrets = [path for path in (ROOT / "firmware").rglob("secrets.h")
                        if path.is_file()] if (ROOT / "firmware").is_dir() else []
    for path in firmware_secrets:
        warns.append(f"{path.relative_to(ROOT).as_posix()} 存在：可正常运行，但**不要**拷进交付包 / 投屏目录")


def _check_dist_fresh(warns: list[str]) -> None:
    dist = ROOT / "web" / "dist"
    src = ROOT / "web" / "src"
    if not dist.is_dir() or not src.is_dir():
        return
    index = dist / "index.html"
    if not index.is_file():
        return
    try:
        newest_src = max(
            (p.stat().st_mtime for p in src.rglob("*") if p.is_file()), default=0.0)
        if index.stat().st_mtime < newest_src:
            warns.append("web/dist 比 web/src 旧：交付前跑 `npm run build` 重建管理端")
    except OSError:
        pass


def _check_miniapp(warns: list[str]) -> None:
    config = ROOT / "miniapp" / "config.js"
    if not config.is_file():
        return
    try:
        text = config.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    if re.search(r"(?:BASE_URL|PROD_BASE_URL)\s*=\s*['\"]http://", text):
        warns.append("小程序 BASE_URL / PROD_BASE_URL 仍是 http://："
                     "正式发布需 HTTPS 备案域名，当前配置只适合测试与演示")
    if re.search(r"(?:BASE_URL|PROD_BASE_URL)\s*=\s*['\"][^'\"]*(?:127\.0\.0\.1|192\.168\.)", text):
        warns.append("小程序配置含本机 / 局域网地址：真机演示前换成手机可访问的地址")


def audit() -> tuple[list[str], list[str]]:
    """返回 `(阻断项, 提示项)`。阻断项非空时退出码为 1。"""
    fails: list[str] = []
    warns: list[str] = []
    _check_required(fails, warns)
    _check_secrets(fails, warns)
    _check_dist_fresh(warns)
    _check_miniapp(warns)
    return fails, warns


def _make_console_encoding_safe() -> None:
    """保留控制台编码（如 Windows GBK），只替换无法编码的字符。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(errors="backslashreplace")
            except (OSError, ValueError):
                pass  # 被重定向/已关闭的流不需要也无法重配


def main() -> int:
    _make_console_encoding_safe()
    fails, warns = audit()
    print(f"交付自检：{ROOT}")
    for msg in fails:
        print(f"  ✗ {msg}")
    for msg in warns:
        print(f"  ⚠ {msg}")
    if fails:
        print(f"delivery_audit: FAIL（{len(fails)} 阻断 / {len(warns)} 提示）")
        return 1
    print(f"delivery_audit: PASS（{len(warns)} 提示，无阻断项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())