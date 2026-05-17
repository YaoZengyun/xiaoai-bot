from __future__ import annotations

import html
import json
import re
import time
from typing import Any

import requests
import hashlib
from urllib.parse import urlencode

from .models import BiliDynamic
from typing import Iterable


_WBI_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_WBI_MIXIN_CACHE: dict[str, tuple[str, float]] = {}
_WBI_MIXIN_CACHE_TTL_SEC = 6 * 60 * 60


def _invalidate_mixin_cache(cache_key: str) -> None:
    _WBI_MIXIN_CACHE.pop(cache_key, None)

def _extract_images_from_item(item: dict[str, Any]) -> list[str]:
    image_urls = []
    modules = item.get("modules") or {}
    module_dynamic = modules.get("module_dynamic") or {}
    major = module_dynamic.get("major") or {}
    
    # 图片动态
    draw = major.get("draw") or {}
    items = draw.get("items") or []
    if isinstance(items, list):
        for pic in items:
            if isinstance(pic, dict) and pic.get("src"):
                url = pic.get("src")
                if url.startswith("//"): url = "https:" + url
                image_urls.append(url)
                
    # 专栏文章
    article = major.get("article") or {}
    if isinstance(article, dict):
        covers = article.get("covers") or []
        if isinstance(covers, list):
            for cover in covers:
                if cover and isinstance(cover, str):
                    url = cover
                    if url.startswith("//"): url = "https:" + url
                    image_urls.append(url)

    # 视频封面
    archive = major.get("archive") or {}
    if isinstance(archive, dict):
        cover = archive.get("cover")
        if cover and isinstance(cover, str):
            url = cover
            if url.startswith("//"): url = "https:" + url
            image_urls.append(url)
            
    return image_urls



class BiliFetchError(RuntimeError):
    pass


def fetch_user_follower_stat(
    uid: int,
    session: requests.Session | None = None,
    timeout_sec: int = 12,
    cookie: str | None = None,
) -> tuple[str, int]:
    """抓取用户昵称与粉丝数（best-effort）。"""
    sess = session or requests.Session()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36"
        ),
        "Accept": "application/json",
        "Referer": f"https://space.bilibili.com/{uid}",
        "Origin": "https://space.bilibili.com",
    }
    if cookie and cookie.strip():
        headers["Cookie"] = cookie.strip()

    uname = str(uid)
    follower = -1

    try:
        info_url = "https://api.bilibili.com/x/space/wbi/acc/info"
        info_resp = sess.get(info_url, params={"mid": str(uid)}, headers=headers, timeout=timeout_sec)
        if info_resp.status_code == 200:
            info_obj = info_resp.json()
            data = (info_obj.get("data") or {}) if isinstance(info_obj, dict) else {}
            if isinstance(data, dict):
                n = str(data.get("name") or "").strip()
                if n:
                    uname = n
    except Exception:
        pass

    try:
        stat_url = "https://api.bilibili.com/x/relation/stat"
        stat_resp = sess.get(stat_url, params={"vmid": str(uid)}, headers=headers, timeout=timeout_sec)
        if stat_resp.status_code != 200:
            raise BiliFetchError(f"HTTP {stat_resp.status_code}")
        stat_obj = stat_resp.json()
        if not isinstance(stat_obj, dict):
            raise BiliFetchError("响应格式异常")
        if _is_risk_control_code(stat_obj.get("code")):
            raise BiliFetchError("触发风控(code -352/-412)")
        if stat_obj.get("code") != 0:
            raise BiliFetchError(f"接口返回 code={stat_obj.get('code')}")
        data = stat_obj.get("data") or {}
        follower = int(data.get("follower") or 0)
    except Exception as e:
        raise BiliFetchError(f"UID {uid} 粉丝数抓取失败：{e}") from e

    return (uname, follower)


