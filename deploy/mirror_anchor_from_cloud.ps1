# A10 审计链锚点：本地答辩机从云服务器拉取异机副本
# 决策见 deploy/README.md §3.1 与 docs/A10_审计链外部锚点_交付说明_2026-12-05.md §8。
# 首次需先在本地配置 SSH 别名 kitchen-cloud（见部署手册 §3.1），凭据只在本地。
# 用法：powershell -ExecutionPolicy Bypass -File deploy/mirror_anchor_from_cloud.ps1

param(
    [string]$SshHost = "kitchen-cloud",
    [string]$RemoteDir = "/opt/kitchen/deploy",
    [string]$ComposeFile = "docker-compose.1g.yml",
    [string]$LocalDir = (Join-Path $PSScriptRoot "..\var\anchor_mirror")
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command ssh -ErrorAction SilentlyContinue)) {
    throw "未找到 ssh。Windows 10/11 请在「设置 > 应用 > 可选功能」安装 OpenSSH 客户端。"
}

if (-not (Test-Path -LiteralPath $LocalDir)) {
    New-Item -ItemType Directory -Path $LocalDir -Force | Out-Null
}

# 只读容器内锚点文件，不在容器内改写；用 BatchMode 保证定时任务不卡密码输入。
$remoteCommand = "cd '$RemoteDir' && docker compose -f '$ComposeFile' exec -T api cat /app/var/audit_chain_anchor.jsonl"
$anchorLines = @(ssh -o BatchMode=yes $SshHost $remoteCommand)
if ($LASTEXITCODE -ne 0) {
    throw "拉取失败：ssh $SshHost 返回码 $LASTEXITCODE。检查 SSH 别名、服务器 docker compose 状态与 /app/var/audit_chain_anchor.jsonl。"
}

$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$target = Join-Path $LocalDir "anchor_$stamp.jsonl"
Set-Content -Path $target -Value $anchorLines -Encoding utf8

$latest = Join-Path $LocalDir "latest.jsonl"
Copy-Item -LiteralPath $target -Destination $latest -Force

Write-Output "异机锚点镜像完成：$target（$($anchorLines.Count) 条），已同步 $latest"
