# 动态机器人项目技术说明文档

## 1. 项目定位

`动态机器人` 是一个面向 B 站与贴吧联动的自动化系统，核心目标是：

- 轮询指定 B 站用户动态并投递到贴吧（网页发帖或聊天频道）
- 跟踪直播状态（开播/下播）并推送消息
- 采集直播音频并进行转写，用于 AI 问答上下文
- 根据直播转写在合适时机自动发送直播弹幕（API 优先，浏览器兜底）
- 提供 GUI 控制台与 CLI 两种运行方式

## 2. 总体架构

项目采用“配置驱动 + 多链路投递 + 本地持久化去重”架构：

- 配置层：`src/config.py`
- 业务编排层：`src/main.py`
- 抓取层：`src/bili_fetcher.py`、`src/live_fetcher.py`、`src/danmakus_fetcher.py`
- 投递层：`src/tieba_poster.py`（网页）、`src/tieba_chat_sender.py`（Appium）
- 音频与弹幕层：`src/live_audio.py`、`src/live_danmaku_sender.py`
- 存储层：`src/storage.py`（SQLite）
- 交互层：`src/gui.py`

## 3. 核心模块说明

### 3.1 配置模块（`src/config.py`）

- 使用 Pydantic 定义 `AppConfig`
- 统一管理 AI、直播、推送、Appium、Playwright 等参数
- `load_config` 负责 YAML 解析与模型校验
- 当前实现中，`live_danmaku_ai_prompt` 在加载后与 `ai_system_prompt` 对齐

### 3.2 主流程模块（`src/main.py`）

- 提供命令入口：`run-once`、`run-daemon`、`init-tieba-session`、`chat-smoke` 等
- 负责调度抓取、生成内容、发送投递、落库去重
- AI 请求使用复用的全局 `requests.Session` 连接池，减少重复建连
- 支持 `web/chat/both` 多投递目标，并按 side 记录发送状态

### 3.3 存储模块（`src/storage.py`）

本地 SQLite（WAL）用于幂等与状态恢复，关键表包括：

- `posted_dynamics`：动态去重
- `delivery_status`：web/chat 双侧送达状态
- `live_status`：直播在线状态
- `live_session_stats`：直播场次指标
- `live_audio_segments`：音频转写片段（含可选 `file_path`）
- `replied_chat_messages`：聊天回复去重
- `fan_stats_hourly`：粉丝快照
- `daily_schedule_posts`：日程帖发布状态
- `live_danmaku_events`：自动弹幕发送事件去重

### 3.4 直播音频模块（`src/live_audio.py`）

- 通过 B 站直播接口获取播放地址
- 使用 `ffmpeg` 拉流并按时间片录制
- 使用 `faster-whisper` 进行离线转写
- 按日期归档音频分片（可配置）
- 通过 `segment_callback` 将转写推送给自动弹幕链路
- 已处理直播间切换场景：房间 URL 变化时自动重启 worker

### 3.5 自动弹幕模块（`src/live_danmaku_sender.py`）

- 队列 + 后台线程消费直播转写
- 发送策略：
  - 优先 HTTP API（`https://api.live.bilibili.com/msg/send`）
  - 失败时回退 Playwright 页面操作
- 去重策略：`uid + transcript_hash` 唯一约束
- 频控策略：`live_danmaku_min_interval_sec`
- 文本生成策略：
  - AI 生成（可开关）
  - 规则兜底（关键词/问句/长度）

### 3.6 GUI 模块（`src/gui.py`）

- 一键启动/停止守护进程
- 运行日志可视化
- AI 直聊窗口
- AI 弹幕记录窗口
- 直播音频监控控制
- 支持保存关键开关项到配置

## 4. 关键业务数据流

### 4.1 动态同步流

1. 拉取目标 UID 动态
2. 与 `posted_dynamics` 比对去重
3. 渲染标题与正文模板
4. 按投递模式发送到 web/chat
5. 写入发送结果与时间戳

### 4.2 直播状态流

1. 批量查询 UID 直播状态
2. 判断离线->开播、开播->下播状态变化
3. 生成并发送推送文案
4. 落库直播状态与场次指标

### 4.3 音频转写与 AI 问答流

1. 拉流录音分片
2. Whisper 转写
3. 入库 `live_audio_segments`
4. 命中触发词时向 AI 注入最近转写上下文

### 4.4 自动弹幕流

1. 监听音频转写片段
2. 生成候选弹幕文本（AI/规则）
3. 频控与去重检查
4. API 发送（含 `csrf`、`rnd`）
5. 回退浏览器发送（必要时）

## 5. 运行与部署

### 5.1 依赖

- Python 3.10+
- 主要依赖：`requests`、`PyYAML`、`pydantic`、`playwright`
- 扩展依赖：
  - `faster-whisper`（直播音频）
  - `ffmpeg`（音频拉流）
  - Appium + adb（贴吧聊天频道投递）

### 5.2 启动方式

- GUI：`python -m src.gui`
- 单次：`python -m src.main run-once --config config.yaml`
- 守护：`python -m src.main run-daemon --config config.yaml --interval 120`

## 6. 配置与安全

### 6.1 高敏字段

以下字段涉及隐私或凭据，禁止外发：

- `ai_api_key`
- `ai_api_key_presets`
- `ai_api_url_key_map`
- `bilibili_cookie`
- `live_danmaku_cookie`

### 6.2 高风险目录/文件

- 会话目录：`.playwright*`、`playwright_profile`、`tieba_session`
- 数据文件：`state.db`、`*.sqlite*`
- 日志与记录：`chat_record_*`、`chat_dump*`、`live_audio_log.txt`

## 7. 故障排查建议

- YAML 解析失败：优先检查 `config.yaml` 缩进、引号、多行字符串
- API 发送弹幕失败：检查 `SESSDATA`、`bili_jct`、`rnd` 参数、Referer
- Appium 连通失败：确认 4723 端口与设备 `adb devices`
- 音频转写慢：上调 `ai_live_metric_timeout_sec` 并优化 Whisper 模型档位

## 8. 版本交付建议

- 代码包与运行数据包分离
- 统一使用“脱敏打包脚本”生成外发包
- 交付前执行敏感词扫描与目录审计
- 对外文档使用 `config.example.yaml`，避免真实配置泄露
