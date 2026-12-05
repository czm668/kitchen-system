# A10 audit-chain anchor mirror: pull from cloud to local Windows host.
# Decision: deploy/README.md section 3.1 and docs/A10..._2026-12-05.md section 8.
# First-time setup: add SSH alias kitchen-cloud in ~/.ssh/config (see deploy README).
# Run: powershell -ExecutionPolicy Bypass -File deploy/mirror_anchor_from_cloud.ps1

param(
    [string]$SshHost = "kitchen-cloud",
    [string]$RemoteDir = "/opt/kitchen/deploy",
    [string]$ComposeFile = "docker-compose.1g.yml",
    [string]$LocalDir = (Join-Path $PSScriptRoot "..\var\anchor_mirror")
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command ssh -ErrorAction SilentlyContinue)) {
    throw "ssh not found. Install OpenSSH client on Windows 10/11."
}

if (-not (Test-Path -LiteralPath $LocalDir)) {
    New-Item -ItemType Directory -Path $LocalDir -Force | Out-Null
}

# Read-only cat inside the container. Use plain docker exec: no compose interpolation,
# no -T flag (not supported by the cloud docker CLI). BatchMode avoids password prompts.
$remoteCommand = "docker exec kitchen-api cat /app/var/audit_chain_anchor.jsonl"
$anchorLines = @(ssh -o BatchMode=yes $SshHost $remoteCommand)
if ($LASTEXITCODE -ne 0) {
    throw "Pull failed: ssh $SshHost exit=$LASTEXITCODE. Check SSH alias, docker compose state, and /app/var/audit_chain_anchor.jsonl."
}

$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$target = Join-Path $LocalDir "anchor_$stamp.jsonl"
# Windows PowerShell 5.1 -Encoding utf8 writes a BOM, which breaks json.loads.
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($target, (($anchorLines -join "`n") + "`n"), $utf8NoBom)

$latest = Join-Path $LocalDir "latest.jsonl"
Copy-Item -LiteralPath $target -Destination $latest -Force

Write-Output "Anchor mirror done: $target ($($anchorLines.Count) lines), synced to $latest"
