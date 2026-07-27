# 动态机器人（B站动态 → 贴吧发帖/聊天频道发送）

> 说明：本项目仅用于你自己的账号、在遵守哔哩哔哩与百度贴吧的服务条款/社区规范前提下使用。
> - 抓取部分优先使用公开可访问的接口；接口可能变动。
> - 贴吧部分使用 Playwright 自动化浏览器：首次需要你手动登录（可能含验证码），项目不会也不能帮你绕过验证。

## 功能

- 抓取指定 B 站 UID 的最新动态（文本/链接/时间）
- 本地去重（SQLite）防止重复发帖
- 将新动态自动发到指定贴吧（发新帖）
- 使用模拟器 + 贴吧 App 将新动态发送到聊天频道（`tieba_chat` 模式）
- 支持通过 QQ OneBot（NapCat/go-cqhttp）发送到 QQ 群/私聊（`delivery_platform: qq_onebot`）
- QQ 模式下支持 `chat-smoke`、`chat-export`、`chat-record-daemon`、AI 自动回复
- 视频动态会尽量提取并附带视频标题
- 可选直播开播推送（仅在检测到离线 -> 开播时推送一次）
- 可选直播音频转写与总结（录制直播音频分段并注入 AI 上下文）

## 快速开始（Windows PowerShell）

1) 创建/选择 Python 环境（建议 venv）

2) 安装依赖（推荐分阶段，先快跑）

```powershell
pip install -r requirements.txt
```

如果你在国内网络环境，建议加镜像（显著提速）：

```powershell
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

3) 仅在需要“贴吧自动化发送”时，再安装扩展依赖

```powershell
pip install -r requirements.tieba.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

如果你要启用直播音频转写与总结，还需要安装完整依赖：

```powershell
pip install -r requirements.full.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

并确保系统里有 `ffmpeg` 可执行文件。

如果你使用 `tieba_post`（网页发帖）模式，还需要：

```powershell
python -m playwright install chromium
```

4) 配置

复制配置样例并修改：

```powershell
Copy-Item .\config.example.yaml .\config.yaml
```

如果要迁移到 QQ（OneBot）发送，请至少设置：

- `delivery_platform: "qq_onebot"`
- `qq_onebot_url: "http://127.0.0.1:3000"`（按你的 OneBot 服务实际地址修改）
- `qq_group_id` 或 `qq_user_id`（至少一个）

5) 初始化贴吧登录会话（会弹出浏览器）

```powershell
python -m src.main init-tieba-session --config .\config.yaml
```

如果使用 QQ OneBot 模式，此步骤可跳过。

6) 运行一次（抓取并发帖）

```powershell
python -m src.main run-once --config .\config.yaml
```

7) 定时运行（每 N 秒轮询）

```powershell
python -m src.main run-daemon --config .\config.yaml --interval 120
```

## 图形界面（GUI）

如果你希望用按钮操作，不走命令行，可以直接启动 GUI：

```powershell
python -m src.gui
```

GUI 支持：

- 选择配置文件（`config.yaml`）
- 一键 `run-once`
- 启动/停止 `run-daemon`
- 一键 `chat-smoke`
- 实时查看运行日志

## 你需要提供的信息

- `bilibili_uid`: 目标 B 站账号 UID
- `tieba_name`: 贴吧名称（吧名）
- `tieba_title_template`: 发帖标题模板

可选直播推送配置：

- `enable_live_push`: 是否开启直播推送（默认开启）
- `live_push_template`: 开播消息模板，支持 `{author}` `{title}` `{room_url}` `{uid}` `{room_id}` `{time}` `{time_only}`

直播音频总结配置：

- `enable_live_audio_summary`: 是否开启直播音频转写
- `live_audio_whisper_model`: Whisper 模型名，默认 `base`
- `live_audio_segment_sec`: 每段录制秒数
- `ai_live_audio_trigger_keywords`: 哪些提问会触发把直播转写上下文注入给 AI

## 备注

- 自动化发帖受页面结构、风控、登录状态影响；如果贴吧页面改版，可能需要调整选择器。

## 跨机解压即运行（Windows）

如果你要把项目拷到另一台主机，推荐使用仓库根目录的脚本：

1) 直接双击 `run.bat`

`run.bat` 会自动完成：

- 创建 `.venv`（若不存在）
- 安装 `requirements.full.txt` 全量依赖
- 生成 `config.yaml`（若不存在）
- 在 `tieba_post` 模式下自动执行 `playwright install chromium`
- 启动主程序 `python -m src.gui`

2) 需要打包发布时，执行：

```powershell
powershell -ExecutionPolicy Bypass -File .\build_portable_package.ps1
```

脚本会在 `release/` 下生成可分发目录和 zip（包含源码、配置、启动脚本与说明文档）。

详细说明见 `PORTABLE.md`。

## 模拟器聊天频道模式（tieba_chat）

1) 安装 Android 模拟器（Android Studio Emulator / 雷电 / 夜神 / MuMu 均可）
2) 在模拟器里安装并登录百度贴吧 App
3) 安装 Appium Server（Node.js 环境）

```powershell
npm install -g appium
appium driver install uiautomator2
appium
```

4) 配置 `config.yaml`

- `tieba_delivery_mode: "tieba_chat"`
- `tieba_name`: 目标吧名
- `tieba_channel`: 目标聊天频道名
- `appium_server_url`: 默认 `http://127.0.0.1:4723`

5) 连通性测试（会发送一条测试消息）

```powershell
python -m src.main --config .\config.yaml chat-smoke --message "连通性测试"
```

说明：`chat-smoke` 会自动按 `delivery_platform` 走贴吧或 QQ。

QQ 模式下，聊天导出/持续记录/AI 监听依赖 OneBot 提供历史消息接口（如 `get_group_msg_history`）。

6) 正式同步

```powershell
python -m src.main --config .\config.yaml run-once
python -m src.main --config .\config.yaml run-daemon --interval 120
```

注意：频道页 UI 可能变化，若自动导航失败，请先在模拟器里手动进入目标吧聊天频道，再执行命令。

常见报错排查：

- `Could not find a connected Android device`：模拟器未启动或未开启 ADB，执行 `adb devices` 应该能看到设备。
- `Neither ANDROID_HOME nor ANDROID_SDK_ROOT`：未配置 Android SDK 环境变量，重开终端后再启动 Appium。
