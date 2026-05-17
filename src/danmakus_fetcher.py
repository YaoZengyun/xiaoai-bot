from __future__ import annotations

from dataclasses import dataclass
from typing import Any
import time

import requests
from requests.exceptions import ReadTimeout


class DanmakusFetchError(RuntimeError):
    pass


DEFAULT_DANMAKUS_FILTER_URL = "https://ukamnads.icu/api/v2/channel/filter"
_CACHE_TTL_SEC = 900
_CHANNEL_PAGE_CACHE: dict[str, tuple[float, "DanmakusChannelPage"]] = {}
_LATEST_LIVE_CACHE: dict[int, tuple[float, "DanmakusLatestLiveMetrics | None"]] = {}


@dataclass(frozen=True)
class DanmakusChannel:
    uid: int
    uname: str
    is_living: bool
    room_id: str
    title: str
    danmakus_count: int
    watch_count: int
    online_rank: int
    total_income: float
    max_online_count: int
    last_live_income: float


@dataclass(frozen=True)
class DanmakusChannelPage:
    total: int
    page_num: int
    page_size: int
    has_more: bool
    channels: list[DanmakusChannel]


@dataclass(frozen=True)
class DanmakusLatestLiveMetrics:
    uid: int
    title: str
    max_online_count: int
    total_income: float
    watch_count: int
    start_date_ms: int
    stop_date_ms: int


