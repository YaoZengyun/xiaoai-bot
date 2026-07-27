from __future__ import annotations

import argparse
from collections import deque
from datetime import datetime, timedelta
import hashlib
import html
import json
import queue
import re
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional
from urllib.parse import quote_plus, urlparse

import requests
from requests.adapters import HTTPAdapter
from requests.exceptions import RequestException

from .bili_fetcher import BiliFetchError, fetch_latest_dynamics, fetch_user_follower_stat
from .config import get_target_uids, load_config
from .danmakus_fetcher import (
    DanmakusFetchError,
    fetch_danmakus_channels,
    fetch_danmakus_latest_live_metrics,
)
from .live_fetcher import BiliLiveFetchError, fetch_live_statuses
from .models import BiliDynamic
from .storage import StateStore
from .utils import fmt_date, fmt_time


_AI_HTTP_SESSION: requests.Session | None = None
_AI_HTTP_SESSION_LOCK = threading.Lock()
_STARTUP_DYNAMIC_BASELINE_MARKER = "__startup_dynamic_baseline__"


def _get_ai_http_session() -> requests.Session:
    global _AI_HTTP_SESSION
    with _AI_HTTP_SESSION_LOCK:
        if _AI_HTTP_SESSION is None:
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            _AI_HTTP_SESSION = session
    return _AI_HTTP_SESSION


def _needs_startup_dynamic_baseline(store: StateStore) -> bool:
    return not store.has_posted(_STARTUP_DYNAMIC_BASELINE_MARKER)


def _apply_startup_dynamic_baseline(store: StateStore, dynamics: list[BiliDynamic]) -> None:
    now_ts = int(time.time())
    for d in dynamics:
        store.mark_posted(d.dynamic_id, now_ts)
    store.mark_posted(_STARTUP_DYNAMIC_BASELINE_MARKER, now_ts)


def _normalize_ai_api_url(api_url: str) -> str:
    raw = str(api_url or "").strip()
    if not raw:
        return raw

    parsed = urlparse(raw)
    host = (parsed.netloc or "").lower()
    path = parsed.path or ""

    # 兼容把 DeepSeek 根域名写成接口地址的旧配置。
    if host.endswith("deepseek.com") and path in {"", "/"}:
        return raw.rstrip("/") + "/chat/completions"

    return raw


def _render_title(template: str, author: Optional[str], date: str, dynamic_id: str) -> str:
    return template.format(author=author or "", date=date, dynamic_id=dynamic_id)


def _render_body(
    template: str,
    text: str,
    url: str,
    time_str: str,
    time_only: str,
    dynamic_id: str,
    author: Optional[str],
) -> str:
    safe_text = (text or "").strip() or "（该动态未解析到文本，详见链接）"
    return template.format(
        text=safe_text,
        url=url,
        time=time_str,
        time_only=time_only,
        dynamic_id=dynamic_id,
        author=author or "",
    )


def _send_payload(
    cfg,
    title: str,
    body: str,
    image_paths: list[str] | None = None,
    image_urls: list[str] | None = None,
    dynamic_id: str | None = None,
    force_post: bool = False,
) -> None:
    platform = (str(getattr(cfg, "delivery_platform", "tieba") or "tieba").strip().lower())
    if platform in {"qq", "onebot", "qq_onebot", "napcat", "gocq", "go-cqhttp"}:
        from .qq_onebot_sender import send_qq_message

        msg = body
        # 动态分享卡片截图
        if dynamic_id and bool(getattr(cfg, "enable_dynamic_card_image", True)):
            try:
                from .dynamic_card import capture_dynamic_card
                card_path = capture_dynamic_card(dynamic_id, cookie=getattr(cfg, "bilibili_cookie", None))
                if card_path:
                    msg = f"{body}\n[CQ:image,file=file:///{card_path}]"
            except Exception as e:
                print(f"[card] 截图失败: {e}")
        # 拼接图片 CQ 码
        urls = [u for u in (image_urls or []) if u and str(u).strip()]
        if urls:
            cq_images = "".join(f"[CQ:image,file={u}]" for u in urls)
            msg = f"{msg}\n{cq_images}"

        send_qq_message(
            onebot_url=cfg.qq_onebot_url,
            message=msg,
            group_id=cfg.qq_group_id,
            user_id=cfg.qq_user_id,
            access_token=cfg.qq_onebot_access_token,
            timeout_sec=cfg.qq_http_timeout_sec,
        )
        return

    mode = (cfg.tieba_delivery_mode or "tieba_post").strip().lower()
    # 支持三种模式：
    # - "tieba_chat" -> 仅通过模拟器(Appium)发送聊天消息
    # - 其它（默认） -> 仅通过网页端发帖
    # - "both" 或 "sync" -> 同步到网页发帖与模拟器聊天，两端并行执行，单端失败不会阻塞另一端
    if (not force_post) and mode == "tieba_chat":
        from .tieba_chat_sender import send_chat_message

        send_chat_message(
            appium_server_url=cfg.appium_server_url,
            device_name=cfg.android_device_name,
            platform_version=cfg.android_platform_version,
            udid=cfg.android_udid,
            adb_path=cfg.android_adb_path,
            send_tap_x=cfg.android_send_tap_x,
            send_tap_y=cfg.android_send_tap_y,
            send_tap_rx=cfg.android_send_tap_rx,
            send_tap_ry=cfg.android_send_tap_ry,
            app_package=cfg.tieba_app_package,
            app_activity=cfg.tieba_app_activity,
            tieba_name=cfg.tieba_name,
            channel_name=cfg.tieba_channel,
            message=body,
        )
        return

    if mode in ("both", "sync"):
        # 并行调用两端，使用线程收集异常但不相互干扰
        errors: list[tuple[str, Exception]] = []

        def _web_post():
            try:
                from .tieba_poster import post_new_thread

                post_new_thread(
                    user_data_dir=cfg.playwright_user_data_dir,
                    tieba_name=cfg.tieba_name,
                    title=title,
                    body=body,
                    image_paths=list(image_paths or []),
                    channel=cfg.tieba_channel,
                    preferred_channel=cfg.playwright_channel,
                )
            except Exception as e:
                errors.append(("web", e))

        def _chat_send():
            try:
                from .tieba_chat_sender import send_chat_message

                send_chat_message(
                    appium_server_url=cfg.appium_server_url,
                    device_name=cfg.android_device_name,
                    platform_version=cfg.android_platform_version,
                    udid=cfg.android_udid,
                    adb_path=cfg.android_adb_path,
                    send_tap_x=cfg.android_send_tap_x,
                    send_tap_y=cfg.android_send_tap_y,
                    send_tap_rx=cfg.android_send_tap_rx,
                    send_tap_ry=cfg.android_send_tap_ry,
                    app_package=cfg.tieba_app_package,
                    app_activity=cfg.tieba_app_activity,
                    tieba_name=cfg.tieba_name,
                    channel_name=cfg.tieba_channel,
                    message=body,
                )
            except Exception as e:
                errors.append(("chat", e))

        th_web = threading.Thread(target=_web_post, daemon=True)
        th_chat = threading.Thread(target=_chat_send, daemon=True)
        th_web.start()
        th_chat.start()
        th_web.join(timeout=60)
        th_chat.join(timeout=60)

        if errors:
            # 报告但不抛出合并异常，保留部分成功的状态。
            msgs = ", ".join(f"{k}: {v}" for k, v in errors)
            raise RuntimeError(f"同步发帖出现错误：{msgs}")
        return

    # 默认：网页发帖
    from .tieba_poster import post_new_thread

    post_new_thread(
        user_data_dir=cfg.playwright_user_data_dir,
        tieba_name=cfg.tieba_name,
        title=title,
        body=body,
        image_paths=list(image_paths or []),
        channel=cfg.tieba_channel,
        preferred_channel=cfg.playwright_channel,
    )


def _download_dynamic_images(image_urls: list[str], max_images: int = 9) -> tuple[list[str], str | None]:
    urls = [str(x).strip() for x in list(image_urls or []) if str(x).strip()][: max(0, int(max_images))]
    if not urls:
        return ([], None)

    tmp_dir = tempfile.mkdtemp(prefix="dyn_imgs_")
    paths: list[str] = []
    session = requests.Session()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
        ),
        "Referer": "https://www.bilibili.com/",
    }

    for idx, url in enumerate(urls, start=1):
        try:
            resp = session.get(url, headers=headers, timeout=12)
            if resp.status_code != 200 or not resp.content:
                continue

            ctype = (resp.headers.get("content-type") or "").lower()
            suffix = ".jpg"
            if "png" in ctype:
                suffix = ".png"
            elif "jpeg" in ctype or "jpg" in ctype:
                suffix = ".jpg"
            elif "webp" in ctype:
                suffix = ".webp"
            else:
                path_suffix = Path(urlparse(url).path).suffix.lower()
                if path_suffix in {".jpg", ".jpeg", ".png", ".webp"}:
                    suffix = path_suffix

            p = Path(tmp_dir) / f"img_{idx:02d}{suffix}"
            p.write_bytes(resp.content)

            # 贴吧上传通常只接受 jpg/png，必要时把 webp 转成 jpg。
            if p.suffix.lower() == ".webp":
                try:
                    from PIL import Image  # type: ignore[import-not-found]

                    converted = Path(tmp_dir) / f"img_{idx:02d}.jpg"
                    with Image.open(p) as im:
                        rgb = im.convert("RGB")
                        rgb.save(converted, format="JPEG", quality=95)
                    p.unlink(missing_ok=True)
                    p = converted
                except Exception:
                    # 无法转换时跳过该图，避免上传报格式错误。
                    p.unlink(missing_ok=True)
                    continue

            paths.append(str(p))
        except Exception:
            continue

    return (paths, tmp_dir)


def _cleanup_temp_dir(path: str | None) -> None:
    if not path:
        return
    try:
        p = Path(path)
        if p.exists():
            for child in p.iterdir():
                try:
                    if child.is_file():
                        child.unlink()
                except Exception:
                    pass
            p.rmdir()
    except Exception:
        pass


def _build_today_schedule_lines(schedule_text: str, max_items: int) -> list[str]:
    lines = [x.strip() for x in (schedule_text or "").splitlines() if x.strip()]
    if not lines:
        return []
    picked = _filter_schedule_lines_by_prompt("今天 直播日程", lines)
    if not picked:
        return lines[: max(1, int(max_items))]
    return picked[: max(1, int(max_items))]


def _try_post_daily_schedule_on_startup(cfg, store: StateStore) -> None:
    if not bool(getattr(cfg, "enable_daily_schedule_post", True)):
        return

    today = datetime.now().strftime("%Y-%m-%d")
    if store.has_daily_schedule_posted(today):
        print(f"[schedule] 今日已发日程帖：{today}")
        return

    try:
        schedule_text = _fetch_asoul_live_schedule(
            timeout_sec=max(5, int(getattr(cfg, "ai_schedule_timeout_sec", 15) or 15)),
            urls=list(getattr(cfg, "ai_schedule_urls", []) or []),
            proxy_url=(getattr(cfg, "ai_schedule_proxy", None) or "").strip() or None,
        )
    except Exception as e:
        print(f"[schedule] 开机日程抓取失败：{e}")
        return

    today_lines = _build_today_schedule_lines(
        schedule_text,
        max_items=max(1, int(getattr(cfg, "daily_schedule_max_items", 8) or 8)),
    )
    if not today_lines:
        print("[schedule] 未解析到可发布的日程条目，跳过今日发帖。")
        return

    title_tpl = getattr(cfg, "daily_schedule_title_template", "{date} 直播日程表") or "{date} 直播日程表"
    title = title_tpl.format(date=today)

    ai_prompt = (
        (getattr(cfg, "daily_schedule_ai_prompt", "") or "").strip()
        or "请根据给定日程写一篇贴吧日程帖，语言简洁友好。"
    )
    lines_text = "\n".join(f"- {x}" for x in today_lines)
    user_message = (
        f"今天日期：{today}\n"
        "请只围绕今天的直播安排写帖子正文，不要编造不存在的场次。\n"
        f"{ai_prompt}\n\n"
        f"今日候选日程：\n{lines_text}"
    )

    try:
        body = _ask_ai_reply(
            cfg,
            user_message,
            recent_messages=None,
            timeout_override_sec=max(10, int(getattr(cfg, "ai_worker_timeout_sec", 10) or 10)),
            retries_override=max(1, int(getattr(cfg, "ai_worker_retries", 1) or 1)),
        )
    except Exception as e:
        print(f"[schedule] AI 生成失败，使用模板兜底：{e}")
        body = (
            f"{today} 直播日程速览\n\n"
            + "\n".join(today_lines)
            + "\n\n以上为今日可见安排，欢迎补充和纠正。"
        )

    try:
        _send_payload(cfg, title=title, body=body, force_post=True)
        store.mark_daily_schedule_posted(today, int(time.time()))
        print(f"[schedule] 已发布今日日程帖：{today}")
    except Exception as e:
        print(f"[schedule] 日程帖发送失败：{e}")


def _ask_ai_reply(
    cfg,
    user_message: str,
    recent_messages: list[dict[str, str]] | None = None,
    timeout_override_sec: int | None = None,
    retries_override: int | None = None,
) -> str:
    if not (cfg.ai_api_key and cfg.ai_api_key.strip()):
        raise RuntimeError("未配置 ai_api_key，无法调用 AI 接口。")

    messages: list[dict[str, str]] = [{"role": "system", "content": cfg.ai_system_prompt}]
    for item in list(recent_messages or []):
        role = str(item.get("role") or "").strip().lower()
        content = str(item.get("content") or "").strip()
        if role in {"user", "assistant"} and content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": user_message})

    payload = {
        "model": cfg.ai_model,
        "messages": messages,
        "temperature": cfg.ai_temperature,
    }
    if (getattr(cfg, "ai_max_tokens", None) or 0) > 0:
        payload["max_tokens"] = cfg.ai_max_tokens
    headers = {
        "Authorization": f"Bearer {cfg.ai_api_key}",
        "Content-Type": "application/json",
    }
    max_retries = max(1, int(retries_override if retries_override is not None else (getattr(cfg, "ai_http_retries", 5) or 5)))
    read_timeout = max(8, int(timeout_override_sec if timeout_override_sec is not None else (getattr(cfg, "ai_http_timeout_sec", 25) or 25)))
    api_url = _normalize_ai_api_url(cfg.ai_api_url)

    last_err: Exception | None = None
    session = _get_ai_http_session()
    resp = None
    for attempt in range(max_retries):
        try:
            resp = session.post(
                api_url,
                headers=headers,
                json=payload,
                timeout=(5, read_timeout),
            )
        except RequestException as e:
            last_err = e
            if attempt < max_retries - 1:
                time.sleep(1.0 + attempt * 0.4)
                continue
            break

        if resp.status_code in {429, 500, 502, 503, 504} and attempt < max_retries - 1:
            time.sleep(1.0 + attempt * 0.4)
            continue
        break
    else:
        pass

    if resp is None:
        raise RuntimeError(f"AI API 网络失败：{last_err}")

    if resp.status_code != 200:
        raise RuntimeError(f"AI API HTTP {resp.status_code}: {resp.text[:200]}")
    obj = resp.json()
    text = (
        (((obj.get("choices") or [{}])[0].get("message") or {}).get("content"))
        if isinstance(obj, dict)
        else None
    )
    out = (text or "").strip()
    if not out:
        raise RuntimeError("AI 返回为空")
    return out


