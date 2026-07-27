from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, Field


class AppConfig(BaseModel):
    bilibili_uid: Optional[int] = None
    bilibili_uids: List[int] = Field(default_factory=list)
    bilibili_cookie: Optional[str] = None

    delivery_platform: str = "qq_onebot"

    tieba_name: str = ""
    tieba_channel: Optional[str] = None
    tieba_delivery_mode: str = "tieba_post"
    tieba_title_template: str = "B站动态同步 {date}"
    tieba_body_template: str = "作者：{author}\n时间点：{time_only}\n\n{text}"
    enable_daily_schedule_post: bool = True
    daily_schedule_title_template: str = "{date} 直播日程表"
    daily_schedule_ai_prompt: str = (
        "请基于给定的今日直播日程，写一篇适合贴吧发帖的日程介绍。"
        "要求：中文、结构清晰、语气友好，包含时间点与成员，并在结尾给出互动引导。"
    )
    daily_schedule_max_items: int = Field(default=8, ge=1, le=20)
    enable_live_push: bool = True
    live_push_on_first_seen_live: bool = True
    live_push_template: str = "作者：{author}\n时间点：{time_only}\n\n开播了：{title}"
    enable_live_offline_push: bool = True
    live_offline_push_template: str = (
        "作者：{author}\n时间点：{time_only}\n\n下播了：{title}"
        "\n本场开播：{live_start_time}"
        "\n最高同接：{peak_online}"
        "\n营收贡献值峰值(前50榜score)：{peak_contrib_score}"
        "\n营收贡献累计总和(本场增量)：{total_contrib_increase}"
    )

    enable_dynamic_polling: bool = True
    # 是否仅推送启动之后的动态（首次运行建立基线，避免补发旧动态）
    enable_dynamic_startup_baseline: bool = True
    enable_dynamic_card_image: bool = True  # QQ模式：为动态生成分享截图

    enable_ai_reply: bool = False
    ai_trigger_prefix: str = "QM"
    ai_api_url: str = "https://api.deepseek.com/chat/completions"
    ai_api_key: Optional[str] = None
    ai_model: str = "deepseek-chat"
    ai_system_prompt: str = "你是贴吧群聊助手，请用简洁、友好的中文回复。"
    ai_short_memory_enabled: bool = True
    ai_short_memory_turns: int = 8
    ai_echo_repeat_enabled: bool = True
    ai_echo_repeat_min_count: int = 3
    ai_send_interval_enabled: bool = False
    ai_send_interval_sec: float = 0.0
    ai_ui_fallback_every_n: int = 3
    ai_echo_repeat_check_interval_sec: float = 2.5
    ai_schedule_trigger_keywords: List[str] = Field(
        default_factory=lambda: ["日程", "日程表", "开播安排", "直播时间", "今天谁播", "今晚谁播"]
    )
    ai_live_metric_trigger_keywords: List[str] = Field(
        default_factory=lambda: ["同接", "应收", "收益", "营收", "这场直播", "上一场直播"]
    )
    ai_sensitive_words: List[str] = Field(default_factory=list)
    ai_ignore_senders: List[str] = Field(default_factory=list)
    ai_temperature: float = 0.7
    ai_max_tokens: int = 200
    ai_poll_interval_sec: int = 1
    ai_http_timeout_sec: int = 25
    ai_http_retries: int = 5
    ai_worker_timeout_sec: int = 10
    ai_worker_retries: int = 1
    ai_web_search_enabled: bool = True
    ai_web_search_timeout_sec: int = 12
    ai_web_search_max_results: int = 3
    ai_web_search_proxy: Optional[str] = None
    ai_web_decide_timeout_sec: int = 10
    ai_schedule_urls: List[str] = Field(
        default_factory=lambda: [
            "https://asoulcalendar.com/api/lives",
            "https://asoulcalendar.com/latest",
            "https://asoulcalendar.com/calendar",
            "https://asoulcalendar.com/",
        ]
    )
    ai_schedule_proxy: Optional[str] = None
    ai_schedule_timeout_sec: int = 15
    ai_fans_enabled: bool = True
    ai_fans_interval_sec: int = 3600
    ai_fans_exclude_uids: List[int] = Field(default_factory=list)
    ai_fans_exclude_names: List[str] = Field(default_factory=lambda: ["青羽"])
    ai_fans_uid_aliases: Dict[str, str] = Field(default_factory=dict)
    ai_fans_timeout_sec: int = 12
    ai_live_metric_timeout_sec: int = 15
    ai_live_metric_retries: int = 2

    playwright_user_data_dir: str = ".playwright"
    playwright_channel: Optional[str] = None

    appium_server_url: str = "http://127.0.0.1:4723"
    android_device_name: Optional[str] = "Android Emulator"
    android_platform_version: Optional[str] = None
    android_udid: Optional[str] = None
    android_adb_path: Optional[str] = None
    android_send_tap_x: Optional[int] = None
    android_send_tap_y: Optional[int] = None
    android_send_tap_rx: Optional[float] = None
    android_send_tap_ry: Optional[float] = None
    tieba_app_package: str = "com.baidu.tieba"
    tieba_app_activity: str = "com.baidu.tieba.tblauncher.MainTabActivity"

    qq_onebot_url: str = "http://127.0.0.1:3000"
    qq_onebot_access_token: Optional[str] = None
    qq_group_id: Optional[int] = None
    qq_user_id: Optional[int] = None
    qq_http_timeout_sec: int = 10
    qq_max_chunk_chars: int = Field(default=300, ge=0, le=5000)

    sqlite_path: str = "state.db"

    fetch_limit: int = Field(default=20, ge=1, le=50)
    max_posts_per_run: int = Field(default=1, ge=1, le=20)


def load_config(path: str | Path) -> AppConfig:
    config_path = Path(path)
    data: dict[str, Any] = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    cfg = AppConfig.model_validate(data)

    # 兼容旧配置：DeepSeek 的根域名需要补全到 chat/completions。
    api_url = str(getattr(cfg, "ai_api_url", "") or "").strip()
    if api_url:
        parsed = urlparse(api_url)
        if parsed.netloc.endswith("deepseek.com") and parsed.path in {"", "/"}:
            cfg = cfg.model_copy(update={"ai_api_url": api_url.rstrip("/") + "/chat/completions"})

    return cfg


def get_target_uids(cfg: AppConfig) -> List[int]:
    uids = [int(x) for x in cfg.bilibili_uids if int(x) > 0]
    if cfg.bilibili_uid and int(cfg.bilibili_uid) > 0:
        uids.append(int(cfg.bilibili_uid))

    # Preserve order while removing duplicates.
    seen: set[int] = set()
    unique: List[int] = []
    for uid in uids:
        if uid in seen:
            continue
        seen.add(uid)
        unique.append(uid)
    return unique
