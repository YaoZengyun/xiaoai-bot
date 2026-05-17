# 跨机解压即运行指南（Windows）

## 1. 解压
将发布包解压到任意目录（例如 `D:\dynamic-bot`）。

## 2. 一键启动
双击 `run.bat`。

`run.bat` 会自动完成：
- 检测 Python 3
- 创建 `.venv` 虚拟环境
- 安装全部依赖（含贴吧自动化依赖）
- 生成 `config.yaml`（若不存在）
- 启动主程序（`python -m src.gui`）

## 3. 首次必做配置
编辑 `config.yaml`，至少填写：
- `bilibili_uid` 或 `bilibili_uids`
- `tieba_name`
- 根据场景配置 `tieba_delivery_mode`

## 4. 外部工具说明
若使用 `tieba_chat`（模拟器聊天频道），目标主机还需要：
- adb（建议加入 PATH）
- Appium Server（并安装 uiautomator2 驱动）
- Android 模拟器 + 贴吧 App 已登录

若使用 `tieba_post`（网页发帖），首次需要本机浏览器登录态初始化。

## 5. 常见问题
- 提示找不到 Python：安装 Python 3.10+ 后重试。
- `adb` 或 `appium` 未找到：只影响 `tieba_chat` 模式。
- GUI 启动失败：脚本会自动回退到 `run-daemon` CLI。