def _get_mixin_key(session: requests.Session | None = None, cookie: str | None = None, timeout_sec: int = 8) -> str | None:
    cache_key = (cookie or "").strip() or "__anon__"
    cached = _WBI_MIXIN_CACHE.get(cache_key)
    if cached:
        mixin, cached_at = cached
        if (time.time() - cached_at) <= _WBI_MIXIN_CACHE_TTL_SEC and mixin:
            return mixin
        _invalidate_mixin_cache(cache_key)

    sess = session or requests.Session()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36"
        ),
        "Accept": "application/json, text/javascript, */*; q=0.01",
    }
    if cookie and cookie.strip():
        headers["Cookie"] = cookie.strip()

    try:
        url = "https://api.bilibili.com/x/web-interface/nav"
        r = sess.get(url, headers=headers, timeout=timeout_sec)
        if r.status_code == 200:
            try:
                j = r.json()
                data = j.get("data") or {}
                wbi_img = data.get("wbi_img") or {}
                if isinstance(wbi_img, dict):
                    img_url = str(wbi_img.get("img_url") or "").strip()
                    sub_url = str(wbi_img.get("sub_url") or "").strip()

                    def _basename(url: str) -> str:
                        return url.rsplit("/", 1)[-1].split(".", 1)[0]

                    img_key = _basename(img_url) if img_url else ""
                    sub_key = _basename(sub_url) if sub_url else ""
                    if img_key and sub_key:
                        raw = img_key + sub_key
                        mixin = "".join(raw[i] for i in _WBI_MIXIN_KEY_ENC_TAB)[:32]
                        if mixin:
                            _WBI_MIXIN_CACHE[cache_key] = (mixin, time.time())
                            return mixin
            except Exception:
                pass

        # 尝试兜底：直接请求首页并从 HTML 中寻找 mixin key 字符串片段
        r2 = sess.get("https://www.bilibili.com", headers=headers, timeout=timeout_sec)
        if r2.status_code == 200 and r2.text:
            m = re.search(r"mixin_key\W*[:=]\W*'([a-zA-Z0-9_-]{8,})'", r2.text)
            if m:
                mixin = m.group(1)
                _WBI_MIXIN_CACHE[cache_key] = (mixin, time.time())
                return mixin
    except Exception:
        return None
    return None


def _wbi_sign_params(params: dict[str, str], mixin: str) -> dict[str, str]:
    query = urlencode(sorted(params.items()))
    query = re.sub(r"['!()*]", "", query)
    signed = dict(params)
    signed["w_rid"] = hashlib.md5((query + mixin).encode("utf-8")).hexdigest()
    return signed


def fetch_user_level_via_wbi(
    uid: int,
    session: requests.Session | None = None,
    cookie: str | None = None,
    timeout_sec: int = 8,
) -> int | None:
    """使用 WBI 签名调用 x/space/wbi/acc/info 获取用户等级，返回等级整数或 None。"""
    sess = session or requests.Session()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36"
        ),
        "Accept": "application/json",
    }
    if cookie and cookie.strip():
        headers["Cookie"] = cookie.strip()

    cache_key = (cookie or "").strip() or "__anon__"

    try:
        api = "https://api.bilibili.com/x/space/wbi/acc/info"
        params = {"mid": str(int(uid)), "wts": str(int(time.time()))}
        for attempt in range(2):
            mixin = _get_mixin_key(sess, cookie=cookie, timeout_sec=max(4, int(timeout_sec)))
            if not mixin:
                return None

            resp = sess.get(api, params=_wbi_sign_params(params, mixin), headers=headers, timeout=timeout_sec)
            if resp.status_code != 200:
                if resp.status_code in {403, 412}:
                    _invalidate_mixin_cache(cache_key)
                    continue
                return None

            try:
                obj = resp.json()
            except Exception:
                return None

            if not isinstance(obj, dict):
                return None

            code = obj.get("code")
            if code != 0:
                if str(code) in {"-352", "-403", "-412"}:
                    _invalidate_mixin_cache(cache_key)
                    continue
                return None

            data = obj.get("data") or {}
            if not isinstance(data, dict):
                return None
            level_info = data.get("level_info") or {}
            lv = data.get("level") or data.get("current_level") or level_info.get("current_level")
            try:
                return int(lv) if lv is not None else None
            except Exception:
                return None
    except Exception:
        return None
    return None


def _is_risk_control_code(code: Any) -> bool:
    return str(code) in {"-352", "-412"}


# 进程内缓存：避免每轮都重复请求 detail 接口，降低 412 触发概率。
_DETAIL_TEXT_CACHE: dict[str, str] = {}


