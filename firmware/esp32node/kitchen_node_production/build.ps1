$ErrorActionPreference = "Stop"

$CliCommand = Get-Command arduino-cli -ErrorAction SilentlyContinue
$Cli = if ($env:ARDUINO_CLI) {
    $env:ARDUINO_CLI
} elseif ($CliCommand) {
    $CliCommand.Source
} else {
    "D:\liulan1\tools\arduino-cli\arduino-cli.exe"
}
$DefaultConfig = "D:\liulan1\tools\arduino-cli\config\arduino-cli.yaml"
$Config = if ($env:ARDUINO_CONFIG) {
    $env:ARDUINO_CONFIG
} elseif (Test-Path $DefaultConfig) {
    $DefaultConfig
} else {
    throw "Arduino CLI config not found; set `$env:ARDUINO_CONFIG"
}
$DefaultTmp = "D:\liulan1\tools\arduino-cli\config\tmp"
$Tmp = if ($env:ARDUINO_TMP) {
    $env:ARDUINO_TMP
} elseif (Test-Path $DefaultTmp) {
    $DefaultTmp
} else {
    [System.IO.Path]::GetTempPath()
}
$BuildPath = Join-Path $PSScriptRoot ".build"

if (-not (Test-Path $Cli)) {
    throw "Arduino CLI not found: $Cli"
}
New-Item -ItemType Directory -Force -Path $Tmp | Out-Null
$env:TMP = $Tmp
$env:TEMP = $Tmp

if (-not (Test-Path $Config)) {
    throw "Arduino CLI config not found: $Config"
}
$cores = & $Cli --config-file $Config core list
if ($LASTEXITCODE -ne 0 -or ($cores -join "`n") -notmatch "(?m)^esp32:esp32\s+2\.0\.17(?:\s|$)") {
    throw "ESP32 core 2.0.17 is required"
}

$RequiredLibraries = [ordered]@{
    "DallasTemperature" = "4.0.6"
    "HX711" = "0.6.6"
    "MFRC522" = "1.4.12"
    "OneWire" = "2.3.8"
    "PubSubClient" = "2.8"
}
$libraries = & $Cli --config-file $Config lib list
if ($LASTEXITCODE -ne 0) {
    throw "Unable to list Arduino libraries"
}
$libraryText = $libraries -join "`n"
foreach ($name in $RequiredLibraries.Keys) {
    $version = $RequiredLibraries[$name]
    $pattern = "(?m)^" + [regex]::Escape($name) + "\s+" + [regex]::Escape($version) + "(?:\s|$)"
    if ($libraryText -notmatch $pattern) {
        throw "Required Arduino library not installed: $name $version"
    }
}

& $Cli --config-file $Config compile `
    --fqbn "esp32:esp32:esp32s3" `
    --build-path $BuildPath `
    --clean `
    $PSScriptRoot
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

Write-Output "Firmware: $BuildPath\kitchen_node_production.ino.bin"