def _extract_first_json_object(text: str) -> dict | None:
    s = (text or "").strip()
    if not s:
        return None
    start = s.find("{")
    end = s.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(s[start : end + 1])
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _decide_need_web_search(cfg, prompt: str) -> tuple[bool, str, str]:
    if not bool(getattr(cfg, "ai_web_search_enabled", True)):
        return (False, "", "disabled")
    q = (prompt or "").strip()
    if not q:
        return (False, "", "empty")

    # 这些问题已走专用通道，不再触发通用联网搜索。
    if _is_schedule_query(q) or _is_fans_query(q):
        return (False, "", "dedicated-path")

    if not (cfg.ai_api_key and cfg.ai_api_key.strip()):
        return (False, "", "no-api-key")

    decide_payload = {
        "model": cfg.ai_model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是联网决策器。请判断用户问题是否必须联网搜索。"
                    "仅输出 JSON：{\"need_web\":true/false,\"query\":\"...\",\"reason\":\"...\"}。"
                    "规则：涉及最新时效/事实核查/外部新闻资料时 need_web=true；"
                    "闲聊、主观建议、本地上下文可答时 need_web=false。"
                ),
            },
            {"role": "user", "content": q},
        ],
        "temperature": 0.0,
        "max_tokens": 120,
    }
    headers = {
        "Authorization": f"Bearer {cfg.ai_api_key}",
        "Content-Type": "application/json",
    }
    timeout_sec = max(6, int(getattr(cfg, "ai_web_decide_timeout_sec", 10) or 10))
    api_url = _normalize_ai_api_url(cfg.ai_api_url)
    try:
        resp = requests.post(
            api_url,
            headers=headers,
            json=decide_payload,
            timeout=(6, timeout_sec),
        )
        if resp.status_code != 200:
            return (False, "", f"decide-http-{resp.status_code}")
        obj = resp.json()
        text = (
            (((obj.get("choices") or [{}])[0].get("message") or {}).get("content"))
            if isinstance(obj, dict)
            else ""
        )
        parsed = _extract_first_json_object(str(text or ""))
        if not parsed:
            return (False, "", "decide-parse-empty")
        need = bool(parsed.get("need_web", False))
        query = str(parsed.get("query") or "").strip()
        reason = str(parsed.get("reason") or "").strip()
        if need and not query:
            query = q
        return (need, query, reason)
    except Exception as e:
        return (False, "", f"decide-ex:{e}")


def _search_web_brief(cfg, query: str) -> list[tuple[str, str, str]]:
    q = (query or "").strip()
    if not q:
        return []

    timeout_sec = max(6, int(getattr(cfg, "ai_web_search_timeout_sec", 12) or 12))
    max_results = max(1, min(5, int(getattr(cfg, "ai_web_search_max_results", 3) or 3)))
    proxy = (getattr(cfg, "ai_web_search_proxy", None) or "").strip() or (
        getattr(cfg, "ai_schedule_proxy", None) or ""
    ).strip()
    proxies = {"http": proxy, "https": proxy} if proxy else None
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
        ),
        "Accept": "application/json,text/xml,text/html,*/*;q=0.8",
    }

    out: list[tuple[str, str, str]] = []

    # 优先 DuckDuckGo instant answer（轻量 JSON）。
    try:
        u = f"https://api.duckduckgo.com/?q={quote_plus(q)}&format=json&no_html=1&skip_disambig=1"
        r = requests.get(u, headers=headers, timeout=timeout_sec, proxies=proxies)
        if r.status_code == 200:
            j = r.json()
            if isinstance(j, dict):
                at = str(j.get("AbstractText") or "").strip()
                au = str(j.get("AbstractURL") or "").strip()
                ah = str(j.get("Heading") or "").strip() or "DuckDuckGo"
                if at:
                    out.append((ah, at, au or "https://duckduckgo.com/"))
                rel = j.get("RelatedTopics") or []
                if isinstance(rel, list):
                    for it in rel:
                        if len(out) >= max_results:
                            break
                        if isinstance(it, dict):
                            txt = str(it.get("Text") or "").strip()
                            fu = str(it.get("FirstURL") or "").strip()
                            if txt:
                                out.append(("Related", txt, fu or "https://duckduckgo.com/"))
    except Exception:
        pass

    # 兜底 Bing RSS，补齐搜索摘要。
    if len(out) < max_results:
        try:
            u = f"https://www.bing.com/search?q={quote_plus(q)}&format=rss"
            r = requests.get(u, headers=headers, timeout=timeout_sec, proxies=proxies)
            if r.status_code == 200 and (r.text or "").strip():
                root = ET.fromstring(r.text)
                for item in root.findall(".//item"):
                    if len(out) >= max_results:
                        break
                    title = (item.findtext("title") or "").strip()
                    desc = (item.findtext("description") or "").strip()
                    link = (item.findtext("link") or "").strip()
                    if title or desc:
                        out.append((title or "Bing", desc, link or "https://www.bing.com/"))
        except Exception:
            pass

    # 去重并限长
    dedup: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for t, s, u in out:
        k = f"{t}|{s}"
        if k in seen:
            continue
        seen.add(k)
        dedup.append((t[:80], s[:220], u[:220]))
        if len(dedup) >= max_results:
            break
    return dedup


def _has_asoul_intent(text: str) -> bool:
    s = (text or "").lower()
    if not s:
        return False
    a_soul_markers = [
        "a-soul",
        "asoul",
        "枝江",
        "枝江娱乐",
        "枝江",
        "嘉然",
        "贝拉",
        "乃琳",
        "向晚",
        "思诺",
        "心宜",
        "diana",
        "bella",
        "eileen",
        "fiona",
        "gladys",
    ]
    return any(k in s for k in a_soul_markers)


def _rewrite_web_query_with_rules(prompt: str, query: str, asoul_intent: bool) -> str:
    q_prompt = (prompt or "").strip()
    q_query = (query or "").strip()
    base = q_query or q_prompt
    if not base:
        return ""

    if asoul_intent:
        return f"A-SOUL 虚拟偶像 团体 最新动态 新闻 公告 {base}"
    return base


def _is_irrelevant_search_hit(title: str, snippet: str, asoul_intent: bool) -> bool:
    if not asoul_intent:
        return False

    merged = f"{title} {snippet}".lower()
    # 过滤常见“社交软件 Soul”语义噪声，避免和 A-SOUL 混淆。
    blocked = [
        "社交软件",
        "灵魂社交",
        "恋爱软件",
        "陌生人社交",
        "soul app",
        "dating app",
        "soul这个软件",
        "如何评价soul",
    ]
    if any(b in merged for b in blocked):
        return True

    # 命中 soul 但不包含 A-SOUL 语义锚点时，按噪声过滤。
    if "soul" in merged:
        anchors = [
            "a-soul",
            "asoul",
            "a soul",
            "枝江",
            "嘉然",
            "贝拉",
            "乃琳",
            "向晚",
            "思诺",
            "心宜",
        ]
        if not any(a in merged for a in anchors):
            return True
    return False


def _maybe_build_web_search_context(cfg, prompt: str) -> tuple[str, str]:
    need_web, q, reason = _decide_need_web_search(cfg, prompt)
    if not need_web:
        return ("", reason)
    asoul_intent = _has_asoul_intent((prompt or "") + " " + (q or ""))
    query = _rewrite_web_query_with_rules(prompt, q or (prompt or "").strip(), asoul_intent)
    rows = _search_web_brief(cfg, query)
    rows = [x for x in rows if not _is_irrelevant_search_hit(x[0], x[1], asoul_intent)]
    if not rows:
        return ("", "search-empty")
    lines = [
        "\n\n联网检索摘要（自动触发）：",
        f"检索词: {query}",
    ]
    for idx, (title, snippet, url) in enumerate(rows, start=1):
        lines.append(f"{idx}. {title}")
        lines.append(f"   摘要: {snippet}")
        lines.append(f"   来源: {url}")
    lines.append("请优先基于以上检索结果回答；若信息冲突请说明不确定性。")
    return ("\n".join(lines), reason)