def _normalize_dynamic_text(text: str) -> str:
    s = html.unescape((text or "").strip())
    if not s:
        return ""

    # 清理常见富文本占位
    replacements = [
        "[p]",
        "[/p]",
        "网页链接",
        "\u200b",
    ]
    for t in replacements:
        s = s.replace(t, " ")

    # 合并多余空白
    s = " ".join(s.split())
    return s.strip()


def _extract_text_from_desc(desc: Any) -> str:
    if not isinstance(desc, dict):
        return ""

    raw = _normalize_dynamic_text(str(desc.get("text") or ""))
    if raw:
        return raw

    nodes = desc.get("rich_text_nodes") or []
    if isinstance(nodes, list) and nodes:
        parts: list[str] = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            t = str(node.get("text") or node.get("orig_text") or "")
            if t:
                parts.append(t)
        merged = _normalize_dynamic_text("".join(parts))
        if merged:
            return merged

    return ""


def _extract_text_from_web_item(item: dict[str, Any]) -> str:
    modules = item.get("modules") or {}
    module_dynamic = modules.get("module_dynamic") or {}
    module_author = modules.get("module_author") or {}

    desc = module_dynamic.get("desc") or {}
    raw = _extract_text_from_desc(desc)
    if raw:
        return raw

    major = module_dynamic.get("major") or {}
    major_type = str(major.get("type") or "")

    # 视频动态
    archive = major.get("archive") or {}
    if isinstance(archive, dict):
        title = _normalize_dynamic_text(str(archive.get("title") or ""))
        if title:
            return f"视频动态：{title}"

    # 专栏动态
    article = major.get("article") or {}
    if isinstance(article, dict):
        title = _normalize_dynamic_text(str(article.get("title") or ""))
        if title:
            return f"专栏动态：{title}"

    # 图文/图片动态
    draw = major.get("draw") or {}
    if isinstance(draw, dict):
        items = draw.get("items") or []
        if isinstance(items, list) and len(items) > 0:
            return f"图片动态（{len(items)} 张）"
        if major_type == "MAJOR_TYPE_DRAW":
            return "图片动态"

    # 预约/附加信息
    additional = module_dynamic.get("additional") or {}
    reserve = additional.get("reserve") if isinstance(additional, dict) else None
    if isinstance(reserve, dict):
        title = _normalize_dynamic_text(str(reserve.get("title") or ""))
        if title:
            return title

    author = _normalize_dynamic_text(str(module_author.get("name") or ""))
    if author:
        return f"{author} 发布了新动态"

    return ""


def _extract_author_level(module_author: dict[str, Any]) -> int | None:
    level_info = module_author.get("level_info") or {}
    raw = (
        level_info.get("current_level")
        or level_info.get("level")
        or module_author.get("level")
        or module_author.get("current_level")
    )
    try:
        level = int(raw)
        return level if level >= 0 else None
    except Exception:
        return None


def _extract_author_uid(module_author: dict[str, Any]) -> int | None:
    raw = module_author.get("mid") or module_author.get("uid") or module_author.get("user_id")
    try:
        uid = int(raw)
        return uid if uid > 0 else None
    except Exception:
        return None


def _build_dynamic_from_web_item(
    item: dict[str, Any],
    topic_id: int | None = None,
    topic_name: str | None = None,
) -> BiliDynamic | None:
    dynamic_id = str(item.get("id_str") or item.get("id") or "").strip()
    if not dynamic_id:
        return None

    modules = item.get("modules") or {}
    module_author = modules.get("module_author") or {}
    text = _extract_text_from_web_item(item)
    ts = int(module_author.get("pub_ts") or item.get("timestamp") or 0)
    author = module_author.get("name")
    author_uid = _extract_author_uid(module_author)
    author_level = _extract_author_level(module_author)
    dyn_url = f"https://t.bilibili.com/{dynamic_id}"
    image_urls = _extract_images_from_item(item)

    return BiliDynamic(
        dynamic_id=dynamic_id,
        text=text,
        url=dyn_url,
        timestamp=ts,
        author=author,
        image_urls=image_urls,
        author_uid=author_uid,
        author_level=author_level,
        topic_id=topic_id,
        topic_name=topic_name,
    )


