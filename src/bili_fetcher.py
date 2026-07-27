from __future__ import annotations

import html
import json
import time
from typing import Any

import requests

from .models import BiliDynamic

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
