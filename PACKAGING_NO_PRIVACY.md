# 动态机器人脱敏打包技术文档（Windows）

## 1. 目标

将项目打包为可交付压缩包，同时确保不包含以下隐私/敏感信息：

- 账号凭据：`ai_api_key`、`bilibili_cookie`、`live_danmaku_cookie`、任何 token/key/cookie
- 登录态目录：浏览器或会话目录
- 运行数据：聊天记录、音频日志、数据库、失败页面抓取
- 本机环境痕迹：临时目录、缓存、调试输出

本方案使用“白名单复制 + 脱敏配置模板”原则，避免误带隐私文件。

## 2. 打包范围（白名单）

建议仅包含以下内容：

- `src/`
- `README.md`
- `PORTABLE.md`
- `config.example.yaml`
- `requirements.txt`
- `requirements.tieba.txt`
- `requirements.full.txt`
- `run.bat`
- `build_portable_package.ps1`

可选（按需）：

- `window_dump.xml`（仅在你确认不含敏感信息时）
- `window_dump_live.xml`（仅在你确认不含敏感信息时）

## 3. 必须排除项

以下内容严禁打包：

- `config.yaml`
- `state.db`
- `playwright_profile/`
- `tieba_session/`
- `.playwright/`
- `.playwright_danmaku/`
- `release/`
- `chat_record_*.txt`
- `chat_dump*.txt`
- `live_audio_log.txt`
- `live_audio_archive/`
- `tieba_post_failed_*.html`
- `*.log`
- `*.db`
- `*.sqlite*`
- 任何包含 `cookie`、`token`、`key` 的临时导出文件

## 4. 脱敏打包步骤

### 4.1 创建打包暂存目录

```powershell
$ErrorActionPreference = 'Stop'
$ProjectRoot = Get-Location
$Timestamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$ReleaseRoot = Join-Path $ProjectRoot 'release'
$StageDir = Join-Path $ReleaseRoot ("dynamic-bot-sanitized-" + $Timestamp)
$ZipPath = $StageDir + '.zip'

New-Item -ItemType Directory -Path $ReleaseRoot -Force | Out-Null
New-Item -ItemType Directory -Path $StageDir -Force | Out-Null
```

### 4.2 仅复制白名单文件

```powershell
$IncludeItems = @(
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

foreach ($item in $IncludeItems) {
  $from = Join-Path $ProjectRoot $item
  if (Test-Path $from) {
    Copy-Item -Path $from -Destination $StageDir -Recurse -Force
  }
}
```

### 4.3 生成可发布配置（不带敏感信息）

```powershell
Copy-Item (Join-Path $ProjectRoot 'config.example.yaml') (Join-Path $StageDir 'config.yaml') -Force
```

说明：发布包中使用示例配置，接收方自行填写，不传递你的真实配置。

### 4.4 打包为 zip

```powershell
if (Test-Path $ZipPath) { Remove-Item $ZipPath -Force }
Compress-Archive -Path (Join-Path $StageDir '*') -DestinationPath $ZipPath -Force
Write-Host "Sanitized package created: $ZipPath"
```

## 5. 打包后安全校验（必须执行）

### 5.1 搜索高风险关键字

```powershell
$SensitivePatterns = @(
  'ai_api_key',
  'bilibili_cookie',
  'live_danmaku_cookie',
  'SESSDATA',
  'bili_jct',
  'Authorization:',
  'token',
  'password'
)

foreach ($p in $SensitivePatterns) {
  Write-Host "==== scan: $p ===="
  Select-String -Path (Join-Path $StageDir '*') -Pattern $p -SimpleMatch -Recurse -ErrorAction SilentlyContinue
}
```

结果要求：无命中（示例文档里的字段名说明除外）。

### 5.2 检查是否误带会话/数据库/日志

```powershell
Get-ChildItem $StageDir -Recurse -Force |
  Where-Object {
    $_.PSIsContainer -and $_.Name -match 'playwright|session|release|archive'
    -or $_.Name -match '\.(db|sqlite|log)$'
    -or $_.Name -like 'chat_record_*'
    -or $_.Name -like 'chat_dump*'
  } |
  Select-Object FullName
```

结果要求：无敏感目录与敏感文件。

## 6. 交付说明模板

给接收方的说明建议：

1. 解压后先编辑 `config.yaml`（由 `config.example.yaml` 复制而来）。
2. 自行填写 API Key、B 站 Cookie、贴吧登录态。
3. 首次按 `README.md` 执行环境初始化。

## 7. 常见误区

- 误区 1：直接复制整个项目目录后压缩。  
  风险：极易包含 `config.yaml`、数据库、聊天记录和登录态。

- 误区 2：复用现有发布目录二次压缩。  
  风险：历史版本可能残留真实配置与会话文件。

- 误区 3：认为删除 `config.yaml` 就足够。  
  风险：`state.db`、会话目录、日志同样可能泄露隐私。

## 8. 建议的长期措施

- 将脱敏打包流程固化为单独脚本，例如 `build_portable_package_sanitized.ps1`。
- 在 CI/CD 中增加敏感词扫描步骤。
- 所有外发包统一通过白名单构建，不允许黑名单“删减式”打包。
