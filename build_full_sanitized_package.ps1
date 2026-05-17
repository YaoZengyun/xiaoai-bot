$ErrorActionPreference = 'Stop'

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

$timestamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$releaseRoot = Join-Path $ProjectRoot 'release'
$stageDir = Join-Path $releaseRoot "dynamic-bot-full-sanitized-$timestamp"
$zipPath = "$stageDir.zip"

$excludedDirs = @(
    '.git',
    '.venv',
    'release',
    '__pycache__',
    '.playwright',
    '.playwright_danmaku',
    'playwright_profile',
    'tieba_session',
    'live_audio_archive'
)

$excludedFilePatterns = @(
    'config.yaml',
    '*.db',
    '*.sqlite*',
    '*.log',
    '*.pyc',
    'chat_record_*.txt',
    'chat_dump*.txt',
    'live_audio_log.txt',
    'tieba_post_failed_*.html'
)

function Test-IsExcludedDir([string]$relativePath) {
    $norm = $relativePath.Replace('/', '\')
    foreach ($dir in $excludedDirs) {
        if ($norm -eq $dir -or $norm.StartsWith("$dir\")) {
            return $true
        }
    }
    return $false
}

function Test-IsExcludedFile([string]$fileName) {
    foreach ($pattern in $excludedFilePatterns) {
        if ($fileName -like $pattern) {
            return $true
        }
    }
    return $false
}

function Ensure-ParentDir([string]$path) {
    $parent = Split-Path -Parent $path
    if (-not (Test-Path $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
}

function New-SanitizedConfig([string]$srcPath, [string]$dstPath) {
    if (-not (Test-Path $srcPath)) {
        return
    }

    $raw = Get-Content -Path $srcPath -Raw -Encoding UTF8
    $lines = $raw -split "`r?`n"
    $out = New-Object System.Collections.Generic.List[string]

    $skipPresetList = $false
    $skipUrlMap = $false

    foreach ($line in $lines) {
        if ($skipPresetList) {
            if ($line -match '^\s*-\s+') {
                continue
            }
            $skipPresetList = $false
        }

        if ($skipUrlMap) {
            if ($line -match '^\s+' -or $line.Trim() -eq '') {
                continue
            }
            $skipUrlMap = $false
        }

        if ($line -match '^ai_api_key\s*:') {
            $out.Add("ai_api_key: ''")
            continue
        }

        if ($line -match '^bilibili_cookie\s*:') {
            $out.Add("bilibili_cookie: ''")
            continue
        }

        if ($line -match '^live_danmaku_cookie\s*:') {
            $out.Add("live_danmaku_cookie: ''")
            continue
        }

        if ($line -match '^ai_api_key_presets\s*:') {
            $out.Add('ai_api_key_presets: []')
            $skipPresetList = $true
            continue
        }

        if ($line -match '^ai_api_url_key_map\s*:') {
            $out.Add('ai_api_url_key_map: {}')
            $skipUrlMap = $true
            continue
        }

        $out.Add($line)
    }

    $content = ($out -join "`r`n")
    Ensure-ParentDir $dstPath
    Set-Content -Path $dstPath -Value $content -Encoding UTF8
}

if (-not (Test-Path $releaseRoot)) {
    New-Item -ItemType Directory -Path $releaseRoot | Out-Null
}
New-Item -ItemType Directory -Path $stageDir | Out-Null

$allFiles = Get-ChildItem -Path $ProjectRoot -Recurse -Force -File

foreach ($file in $allFiles) {
    $full = $file.FullName
    if ($full.StartsWith($stageDir)) {
        continue
    }

    $relative = $full.Substring($ProjectRoot.Length).TrimStart('\')
    $parentRelative = Split-Path -Path $relative -Parent

    if ($parentRelative -and (Test-IsExcludedDir $parentRelative)) {
        continue
    }

    if (Test-IsExcludedFile $file.Name) {
        continue
    }

    $dest = Join-Path $stageDir $relative
    Ensure-ParentDir $dest
    Copy-Item -Path $full -Destination $dest -Force
}

# place release config.yaml from example template only (strongest privacy guarantee)
$srcConfig = Join-Path $ProjectRoot 'config.yaml'
$srcExample = Join-Path $ProjectRoot 'config.example.yaml'
$dstConfig = Join-Path $stageDir 'config.yaml'
if (Test-Path $srcExample) {
    Copy-Item -Path $srcExample -Destination $dstConfig -Force
} elseif (Test-Path $srcConfig) {
    New-SanitizedConfig -srcPath $srcConfig -dstPath $dstConfig
}

# include tech docs
foreach ($doc in @('TECHNICAL_OVERVIEW.md', 'PACKAGING_NO_PRIVACY.md')) {
    $srcDoc = Join-Path $ProjectRoot $doc
    if (Test-Path $srcDoc) {
        Copy-Item -Path $srcDoc -Destination (Join-Path $stageDir $doc) -Force
    }
}

if (Test-Path $zipPath) {
    Remove-Item -Path $zipPath -Force
}
Compress-Archive -Path (Join-Path $stageDir '*') -DestinationPath $zipPath -Force

# lightweight sensitive scan on stage dir
$sensitive = @('SESSDATA', 'bili_jct', 'live_danmaku_cookie:', 'bilibili_cookie:', 'ai_api_key:')
Write-Host "==== Sanitized package scan ===="
foreach ($p in $sensitive) {
    $hits = Get-ChildItem -Path $stageDir -Recurse -File -ErrorAction SilentlyContinue |
        Select-String -Pattern $p -SimpleMatch -ErrorAction SilentlyContinue
    if ($hits) {
        Write-Host "[scan] pattern '$p' hits: $($hits.Count)"
    } else {
        Write-Host "[scan] pattern '$p' hits: 0"
    }
}

Write-Host "Sanitized full package created: $zipPath"
