from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from pydantic import BaseModel, Field


class AppConfig(BaseModel):
    bilibili_uid: Optional[int] = None
    bilibili_uids: List[int] = Field(default_factory=list)
    bilibili_cookie: Optional[str] = None

    tieba_name: str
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
    enable_topic_watch: bool = False
    topic_watch_urls: List[str] = Field(default_factory=list)
    topic_watch_level_threshold: int = 2
    topic_watch_max_alerts_per_run: int = 3
    topic_watch_alert_template: str = (
        "【话题巡查报警】\n"
        "话题：{topic_name}\n"
        "用户：{author} (uid={author_uid}, Lv{author_level})\n"
        "时间点：{time_only}\n"
        "{url}\n"
        "{text}"
    )

    enable_ai_reply: bool = False
    ai_trigger_prefix: str = "QM"
    ai_api_url: str = "https://api.deepseek.com/chat/completions"
    ai_api_urls: List[str] = Field(default_factory=list)
    ai_api_key: Optional[str] = None
    # Optional mapping of API URL -> API key. Example in YAML:
    # ai_api_url_key_map:
    #   https://tb.api.mkeai.com: sk-xxxxx
    ai_api_url_key_map: Dict[str, str] = Field(default_factory=dict)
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
    ai_favorability_enabled: bool = True
    ai_favorability_query_keyword: str = "小艾好感度"
    ai_favorability_min_score: int = -30
    ai_favorability_max_score: int = 30
    ai_favorability_max_senders: List[str] = Field(default_factory=lambda: ["青羽qmQAQ"])
    ai_favorability_base_delta: int = 1
    ai_favorability_positive_delta: int = 2
    ai_favorability_negative_delta: int = 2
    ai_favorability_min_delta: int = -5
    ai_favorability_max_delta: int = 5
    ai_favorability_positive_keywords: List[str] = Field(
        default_factory=lambda: [
            "谢谢",
            "感谢",
            "喜欢",
            "爱",
            "厉害",
            "牛",
            "赞",
            "可爱",
            "贴贴",
            "抱抱",
            "好棒",
            "支持",
            "辛苦了",
            "太强了",
            "太好了",
            "开心",
            "感动",
            "respect",
            "love",
            "nice",
        ]
    )
    ai_favorability_negative_keywords: List[str] = Field(
        default_factory=lambda: [
            "滚",
            "傻",
            "笨",
            "垃圾",
            "烦",
            "讨厌",
            "恶心",
            "闭嘴",
            "蠢",
            "废物",
            "爬",
            "脑残",
            "菜",
            "破防",
            "垃圾",
            "拉胯",
            "别吵",
            "无语",
            "举报",
            "hate",
            "trash",
        ]
    )
    ai_live_metric_trigger_keywords: List[str] = Field(
        default_factory=lambda: ["同接", "应收", "收益", "营收", "这场直播", "上一场直播"]
    )
    ai_live_audio_trigger_keywords: List[str] = Field(
        default_factory=lambda: ["直播内容", "在讲什么", "刚刚说了什么", "总结", "概括", "复盘"]
    )
    ai_sensitive_words: List[str] = Field(default_factory=list)
    ai_ignore_senders: List[str] = Field(default_factory=list)
    ai_temperature: float = 0.7
    ai_max_tokens: int = 200
    ai_poll_interval_sec: int = 1
    ai_http_timeout_sec: int = 30
    ai_http_retries: int = 5
    ai_worker_timeout_sec: int = 20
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

    enable_live_audio_summary: bool = False
    live_audio_segment_sec: int = 30
    live_audio_gap_sec: float = 2.0
    live_audio_ffmpeg_path: str = "ffmpeg"
    live_audio_whisper_model: str = "base"
    live_audio_whisper_device: str = "cpu"
    live_audio_whisper_compute_type: str = "int8"
    live_audio_whisper_language: str = "zh"
    live_audio_whisper_beam_size: int = 1
    live_audio_room_timeout_sec: int = 25
    live_audio_room_idle_sec: int = 15
    live_audio_retention_hours: int = 12
    live_audio_context_segments: int = 6
    live_audio_context_max_chars: int = 2000
    live_audio_log_path: str = "live_audio_log.txt"
    live_audio_archive_dir: str = "live_audio_archive"

    enable_live_danmaku_auto_send: bool = False
    live_danmaku_ai_enabled: bool = True
    live_danmaku_min_transcript_chars: int = 10
    live_danmaku_max_chars: int = 18
    live_danmaku_min_interval_sec: int = 90
    live_danmaku_ai_timeout_sec: int = 20
    live_danmaku_ai_retries: int = 1
    live_danmaku_ai_prompt: str = (
        "你是直播间弹幕助手。根据下面的直播音频转写，判断是否适合此时发送一条简短弹幕。"
        "只输出一条弹幕内容，或者在不适合发送时输出空字符串。"
        "要求：中文、自然、轻量、不刷屏、不提及 AI，不超过 18 个汉字或字符。"
    )

    playwright_user_data_dir: str = ".playwright"
    playwright_channel: Optional[str] = None
    # 专用于弹幕发送的长期登录 profile（优先于 playwright_user_data_dir）
    live_danmaku_user_data_dir: Optional[str] = ".playwright_danmaku"
    # Use HTTP API to send danmaku when possible (preferred for headless/background)
    live_danmaku_use_api: bool = True
    # B站登录 Cookie string (e.g. "SESSDATA=...; bili_jct=...; ...").
    # Prefer storing SESSDATA and bili_jct; keep secure.
    live_danmaku_cookie: Optional[str] = None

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
    # Maximum characters per single chat message when delivering to Tieba chat.
    # 如果发送长文本到聊天频道，会按此长度拆分为多条发送。
    tieba_chat_max_chunk_chars: int = 180
    tieba_chat_chunk_interval_sec: float = 0.8

    sqlite_path: str = "state.db"

    fetch_limit: int = Field(default=20, ge=1, le=50)
    max_posts_per_run: int = Field(default=1, ge=1, le=20)


def load_config(path: str | Path) -> AppConfig:
    config_path = Path(path)
    data: dict[str, Any] = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    cfg = AppConfig.model_validate(data)
    # Keep danmaku AI prompt consistent with the main AI system prompt
    try:
        cfg.live_danmaku_ai_prompt = cfg.ai_system_prompt
    except Exception:
        pass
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