def _build_dynamic_from_card_item(
    item: dict[str, Any],
    topic_id: int | None = None,
    topic_name: str | None = None,
) -> BiliDynamic | None:
    desc = item.get("desc") or {}
    dynamic_id = str(desc.get("dynamic_id") or desc.get("dynamic_id_str") or "").strip()
    if not dynamic_id:
        return None

    ts = int(desc.get("timestamp") or 0)
    card_raw = item.get("card")
    card_obj: dict[str, Any] = {}
    if isinstance(card_raw, str):
        try:
            card_obj = json.loads(card_raw)
        except Exception:
            card_obj = {}
    elif isinstance(card_raw, dict):
        card_obj = card_raw

    text = _normalize_dynamic_text(_extract_text_from_dynamic_card(card_obj))
    author = None
    author_uid = None
    author_level = None
    if isinstance(card_obj.get("user"), dict):
        user_obj = card_obj["user"]
        author = user_obj.get("uname")
        try:
            author_uid = int(user_obj.get("uid") or 0) or None
        except Exception:
            author_uid = None
        if isinstance(user_obj.get("level_info"), dict):
            try:
                author_level = int(user_obj["level_info"].get("current_level") or 0) or None
            except Exception:
                author_level = None

    dyn_url = f"https://t.bilibili.com/{dynamic_id}"
    return BiliDynamic(
        dynamic_id=dynamic_id,
        text=text,
        url=dyn_url,
        timestamp=ts,
        author=author,
        image_urls=[],
        author_uid=author_uid,
        author_level=author_level,
        topic_id=topic_id,
        topic_name=topic_name,
    )


def _extract_topic_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("items", "cards", "card_list", "dynamic_list", "topic_card_list"):
        val = data.get(key)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]

    for key in ("data", "topic_detail", "topic_card", "topic_dynamic", "topic"):
        val = data.get(key)
        if isinstance(val, dict):
            out = _extract_topic_items(val)
            if out:
                return out

    return []


def _extract_topic_name(data: dict[str, Any]) -> str | None:
    for key in ("topic_name", "name", "topicTitle"):
        raw = data.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()

    for key in ("topic_detail", "topic_info", "topic"):
        val = data.get(key)
        if isinstance(val, dict):
            out = _extract_topic_name(val)
            if out:
                return out
    return None


