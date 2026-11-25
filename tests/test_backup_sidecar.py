# -*- coding: utf-8 -*-
"""备份侧车故障注入：只跑临时目录与假命令，不连数据库或生产卷。"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _find_shell() -> str | None:
    if os.name != "nt":
        return shutil.which("sh") or shutil.which("bash")
    # Windows 的 bash.exe 常是无发行版的 WSL 启动器，优先 Git 自带 Bash。
    git = shutil.which("git")
    if git:
        proc = subprocess.run([git, "--exec-path"], capture_output=True, text=True)
        if proc.returncode == 0:
            candidate = Path(proc.stdout.strip()).parents[2] / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
    return shutil.which("bash")


SH = _find_shell()
pytestmark = pytest.mark.skipif(SH is None, reason="需要 POSIX shell 运行真实备份脚本")


def _shell_path(path: Path) -> str:
    """Windows 下把临时目录交给 Git Bash；Linux 原样返回。"""
    resolved = path.resolve()
    if os.name != "nt":
        return str(resolved)
    drive, tail = os.path.splitdrive(str(resolved))
    return f"/{drive[0].lower()}{Path(tail).as_posix()}"


def _fake_command(bin_dir: Path, name: str, body: str) -> None:
    (bin_dir / name).write_text("#!/bin/sh\n" + body, encoding="utf-8", newline="\n")


def _seed_old_backups(dest: Path) -> tuple[Path, Path]:
    paths = (dest / "mysql_20000101.sql.gz", dest / "api_var_20000101.tar.gz")
    for path in paths:
        path.write_bytes(b"old")
        old = time.time() - 40 * 86400
        os.utime(path, (old, old))
    return paths


def _run_sidecar(tmp_path: Path, *, fail: str = "", loops: int = 1, old: bool = False):
    dest = tmp_path / "dest"
    source = tmp_path / "source"
    work = tmp_path / "work"
    state = tmp_path / "state"
    bin_dir = tmp_path / "bin"
    for directory in (dest, source / "var", work, state, bin_dir):
        directory.mkdir(parents=True, exist_ok=True)
    if old:
        _seed_old_backups(dest)

    _fake_command(bin_dir, "date", '''echo call >> "$TEST_STATE/date.calls"
case "$1" in
  +%H) echo 02 ;;
  +%Y%m%d) echo 20261122 ;;
  -Iseconds) echo 2026-11-22T02:00:00+08:00 ;;
esac
''')
    dump_action = "exit 1" if fail == "mysqldump" else "echo 'CREATE TABLE probe (id INT);'"
    _fake_command(bin_dir, "mysqldump", f'''echo attempt >> "$TEST_STATE/mysqldump.calls"
{dump_action}
''')
    tar_action = "exit 1" if fail == "tar" else 'printf archive > "$2"'
    _fake_command(bin_dir, "tar", f'''echo attempt >> "$TEST_STATE/tar.calls"
{tar_action}
''')
    _fake_command(bin_dir, "mysql", '''echo "$*" >> "$TEST_STATE/mysql.calls"
echo 0
''')
    _fake_command(bin_dir, "find", '''echo "$*" >> "$TEST_STATE/find.calls"
/usr/bin/find "$@"
''')
    _fake_command(bin_dir, "sleep", "exit 0\n")

    env = os.environ.copy()
    env.update({
        "PATH": f"{_shell_path(bin_dir)}{os.pathsep}{env['PATH']}",
        "MYSQL_PASSWORD": "test-only-not-a-real-password",
        "TEST_STATE": _shell_path(state),
        "KITCHEN_BACKUP_DEST_DIR": _shell_path(dest),
        "KITCHEN_BACKUP_SOURCE_DIR": _shell_path(source),
        "KITCHEN_BACKUP_WORK_DIR": _shell_path(work),
    })
    # 仓库在 Windows 可检出 CRLF；临时转 LF，避免 \r 进入 shell 参数。
    script = tmp_path / "backup-sidecar.sh"
    prefix = f'PATH="{_shell_path(bin_dir)}:/usr/bin:/bin"\nexport PATH\n'
    script.write_bytes(prefix.encode() + (ROOT / "deploy/backup-sidecar.sh").read_bytes().replace(b"\r\n", b"\n"))
    proc = subprocess.run(
        [SH, _shell_path(script)], cwd=ROOT, env=env,
        input=f"TEST_LOOPS={loops}\nTEST_SLEEP=0\n".encode(),
        capture_output=True, text=False, timeout=15,
    )
    assert proc.returncode == 0, (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
    assert len(_calls(state, "date")) >= loops, (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
    proc.stdout = proc.stdout.decode("utf-8", errors="replace")
    proc.stderr = proc.stderr.decode("utf-8", errors="replace")
    return dest, state, proc


def _calls(state: Path, command: str) -> list[str]:
    path = state / f"{command}.calls"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


@pytest.mark.parametrize("failed_command", ["mysqldump", "tar"])
def test_任一备份失败都保留旧包且下周期重试(tmp_path: Path, failed_command: str):
    dest, state, proc = _run_sidecar(tmp_path, fail=failed_command, loops=2, old=True)
    for path in (dest / "mysql_20000101.sql.gz", dest / "api_var_20000101.tar.gz"):
        assert path.read_bytes() == b"old"
    assert len(_calls(state, failed_command)) == 2
    assert len(_calls(state, "mysqldump")) == 2
    assert len(_calls(state, "tar")) == 2
    assert not _calls(state, "mysql")
    assert not _calls(state, "find")
    assert not (dest / ".last_backup").exists()
    assert proc.stderr.count("backup INCOMPLETE") == 2


def test_双备份成功才轮转清理并写完成标记(tmp_path: Path):
    dest, state, proc = _run_sidecar(tmp_path, old=True)
    assert not (dest / "mysql_20000101.sql.gz").exists()
    assert not (dest / "api_var_20000101.tar.gz").exists()
    assert (dest / ".last_backup").read_text(encoding="utf-8").strip() == "20261122"
    assert (dest / "mysql_20261122.sql.gz").is_file()
    assert (dest / "api_var_20261122.tar.gz").is_file()
    assert len(_calls(state, "mysql")) == 2
    assert len(_calls(state, "find")) == 2
    assert "backup INCOMPLETE" not in proc.stderr


def test_同日完成标记阻止重复备份与清理(tmp_path: Path):
    dest, state, _ = _run_sidecar(tmp_path)
    first_counts = {name: len(_calls(state, name))
                    for name in ("mysqldump", "tar", "mysql", "find")}
    assert first_counts == {"mysqldump": 1, "tar": 1, "mysql": 2, "find": 2}

    _dest, state, _ = _run_sidecar(tmp_path, loops=2)
    for name, count in first_counts.items():
        assert len(_calls(state, name)) == count
    assert (dest / ".last_backup").read_text(encoding="utf-8").strip() == "20261122"