def fetch_danmakus_channels(
    *,
    api_url: str = DEFAULT_DANMAKUS_FILTER_URL,
    type_id: int = 1,
    range_minutes: int = 10,
    keyword: str = "",
    area: str | None = None,
    page_num: int = 0,
    page_size: int = 30,
    ids: list[int] | None = None,
    timeout_sec: int = 45,
    retries: int = 2,
    session: requests.Session | None = None,
) -> DanmakusChannelPage:
    cache_key = (
        f"{api_url}|{int(type_id)}|{int(range_minutes)}|{(keyword or '').strip()}|"
        f"{(area or '')}|{int(page_num)}|{max(1, int(page_size))}|{','.join(str(int(x)) for x in (ids or []))}"
    )

    def _get_cached_page() -> DanmakusChannelPage | None:
        hit = _CHANNEL_PAGE_CACHE.get(cache_key)
        if not hit:
            return None
        ts, page = hit
        if time.time() - float(ts) <= _CACHE_TTL_SEC:
            return page
        return None

    sess = session or requests.Session()
    payload: dict[str, Any] = {
        "type": int(type_id),
        "range": int(range_minutes),
        "keyword": (keyword or "").strip(),
        "area": (area or None),
        "pageNum": int(page_num),
        "pageSize": max(1, int(page_size)),
        "ids": [int(x) for x in ids] if ids else None,
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    last_err: Exception | None = None
    resp = None
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        # Danmakus API may respond slowly (30s+), so keep connect timeout short and
        # gradually increase read timeout to avoid failing on transient slowness.
        connect_timeout = 6
        read_timeout = max(20, int(timeout_sec)) + attempt * 12
        try:
            resp = sess.post(
                api_url,
                headers=headers,
                json=payload,
                timeout=(connect_timeout, read_timeout),
            )
            break
        except ReadTimeout as e:
            last_err = e
            if attempt < attempts - 1:
                time.sleep(0.8 + attempt * 0.6)
                continue
        except Exception as e:
            last_err = e
            if attempt < attempts - 1:
                time.sleep(0.6 + attempt * 0.4)
                continue

    if resp is None:
        cached = _get_cached_page()
        if cached is not None:
            return cached
        raise DanmakusFetchError(f"请求 Danmakus 失败: {last_err}") from last_err

    if resp.status_code != 200:
        cached = _get_cached_page()
        if cached is not None:
            return cached
        raise DanmakusFetchError(f"Danmakus HTTP {resp.status_code}: {resp.text[:200]}")
    resp.encoding = "utf-8"

    try:
        obj = resp.json()
    except Exception as e:
        cached = _get_cached_page()
        if cached is not None:
            return cached
        raise DanmakusFetchError(f"Danmakus 返回非 JSON: {e}") from e

    code = int(obj.get("code") or -1) if isinstance(obj, dict) else -1
    if code != 200:
        msg = ""
        if isinstance(obj, dict):
            msg = str(obj.get("message") or "")
        cached = _get_cached_page()
        if cached is not None:
            return cached
        raise DanmakusFetchError(f"Danmakus 业务错误 code={code} msg={msg}")

    data = (obj.get("data") or {}) if isinstance(obj, dict) else {}
    raw_items = list((data.get("data") or []))
    channels: list[DanmakusChannel] = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        living = (it.get("livingInfo") or {}) if isinstance(it.get("livingInfo"), dict) else {}
        channels.append(
            DanmakusChannel(
                uid=int(it.get("uId") or 0),
                uname=str(it.get("uName") or ""),
                is_living=bool(it.get("isLiving") or False),
                room_id=str(it.get("roomId") or ""),
                title=str((living.get("title") or it.get("title") or "")),
                danmakus_count=int(living.get("danmakusCount") or 0),
                watch_count=int(living.get("watchCount") or 0),
                online_rank=int(living.get("onlineRank") or 0),
                total_income=float(living.get("totalIncome") or 0.0),
                max_online_count=int(living.get("maxOnlineCount") or 0),
                last_live_income=float(it.get("lastLiveIncome") or 0.0),
            )
        )

    page = DanmakusChannelPage(
        total=int(data.get("total") or 0),
        page_num=int(data.get("pageNum") or page_num),
        page_size=int(data.get("pageSize") or page_size),
        has_more=bool(data.get("hasMore") or False),
        channels=channels,
    )
    _CHANNEL_PAGE_CACHE[cache_key] = (time.time(), page)
    return page


def fetch_danmakus_latest_live_metrics(
    uid: int,
    *,
    timeout_sec: int = 45,
    retries: int = 2,
    session: requests.Session | None = None,
) -> DanmakusLatestLiveMetrics | None:
    cache_uid = int(uid)

    def _get_cached_latest() -> DanmakusLatestLiveMetrics | None:
        hit = _LATEST_LIVE_CACHE.get(cache_uid)
        if not hit:
            return None
        ts, data = hit
        if time.time() - float(ts) <= _CACHE_TTL_SEC:
            return data
        return None

    sess = session or requests.Session()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36",
        "Accept": "application/json",
    }
    url = f"https://ukamnads.icu/api/v2/channel?uid={cache_uid}"

    last_err: Exception | None = None
    resp = None
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        connect_timeout = 6
        read_timeout = max(20, int(timeout_sec)) + attempt * 12
        try:
            resp = sess.get(url, headers=headers, timeout=(connect_timeout, read_timeout))
            break
        except ReadTimeout as e:
            last_err = e
            if attempt < attempts - 1:
                time.sleep(0.8 + attempt * 0.6)
                continue
        except Exception as e:
            last_err = e
            if attempt < attempts - 1:
                time.sleep(0.6 + attempt * 0.4)
                continue

    if resp is None:
        cached = _get_cached_latest()
        if cached is not None:
            return cached
        raise DanmakusFetchError(f"请求 Danmakus channel 详情失败: {last_err}") from last_err
    if resp.status_code != 200:
        cached = _get_cached_latest()
        if cached is not None:
            return cached
        raise DanmakusFetchError(f"Danmakus channel HTTP {resp.status_code}: {resp.text[:200]}")
    resp.encoding = "utf-8"

    try:
        obj = resp.json()
    except Exception as e:
        cached = _get_cached_latest()
        if cached is not None:
            return cached
        raise DanmakusFetchError(f"Danmakus channel 返回非 JSON: {e}") from e

    code = int(obj.get("code") or -1) if isinstance(obj, dict) else -1
    if code != 200:
        msg = str((obj.get("message") if isinstance(obj, dict) else "") or "")
        cached = _get_cached_latest()
        if cached is not None:
            return cached
        raise DanmakusFetchError(f"Danmakus channel 业务错误 code={code} msg={msg}")

    data = (obj.get("data") or {}) if isinstance(obj, dict) else {}
    lives = list(data.get("lives") or [])
    if not lives:
        _LATEST_LIVE_CACHE[cache_uid] = (time.time(), None)
        return None

    def _ts(x: dict[str, Any]) -> int:
        return int(x.get("stopDate") or x.get("startDate") or 0)

    latest = max((x for x in lives if isinstance(x, dict)), key=_ts, default=None)
    if latest is None:
        _LATEST_LIVE_CACHE[cache_uid] = (time.time(), None)
        return None

    metrics = DanmakusLatestLiveMetrics(
        uid=cache_uid,
        title=str(latest.get("title") or ""),
        max_online_count=max(0, int(latest.get("maxOnlineCount") or 0)),
        total_income=float(latest.get("totalIncome") or 0.0),
        watch_count=max(0, int(latest.get("watchCount") or 0)),
        start_date_ms=max(0, int(latest.get("startDate") or 0)),
        stop_date_ms=max(0, int(latest.get("stopDate") or 0)),
    )
    _LATEST_LIVE_CACHE[cache_uid] = (time.time(), metrics)
    return metrics
