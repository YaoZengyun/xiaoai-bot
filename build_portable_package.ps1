$ErrorActionPreference = 'Stop'

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

$timestamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$releaseRoot = Join-Path $ProjectRoot 'release'
$stageDir = Join-Path $releaseRoot "dynamic-bot-portable-$timestamp"
$zipPath = "$stageDir.zip"

if (-not (Test-Path $releaseRoot)) {
    New-Item -ItemType Directory -Path $releaseRoot | Out-Null
}
New-Item -ItemType Directory -Path $stageDir | Out-Null

$includeItems = @(
    'src',
    'README.md',
    'PORTABLE.md',
    'config.example.yaml',
    'requirements.txt',
    'requirements.tieba.txt',
    'requirements.full.txt',
    'run.bat',
    'build_portable_package.ps1'
)

foreach ($item in $includeItems) {
    $from = Join-Path $ProjectRoot $item
    if (Test-Path $from) {
        Copy-Item -Path $from -Destination $stageDir -Recurse -Force
    }
}

$configPath = Join-Path $ProjectRoot 'config.yaml'
if (Test-Path $configPath) {
    Copy-Item -Path $configPath -Destination $stageDir -Force
} else {
    Copy-Item -Path (Join-Path $ProjectRoot 'config.example.yaml') -Destination (Join-Path $stageDir 'config.yaml') -Force
}

$stateDb = Join-Path $ProjectRoot 'state.db'
if (Test-Path $stateDb) {
    Copy-Item -Path $stateDb -Destination $stageDir -Force
}

$playwrightDir = Join-Path $ProjectRoot '.playwright'
if (Test-Path $playwrightDir) {
    Copy-Item -Path $playwrightDir -Destination (Join-Path $stageDir '.playwright') -Recurse -Force
}

if (Test-Path $zipPath) {
    Remove-Item -Path $zipPath -Force
}
Compress-Archive -Path (Join-Path $stageDir '*') -DestinationPath $zipPath -Force

Write-Host "Portable package created: $zipPath"