def _is_schedule_query(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    keys = [
        "直播日程",
        "日程",
        "开播安排",
        "本周安排",
        "今天直播",
        "今晚直播",
        "明天直播",
        "什么时候播",
        "直播时间",
        "今天谁播",
        "今晚谁播",
        "谁开播",
        "排班",
    ]
    return any(k in s for k in keys)


def _is_fans_query(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    keys = [
        "粉丝",
        "涨粉",
        "掉粉",
        "变化量",
        "增量",
        "关注数",
        "粉丝数",
    ]
    return any(k in s for k in keys)


def _is_live_metric_query(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    s_lower = s.lower()
    metric_keys = [
        "同接",
        "最高同接",
        "应收",
        "收益",
        "营收",
        "观看",
        "在线榜",
    ]
    if not any(k in s for k in metric_keys):
        return False

    scene_keys = [
        "直播",
        "这场",
        "这次",
        "上一场",
        "上场",
        "最近一场",
        "本场",
    ]
    if any(k in s for k in scene_keys):
        return True

    member_keys = [
        "嘉然",
        "然然",
        "贝拉",
        "乃琳",
        "思诺",
        "心宜",
        "diana",
        "bella",
        "eileen",
        "sino",
        "xinyi",
    ]
    return any(k in s for k in member_keys) or any(k in s_lower for k in member_keys)


def _normalize_live_query_token(s: str) -> str:
    return "".join(str(s or "").lower().split())


def _pick_live_metric_channels(prompt: str, cfg, target_uids: list[int], channels) -> list:
    by_uid = {int(getattr(ch, "uid", 0)): ch for ch in list(channels or [])}
    prompt_token = _normalize_live_query_token(prompt)
    alias_map_raw = dict(getattr(cfg, "ai_fans_uid_aliases", {}) or {})
    alias_map = {str(k).strip(): str(v).strip() for k, v in alias_map_raw.items() if str(v).strip()}
    builtin_aliases: dict[int, list[str]] = {
        672328094: ["嘉然", "然然", "diana"],
        672353429: ["贝拉", "bella"],
        672342685: ["乃琳", "eileen"],
        3537115310721181: ["思诺", "sino"],
        3537115310721781: ["心宜", "xinyi"],
    }

    # If the prompt explicitly names a known member, lock selection to that member
    # to avoid accidental cross-match from OCR noise or garbled upstream names.
    explicit_uid_hits: list[int] = []
    for uid, aliases in builtin_aliases.items():
        if int(uid) not in set(target_uids):
            continue
        norm_aliases = [_normalize_live_query_token(x) for x in aliases if _normalize_live_query_token(x)]
        if any(a and a in prompt_token for a in norm_aliases):
            explicit_uid_hits.append(int(uid))
    if explicit_uid_hits:
        locked: list = []
        for uid in explicit_uid_hits:
            ch = by_uid.get(int(uid))
            if ch is not None:
                locked.append(ch)
        if locked:
            return locked

    selected = []
    for uid in target_uids:
        ch = by_uid.get(int(uid))
        if ch is None:
            continue
        tokens = {str(uid)}
        if alias_map.get(str(uid)):
            tokens.add(_normalize_live_query_token(alias_map[str(uid)]))
        for item in builtin_aliases.get(int(uid), []):
            norm = _normalize_live_query_token(item)
            if norm:
                tokens.add(norm)
        uname = str(getattr(ch, "uname", "") or "").strip()
        if uname:
            tokens.add(_normalize_live_query_token(uname))
        if any(tok and tok in prompt_token for tok in tokens):
            selected.append(ch)

    if selected:
        return selected

    if len(target_uids) == 1:
        only = by_uid.get(int(target_uids[0]))
        return [only] if only is not None else []

    return []


def _build_live_metric_targeted_context(cfg, prompt: str, target_uids: list[int]) -> tuple[str, str]:
    if not target_uids:
        return ("", "no-target-uids")

    timeout_sec = max(30, int(getattr(cfg, "ai_live_metric_timeout_sec", 15) or 15))
    retries = max(1, int(getattr(cfg, "ai_live_metric_retries", 2) or 2))
    try:
        page = fetch_danmakus_channels(
            ids=[int(x) for x in target_uids],
            page_size=max(30, len(target_uids) + 5),
            timeout_sec=timeout_sec,
            retries=retries,
        )
    except Exception as e:
        return ("", f"fetch-failed: {e}")

    channels = [ch for ch in list(page.channels or []) if int(getattr(ch, "uid", 0)) in set(target_uids)]
    if not channels:
        return ("", "empty")

    selected = _pick_live_metric_channels(prompt, cfg, target_uids, channels)
    if not selected:
        shortlist = channels[:5]
        tips = [
            "\n\n直播指标说明（仅支持当前监听成员）:",
            "你问的是直播应收/同接，但没有明确成员名。",
            "可查询成员示例：",
        ]
        for ch in shortlist:
            tips.append(f"- {ch.uname or ch.uid} (uid={ch.uid})")
        tips.append("请在问题里带成员名，例如：`嘉然这场直播应收和同接`。")
        return ("\n".join(tips), "no-member-match")

    lines = [
        "\n\n直播指标数据源: Danmakus",
        "限制：仅可回答当前机器人监听的 UID 成员，不回答其他主播。",
        "以下是与用户问题匹配到的成员直播指标：",
    ]
    for ch in selected[:3]:
        who = (ch.uname or str(ch.uid)).strip() or str(ch.uid)
        lines.append(f"- 成员: {who} (uid={ch.uid})")
        lines.append(f"  标题: {ch.title or '未知'}")
        lines.append(f"  是否直播中: {'是' if bool(ch.is_living) else '否'}")
        lines.append(f"  本场应收估算(totalIncome): {float(ch.total_income):.2f}")
        lines.append(f"  最近一场应收(lastLiveIncome): {float(ch.last_live_income):.2f}")
        lines.append(f"  本场最高同接(maxOnlineCount): {int(ch.max_online_count)}")
        lines.append(f"  当前观看(watchCount): {int(ch.watch_count)}")

    lines.append(
        "请仅基于上述字段回答用户问题："
        "如果用户问“这场/本场”，优先使用 totalIncome 与 maxOnlineCount；"
        "如果用户明确问“上一场/最近一场”，优先使用 lastLiveIncome。"
    )
    reply = "\n".join(lines)
    reply = _stylize_digits_non_numeric(reply)
    return (reply, "ok")


def _build_live_metric_direct_reply(cfg, prompt: str, target_uids: list[int]) -> tuple[str, str]:
    if not target_uids:
        return ("我这边没有配置可查询的直播成员。", "no-target-uids")

    timeout_sec = max(30, int(getattr(cfg, "ai_live_metric_timeout_sec", 15) or 15))
    retries = max(1, int(getattr(cfg, "ai_live_metric_retries", 2) or 2))
    try:
        page = fetch_danmakus_channels(
            ids=[int(x) for x in target_uids],
            page_size=max(30, len(target_uids) + 5),
            timeout_sec=timeout_sec,
            retries=retries,
        )
    except Exception as e:
        return (
            "我刚刚抓取直播应收/同接数据失败了，请稍后再问一次。",
            f"fetch-failed: {e}",
        )

    channels = [ch for ch in list(page.channels or []) if int(getattr(ch, "uid", 0)) in set(target_uids)]
    if not channels:
        return ("我现在没拿到可用的直播指标数据。", "empty")

    selected = _pick_live_metric_channels(prompt, cfg, target_uids, channels)
    if not selected:
        tips = [
            "我只能查询当前监听成员的直播应收/同接。",
            "请在问题里带成员名，例如：嘉然这场直播应收和同接。",
        ]
        return ("\n".join(tips), "no-member-match")

    ask_last = any(k in (prompt or "") for k in ["上一场", "上场", "最近一场", "最近一次"])
    lines: list[str] = []
    for ch in selected[:2]:
        who = (ch.uname or str(ch.uid)).strip() or str(ch.uid)
        if ch.is_living:
            lines.append(f"{who} 目前在直播。")
            lines.append(f"本场应收估算：{float(ch.total_income):.2f}")
            lines.append(f"本场最高同接：{int(ch.max_online_count)}")
            lines.append(f"当前观看：{int(ch.watch_count)}")
            if ch.title:
                lines.append(f"直播标题：{ch.title}")
            continue

        # 未开播时优先给最近一场应收，且避免把金额误当同接。
        lines.append(f"{who} 目前不在直播。")
        if ask_last:
            lines.append(f"最近一场应收估算：{float(ch.last_live_income):.2f}")
        else:
            lines.append(f"最近一场应收估算：{float(ch.last_live_income):.2f}")

        fallback_max_online = int(ch.max_online_count)
        fallback_title = ch.title or ""
        if fallback_max_online <= 0:
            try:
                latest = fetch_danmakus_latest_live_metrics(
                    int(ch.uid),
                    timeout_sec=timeout_sec,
                    retries=retries,
                )
            except Exception:
                latest = None
            if latest is not None:
                fallback_max_online = int(latest.max_online_count)
                if latest.title:
                    fallback_title = latest.title

        if fallback_max_online > 0:
            lines.append(f"最近一场最高同接：{fallback_max_online}")
        else:
            lines.append("最近一场最高同接：暂无可用数据")
        if fallback_title:
            lines.append(f"最近标题：{fallback_title}")

    reply = "\n".join(lines)
    reply = _stylize_digits_non_numeric(reply)
    return (reply, "ok")


def _to_hour_bucket(ts: int | float) -> int:
    t = int(ts)
    return t - (t % 3600)


def _stylize_digits_non_numeric(text: str) -> str:
    return str(text or "")


def _build_ai_time_context() -> str:
    now_local = datetime.now().astimezone()
    weekday_cn = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][now_local.weekday()]
    tz_name = str(now_local.tzname() or "LOCAL")
    offset = now_local.strftime("%z")
    if offset and len(offset) == 5:
        offset = f"{offset[:3]}:{offset[3:]}"
    unix_ts = int(now_local.timestamp())
    return (
        f"当前本地时间({tz_name}, UTC{offset or '+00:00'}): {now_local.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"当前日期: {now_local.strftime('%Y-%m-%d')} {weekday_cn}\n"
        f"Unix时间戳: {unix_ts}\n"
        "回答涉及今天/明天/近期/倒计时时，请严格以上述时间为准。"
    )


def _is_excluded_name(name: str, cfg) -> bool:
    target = "".join((name or "").lower().split())
    if not target:
        return False
    for item in list(getattr(cfg, "ai_fans_exclude_names", []) or []):
        token = "".join(str(item or "").lower().split())
        if token and token in target:
            return True
    return False


def _get_fans_target_uids(cfg, target_uids: list[int]) -> list[int]:
    excluded = {int(x) for x in list(getattr(cfg, "ai_fans_exclude_uids", []) or []) if int(x) > 0}
    out: list[int] = []
    for uid in target_uids:
        if uid in excluded:
            continue
        out.append(uid)
    return out


def _collect_fans_hourly_snapshot(store: StateStore, cfg, target_uids: list[int]) -> tuple[int, int]:
    if not bool(getattr(cfg, "ai_fans_enabled", True)):
        return (0, 0)

    timeout_sec = max(6, int(getattr(cfg, "ai_fans_timeout_sec", 12) or 12))
    now_ts = int(time.time())
    hour_bucket = _to_hour_bucket(now_ts)
    tracked = _get_fans_target_uids(cfg, target_uids)

    ok_count = 0
    fail_count = 0
    sess = requests.Session()
    for uid in tracked:
        try:
            latest = store.get_latest_fan_stat(uid)
            if latest and int(latest[0]) >= hour_bucket:
                continue

            uname, follower = fetch_user_follower_stat(
                uid=uid,
                session=sess,
                timeout_sec=timeout_sec,
                cookie=cfg.bilibili_cookie,
            )
            if _is_excluded_name(uname, cfg):
                continue

            store.upsert_fan_stat_hourly(
                uid=uid,
                snapshot_hour=hour_bucket,
                follower_count=int(follower),
                uname=uname,
                recorded_at=now_ts,
            )
            ok_count += 1
        except Exception as e:
            fail_count += 1
            print(f"[fans] UID {uid} 抓取失败：{e}")
    return (ok_count, fail_count)


def _format_delta(n: int | None) -> str:
    if n is None:
        return "N/A"
    if n > 0:
        return f"+{n}"
    return str(n)


def _build_fans_rows(
    store: StateStore, cfg, target_uids: list[int]
) -> tuple[int, list[tuple[str, int, int, int | None, int | None]]]:
    tracked = _get_fans_target_uids(cfg, target_uids)
    alias_map_raw = dict(getattr(cfg, "ai_fans_uid_aliases", {}) or {})
    alias_map = {str(k).strip(): str(v).strip() for k, v in alias_map_raw.items() if str(v).strip()}
    latest_hour = 0
    rows: list[tuple[str, int, int, int | None, int | None]] = []

    for uid in tracked:
        latest = store.get_latest_fan_stat(uid)
        if not latest:
            continue
        snap_hour, fans, uname = latest
        latest_hour = max(latest_hour, snap_hour)

        prev = store.get_prev_fan_stat(uid, snap_hour)
        hour_delta = (fans - int(prev[1])) if prev else None
        day_ref = snap_hour - 24 * 3600
        day_base = store.get_fan_stat_at_or_before(uid, day_ref)
        day_delta = (fans - int(day_base[1])) if day_base else None

        display_name = (alias_map.get(str(uid), "") or uname or str(uid)).strip()
        rows.append((display_name, uid, fans, hour_delta, day_delta))

    return (latest_hour, rows)


def _build_fans_context(store: StateStore, cfg, target_uids: list[int]) -> str:
    latest_hour, rows = _build_fans_rows(store, cfg, target_uids)
    lines: list[str] = []
    for display_name, uid, fans, hour_delta, day_delta in rows:
        lines.append(
            f"- {display_name}({uid}): 粉丝 {fans}，较上次 {_format_delta(hour_delta)}，24h {_format_delta(day_delta)}"
        )

    if not lines:
        return ""

    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(latest_hour)) if latest_hour else "未知"
    return (
        "\n\n粉丝数据（按小时抓取，除青羽外）：\n"
        f"数据时间: {ts}\n"
        + "\n".join(lines)
        + "\n回答规则：必须严格按上面每行的 UID-成员-粉丝对应关系回答，禁止互换成员名。"
        "若用户问到未在表中的成员，请明确说明当前无该成员数据。"
    )


def _build_fans_direct_packets(
    prompt: str,
    store: StateStore,
    cfg,
    target_uids: list[int],
) -> list[str]:
    latest_hour, rows = _build_fans_rows(store, cfg, target_uids)
    if not rows:
        return ["我这边暂时还没有可用的粉丝快照数据，请稍后再问我一次。"]

    q = (prompt or "").strip()
    picked: list[tuple[str, int, int, int | None, int | None]] = []
    for row in rows:
        name, uid, fans, hour_delta, day_delta = row
        if (name and name in q) or (str(uid) in q):
            picked.append((name, uid, fans, hour_delta, day_delta))
    if not picked:
        picked = rows

    packets: list[str] = []

    # 粉丝数按 1 人一包发送（5 人即 5 条）。
    for name, _, fans, _, _ in picked:
        packets.append(f"{name} {fans}")

    # 增量合并为一条。
    delta_lines: list[str] = []
    for name, _, _, hour_delta, day_delta in picked:
        delta_lines.append(f"{name} 上次{_format_delta(hour_delta)} 24h{_format_delta(day_delta)}")
    packets.append("\n".join(delta_lines))

    return packets


def _normalize_sender_token(s: str) -> str:
    return "".join((s or "").lower().split())


def _is_ignored_sender(sender: str, ignore_list: list[str]) -> bool:
    target = _normalize_sender_token(sender)
    if not target:
        return False
    for item in ignore_list or []:
        token = _normalize_sender_token(item)
        if token and token in target:
            return True
    return False


def _extract_schedule_lines_from_html(raw_html: str) -> list[str]:
    if not raw_html:
        return []

    text = raw_html
    text = re.sub(r"<script[^>]*>.*?</script>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<style[^>]*>.*?</style>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"</?(br|p|div|li|tr|h\d)[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)

    lines: list[str] = []
    for raw in text.splitlines():
        s = " ".join(raw.split())
        if not s:
            continue
        lines.append(s)

    out: list[str] = []
    current_date = ""
    for ln in lines:
        m_date = re.search(r"(20\d{2}/\d{2}/\d{2}(?:周[一二三四五六日天])?)", ln)
        if m_date:
            current_date = m_date.group(1)

        if re.search(r"\b\d{1,2}:\d{2}\b", ln):
            merged = ln
            if current_date and current_date not in merged:
                merged = f"{current_date} {merged}"
            out.append(merged)

    deduped: list[str] = []
    for x in out:
        if deduped and deduped[-1] == x:
            continue
        deduped.append(x)
    return deduped


def _extract_schedule_lines_from_api_json(data: object) -> list[str]:
    if not isinstance(data, list):
        return []

    rows: list[tuple[datetime, str]] = []

    def _parse_time(value: str) -> datetime | None:
        s = (value or "").strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt

    for item in data:
        if not isinstance(item, dict):
            continue
        start_time = str(item.get("start_time") or "").strip()
        title = str(item.get("title") or "").strip()
        members = item.get("members")
        host = str(item.get("host") or "").strip()

        if isinstance(members, list):
            ms = [str(x).strip() for x in members if str(x).strip()]
            member_text = "、".join(ms)
        else:
            member_text = ""

        who = member_text or host or "未知成员"
        dt = _parse_time(start_time)
        if dt is None and (not title):
            continue

        if dt is None:
            continue

        when = dt.strftime("%Y-%m-%d %H:%M")
        summary = f"{when} {who} {title}".strip()
        rows.append((dt, summary))

    rows.sort(key=lambda x: x[0])

    now = datetime.now()
    week_start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    week_end = week_start + timedelta(days=7)

    this_week = [x for x in rows if week_start <= x[0] < week_end]
    if this_week:
        return [x[1] for x in this_week[:30]]

    upcoming = [x for x in rows if x[0] >= now]
    if upcoming:
        return [x[1] for x in upcoming[:30]]

    # 若无本周/未来日程，则返回最近历史条目，避免空列表。
    return [x[1] for x in rows[-30:]]


def _filter_schedule_lines_by_prompt(prompt: str, lines: list[str]) -> list[str]:
    q = (prompt or "").strip()
    if not q or not lines:
        return []

    today = datetime.now().date()
    target_dates: set[str] = set()
    weekday_map = {
        "周一": 0,
        "周二": 1,
        "周三": 2,
        "周四": 3,
        "周五": 4,
        "周六": 5,
        "周日": 6,
        "周天": 6,
        "星期一": 0,
        "星期二": 1,
        "星期三": 2,
        "星期四": 3,
        "星期五": 4,
        "星期六": 5,
        "星期日": 6,
        "星期天": 6,
    }

    # 自然语言日期。
    if "今天" in q:
        target_dates.add(today.strftime("%Y-%m-%d"))
    if "明天" in q:
        target_dates.add((today + timedelta(days=1)).strftime("%Y-%m-%d"))
    if "后天" in q:
        target_dates.add((today + timedelta(days=2)).strftime("%Y-%m-%d"))

    # 明确星期几（默认取本周）。
    for k, wd in weekday_map.items():
        if k in q:
            week_start = today - timedelta(days=today.weekday())
            target_dates.add((week_start + timedelta(days=wd)).strftime("%Y-%m-%d"))

    # YYYY-MM-DD / YYYY/MM/DD
    for m in re.findall(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})", q):
        yy, mm, dd = m
        target_dates.add(f"{int(yy):04d}-{int(mm):02d}-{int(dd):02d}")

    # MM-DD / M月D日（默认当年）
    for m in re.findall(r"(\d{1,2})[-/月](\d{1,2})日?", q):
        mm, dd = m
        target_dates.add(f"{today.year:04d}-{int(mm):02d}-{int(dd):02d}")

    # 成员关键词（含常见英文别名）。
    member_alias = {
        "嘉然": "嘉然",
        "然然": "嘉然",
        "diana": "嘉然",
        "贝拉": "贝拉",
        "bella": "贝拉",
        "乃琳": "乃琳",
        "eileen": "乃琳",
        "珈乐": "珈乐",
        "carol": "珈乐",
        "向晚": "向晚",
        "ava": "向晚",
        "思诺": "思诺",
        "sino": "思诺",
        "心宜": "心宜",
        "xinyi": "心宜",
    }
    lower_q = q.lower()
    member_terms: set[str] = set()
    for alias, canonical in member_alias.items():
        if alias in lower_q:
            member_terms.add(canonical)

    def _line_date(line: str) -> str:
        m = re.search(r"(20\d{2})-(\d{2})-(\d{2})", line)
        if m:
            return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        return ""

    filtered = list(lines)
    if target_dates:
        filtered = [ln for ln in filtered if _line_date(ln) in target_dates]
    if member_terms:
        filtered = [ln for ln in filtered if any(name in ln for name in member_terms)]

    return filtered


def _build_schedule_targeted_context(prompt: str, schedule_text: str) -> str:
    lines = [x.strip() for x in (schedule_text or "").splitlines() if x.strip()]
    if not lines:
        return ""

    filtered = _filter_schedule_lines_by_prompt(prompt, lines)
    if filtered:
        chosen = filtered[:10]
        return (
            "\n\n实时日程来源: https://asoulcalendar.com/latest\n"
            "已根据用户问题筛选到这些候选日程：\n"
            + "\n".join(f"- {x}" for x in chosen)
            + "\n请仅基于上述条目与用户问题做针对性回答，不要罗列整周全部安排；"
            "若信息不足请明确说明不确定。"
        )

    # 未筛到明确目标时，仍交给 AI，但只给少量近期条目避免整周复读。
    summary = lines[:5]
    if not summary:
        return ""
    return (
        "\n\n实时日程来源: https://asoulcalendar.com/latest\n"
        "未识别到明确日期/成员，先提供近期日程样本：\n"
        + "\n".join(f"- {x}" for x in summary)
        + "\n请先基于这些信息回答，并引导用户补充“今天/明天/周几/某成员”以便精确查询。"
    )


def _latest_schedule_datetime(schedule_text: str) -> datetime | None:
    latest: datetime | None = None
    for ln in [x.strip() for x in (schedule_text or "").splitlines() if x.strip()]:
        m = re.search(r"(20\d{2})-(\d{2})-(\d{2})\s+(\d{1,2}):(\d{2})", ln)
        if not m:
            continue
        try:
            dt = datetime(
                int(m.group(1)),
                int(m.group(2)),
                int(m.group(3)),
                int(m.group(4)),
                int(m.group(5)),
            )
        except Exception:
            continue
        if latest is None or dt > latest:
            latest = dt
    return latest


def _schedule_cache_file() -> Path:
    return Path(".schedule_cache_asoul.txt")


def _load_schedule_cache() -> tuple[str, str] | None:
    p = _schedule_cache_file()
    if not p.exists():
        return None
    try:
        text = p.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return None
    lines = text.splitlines()
    if len(lines) < 3:
        return None
    if not lines[0].startswith("# ts="):
        return None
    ts = lines[0][5:].strip()
    body = "\n".join(lines[2:]).strip()
    if not body:
        return None
    return (ts, body)


def _save_schedule_cache(body: str) -> None:
    p = _schedule_cache_file()
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    content = f"# ts={ts}\n# source=asoul\n{body}\n"
    try:
        p.write_text(content, encoding="utf-8")
    except Exception:
        pass


def _fetch_asoul_live_schedule(
    timeout_sec: int = 15,
    urls: list[str] | None = None,
    proxy_url: str | None = None,
) -> str:
    if urls:
        candidates = [str(x).strip() for x in urls if str(x).strip()]
    else:
        candidates = [
            "https://asoulcalendar.com/api/lives",
            "https://asoulcalendar.com/latest",
            "https://asoulcalendar.com/calendar",
            "https://asoulcalendar.com/",
        ]

    proxies = None
    if proxy_url and proxy_url.strip():
        p = proxy_url.strip()
        proxies = {"http": p, "https": p}

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    last_err = ""

    for url in candidates:
        try:
            resp = requests.get(url, headers=headers, timeout=timeout_sec, proxies=proxies)
        except Exception as e:
            last_err = f"{url} 请求失败: {e}"
            continue

        if resp.status_code != 200:
            last_err = f"{url} HTTP {resp.status_code}"
            continue

        ctype = (resp.headers.get("content-type") or "").lower()
        rows: list[str] = []
        if "application/json" in ctype or url.endswith("/api/lives"):
            try:
                rows = _extract_schedule_lines_from_api_json(resp.json())
            except Exception:
                rows = []
        else:
            body = resp.text or ""
            lower = body.lower()
            if "just a moment" in lower and "cloudflare" in lower:
                last_err = f"{url} 命中 Cloudflare 验证页"
                continue
            rows = _extract_schedule_lines_from_html(body)

        if not rows:
            last_err = f"{url} 未解析到有效日程条目"
            continue

        result = "\n".join(rows[:20])
        _save_schedule_cache(result)
        return result

    cached = _load_schedule_cache()
    if cached:
        ts, body = cached
        return f"[缓存日程，更新时间 {ts}]\n{body}"

    hint = "；可在 config.yaml 配置 ai_schedule_proxy 与 ai_schedule_urls"
    raise RuntimeError(f"日程抓取失败：{last_err or '未知错误'}{hint}")


def cmd_schedule_fetch(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    timeout_sec = max(5, int(getattr(cfg, "ai_schedule_timeout_sec", 15) or 15))
    try:
        text = _fetch_asoul_live_schedule(
            timeout_sec=timeout_sec,
            urls=list(getattr(cfg, "ai_schedule_urls", []) or []),
            proxy_url=(getattr(cfg, "ai_schedule_proxy", None) or "").strip() or None,
        )
    except Exception as e:
        print(f"[schedule] 获取失败：{e}")
        return 4

    print("[schedule] 获取成功：")
    print(text)
    return 0


def cmd_fans_report(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.sqlite_path)
    target_uids = get_target_uids(cfg)
    if not target_uids:
        print("[fans] 未配置 bilibili_uid 或 bilibili_uids。")
        return 2

    ok_count, fail_count = _collect_fans_hourly_snapshot(store, cfg, target_uids)
    if ok_count or fail_count:
        print(f"[fans] 本轮采集完成：成功 {ok_count}，失败 {fail_count}")

    context = _build_fans_context(store, cfg, target_uids)
    if not context.strip():
        print("[fans] 当前无可用粉丝快照数据。")
        return 4
    print(context.strip())
    return 0


def cmd_danmakus_fetch(args: argparse.Namespace) -> int:
    try:
        page = fetch_danmakus_channels(
            type_id=int(args.type_id),
            range_minutes=int(args.range_minutes),
            keyword=(args.keyword or "").strip(),
            area=((args.area or "").strip() or None),
            page_num=max(0, int(args.page_num)),
            page_size=max(1, int(args.page_size)),
            ids=[int(x.strip()) for x in (args.ids or "").split(",") if x.strip()] or None,
            timeout_sec=max(6, int(args.timeout_sec)),
            retries=max(1, int(args.retries)),
        )
    except DanmakusFetchError as e:
        print(f"[danmakus] 抓取失败：{e}")
        return 2

    print(
        f"[danmakus] total={page.total} page={page.page_num} size={page.page_size} "
        f"has_more={page.has_more} got={len(page.channels)}"
    )
    if not page.channels:
        return 0

    for ch in page.channels:
        print(
            f"uid={ch.uid} uname={ch.uname} living={int(ch.is_living)} "
            f"danmaku={ch.danmakus_count} watch={ch.watch_count} online_rank={ch.online_rank} "
            f"income={ch.total_income:.2f} max_online={ch.max_online_count} title={ch.title}"
        )
    return 0


def _send_chat_message_via_smoke_channel(
    cfg,
    message: str,
    max_attempts: int = 3,
    single_shot: bool = False,
) -> None:
    """统一聊天发送通道：与 GUI chat-smoke 使用同一参数与重试策略。"""
    platform = (str(getattr(cfg, "delivery_platform", "tieba") or "tieba").strip().lower())

    if platform in {"qq", "onebot", "qq_onebot", "napcat", "gocq", "go-cqhttp"}:
        from .qq_onebot_sender import send_qq_message

        last_err: Exception | None = None
        for attempt in range(max(1, int(max_attempts))):
            try:
                send_qq_message(
                    onebot_url=cfg.qq_onebot_url,
                    message=message,
                    group_id=cfg.qq_group_id,
                    user_id=cfg.qq_user_id,
                    access_token=cfg.qq_onebot_access_token,
                    timeout_sec=cfg.qq_http_timeout_sec,
                )
                return
            except Exception as e:
                last_err = e
                if attempt < max_attempts - 1:
                    time.sleep(0.6 + attempt * 0.4)
                    continue
        raise RuntimeError(f"QQ 发送失败：{last_err}")

    from .tieba_chat_sender import send_chat_message

    def _split_chat_chunks(text: str, max_len: int = 120, min_len: int = 20) -> list[str]:
        raw = (text or "").strip()
        if not raw:
            return []
        if len(raw) <= max_len:
            return [raw]

        parts = re.split(r"[\r\n]+|(?<=[。！？；;])", raw)
        chunks: list[str] = []
        buf = ""
        for p in parts:
            s = (p or "").strip()
            if not s:
                continue
            if len(s) > max_len:
                if buf:
                    chunks.append(buf)
                    buf = ""
                for i in range(0, len(s), max_len):
                    chunks.append(s[i : i + max_len])
                continue

            if not buf:
                buf = s
                continue

            merged = f"{buf} {s}"
            if len(merged) <= max_len:
                buf = merged
            elif len(buf) < min_len:
                buf = merged
            else:
                chunks.append(buf)
                buf = s
        if buf:
            chunks.append(buf)
        return chunks

    chunks = [message.strip()] if single_shot else _split_chat_chunks(message, max_len=120, min_len=20)
    if len(chunks) > 1:
        print(f"[tieba-chat] 长消息分段发送：{len(chunks)} 段")

    last_err: Exception | None = None
    for idx, chunk in enumerate(chunks, start=1):
        sent = False
        for attempt in range(max(1, int(max_attempts))):
            try:
                send_chat_message(
                    appium_server_url=cfg.appium_server_url,
                    device_name=cfg.android_device_name,
                    platform_version=cfg.android_platform_version,
                    udid=cfg.android_udid,
                    adb_path=cfg.android_adb_path,
                    send_tap_x=cfg.android_send_tap_x,
                    send_tap_y=cfg.android_send_tap_y,
                    send_tap_rx=cfg.android_send_tap_rx,
                    send_tap_ry=cfg.android_send_tap_ry,
                    app_package=cfg.tieba_app_package,
                    app_activity=cfg.tieba_app_activity,
                    tieba_name=cfg.tieba_name,
                    channel_name=cfg.tieba_channel,
                    message=chunk,
                )
                sent = True
                if idx < len(chunks):
                    time.sleep(0.45)
                break
            except Exception as e:
                last_err = e
                if attempt < max_attempts - 1:
                    time.sleep(1.0 + attempt * 0.5)
                    continue
                break

        if not sent:
            raise RuntimeError(f"聊天发送失败（第 {idx}/{len(chunks)} 段）：{last_err}")

    if last_err is not None and len(chunks) == 0:
        raise RuntimeError(f"聊天发送失败：{last_err}")


def _get_delivery_platform(cfg) -> str:
    return str(getattr(cfg, "delivery_platform", "tieba") or "tieba").strip().lower()


def _is_qq_delivery(cfg) -> bool:
    return _get_delivery_platform(cfg) in {"qq", "onebot", "qq_onebot", "napcat", "gocq", "go-cqhttp"}


def _chat_target_label(cfg) -> str:
    if _is_qq_delivery(cfg):
        gid = int(getattr(cfg, "qq_group_id", 0) or 0)
        uid = int(getattr(cfg, "qq_user_id", 0) or 0)
        if gid > 0:
            return f"qq-group:{gid}"
        if uid > 0:
            return f"qq-user:{uid}"
        return "qq-unknown"
    return str(getattr(cfg, "tieba_channel", None) or getattr(cfg, "tieba_name", "tieba")).strip() or "tieba"


def _extract_prefixed_prompt(text: str, prefix: str) -> str:
    raw = (text or "").strip()
    p = (prefix or "").strip()
    if not p:
        return ""
    if not raw.startswith(p):
        return ""
    rest = raw[len(p) :].lstrip()
    while rest[:1] in {":", "：", "-", "|", "#"}:
        rest = rest[1:].lstrip()
    return rest.strip()


def _find_latest_qq_trigger_message(
    messages,
    prefix: str,
    extra_keywords: list[str],
):
    for m in reversed(list(messages or [])):
        text = (getattr(m, "text", "") or "").strip()
        if not text:
            continue

        prompt = _extract_prefixed_prompt(text, prefix)
        if prompt:
            fp_raw = f"qq:{getattr(m, 'message_id', '')}:{prompt}"
            fp = hashlib.sha1(fp_raw.encode("utf-8", errors="ignore")).hexdigest()
            sender = (getattr(m, "sender", "") or "").strip() or (getattr(m, "sender_user_id", "") or "").strip()
            return fp, prompt, sender

        for k in extra_keywords:
            kk = str(k or "").strip()
            if kk and kk in text:
                fp_raw = f"qq:{getattr(m, 'message_id', '')}:{text}"
                fp = hashlib.sha1(fp_raw.encode("utf-8", errors="ignore")).hexdigest()
                sender = (getattr(m, "sender", "") or "").strip() or (getattr(m, "sender_user_id", "") or "").strip()
                return fp, text, sender

    return None


def _find_latest_qq_repeat_message(messages, min_repeat: int = 3):
    if min_repeat <= 1:
        return None
    rows = list(messages or [])
    if len(rows) < min_repeat:
        return None

    def _norm(s: str) -> str:
        return " ".join((s or "").split()).strip().lower()

    tail = list(reversed(rows))
    base = _norm(getattr(tail[0], "text", ""))
    if not base:
        return None

    cnt = 0
    last_sender = ""
    for item in tail:
        cur = _norm(getattr(item, "text", ""))
        if cur != base:
            break
        cnt += 1
        last_sender = (getattr(item, "sender", "") or "").strip() or (getattr(item, "sender_user_id", "") or "").strip()

    if cnt < min_repeat:
        return None

    msg = (getattr(tail[0], "text", "") or "").strip()
    msg_id = str(getattr(tail[0], "message_id", "") or "")
    fp_raw = f"qq-echo:{msg_id}:{msg}:{cnt}"
    fp = hashlib.sha1(fp_raw.encode("utf-8", errors="ignore")).hexdigest()
    return fp, msg, last_sender, cnt


def _fetch_live_contribution_score(uid: int, room_id: str | None, cookie: str | None) -> int:
    rid = (room_id or "").strip()
    if not rid:
        return 0
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36",
        "Accept": "application/json",
        "Origin": "https://live.bilibili.com",
        "Referer": f"https://live.bilibili.com/{rid}",
    }
    if cookie and cookie.strip():
        headers["Cookie"] = cookie.strip()

    try:
        resp = requests.get(
            "https://api.live.bilibili.com/xlive/general-interface/v1/rank/queryContributionRank",
            headers=headers,
            params={
                "ruid": str(uid),
                "room_id": rid,
                "page": 1,
                "page_size": 50,
                "type": "online_rank",
                "switch": "contribution_rank",
                "platform": "web",
            },
            timeout=8,
        )
        if resp.status_code != 200:
            return 0
        obj = resp.json()
        if not isinstance(obj, dict) or int(obj.get("code") or -1) != 0:
            return 0
        items = ((obj.get("data") or {}).get("item") or [])
        total = 0
        for it in items:
            if not isinstance(it, dict):
                continue
            total += int(it.get("score") or 0)
        return max(0, int(total))
    except Exception:
        return 0


def _update_live_session_stats(store: StateStore, uid: int, st, now_ts: int, cookie: str | None) -> None:
    if not bool(getattr(st, "is_live", False)):
        return
    curr_online = max(0, int(getattr(st, "online", 0) or 0))
    curr_contrib = _fetch_live_contribution_score(uid, getattr(st, "room_id", None), cookie)
    old = store.get_live_session_stats(uid)
    if old is None:
        store.upsert_live_session_stats(
            uid=uid,
            session_started_at=now_ts,
            peak_online=curr_online,
            last_online=curr_online,
            peak_contrib_score=curr_contrib,
            last_contrib_score=curr_contrib,
            total_contrib_increase=0,
            updated_at=now_ts,
        )
        return

    (
        session_started_at,
        peak_online,
        _last_online,
        peak_contrib,
        last_contrib,
        total_contrib_increase,
        _updated_at,
    ) = old
    delta = max(0, int(curr_contrib) - int(last_contrib))
    store.upsert_live_session_stats(
        uid=uid,
        session_started_at=session_started_at,
        peak_online=max(int(peak_online), curr_online),
        last_online=curr_online,
        peak_contrib_score=max(int(peak_contrib), curr_contrib),
        last_contrib_score=curr_contrib,
        total_contrib_increase=max(0, int(total_contrib_increase) + delta),
        updated_at=now_ts,
    )


def _build_offline_stats_payload(store: StateStore, uid: int, cfg=None) -> dict[str, str]:
    stats = store.get_live_session_stats(uid)
    if stats is None:
        return {
            "live_start_time": "未知",
            "peak_online": "0",
            "last_online": "0",
            "peak_contrib_score": "0",
            "last_contrib_score": "0",
            "total_contrib_increase": "0",
        }

    (
        session_started_at,
        peak_online,
        last_online,
        peak_contrib,
        last_contrib,
        total_contrib_increase,
        _updated_at,
    ) = stats
    start_str = fmt_time(int(session_started_at))
    payload = {
        "live_start_time": start_str,
        "peak_online": str(max(0, int(peak_online))),
        "last_online": str(max(0, int(last_online))),
        "peak_contrib_score": str(max(0, int(peak_contrib))),
        "last_contrib_score": str(max(0, int(last_contrib))),
        "total_contrib_increase": str(max(0, int(total_contrib_increase))),
    }

    # B站 live_status.online 更接近人气值，不一定等于同接。
    # 下播时优先用 Danmakus 最近一场 maxOnlineCount/开播时间校准，避免数据口径错位。
    try:
        timeout_sec = max(20, int(getattr(cfg, "ai_live_metric_timeout_sec", 45) or 45))
        retries = max(1, int(getattr(cfg, "ai_live_metric_retries", 3) or 3))
        latest = fetch_danmakus_latest_live_metrics(
            int(uid),
            timeout_sec=timeout_sec,
            retries=retries,
        )
        if latest is not None:
            if int(latest.max_online_count or 0) > 0:
                payload["peak_online"] = str(int(latest.max_online_count))
            if int(latest.start_date_ms or 0) > 0:
                payload["live_start_time"] = fmt_time(int(latest.start_date_ms) // 1000)
    except Exception:
        pass

    return payload


def cmd_init_tieba_session(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    from .tieba_poster import init_tieba_session

    init_tieba_session(cfg.playwright_user_data_dir, preferred_channel=cfg.playwright_channel)
    return 0


def cmd_run_once(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.sqlite_path)
    target_uids = get_target_uids(cfg)

    if not target_uids:
        print("[config] 未配置 bilibili_uid 或 bilibili_uids。")
        return 2

    _try_post_daily_schedule_on_startup(cfg, store)

    dynamic_fetch_limit = max(
        1,
        min(
            50,
            max(
                int(getattr(cfg, "fetch_limit", 20) or 20),
                int(getattr(cfg, "max_posts_per_run", 1) or 1) * 3,
            ),
        ),
    )

    all_items: list[BiliDynamic] = []
    fetch_fail_count = 0
    if cfg.enable_dynamic_polling:
        for uid in target_uids:
            try:
                items = fetch_latest_dynamics(
                    uid,
                    limit=dynamic_fetch_limit,
                    cookie=cfg.bilibili_cookie,
                )
                all_items.extend(items)
                print(f"[bili] UID {uid} 抓取到 {len(items)} 条（limit={dynamic_fetch_limit}）")
            except BiliFetchError as e:
                fetch_fail_count += 1
                print(f"[bili] UID {uid} 抓取失败：{e}")
    else:
        print("[bili] 动态轮询已关闭，跳过动态抓取。")

    if not all_items and fetch_fail_count == len(target_uids):
        print("[bili] 所有 UID 均无可用动态。")

    posted = 0
    if cfg.enable_dynamic_polling:
        # 不同 UID 可能有重复卡片，按 dynamic_id 去重后按时间升序。
        dedup_map = {d.dynamic_id: d for d in all_items}
        dynamics = list(dedup_map.values())
        dynamics.sort(key=lambda d: d.timestamp)

        use_startup_baseline = bool(getattr(cfg, "enable_dynamic_startup_baseline", True))
        if use_startup_baseline and _needs_startup_dynamic_baseline(store):
            _apply_startup_dynamic_baseline(store, dynamics)
            print("[bili] 已建立启动基线，仅推送启动之后的新动态。")
            new_items = []
        else:
            new_items = [d for d in dynamics if not store.has_posted(d.dynamic_id)]
        if not new_items:
            print("没有新动态需要同步。")
        else:
            if len(new_items) > cfg.max_posts_per_run:
                print(f"[tieba] 本次仅发送最新 {cfg.max_posts_per_run} 条，避免一次性刷屏。")
                new_items = new_items[-cfg.max_posts_per_run :]

            for d in new_items:
                title = _render_title(cfg.tieba_title_template, d.author, fmt_date(d.timestamp), d.dynamic_id)
                body = _render_body(
                    cfg.tieba_body_template,
                    d.text,
                    d.url,
                    fmt_time(d.timestamp),
                    time.strftime("%H:%M:%S", time.localtime(d.timestamp)),
                    d.dynamic_id,
                    d.author,
                )

                image_paths, temp_dir = _download_dynamic_images(d.image_urls, max_images=9)

                try:
                    _send_payload(
                        cfg,
                        title=title,
                        body=body,
                        image_paths=image_paths,
                        image_urls=list(d.image_urls or []),
                        dynamic_id=d.dynamic_id,
                        force_post=True,
                    )
                except Exception as e:
                    mode = (cfg.tieba_delivery_mode or "tieba_post").strip().lower()
                    tag = "tieba-chat" if mode == "tieba_chat" else "tieba"
                    print(f"[{tag}] 发送失败（dynamic_id={d.dynamic_id}）：{e}")
                    _cleanup_temp_dir(temp_dir)
                    return 3
                finally:
                    _cleanup_temp_dir(temp_dir)

                store.mark_posted(d.dynamic_id, int(time.time()))
                posted += 1
                print(f"已同步动态 {d.dynamic_id}")

    live_pushed = 0
    if cfg.enable_live_push:
        try:
            statuses = fetch_live_statuses(target_uids, cookie=cfg.bilibili_cookie)
            now_ts = int(time.time())
            for uid in target_uids:
                st = statuses.get(uid)
                if st is None:
                    continue

                prev = store.get_live_state(uid)
                if prev is None:
                    if st.is_live and cfg.live_push_on_first_seen_live:
                        author = st.uname or str(uid)
                        title = f"{author} 开播提醒"
                        body = cfg.live_push_template.format(
                            author=author,
                            title=st.title or "直播已开启",
                            room_url=st.room_url,
                            uid=uid,
                            room_id=st.room_id or "",
                            time=fmt_time(now_ts),
                            time_only=time.strftime("%H:%M:%S", time.localtime(now_ts)),
                        )
                        try:
                            _send_payload(cfg, title=title, body=body)
                            live_pushed += 1
                            print(f"[live] 首次检测即开播并已推送 uid={uid}")
                        except Exception as e:
                            print(f"[live] 首次开播推送失败 uid={uid}: {e}")
                            return 5
                    if st.is_live:
                        _update_live_session_stats(store, uid, st, now_ts, cfg.bilibili_cookie)
                    store.set_live_state(uid, st.is_live, st.title, st.room_id, now_ts)
                    continue

                if (not prev) and st.is_live:
                    author = st.uname or str(uid)
                    title = f"{author} 开播提醒"
                    body = cfg.live_push_template.format(
                        author=author,
                        title=st.title or "直播已开启",
                        room_url=st.room_url,
                        uid=uid,
                        room_id=st.room_id or "",
                        time=fmt_time(now_ts),
                        time_only=time.strftime("%H:%M:%S", time.localtime(now_ts)),
                    )
                    try:
                        _send_payload(cfg, title=title, body=body)
                        live_pushed += 1
                        print(f"[live] 检测到开播并已推送 uid={uid}")
                    except Exception as e:
                        print(f"[live] 开播推送失败 uid={uid}: {e}")
                        return 5

                if st.is_live:
                    _update_live_session_stats(store, uid, st, now_ts, cfg.bilibili_cookie)

                if prev and (not st.is_live) and cfg.enable_live_offline_push:
                    author = st.uname or str(uid)
                    title = f"{author} 下播提醒"
                    stats_payload = _build_offline_stats_payload(store, uid, cfg)
                    body = cfg.live_offline_push_template.format(
                        author=author,
                        title=st.title or "直播已结束",
                        room_url=st.room_url,
                        uid=uid,
                        room_id=st.room_id or "",
                        time=fmt_time(now_ts),
                        time_only=time.strftime("%H:%M:%S", time.localtime(now_ts)),
                        live_start_time=stats_payload["live_start_time"],
                        peak_online=stats_payload["peak_online"],
                        last_online=stats_payload["last_online"],
                        peak_contrib_score=stats_payload["peak_contrib_score"],
                        last_contrib_score=stats_payload["last_contrib_score"],
                        total_contrib_increase=stats_payload["total_contrib_increase"],
                    )
                    try:
                        _send_payload(cfg, title=title, body=body)
                        live_pushed += 1
                        print(f"[live] 检测到下播并已推送 uid={uid}")
                    except Exception as e:
                        print(f"[live] 下播推送失败 uid={uid}: {e}")
                        return 5
                    store.clear_live_session_stats(uid)

                store.set_live_state(uid, st.is_live, st.title, st.room_id, now_ts)
        except BiliLiveFetchError as e:
            print(f"[live] 查询失败：{e}")

    print(f"完成，同步 {posted} 条，开播推送 {live_pushed} 条。")
    if posted > 0 or live_pushed > 0:
        return 0
    if fetch_fail_count == len(target_uids):
        return 2
    return 0


def cmd_run_daemon(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    delivery_platform = _get_delivery_platform(cfg)
    qq_mode = _is_qq_delivery(cfg)
    store = StateStore(cfg.sqlite_path)
    target_uids = get_target_uids(cfg)

    if not target_uids:
        print("[config] 未配置 bilibili_uid 或 bilibili_uids。")
        return 2

    _try_post_daily_schedule_on_startup(cfg, store)

    interval = int(args.interval)
    if interval < 5:
        print("interval 太小，建议 >= 5 秒。")
        return 2

    dynamic_fetch_limit = max(
        1,
        min(
            50,
            max(
                int(getattr(cfg, "fetch_limit", 20) or 20),
                int(getattr(cfg, "max_posts_per_run", 1) or 1) * 3,
            ),
        ),
    )

    send_queue: queue.Queue[tuple[str, str, str, str, list[str]]] = queue.Queue()
    pending_ids: set[str] = set()
    pending_lock = threading.Lock()
    appium_lock = threading.Lock()
    uid_cooldown_until: dict[int, float] = {}
    uid_412_hits: dict[int, int] = {}

    chat_record_enabled = bool((args.chat_record_output or "").strip())
    chat_record_interval = max(5, int(args.chat_record_interval or 30))
    next_chat_record_ts = time.time()
    fans_interval = max(600, int(getattr(cfg, "ai_fans_interval_sec", 3600) or 3600))
    next_fans_ts = 0.0
    chat_record_path = Path(args.chat_record_output).expanduser() if chat_record_enabled else None
    chat_record_seen: set[str] = set()

    if chat_record_enabled and chat_record_path is not None:
        chat_record_path.parent.mkdir(parents=True, exist_ok=True)
        if not chat_record_path.exists():
            header = [
                f"# Chat Record Start @ {time.strftime('%Y-%m-%d %H:%M:%S')}",
                f"# Channel: {_chat_target_label(cfg)}",
                "",
            ]
            chat_record_path.write_text("\n".join(header), encoding="utf-8")
        chat_record_seen = _load_seen_fingerprints_from_record_file(chat_record_path)
        record_tag = "qq-chat" if qq_mode else "tieba-chat"
        print(
            f"[{record_tag}] 已启用持续记录（同进程）：{chat_record_path}，轮询 {chat_record_interval}s，"
            f"历史去重 {len(chat_record_seen)} 条"
        )

    def sender_worker() -> None:
        while True:
            kind, msg_id, title, body, image_urls = send_queue.get()
            temp_dir: str | None = None
            try:
                if kind == "dynamic":
                    image_paths, temp_dir = _download_dynamic_images(image_urls, max_images=9)
                    _send_payload(
                        cfg,
                        title=title,
                        body=body,
                        image_paths=image_paths,
                        image_urls=list(image_urls or []),
                        dynamic_id=msg_id,
                        force_post=True,
                    )
                elif (not qq_mode) and ((cfg.tieba_delivery_mode or "").strip().lower() == "tieba_chat"):
                    with appium_lock:
                        _send_payload(cfg, title=title, body=body)
                else:
                    _send_payload(cfg, title=title, body=body)
                if kind == "dynamic":
                    store.mark_posted(msg_id, int(time.time()))
                    print(f"已同步动态 {msg_id}")
                else:
                    print(f"[live] 已推送 {msg_id}")
            except Exception as e:
                if kind == "dynamic":
                    print(f"[tieba-chat] 异步发送失败（dynamic_id={msg_id}）：{e}")
                    with pending_lock:
                        pending_ids.discard(msg_id)
                else:
                    print(f"[live] 异步推送失败 {msg_id}: {e}")
            finally:
                _cleanup_temp_dir(temp_dir)
                send_queue.task_done()

    threading.Thread(target=sender_worker, daemon=True).start()

    if cfg.enable_ai_reply:
        if qq_mode:
            from .qq_onebot_sender import fetch_recent_qq_messages

            print(
                f"[ai-reply][qq] 已启用，前缀={cfg.ai_trigger_prefix}，轮询={max(1, int(cfg.ai_poll_interval_sec))}s"
            )
            if "api.openai.com" in (cfg.ai_api_url or "") and not (cfg.ai_api_key or "").startswith("sk-"):
                print("[ai-reply][qq] 警告：当前使用 OpenAI URL，但 Key 前缀不是 sk-，请确认是否应改 ai_api_url。")

            def ai_reply_worker_qq() -> None:
                poll_sec = max(1, int(cfg.ai_poll_interval_sec))
                fans_query_cooldown_until: dict[str, float] = {}
                fans_cooldown_sec = 600
                memory_enabled = bool(getattr(cfg, "ai_short_memory_enabled", True))
                memory_turns = max(1, min(20, int(getattr(cfg, "ai_short_memory_turns", 8) or 8)))
                short_memory: deque[dict[str, str]] = deque(maxlen=memory_turns * 2)
                send_interval_enabled = bool(getattr(cfg, "ai_send_interval_enabled", False))
                send_interval_sec = max(0.0, float(getattr(cfg, "ai_send_interval_sec", 0.0) or 0.0))
                last_send_ts = 0.0
                repeat_check_interval = max(
                    0.5,
                    float(getattr(cfg, "ai_echo_repeat_check_interval_sec", 2.5) or 2.5),
                )
                next_repeat_check_ts = 0.0
                schedule_triggers = [
                    x.strip() for x in list(getattr(cfg, "ai_schedule_trigger_keywords", []) or []) if str(x).strip()
                ]
                extra_trigger_keywords = list(
                    dict.fromkeys(
                        list(getattr(cfg, "ai_sensitive_words", []) or [])
                        + schedule_triggers
                    )
                )
                bootstrapped = False
                seen_message_ids: set[str] = set()
                _last_msg_id = ""

                def _apply_send_interval() -> None:
                    nonlocal last_send_ts
                    if (not send_interval_enabled) or send_interval_sec <= 0:
                        return
                    wait = send_interval_sec - (time.time() - last_send_ts)
                    if wait > 0:
                        time.sleep(wait)

                def _mark_sent_now() -> None:
                    nonlocal last_send_ts
                    last_send_ts = time.time()

                while True:
                    current_prompt = ""
                    current_sender = ""
                    current_is_schedule_query = False
                    current_is_live_metric_query = False
                    current_ai_started_ts = 0.0
                    try:
                        messages = fetch_recent_qq_messages(
                            onebot_url=cfg.qq_onebot_url,
                            group_id=cfg.qq_group_id,
                            user_id=cfg.qq_user_id,
                            access_token=cfg.qq_onebot_access_token,
                            timeout_sec=max(4, int(getattr(cfg, "qq_http_timeout_sec", 10) or 10)),
                            limit=5,
                        )
                        if not messages:
                            time.sleep(poll_sec)
                            continue

                        latest_id = str(getattr(messages[-1], "message_id", "") or "")
                        if not bootstrapped:
                            _last_msg_id = latest_id
                            seen_message_ids = {str(getattr(m, "message_id", "") or "") for m in messages}
                            bootstrapped = True
                            time.sleep(poll_sec)
                            continue

                        if latest_id == _last_msg_id:
                            time.sleep(poll_sec)
                            continue

                        _last_msg_id = latest_id

                        new_messages = [m for m in messages if str(getattr(m, "message_id", "") or "") not in seen_message_ids]
                        for m in new_messages:
                            seen_message_ids.add(str(getattr(m, "message_id", "") or ""))
                        if len(seen_message_ids) > 5000:
                            seen_message_ids = set(list(seen_message_ids)[-3500:])

                        hit = _find_latest_qq_trigger_message(new_messages, cfg.ai_trigger_prefix, extra_trigger_keywords)
                        if not hit:
                            now_ts = time.time()
                            if bool(getattr(cfg, "ai_echo_repeat_enabled", True)) and now_ts >= next_repeat_check_ts:
                                next_repeat_check_ts = now_ts + repeat_check_interval
                                repeat_hit = _find_latest_qq_repeat_message(messages, min_repeat=max(3, int(getattr(cfg, "ai_echo_repeat_min_count", 3) or 3)))
                                if repeat_hit:
                                    rep_fp, rep_msg, rep_sender, rep_count = repeat_hit
                                    rep_sender_label = (rep_sender or "未知用户").strip()
                                    if _is_ignored_sender(rep_sender_label, list(getattr(cfg, "ai_ignore_senders", []) or [])):
                                        time.sleep(poll_sec)
                                        continue
                                    if not store.has_replied_chat_message(rep_fp):
                                        echo_reply = _stylize_digits_non_numeric(rep_msg)
                                        _apply_send_interval()
                                        _send_chat_message_via_smoke_channel(cfg, echo_reply, max_attempts=2, single_shot=True)
                                        _mark_sent_now()
                                        store.mark_replied_chat_message(rep_fp, int(time.time()))
                                        print(
                                            f"[ai-reply][qq][echo] 检测到连续复读 {rep_count} 条，已跟读：{(rep_msg[:40] + '...') if len(rep_msg) > 40 else rep_msg}"
                                        )
                            time.sleep(poll_sec)
                            continue

                        fingerprint, prompt, sender_id = hit
                        sender_label = (sender_id or "未知用户").strip()
                        is_fans_query = _is_fans_query(prompt)
                        current_prompt = prompt
                        current_sender = sender_label
                        current_is_schedule_query = _is_schedule_query(prompt)
                        current_is_live_metric_query = _is_live_metric_query(prompt)
                        preview = (prompt[:50] + "...") if len(prompt) > 50 else prompt
                        print(f"[ai-reply][qq][detected] sender={sender_label} content={preview}")
                        if _is_ignored_sender(sender_label, list(getattr(cfg, "ai_ignore_senders", []) or [])):
                            time.sleep(poll_sec)
                            continue

                        if is_fans_query:
                            sender_token = _normalize_sender_token(sender_label) or "unknown"
                            now_ts = time.time()
                            blocked_until = float(fans_query_cooldown_until.get(sender_token, 0.0) or 0.0)
                            if blocked_until > now_ts:
                                time.sleep(poll_sec)
                                continue


                        time_context = _build_ai_time_context()
                        schedule_context = ""
                        fans_context = ""
                        live_metric_context = ""
                        web_search_context = ""
                        fans_direct_packets: list[str] = []
                        schedule_force_reply = ""
                        live_metric_force_reply = ""
                        live_metric_direct_reply = ""

                        if current_is_schedule_query:
                            try:
                                schedule_text = _fetch_asoul_live_schedule(
                                    timeout_sec=max(5, int(getattr(cfg, "ai_schedule_timeout_sec", 15) or 15)),
                                    urls=list(getattr(cfg, "ai_schedule_urls", []) or []),
                                    proxy_url=(getattr(cfg, "ai_schedule_proxy", None) or "").strip() or None,
                                )
                                latest_dt = _latest_schedule_datetime(schedule_text)
                                stale_cutoff = datetime.now() - timedelta(days=2)
                                schedule_context = _build_schedule_targeted_context(prompt, schedule_text)
                                if latest_dt is not None and latest_dt < stale_cutoff:
                                    stale_note = (
                                        f"\n\n[日程源时效提示]\n"
                                        f"当前抓到的最新日程时间为：{latest_dt.strftime('%Y-%m-%d %H:%M')}。"
                                        "来源可能尚未更新到当天，请在回答中明确提示这一点。"
                                    )
                                    schedule_context = (schedule_context or "") + stale_note
                            except Exception:
                                schedule_force_reply = (
                                    "我现在无法连通 asoulcalendar.com 的日程页面，"
                                    "本次无法给出基于日程网站的数据回答。"
                                    "请稍后再问一次，或手动查看 https://asoulcalendar.com/latest 。"
                                )

                        if is_fans_query:
                            try:
                                _collect_fans_hourly_snapshot(store, cfg, target_uids)
                            except Exception:
                                pass
                            fans_context = _build_fans_context(store, cfg, target_uids)
                            fans_direct_packets = _build_fans_direct_packets(prompt, store, cfg, target_uids)

                        if (not is_fans_query) and (not current_is_schedule_query) and current_is_live_metric_query:
                            direct_reply, _ = _build_live_metric_direct_reply(cfg, prompt, target_uids)
                            if direct_reply:
                                live_metric_direct_reply = direct_reply
                            if not live_metric_direct_reply:
                                metric_ctx, metric_reason = _build_live_metric_targeted_context(cfg, prompt, target_uids)
                                if metric_ctx:
                                    live_metric_context = metric_ctx
                                    if metric_reason == "no-member-match":
                                        live_metric_force_reply = (
                                            "我只能查询当前监听成员的直播应收/同接。"
                                            "请在问题里带成员名，比如“嘉然这场直播应收和同接”。"
                                        )
                                else:
                                    live_metric_force_reply = "我现在没拿到可用的直播应收/同接数据，请稍后再问一次。"

                        if (not is_fans_query) and (not current_is_schedule_query) and (not current_is_live_metric_query):
                            web_search_context, _ = _maybe_build_web_search_context(cfg, prompt)

                        ai_user_message = (
                            f"{time_context}\n"
                            f"发送者ID: {sender_label}\n"
                            f"用户消息: {prompt}"
                            f"{schedule_context}"
                            f"{fans_context}"
                            f"{live_metric_context}"
                            f"{web_search_context}"
                        )

                        if schedule_force_reply:
                            reply = schedule_force_reply
                        elif live_metric_direct_reply:
                            reply = live_metric_direct_reply
                        elif live_metric_force_reply and (not live_metric_context or "带成员名" in live_metric_force_reply):
                            reply = live_metric_force_reply
                        elif fans_direct_packets:
                            for packet in fans_direct_packets:
                                packet = _stylize_digits_non_numeric(packet)
                                _apply_send_interval()
                                _send_chat_message_via_smoke_channel(cfg, packet, max_attempts=3, single_shot=True)
                                _mark_sent_now()
                            sender_token = _normalize_sender_token(sender_label) or "unknown"
                            fans_query_cooldown_until[sender_token] = time.time() + fans_cooldown_sec
                            if memory_enabled:
                                short_memory.append({"role": "user", "content": f"发送者ID: {sender_label}\n用户消息: {prompt}"})
                                short_memory.append({"role": "assistant", "content": f"已分包回复粉丝统计，共 {len(fans_direct_packets)} 条。"})
                            time.sleep(poll_sec)
                            continue
                        else:
                            recent_messages = list(short_memory) if memory_enabled else []
                            current_ai_started_ts = time.time()
                            reply = _ask_ai_reply(
                                cfg,
                                ai_user_message,
                                recent_messages=recent_messages,
                                timeout_override_sec=max(8, int(getattr(cfg, "ai_worker_timeout_sec", 10) or 10)),
                                retries_override=max(1, int(getattr(cfg, "ai_worker_retries", 1) or 1)),
                            )

                        reply = _stylize_digits_non_numeric(reply)
                        print(f"[ai-reply][qq] 回复长度={len(reply)}字")
                        _apply_send_interval()
                        _send_chat_message_via_smoke_channel(cfg, reply, max_attempts=3, single_shot=False)
                        _mark_sent_now()
                        if memory_enabled:
                            short_memory.append({"role": "user", "content": f"发送者ID: {sender_label}\n用户消息: {prompt}"})
                            short_memory.append({"role": "assistant", "content": reply})
                    except Exception as e:
                        msg = str(e).splitlines()[0] if str(e) else repr(e)
                        print(f"[ai-reply][qq] 处理失败：{msg}")
                        if current_prompt:
                            fallback = "我这边刚刚请求超时/失败了，正在重试链路。你可以稍后再问一次。"
                            if current_is_schedule_query:
                                fallback = "我刚刚查询日程时超时了，请稍后再问一次。"
                            elif current_is_live_metric_query:
                                fallback = "我刚刚查询直播应收/同接时失败了，请稍后再问一次，并尽量带上成员名。"
                            try:
                                _apply_send_interval()
                                _send_chat_message_via_smoke_channel(cfg, _stylize_digits_non_numeric(fallback), max_attempts=2, single_shot=True)
                                _mark_sent_now()
                            except Exception:
                                pass
                    time.sleep(poll_sec)

            threading.Thread(target=ai_reply_worker_qq, daemon=True).start()

        elif (cfg.tieba_delivery_mode or "").strip().lower() == "tieba_chat":
            from .tieba_chat_sender import read_latest_prefixed_chat_message, read_latest_repeating_chat_message

            print(
                f"[ai-reply] 已启用，前缀={cfg.ai_trigger_prefix}，轮询={max(1, int(cfg.ai_poll_interval_sec))}s（大小写敏感）"
            )
            if "api.openai.com" in (cfg.ai_api_url or "") and not (cfg.ai_api_key or "").startswith("sk-"):
                print("[ai-reply] 警告：当前使用 OpenAI URL，但 Key 前缀不是 sk-，请确认是否应改 ai_api_url。")

        def ai_reply_worker() -> None:
            poll_sec = max(1, int(cfg.ai_poll_interval_sec))
            loop_idx = 0
            fans_query_cooldown_until: dict[str, float] = {}
            fans_cooldown_sec = 600
            memory_enabled = bool(getattr(cfg, "ai_short_memory_enabled", True))
            memory_turns = max(1, min(20, int(getattr(cfg, "ai_short_memory_turns", 8) or 8)))
            short_memory: deque[dict[str, str]] = deque(maxlen=memory_turns * 2)
            send_interval_enabled = bool(getattr(cfg, "ai_send_interval_enabled", False))
            send_interval_sec = max(0.0, float(getattr(cfg, "ai_send_interval_sec", 0.0) or 0.0))
            last_send_ts = 0.0
            ui_fallback_every_n = max(1, int(getattr(cfg, "ai_ui_fallback_every_n", 3) or 3))
            ai_worker_timeout_sec = max(8, int(getattr(cfg, "ai_worker_timeout_sec", 10) or 10))
            ai_worker_retries = max(1, int(getattr(cfg, "ai_worker_retries", 1) or 1))
            repeat_check_interval = max(
                0.5,
                float(getattr(cfg, "ai_echo_repeat_check_interval_sec", 2.5) or 2.5),
            )
            next_repeat_check_ts = 0.0
            schedule_triggers = [
                x.strip() for x in list(getattr(cfg, "ai_schedule_trigger_keywords", []) or []) if str(x).strip()
            ]
            extra_trigger_keywords = list(
                dict.fromkeys(
                    list(getattr(cfg, "ai_sensitive_words", []) or [])
                    + schedule_triggers
                )
            )

            def _apply_send_interval() -> None:
                nonlocal last_send_ts
                if (not send_interval_enabled) or send_interval_sec <= 0:
                    return
                wait = send_interval_sec - (time.time() - last_send_ts)
                if wait > 0:
                    time.sleep(wait)

            def _mark_sent_now() -> None:
                nonlocal last_send_ts
                last_send_ts = time.time()

            if memory_enabled:
                print(f"[ai-reply][memory] 已启用短期记忆，窗口={memory_turns}轮")
            if send_interval_enabled and send_interval_sec > 0:
                print(f"[ai-reply][rate-limit] 已启用发送间隔：{send_interval_sec:.2f}s")
            print(
                f"[ai-reply][http] worker timeout={ai_worker_timeout_sec}s retries={ai_worker_retries}"
            )

            while True:
                try:
                    loop_idx += 1
                    current_prompt = ""
                    current_sender = ""
                    current_is_schedule_query = False
                    current_is_live_metric_query = False
                    current_ai_started_ts = 0.0
                    use_ui_fallback = (loop_idx % ui_fallback_every_n == 0)
                    if use_ui_fallback:
                        with appium_lock:
                            hit = read_latest_prefixed_chat_message(
                                appium_server_url=cfg.appium_server_url,
                                device_name=cfg.android_device_name,
                                platform_version=cfg.android_platform_version,
                                udid=cfg.android_udid,
                                adb_path=cfg.android_adb_path,
                                app_package=cfg.tieba_app_package,
                                app_activity=cfg.tieba_app_activity,
                                tieba_name=cfg.tieba_name,
                                channel_name=cfg.tieba_channel,
                                prefix=cfg.ai_trigger_prefix,
                                extra_keywords=extra_trigger_keywords,
                                use_ui_fallback=True,
                            )
                    else:
                        hit = read_latest_prefixed_chat_message(
                            appium_server_url=cfg.appium_server_url,
                            device_name=cfg.android_device_name,
                            platform_version=cfg.android_platform_version,
                            udid=cfg.android_udid,
                            adb_path=cfg.android_adb_path,
                            app_package=cfg.tieba_app_package,
                            app_activity=cfg.tieba_app_activity,
                            tieba_name=cfg.tieba_name,
                            channel_name=cfg.tieba_channel,
                            prefix=cfg.ai_trigger_prefix,
                            extra_keywords=extra_trigger_keywords,
                            use_ui_fallback=False,
                        )

                    if not hit:
                        # 无 QM 触发时，可选执行群聊复读检测。
                        now_ts = time.time()
                        if bool(getattr(cfg, "ai_echo_repeat_enabled", True)) and now_ts >= next_repeat_check_ts:
                            next_repeat_check_ts = now_ts + repeat_check_interval
                            # 复读检测优先走 ADB dump，不占用 appium_lock，避免阻塞动态发送。
                            try:
                                repeat_hit = read_latest_repeating_chat_message(
                                    appium_server_url=cfg.appium_server_url,
                                    device_name=cfg.android_device_name,
                                    platform_version=cfg.android_platform_version,
                                    udid=cfg.android_udid,
                                    adb_path=cfg.android_adb_path,
                                    app_package=cfg.tieba_app_package,
                                    app_activity=cfg.tieba_app_activity,
                                    tieba_name=cfg.tieba_name,
                                    channel_name=cfg.tieba_channel,
                                    min_repeat=max(3, int(getattr(cfg, "ai_echo_repeat_min_count", 3) or 3)),
                                )
                            except Exception:
                                repeat_hit = None
                            if repeat_hit:
                                rep_fp, rep_msg, rep_sender, rep_count = repeat_hit
                                rep_sender_label = (rep_sender or "未知用户").strip()
                                if _is_ignored_sender(rep_sender_label, list(getattr(cfg, "ai_ignore_senders", []) or [])):
                                    time.sleep(poll_sec)
                                    continue
                                if not store.has_replied_chat_message(rep_fp):
                                    echo_reply = _stylize_digits_non_numeric(rep_msg)
                                    with appium_lock:
                                        _apply_send_interval()
                                        _send_chat_message_via_smoke_channel(
                                            cfg,
                                            echo_reply,
                                            max_attempts=2,
                                            single_shot=True,
                                        )
                                        _mark_sent_now()
                                    store.mark_replied_chat_message(rep_fp, int(time.time()))
                                    print(
                                        f"[ai-reply][echo] 检测到连续复读 {rep_count} 条，已跟读：{(rep_msg[:40] + '...') if len(rep_msg) > 40 else rep_msg}"
                                    )
                        time.sleep(poll_sec)
                        continue

                    fingerprint, prompt, sender_id = hit
                    sender_label = (sender_id or "未知用户").strip()
                    is_fans_query = _is_fans_query(prompt)
                    current_prompt = prompt
                    current_sender = sender_label
                    current_is_schedule_query = _is_schedule_query(prompt)
                    current_is_live_metric_query = _is_live_metric_query(prompt)
                    preview = (prompt[:50] + "...") if len(prompt) > 50 else prompt
                    print(f"[ai-reply][detected] sender={sender_label} content={preview}")
                    if (not is_fans_query) and store.has_replied_chat_message(fingerprint):
                        print(f"[ai-reply][skip-dup] fingerprint={fingerprint[:10]}")
                        time.sleep(poll_sec)
                        continue

                    if _is_ignored_sender(sender_label, list(getattr(cfg, "ai_ignore_senders", []) or [])):
                        store.mark_replied_chat_message(fingerprint, int(time.time()))
                        print(f"[ai-reply][skip-sender] sender={sender_label}")
                        time.sleep(poll_sec)
                        continue

                    if is_fans_query:
                        sender_token = _normalize_sender_token(sender_label) or "unknown"
                        now_ts = time.time()
                        blocked_until = float(fans_query_cooldown_until.get(sender_token, 0.0) or 0.0)
                        if blocked_until > now_ts:
                            left = int(blocked_until - now_ts)
                            print(
                                f"[ai-reply][fans][cooldown] sender={sender_label} 冷却中，剩余 {left}s"
                            )
                            time.sleep(poll_sec)
                            continue

                    # 按“只传一次”语义，在调用 AI 前先落库占位，避免同内容重复传给 AI。
                    # 粉丝数问题允许重复提问，不写入去重名单。
                    if not is_fans_query:
                        store.mark_replied_chat_message(fingerprint, int(time.time()))
                    time_context = _build_ai_time_context()
                    schedule_context = ""
                    fans_context = ""
                    live_metric_context = ""
                    web_search_context = ""
                    fans_direct_packets: list[str] = []
                    schedule_force_reply = ""
                    live_metric_force_reply = ""
                    live_metric_direct_reply = ""
                    if current_is_schedule_query:
                        try:
                            schedule_text = _fetch_asoul_live_schedule(
                                timeout_sec=max(
                                    5,
                                    int(getattr(cfg, "ai_schedule_timeout_sec", 15) or 15),
                                ),
                                urls=list(getattr(cfg, "ai_schedule_urls", []) or []),
                                proxy_url=(getattr(cfg, "ai_schedule_proxy", None) or "").strip() or None,
                            )
                            latest_dt = _latest_schedule_datetime(schedule_text)
                            stale_cutoff = datetime.now() - timedelta(days=2)
                            schedule_context = _build_schedule_targeted_context(prompt, schedule_text)
                            if latest_dt is not None and latest_dt < stale_cutoff:
                                stale_note = (
                                    f"\n\n[日程源时效提示]\n"
                                    f"当前抓到的最新日程时间为：{latest_dt.strftime('%Y-%m-%d %H:%M')}。"
                                    "来源可能尚未更新到当天，请在回答中明确提示这一点。"
                                )
                                schedule_context = (schedule_context or "") + stale_note
                                print(
                                    f"[ai-reply][schedule] 检测到日程源过旧：latest={latest_dt.strftime('%Y-%m-%d %H:%M')}"
                                )

                            if schedule_context:
                                print("[ai-reply][schedule] 已注入定向日程上下文，交由 AI 回答。")
                            else:
                                schedule_force_reply = (
                                    "我已访问日程网站，但暂时没解析到可用日程条目。"
                                    "请稍后再问一次，或手动查看 https://asoulcalendar.com/latest 。"
                                )
                        except Exception as e:
                            print(f"[ai-reply][schedule] 抓取失败：{e}")
                            schedule_force_reply = (
                                "我现在无法连通 asoulcalendar.com 的日程页面，"
                                "本次无法给出基于日程网站的数据回答。"
                                "请稍后再问一次，或手动查看 https://asoulcalendar.com/latest 。"
                            )

                    if is_fans_query:
                        try:
                            _collect_fans_hourly_snapshot(store, cfg, target_uids)
                        except Exception:
                            pass
                        fans_context = _build_fans_context(store, cfg, target_uids)
                        fans_direct_packets = _build_fans_direct_packets(prompt, store, cfg, target_uids)
                        if fans_context:
                            print("[ai-reply][fans] 已注入粉丝统计上下文。")
                        if fans_direct_packets:
                            print("[ai-reply][fans] 使用程序直答，避免成员名混淆。")

                    if (not is_fans_query) and (not current_is_schedule_query) and current_is_live_metric_query:
                        direct_reply, direct_reason = _build_live_metric_direct_reply(cfg, prompt, target_uids)
                        if direct_reply:
                            live_metric_direct_reply = direct_reply
                            print(f"[ai-reply][live-metric] 使用程序直答：{direct_reason}")
                        if not live_metric_direct_reply:
                            metric_ctx, metric_reason = _build_live_metric_targeted_context(cfg, prompt, target_uids)
                            if metric_ctx:
                                live_metric_context = metric_ctx
                                print(f"[ai-reply][live-metric] 已注入直播应收/同接上下文：{metric_reason}")
                                if metric_reason == "no-member-match":
                                    live_metric_force_reply = (
                                        "我只能查询当前监听成员的直播应收/同接。"
                                        "请在问题里带成员名，比如“嘉然这场直播应收和同接”。"
                                    )
                            else:
                                live_metric_force_reply = (
                                    "我现在没拿到可用的直播应收/同接数据，"
                                    "请稍后再问一次。"
                                )
                                if metric_reason:
                                    print(f"[ai-reply][live-metric] 上下文构建失败：{metric_reason}")

                    if (not is_fans_query) and (not current_is_schedule_query) and (not current_is_live_metric_query):
                        web_search_context, web_reason = _maybe_build_web_search_context(cfg, prompt)
                        if web_search_context:
                            print("[ai-reply][web] 已注入联网检索上下文。")
                        elif web_reason:
                            print(f"[ai-reply][web] 未触发联网：{web_reason}")

                    ai_user_message = (
                        f"{time_context}\n"
                        f"发送者ID: {sender_label}\n"
                        f"用户消息: {prompt}"
                        f"{schedule_context}"
                        f"{fans_context}"
                        f"{live_metric_context}"
                        f"{web_search_context}"
                    )
                    print(f"[ai-reply][to-ai] fingerprint={fingerprint[:10]} sender={sender_label} prompt={preview}")
                    if schedule_force_reply:
                        reply = schedule_force_reply
                        print("[ai-reply][schedule] 使用故障兜底回复。")
                    elif live_metric_direct_reply:
                        reply = live_metric_direct_reply
                        print("[ai-reply][live-metric] 使用程序直答内容发送。")
                    elif live_metric_force_reply and (not live_metric_context or "带成员名" in live_metric_force_reply):
                        reply = live_metric_force_reply
                        print("[ai-reply][live-metric] 使用定向兜底回复。")
                    elif fans_direct_packets:
                        print(f"[ai-reply][fans] 分包发送 {len(fans_direct_packets)} 条。")
                        with appium_lock:
                            for packet in fans_direct_packets:
                                packet = _stylize_digits_non_numeric(packet)
                                _apply_send_interval()
                                _send_chat_message_via_smoke_channel(
                                    cfg,
                                    packet,
                                    max_attempts=3,
                                    single_shot=True,
                                )
                                _mark_sent_now()
                        sender_token = _normalize_sender_token(sender_label) or "unknown"
                        fans_query_cooldown_until[sender_token] = time.time() + fans_cooldown_sec
                        if memory_enabled:
                            short_memory.append(
                                {
                                    "role": "user",
                                    "content": f"发送者ID: {sender_label}\n用户消息: {prompt}",
                                }
                            )
                            short_memory.append(
                                {
                                    "role": "assistant",
                                    "content": f"已分包回复粉丝统计，共 {len(fans_direct_packets)} 条。",
                                }
                            )
                        print("[ai-reply][sent] 已回复粉丝数问题（分包发送）。")
                        time.sleep(poll_sec)
                        continue
                    else:
                        recent_messages = list(short_memory) if memory_enabled else []
                        current_ai_started_ts = time.time()
                        if current_is_schedule_query:
                            reply = _ask_ai_reply(
                                cfg,
                                ai_user_message,
                                recent_messages=recent_messages,
                                timeout_override_sec=min(12, ai_worker_timeout_sec),
                                retries_override=1,
                            )
                        else:
                            reply = _ask_ai_reply(
                                cfg,
                                ai_user_message,
                                recent_messages=recent_messages,
                                timeout_override_sec=ai_worker_timeout_sec,
                                retries_override=ai_worker_retries,
                            )
                    reply = _stylize_digits_non_numeric(reply)
                    ai_elapsed = (time.time() - current_ai_started_ts) if current_ai_started_ts > 0 else 0.0
                    reply_preview = (reply[:80] + "...") if len(reply) > 80 else reply
                    print(f"[ai-reply][from-ai] chars={len(reply)} elapsed={ai_elapsed:.2f}s preview={reply_preview}")

                    with appium_lock:
                        _apply_send_interval()
                        _send_chat_message_via_smoke_channel(
                            cfg,
                            reply,
                            max_attempts=3,
                            single_shot=False,
                        )
                        _mark_sent_now()
                    if memory_enabled:
                        short_memory.append(
                            {
                                "role": "user",
                                "content": f"发送者ID: {sender_label}\n用户消息: {prompt}",
                            }
                        )
                        short_memory.append(
                            {
                                "role": "assistant",
                                "content": reply,
                            }
                        )
                    print("[ai-reply][sent] 已回复 QM 触发消息。")
                except Exception as e:
                    msg = str(e).splitlines()[0] if str(e) else repr(e)
                    ai_elapsed = (time.time() - current_ai_started_ts) if current_ai_started_ts > 0 else 0.0
                    if "instrumentation process is not running" in str(e):
                        print(f"[ai-reply] 处理失败：{msg}（UiAutomator2 崩溃，已自动重试，失败则等待下一轮） elapsed={ai_elapsed:.2f}s")
                    else:
                        print(f"[ai-reply] 处理失败：{msg} elapsed={ai_elapsed:.2f}s")
                    # 避免“无反应”：有触发消息但 AI 失败时，主动回一条简短兜底。
                    if current_prompt:
                        fallback = (
                            "我这边刚刚请求超时/失败了，正在重试链路。"
                            "你可以稍后再问一次。"
                        )
                        if current_is_schedule_query:
                            fallback = (
                                "我刚刚查询日程时超时了，已记录这次失败。"
                                "请稍后再问一次，我会重新抓取网站数据后回复。"
                            )
                        elif current_is_live_metric_query:
                            fallback = (
                                "我刚刚查询直播应收/同接时失败了，"
                                "请稍后再问一次，并尽量带上成员名。"
                            )
                        fallback = _stylize_digits_non_numeric(fallback)
                        try:
                            with appium_lock:
                                _apply_send_interval()
                                _send_chat_message_via_smoke_channel(
                                    cfg,
                                    fallback,
                                    max_attempts=2,
                                    single_shot=True,
                                )
                                _mark_sent_now()
                        except Exception as send_err:
                            print(f"[ai-reply][fallback-send-failed] {send_err}")
                time.sleep(poll_sec)

        if not qq_mode:
            threading.Thread(target=ai_reply_worker, daemon=True).start()

    print(f"开始轮询：每 {interval} 秒抓取一次")
    if not cfg.enable_dynamic_polling:
        print("[daemon] 动态轮询已关闭，仅执行直播检测与 AI 回复。")
    while True:
        if bool(getattr(cfg, "ai_fans_enabled", True)) and time.time() >= next_fans_ts:
            ok_count, fail_count = _collect_fans_hourly_snapshot(store, cfg, target_uids)
            print(f"[fans] 小时采集：成功 {ok_count}，失败 {fail_count}")
            next_fans_ts = time.time() + fans_interval

        if cfg.enable_dynamic_polling:
            all_items: list[BiliDynamic] = []
            fetch_fail_count = 0
            now_loop = time.time()
            for uid in target_uids:
                cooldown_until = uid_cooldown_until.get(uid, 0.0)
                if cooldown_until > now_loop:
                    left = int(cooldown_until - now_loop)
                    print(f"[bili] UID {uid} 冷却中，{left}s 后重试。")
                    fetch_fail_count += 1
                    continue

                try:
                    items = fetch_latest_dynamics(
                        uid,
                        limit=dynamic_fetch_limit,
                        cookie=cfg.bilibili_cookie,
                    )
                    all_items.extend(items)
                    uid_412_hits[uid] = 0
                    print(f"[bili] UID {uid} 抓取到 {len(items)} 条（limit={dynamic_fetch_limit}）")
                except BiliFetchError as e:
                    fetch_fail_count += 1
                    if "412" in str(e):
                        hits = int(uid_412_hits.get(uid, 0)) + 1
                        uid_412_hits[uid] = hits
                        cooldown_sec = min(1800, 60 * (2 ** (hits - 1)))
                        uid_cooldown_until[uid] = time.time() + cooldown_sec
                        print(
                            f"[bili] UID {uid} 抓取失败：{e} 已进入冷却 {cooldown_sec}s（第 {hits} 次 412）"
                        )
                        continue
                    print(f"[bili] UID {uid} 抓取失败：{e}")

            if all_items:
                dedup_map = {d.dynamic_id: d for d in all_items}
                dynamics = list(dedup_map.values())
                dynamics.sort(key=lambda d: d.timestamp)

                use_startup_baseline = bool(getattr(cfg, "enable_dynamic_startup_baseline", True))
                if use_startup_baseline and _needs_startup_dynamic_baseline(store):
                    _apply_startup_dynamic_baseline(store, dynamics)
                    print("[bili] 已建立启动基线，仅推送启动之后的新动态。")
                    new_items = []
                else:
                    with pending_lock:
                        new_items = [
                            d
                            for d in dynamics
                            if (not store.has_posted(d.dynamic_id)) and (d.dynamic_id not in pending_ids)
                        ]

                if new_items:
                    if len(new_items) > cfg.max_posts_per_run:
                        print(f"[tieba] 本次仅发送最新 {cfg.max_posts_per_run} 条，避免一次性刷屏。")
                        new_items = new_items[-cfg.max_posts_per_run :]

                    for d in new_items:
                        title = _render_title(cfg.tieba_title_template, d.author, fmt_date(d.timestamp), d.dynamic_id)
                        body = _render_body(
                            cfg.tieba_body_template,
                            d.text,
                            d.url,
                            fmt_time(d.timestamp),
                            time.strftime("%H:%M:%S", time.localtime(d.timestamp)),
                            d.dynamic_id,
                            d.author,
                        )

                        with pending_lock:
                            pending_ids.add(d.dynamic_id)
                        send_queue.put(("dynamic", d.dynamic_id, title, body, list(d.image_urls or [])))
                    print(f"[daemon] 已入队 {len(new_items)} 条动态，发送中不阻塞巡视。")
                else:
                    print("没有新动态需要同步。")
            elif fetch_fail_count == len(target_uids):
                print("[bili] 所有 UID 均无可用动态。")

        # 直播状态检测保持同步更新，推送动作同样入队。
        if cfg.enable_live_push:
            try:
                statuses = fetch_live_statuses(target_uids, cookie=cfg.bilibili_cookie)
                now_ts = int(time.time())
                for uid in target_uids:
                    st = statuses.get(uid)
                    if st is None:
                        continue

                    prev = store.get_live_state(uid)
                    if prev is None:
                        if st.is_live and cfg.live_push_on_first_seen_live:
                            author = st.uname or str(uid)
                            title = f"{author} 开播提醒"
                            body = cfg.live_push_template.format(
                                author=author,
                                title=st.title or "直播已开启",
                                room_url=st.room_url,
                                uid=uid,
                                room_id=st.room_id or "",
                                time=fmt_time(now_ts),
                                time_only=time.strftime("%H:%M:%S", time.localtime(now_ts)),
                            )
                            send_queue.put(("live", f"uid={uid}:on", title, body, []))
                        if st.is_live:
                            _update_live_session_stats(store, uid, st, now_ts, cfg.bilibili_cookie)
                        store.set_live_state(uid, st.is_live, st.title, st.room_id, now_ts)
                        continue

                    if (not prev) and st.is_live:
                        author = st.uname or str(uid)
                        title = f"{author} 开播提醒"
                        body = cfg.live_push_template.format(
                            author=author,
                            title=st.title or "直播已开启",
                            room_url=st.room_url,
                            uid=uid,
                            room_id=st.room_id or "",
                            time=fmt_time(now_ts),
                            time_only=time.strftime("%H:%M:%S", time.localtime(now_ts)),
                        )
                        send_queue.put(("live", f"uid={uid}:on", title, body, []))

                    if st.is_live:
                        _update_live_session_stats(store, uid, st, now_ts, cfg.bilibili_cookie)

                    if prev and (not st.is_live) and cfg.enable_live_offline_push:
                        author = st.uname or str(uid)
                        title = f"{author} 下播提醒"
                        stats_payload = _build_offline_stats_payload(store, uid, cfg)
                        body = cfg.live_offline_push_template.format(
                            author=author,
                            title=st.title or "直播已结束",
                            room_url=st.room_url,
                            uid=uid,
                            room_id=st.room_id or "",
                            time=fmt_time(now_ts),
                            time_only=time.strftime("%H:%M:%S", time.localtime(now_ts)),
                            live_start_time=stats_payload["live_start_time"],
                            peak_online=stats_payload["peak_online"],
                            last_online=stats_payload["last_online"],
                            peak_contrib_score=stats_payload["peak_contrib_score"],
                            last_contrib_score=stats_payload["last_contrib_score"],
                            total_contrib_increase=stats_payload["total_contrib_increase"],
                        )
                        send_queue.put(("live", f"uid={uid}:off", title, body, []))
                        store.clear_live_session_stats(uid)

                    store.set_live_state(uid, st.is_live, st.title, st.room_id, now_ts)
            except BiliLiveFetchError as e:
                print(f"[live] 查询失败：{e}")

        if chat_record_enabled and chat_record_path is not None and time.time() >= next_chat_record_ts:
            next_chat_record_ts = time.time() + chat_record_interval
            try:
                if qq_mode:
                    from .qq_onebot_sender import fetch_recent_qq_messages

                    msgs = fetch_recent_qq_messages(
                        onebot_url=cfg.qq_onebot_url,
                        group_id=cfg.qq_group_id,
                        user_id=cfg.qq_user_id,
                        access_token=cfg.qq_onebot_access_token,
                        timeout_sec=max(4, int(getattr(cfg, "qq_http_timeout_sec", 10) or 10)),
                        limit=60,
                    )
                    records = [((m.sender or m.sender_user_id), m.text) for m in msgs]
                else:
                    from .tieba_chat_sender import export_visible_chat_messages

                    with appium_lock:
                        records = export_visible_chat_messages(
                            appium_server_url=cfg.appium_server_url,
                            device_name=cfg.android_device_name,
                            platform_version=cfg.android_platform_version,
                            udid=cfg.android_udid,
                            adb_path=cfg.android_adb_path,
                            app_package=cfg.tieba_app_package,
                            app_activity=cfg.tieba_app_activity,
                            tieba_name=cfg.tieba_name,
                            channel_name=cfg.tieba_channel,
                        )

                ts = time.strftime("%Y-%m-%d %H:%M:%S")
                new_lines: list[str] = []
                new_count = 0
                for sender, msg in records:
                    norm_sender = _normalize_record_message(sender)
                    norm_msg = _normalize_record_message(msg)
                    if (not norm_sender) and (not norm_msg):
                        continue
                    fp_raw = f"{norm_sender}\n{norm_msg}"
                    fp = hashlib.sha1(fp_raw.encode("utf-8", errors="ignore")).hexdigest()
                    if fp in chat_record_seen:
                        continue
                    chat_record_seen.add(fp)
                    if len(chat_record_seen) > 20000:
                        chat_record_seen = set(list(chat_record_seen)[-15000:])
                    new_count += 1
                    new_lines.append(f"[{ts}] sender={sender or '未知用户'}")
                    new_lines.append(msg)
                    new_lines.append("")

                if new_lines:
                    with chat_record_path.open("a", encoding="utf-8") as f:
                        f.write("\n".join(new_lines) + "\n")
                    tag = "qq-chat" if qq_mode else "tieba-chat"
                    print(f"[{tag}] 持续记录追加 {new_count} 条，累计去重指纹 {len(chat_record_seen)}")
            except Exception as e:
                tag = "qq-chat" if qq_mode else "tieba-chat"
                print(f"[{tag}] 持续记录失败：{e}")

        time.sleep(interval)


def cmd_chat_smoke(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    msg = args.message.strip() if args.message else "机器人连通性测试"

    try:
        _send_chat_message_via_smoke_channel(cfg, msg, max_attempts=3)
    except Exception as e:
        print(f"[chat] smoke 失败：{e}")
        return 4

    print("[chat] smoke 成功")
    return 0


def cmd_chat_export(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)

    output_path = Path(args.output).expanduser() if args.output else Path(
        f"chat_export_{time.strftime('%Y%m%d_%H%M%S')}.txt"
    )

    try:
        if _is_qq_delivery(cfg):
            from .qq_onebot_sender import fetch_recent_qq_messages

            msgs = fetch_recent_qq_messages(
                onebot_url=cfg.qq_onebot_url,
                group_id=cfg.qq_group_id,
                user_id=cfg.qq_user_id,
                access_token=cfg.qq_onebot_access_token,
                timeout_sec=max(4, int(getattr(cfg, "qq_http_timeout_sec", 10) or 10)),
                limit=80,
            )
            records = [((m.sender or m.sender_user_id), m.text) for m in msgs]
        else:
            from .tieba_chat_sender import export_visible_chat_messages

            records = export_visible_chat_messages(
                appium_server_url=cfg.appium_server_url,
                device_name=cfg.android_device_name,
                platform_version=cfg.android_platform_version,
                udid=cfg.android_udid,
                adb_path=cfg.android_adb_path,
                app_package=cfg.tieba_app_package,
                app_activity=cfg.tieba_app_activity,
                tieba_name=cfg.tieba_name,
                channel_name=cfg.tieba_channel,
            )
    except Exception as e:
        tag = "qq-chat" if _is_qq_delivery(cfg) else "tieba-chat"
        print(f"[{tag}] 导出失败：{e}")
        return 4

    if not records:
        tag = "qq-chat" if _is_qq_delivery(cfg) else "tieba-chat"
        print(f"[{tag}] 未识别到可导出的聊天消息。")
        return 0

    lines = [
        f"# Chat Export @ {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"# Channel: {_chat_target_label(cfg)}",
        f"# Count: {len(records)}",
        "",
    ]
    for idx, (sender, message) in enumerate(records, start=1):
        lines.append(f"[{idx:03d}] sender={sender}")
        lines.append(message)
        lines.append("")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines), encoding="utf-8")
    tag = "qq-chat" if _is_qq_delivery(cfg) else "tieba-chat"
    print(f"[{tag}] 导出成功：{output_path}（{len(records)} 条）")
    return 0


def _normalize_record_message(msg: str) -> str:
    return " ".join((msg or "").split())


def _is_record_timestamp_line(line: str) -> bool:
    s = (line or "").strip()
    return bool(re.fullmatch(r"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\](\s+sender=.*)?", s))


def _parse_sender_from_record_timestamp_line(line: str) -> str:
    s = (line or "").strip()
    m = re.search(r"\bsender=(.*)$", s)
    if not m:
        return ""
    return _normalize_record_message(m.group(1) or "")


def _load_seen_fingerprints_from_record_file(path: Path) -> set[str]:
    seen: set[str] = set()
    if not path.exists():
        return seen

    try:
        pending_sender = ""
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = (raw or "").strip()
            if not line:
                pending_sender = ""
                continue
            if line.startswith("#"):
                continue
            if _is_record_timestamp_line(line):
                pending_sender = _parse_sender_from_record_timestamp_line(line)
                continue

            norm = _normalize_record_message(line)
            if not norm:
                continue
            fp_raw = f"{pending_sender}\n{norm}"
            seen.add(hashlib.sha1(fp_raw.encode("utf-8", errors="ignore")).hexdigest())
            pending_sender = ""
    except Exception:
        return seen

    return seen


def cmd_chat_record_daemon(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)

    output_path = Path(args.output).expanduser() if args.output else Path(
        f"chat_record_{time.strftime('%Y%m%d')}.txt"
    )
    interval = max(5, int(args.interval or 30))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if not output_path.exists():
        header = [
            f"# Chat Record Start @ {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"# Channel: {_chat_target_label(cfg)}",
            "",
        ]
        output_path.write_text("\n".join(header), encoding="utf-8")

    seen = _load_seen_fingerprints_from_record_file(output_path)
    tag = "qq-chat" if _is_qq_delivery(cfg) else "tieba-chat"
    print(f"[{tag}] 持续记录已启动（用户名-消息模式）：{output_path}，轮询 {interval}s")
    if seen:
        print(f"[{tag}] 已加载历史去重指纹 {len(seen)} 条")

    while True:
        try:
            if _is_qq_delivery(cfg):
                from .qq_onebot_sender import fetch_recent_qq_messages

                msgs = fetch_recent_qq_messages(
                    onebot_url=cfg.qq_onebot_url,
                    group_id=cfg.qq_group_id,
                    user_id=cfg.qq_user_id,
                    access_token=cfg.qq_onebot_access_token,
                    timeout_sec=max(4, int(getattr(cfg, "qq_http_timeout_sec", 10) or 10)),
                    limit=80,
                )
                records = [((m.sender or m.sender_user_id), m.text) for m in msgs]
            else:
                from .tieba_chat_sender import export_visible_chat_messages

                records = export_visible_chat_messages(
                    appium_server_url=cfg.appium_server_url,
                    device_name=cfg.android_device_name,
                    platform_version=cfg.android_platform_version,
                    udid=cfg.android_udid,
                    adb_path=cfg.android_adb_path,
                    app_package=cfg.tieba_app_package,
                    app_activity=cfg.tieba_app_activity,
                    tieba_name=cfg.tieba_name,
                    channel_name=cfg.tieba_channel,
                )
        except Exception as e:
            tag = "qq-chat" if _is_qq_delivery(cfg) else "tieba-chat"
            print(f"[{tag}] 持续记录失败：{e}")
            time.sleep(interval)
            continue

        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        new_lines: list[str] = []
        new_count = 0
        for sender, msg in records:
            norm_sender = _normalize_record_message(sender)
            norm_msg = _normalize_record_message(msg)
            if (not norm_sender) and (not norm_msg):
                continue

            fp_raw = f"{norm_sender}\n{norm_msg}"
            fp = hashlib.sha1(fp_raw.encode("utf-8", errors="ignore")).hexdigest()
            if fp in seen:
                continue
            seen.add(fp)
            if len(seen) > 20000:
                seen = set(list(seen)[-15000:])
            new_count += 1
            new_lines.append(f"[{ts}] sender={sender or '未知用户'}")
            new_lines.append(msg)
            new_lines.append("")

        if new_lines:
            with output_path.open("a", encoding="utf-8") as f:
                f.write("\n".join(new_lines) + "\n")
            tag = "qq-chat" if _is_qq_delivery(cfg) else "tieba-chat"
            print(f"[{tag}] 追加 {new_count} 条用户名-消息记录，累计缓存指纹 {len(seen)}")

        time.sleep(interval)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dynamic-bot")
    parser.add_argument("--config", required=True, help="配置文件路径，例如 .\\config.yaml")

    sub = parser.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("init-tieba-session", help="打开浏览器手动登录贴吧并保存会话")
    p1.set_defaults(func=cmd_init_tieba_session)

    p2 = sub.add_parser("run-once", help="抓取一次并同步新动态")
    p2.set_defaults(func=cmd_run_once)

    p3 = sub.add_parser("run-daemon", help="循环定时同步")
    p3.add_argument("--interval", default="120", help="轮询间隔秒数，默认 120")
    p3.add_argument("--chat-record-output", default="", help="可选：持续记录输出 txt 路径")
    p3.add_argument("--chat-record-interval", default="30", help="可选：持续记录间隔秒，默认 30")
    p3.set_defaults(func=cmd_run_daemon)

    p4 = sub.add_parser("chat-smoke", help="模拟器聊天频道发送一条测试消息")
    p4.add_argument("--message", default="", help="测试消息内容")
    p4.set_defaults(func=cmd_chat_smoke)

    p5 = sub.add_parser("chat-export", help="导出聊天频道可见消息到 txt（含发送人，best-effort）")
    p5.add_argument("--output", default="", help="输出 txt 路径，默认当前目录自动命名")
    p5.set_defaults(func=cmd_chat_export)

    p6 = sub.add_parser("chat-record-daemon", help="持续记录频道消息到 txt（含发送人，best-effort）")
    p6.add_argument("--output", default="", help="输出 txt 路径，默认 chat_record_YYYYMMDD.txt")
    p6.add_argument("--interval", default="30", help="记录轮询间隔秒数，默认 30")
    p6.set_defaults(func=cmd_chat_record_daemon)

    p7 = sub.add_parser("schedule-fetch", help="抓取 A-SOUL 直播日程并打印到终端")
    p7.set_defaults(func=cmd_schedule_fetch)

    p8 = sub.add_parser("fans-report", help="抓取并输出粉丝数与变化量统计")
    p8.set_defaults(func=cmd_fans_report)

    p9 = sub.add_parser("danmakus-fetch", help="抓取 danmakus 直播间统计（含收益字段）")
    p9.add_argument("--type-id", default="1", help="统计类型（默认 1）")
    p9.add_argument("--range-minutes", default="10", help="范围分钟（默认 10）")
    p9.add_argument("--keyword", default="", help="关键词筛选（用户名或 UID）")
    p9.add_argument("--area", default="", help="分区筛选（可选）")
    p9.add_argument("--page-num", default="0", help="页码，从 0 开始")
    p9.add_argument("--page-size", default="30", help="分页大小")
    p9.add_argument("--ids", default="", help="可选 UID 列表，逗号分隔")
    p9.add_argument("--timeout-sec", default="20", help="请求超时秒数")
    p9.add_argument("--retries", default="2", help="网络失败重试次数")
    p9.set_defaults(func=cmd_danmakus_fetch)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