def fetch_topic_dynamics(
    topic_id: int,
    limit: int = 20,
    session: requests.Session | None = None,
    timeout_sec: int = 15,
    cookie: str | None = None,
    topic_url: str | None = None,
) -> list[BiliDynamic]:
    sess = session or requests.Session()
    referer = (topic_url or f"https://www.bilibili.com/v/topic/detail?topic_id={int(topic_id)}").strip()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36",
        "Accept": "application/json",
        "Referer": referer,
        "Origin": "https://www.bilibili.com",
    }
    if cookie and cookie.strip():
        headers["Cookie"] = cookie.strip()

    endpoints = [
        ("https://api.bilibili.com/x/topic/web/details", {"topic_id": str(int(topic_id))}),
        ("https://api.bilibili.com/x/topic/web/dynamic", {"topic_id": str(int(topic_id)), "offset": ""}),
    ]

    last_err: Exception | None = None
    topic_name: str | None = None
    for url, params in endpoints:
        try:
            resp = sess.get(url, params=params, headers=headers, timeout=timeout_sec)
            if resp.status_code == 412:
                raise BiliFetchError(
                    "触发 B 站风控(HTTP 412)。请更新 config.yaml 中 bilibili_cookie（至少 SESSDATA）后重试。"
                )
            if resp.status_code != 200:
                raise BiliFetchError(f"HTTP {resp.status_code}: {resp.text[:200]}")

            obj = resp.json()
            if isinstance(obj, dict) and _is_risk_control_code(obj.get("code")):
                raise BiliFetchError("触发 B 站风控(code -352/-412)。")
            if isinstance(obj, dict) and obj.get("code") not in (0, "0", None):
                raise BiliFetchError(f"接口返回 code={obj.get('code')}")

            data = (obj.get("data") or {}) if isinstance(obj, dict) else {}
            if not isinstance(data, dict):
                raise BiliFetchError("响应格式异常")

            topic_name = _extract_topic_name(data)
            items = _extract_topic_items(data)
            results: list[BiliDynamic] = []
            for item in items:
                dyn = None
                if isinstance(item.get("modules"), dict):
                    dyn = _build_dynamic_from_web_item(item, topic_id=topic_id, topic_name=topic_name)
                elif isinstance(item.get("card"), (str, dict)) or isinstance(item.get("desc"), dict):
                    dyn = _build_dynamic_from_card_item(item, topic_id=topic_id, topic_name=topic_name)

                if dyn is None:
                    continue
                results.append(dyn)
                if len(results) >= limit:
                    break

            if results:
                return results
        except BiliFetchError as e:
            last_err = e
            continue
        except Exception as e:
            last_err = e
            continue

    if last_err is not None:
        # API 未给出有效结果，尝试通过 Playwright 从话题网页的“最新”模块兜底抓取。
        # 仅在提供 topic_url 时尝试；此处为 best-effort，不抛出更具体错误以保留原始异常语义。
        if topic_url:
            try:
                from playwright.sync_api import sync_playwright
                import re as _re
                import time as _time

                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True)
                    page = browser.new_page()
                    page.goto(topic_url, timeout=30000)
                    try:
                        page.wait_for_load_state("networkidle", timeout=15000)
                    except Exception:
                        # best-effort wait; proceed even if timed out
                        pass
                    # 尝试点击“最新”标签以确保显示最新模块（若存在）
                    try:
                        btn = page.query_selector("button:has-text(\"最新\")")
                        if not btn:
                            btn = page.query_selector("text=最新")
                        if btn:
                            btn.click()
                            page.wait_for_timeout(800)
                    except Exception:
                        pass

                    # 常见卡片选择器集合，兼容多种页面结构
                    cards = page.query_selector_all(
                        ".list__topic-card, .card-topic-item, .topic-card, .topic-list-item"
                    )
                    # found cards count (debugging removed)
                    results: list[BiliDynamic] = []
                    for c in cards[: max(0, int(limit))]:
                        try:
                            # 优先读取 data-mid 属性
                            mid_attr = None
                            try:
                                mid_attr = c.get_attribute("data-mid")
                            except Exception:
                                mid_attr = None
                            if not mid_attr:
                                # avatar 节点可能携带 data-mid
                                try:
                                    avatar = c.query_selector("[data-mid]")
                                    if avatar:
                                        mid_attr = avatar.get_attribute("data-mid")
                                except Exception:
                                    mid_attr = None

                            try:
                                uid = int(str(mid_attr)) if mid_attr else None
                            except Exception:
                                uid = None

                            # 尝试提取跳转链接或动态 id
                            dyn_id = ""
                            try:
                                a = c.query_selector("a[href*='t.bilibili.com']") or c.query_selector("a[href*='/dynamic/']")
                                if a:
                                    href = a.get_attribute("href") or ""
                                    m = _re.search(r"/([0-9]{5,})", href)
                                    if m:
                                        dyn_id = m.group(1)
                            except Exception:
                                dyn_id = ""

                            # 文本摘取（多尝试不同类名）
                            txt = ""
                            try:
                                for sel in (".content", ".desc", ".topic-card__desc", ".card-desc", ".text"):
                                    node = c.query_selector(sel)
                                    if node:
                                        t = node.inner_text().strip()
                                        if t:
                                            txt = t
                                            break
                            except Exception:
                                txt = ""

                            ts_val = int(_time.time())
                            dyn_url = f"https://t.bilibili.com/{dyn_id}" if dyn_id else (topic_url or "")

                            results.append(
                                BiliDynamic(
                                    dynamic_id=dyn_id or "",
                                    text=txt,
                                    url=dyn_url,
                                    timestamp=ts_val,
                                    author=None,
                                    image_urls=[],
                                    author_uid=uid,
                                    author_level=None,
                                    topic_id=topic_id,
                                    topic_name=topic_name,
                                )
                            )
                        except Exception:
                            continue

                    try:
                        browser.close()
                    except Exception:
                        pass

                    if results:
                        return results
            except Exception:
                # Playwright 失败后仍然保留原始异常处理逻辑
                pass

    if last_err is None:
        raise BiliFetchError("话题动态抓取失败：未知错误")
    if isinstance(last_err, BiliFetchError):
        raise last_err
    raise BiliFetchError(f"话题动态抓取失败：{last_err}")


def _fetch_detail_text(
    dynamic_id: str,
    session: requests.Session,
    headers: dict[str, str],
    timeout_sec: int,
) -> str:
    did = (dynamic_id or "").strip()
    if not did:
        return ""

    try:
        url = "https://api.bilibili.com/x/polymer/web-dynamic/v1/detail"
        resp = session.get(
            url,
            params={"id": did},
            headers=headers,
            timeout=timeout_sec,
        )
        if resp.status_code == 412:
            legacy = _fetch_legacy_detail_text(did, session, headers, timeout_sec)
            if legacy:
                return legacy
            return "__HTTP412__"
        if resp.status_code != 200:
            return _fetch_legacy_detail_text(did, session, headers, timeout_sec)

        obj = resp.json()
        if not isinstance(obj, dict):
            return _fetch_legacy_detail_text(did, session, headers, timeout_sec)

        if _is_risk_control_code(obj.get("code")):
            return "__HTTP412__"

        if obj.get("code") != 0:
            return _fetch_legacy_detail_text(did, session, headers, timeout_sec)

        item = ((obj.get("data") or {}).get("item") or {})
        if not isinstance(item, dict):
            return _fetch_legacy_detail_text(did, session, headers, timeout_sec)

        modules = item.get("modules") or {}
        module_dynamic = modules.get("module_dynamic") or {}

        text = _extract_text_from_desc(module_dynamic.get("desc"))
        if text:
            return text

        # 兜底再复用主解析逻辑。
        web_text = _extract_text_from_web_item(item)
        if web_text and not web_text.startswith("图片动态"):
            return web_text
        return _fetch_legacy_detail_text(did, session, headers, timeout_sec)
    except Exception:
        return _fetch_legacy_detail_text(did, session, headers, timeout_sec)


def _fetch_legacy_detail_text(
    dynamic_id: str,
    session: requests.Session,
    headers: dict[str, str],
    timeout_sec: int,
) -> str:
    did = (dynamic_id or "").strip()
    if not did:
        return ""
    try:
        url = "https://api.vc.bilibili.com/dynamic_svr/v1/dynamic_svr/get_dynamic_detail"
        resp = session.get(url, params={"dynamic_id": did}, headers=headers, timeout=timeout_sec)
        if resp.status_code != 200:
            return ""

        obj = resp.json()
        if not isinstance(obj, dict) or obj.get("code") not in (0, "0", None):
            return ""

        card = (((obj.get("data") or {}).get("card")) or {})
        card_raw = card.get("card") if isinstance(card, dict) else None
        card_obj: dict[str, Any] = {}
        if isinstance(card_raw, str):
            try:
                card_obj = json.loads(card_raw)
            except Exception:
                card_obj = {}
        elif isinstance(card_raw, dict):
            card_obj = card_raw

        text = _normalize_dynamic_text(_extract_text_from_dynamic_card(card_obj))
        return text
    except Exception:
        return ""


def _extract_text_from_dynamic_card(card: dict[str, Any]) -> str:
    """Best-effort: support common dynamic card structures.

    B 站动态结构经常变化，这里尽量解析出可读文本。
    """

    def pick(*paths: tuple[str, ...]) -> str | None:
        for path in paths:
            cur: Any = card
            ok = True
            for key in path:
                if isinstance(cur, dict) and key in cur:
                    cur = cur[key]
                else:
                    ok = False
                    break
            if ok and isinstance(cur, str) and cur.strip():
                return cur
        return None

    candidates = [
        pick(("item", "description")),
        pick(("item", "content")),
        pick(("item", "title")),
        pick(("item", "summary")),
        pick(("desc",)),
    ]

    for text in candidates:
        if text:
            return html.unescape(text).strip()

    # 有些卡片是嵌套 JSON 字符串
    for key in ("origin", "origin_extend_json", "content"):
        if key in card and isinstance(card[key], str):
            s = card[key]
            if len(s) > 2 and (s.strip().startswith("{") or s.strip().startswith("[")):
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        t = _extract_text_from_dynamic_card(obj)
                        if t:
                            return t
                except Exception:
                    pass

    return ""


def fetch_latest_dynamics(
    host_uid: int,
    limit: int = 20,
    session: requests.Session | None = None,
    timeout_sec: int = 15,
    cookie: str | None = None,
) -> list[BiliDynamic]:
    """抓取指定 UID 最新动态（best-effort）。

    采用 B 站公开可访问的动态接口（可能变动/限流）。
    """

    sess = session or requests.Session()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36",
        "Accept": "application/json",
        "Referer": f"https://space.bilibili.com/{host_uid}/dynamic",
        "Origin": "https://space.bilibili.com",
    }
    if cookie and cookie.strip():
        headers["Cookie"] = cookie.strip()

    results: list[BiliDynamic] = []

    # 优先新接口
    try:
        web_url = "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space"
        web_resp = sess.get(
            web_url,
            params={"host_mid": str(host_uid), "offset": ""},
            headers=headers,
            timeout=timeout_sec,
        )
        if web_resp.status_code == 200:
            web_data = web_resp.json()
            if isinstance(web_data, dict) and _is_risk_control_code(web_data.get("code")):
                raise BiliFetchError(
                    "触发 B 站风控(code -352/-412)。请更新 config.yaml 中 bilibili_cookie（至少 SESSDATA），"
                    "并在浏览器保持登录后重试。"
                )

            if isinstance(web_data, dict) and web_data.get("code") == 0:
                items = (((web_data.get("data") or {}).get("items")) or [])
                detail_enabled = True
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    dynamic_id = str(item.get("id_str") or item.get("id") or "").strip()
                    if not dynamic_id:
                        continue

                    modules = item.get("modules") or {}
                    module_author = modules.get("module_author") or {}

                    text = _extract_text_from_web_item(item)
                    if (not text) or text.startswith("图片动态"):
                        cached = _DETAIL_TEXT_CACHE.get(dynamic_id)
                        if cached:
                            text = cached
                        elif detail_enabled:
                            # 列表接口中部分图文/图片动态正文为空，补查详情接口拿完整文案。
                            detail_text = _fetch_detail_text(dynamic_id, sess, headers, timeout_sec)
                            if detail_text == "__HTTP412__":
                                detail_enabled = False
                            elif detail_text:
                                text = detail_text
                                _DETAIL_TEXT_CACHE[dynamic_id] = detail_text

                    ts = int(module_author.get("pub_ts") or 0)
                    author = module_author.get("name")
                    dyn_url = f"https://t.bilibili.com/{dynamic_id}"
                    image_urls = _extract_images_from_item(item)

                    results.append(
                        BiliDynamic(
                            dynamic_id=dynamic_id,
                            text=text,
                            url=dyn_url,
                            timestamp=ts,
                            author=author,
                            image_urls=image_urls,
                        )
                    )
                    if len(results) >= limit:
                        break
        elif web_resp.status_code == 412:
            raise BiliFetchError(
                "触发 B 站风控(HTTP 412)。请在 config.yaml 中设置 bilibili_cookie 后重试。"
            )
    except BiliFetchError:
        raise
    except Exception:
        # 保持容错，进入旧接口兜底
        pass

    # 旧接口兜底
    if not results:
        url = "https://api.vc.bilibili.com/dynamic_svr/v1/dynamic_svr/space_history"
        params = {
            "host_uid": str(host_uid),
            "offset_dynamic_id": "0",
            "need_top": "1",
        }

        resp = sess.get(url, params=params, headers=headers, timeout=timeout_sec)
        if resp.status_code == 412:
            raise BiliFetchError(
                "触发 B 站风控(HTTP 412)。请更新 config.yaml 中 bilibili_cookie（至少 SESSDATA）后重试。"
            )
        if resp.status_code != 200:
            raise BiliFetchError(f"HTTP {resp.status_code}: {resp.text[:200]}")

        data = resp.json()
        if isinstance(data, dict) and _is_risk_control_code(data.get("code")):
            raise BiliFetchError(
                "触发 B 站风控(code -352/-412)。请更新 config.yaml 中 bilibili_cookie（至少 SESSDATA）后重试。"
            )
        if not isinstance(data, dict) or data.get("code") not in (0, "0", None):
            raise BiliFetchError(f"Unexpected response: {str(data)[:200]}")

        cards = (((data.get("data") or {}).get("cards")) or [])
        for c in cards:
            if not isinstance(c, dict):
                continue
            desc = c.get("desc") or {}
            dynamic_id = str(desc.get("dynamic_id") or desc.get("dynamic_id_str") or "").strip()
            if not dynamic_id:
                continue
            ts = int(desc.get("timestamp") or 0)

            card_raw = c.get("card")
            card_obj: dict[str, Any] = {}
            if isinstance(card_raw, str):
                try:
                    card_obj = json.loads(card_raw)
                except Exception:
                    card_obj = {}
            elif isinstance(card_raw, dict):
                card_obj = card_raw

            text = _normalize_dynamic_text(_extract_text_from_dynamic_card(card_obj))
            author = None
            if isinstance(card_obj.get("user"), dict):
                author = card_obj["user"].get("uname")

            dyn_url = f"https://t.bilibili.com/{dynamic_id}"
            
            image_urls = []
            if "item" in card_obj and isinstance(card_obj["item"], dict):
                pics = card_obj["item"].get("pictures") or []
                if isinstance(pics, list):
                    for pic in pics:
                        if isinstance(pic, dict) and pic.get("img_src"):
                            url = pic.get("img_src")
                            if url.startswith("//"): url = "https:" + url
                            image_urls.append(url)
                            
            results.append(
                BiliDynamic(
                    dynamic_id=dynamic_id,
                    text=text,
                    url=dyn_url,
                    timestamp=ts,
                    author=author,
                    image_urls=image_urls,
                )
            )
            if len(results) >= limit:
                break

    # 按时间升序，便于依次发帖
    results.sort(key=lambda d: d.timestamp or 0)

    # 兜底：如果 timestamp 缺失，尽量保持顺序
    if not results:
        return []

    now = int(time.time())
    normalized: list[BiliDynamic] = []
    for d in results:
        normalized.append(
            BiliDynamic(
                dynamic_id=d.dynamic_id,
                text=d.text,
                url=d.url,
                timestamp=d.timestamp or now,
                author=d.author,
                image_urls=d.image_urls,
            )
        )
    return normalized


def fetch_user_level_via_playwright(
    uid: int,
    timeout_sec: int = 15,
    user_data_dir: str | None = None,
) -> int | None:
    """Best-effort: 使用 Playwright 打开用户空间页面并尝试解析等级（如 Lv3）。

    返回等级整数或 None（表示未解析到）。此函数为轻量级兜底，可能随页面变化失效。
    """
    try:
        from playwright.sync_api import sync_playwright
        import re

        url = f"https://space.bilibili.com/{int(uid)}"
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(url, timeout=max(10000, int(timeout_sec) * 1000))
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass

            # 尝试若干候选选择器，寻找包含 Lv\d 的文本
            selectors = [
                ".vip-item .level-max",
                ".level-info__current",
                "[class*=level]",
                "[class*=Lv]",
                "[data-level]",
                ".user-card__level",
            ]
            for sel in selectors:
                try:
                    nodes = page.query_selector_all(sel)
                    for n in nodes:
                        try:
                            txt = (n.inner_text() or "").strip()
                            if not txt:
                                continue
                            m = re.search(r"Lv\s*(\d+)", txt)
                            if not m:
                                m = re.search(r"等级\D*(\d+)", txt)
                            if not m:
                                m = re.search(r"(\d+)级", txt)
                            if m:
                                try:
                                    lvl = int(m.group(1))
                                    try:
                                        browser.close()
                                    except Exception:
                                        pass
                                    return lvl
                                except Exception:
                                    continue
                        except Exception:
                            continue
                except Exception:
                    continue

            # 兜底：在页面文本中搜索 LvN 模式
            try:
                body = page.content() or ""
                m = re.search(r"Lv\s*(\d+)", body)
                if not m:
                    m = re.search(r"等级\D*(\d+)", body)
                if not m:
                    m = re.search(r"(\d+)级", body)
                if m:
                    try:
                        lvl = int(m.group(1))
                        try:
                            browser.close()
                        except Exception:
                            pass
                        return lvl
                    except Exception:
                        pass
            except Exception:
                pass

            try:
                browser.close()
            except Exception:
                pass
    except Exception:
        pass
    return None
