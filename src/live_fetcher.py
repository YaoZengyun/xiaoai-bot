from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import requests


class BiliLiveFetchError(RuntimeError):
    pass


@dataclass(frozen=True)
class LiveStatus:
    uid: int
    is_live: bool
    uname: str | None
    title: str | None
    room_id: str | None
    online: int = 0

    @property
    def room_url(self) -> str:
        rid = (self.room_id or "").strip()
        if not rid:
            return ""
        return f"https://live.bilibili.com/{rid}"


def fetch_live_statuses(
    uids: list[int],
    session: requests.Session | None = None,
    timeout_sec: int = 15,
    cookie: str | None = None,
) -> dict[int, LiveStatus]:
    if not uids:
        return {}

    sess = session or requests.Session()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36",
        "Accept": "application/json",
        "Origin": "https://live.bilibili.com",
        "Referer": "https://live.bilibili.com/",
    }
    if cookie and cookie.strip():
        headers["Cookie"] = cookie.strip()

    # 官方常用接口，支持批量 UID 查询。
    url = "https://api.live.bilibili.com/room/v1/Room/get_status_info_by_uids"
    data = []
    for uid in uids:
        data.append(("uids[]", str(uid)))

    resp = sess.post(url, data=data, headers=headers, timeout=timeout_sec)
    if resp.status_code == 412:
        raise BiliLiveFetchError("直播状态查询触发风控(HTTP 412)，请检查 Cookie。")
    if resp.status_code != 200:
        raise BiliLiveFetchError(f"HTTP {resp.status_code}: {resp.text[:200]}")

    obj = resp.json()
    if not isinstance(obj, dict) or obj.get("code") != 0:
        raise BiliLiveFetchError(f"Unexpected response: {str(obj)[:200]}")

    raw = (obj.get("data") or {})
    out: dict[int, LiveStatus] = {}
    for uid in uids:
        key = str(uid)
        item: Any = raw.get(key) or raw.get(uid) or {}
        if not isinstance(item, dict):
            item = {}

        live_status = int(item.get("live_status") or 0)
        out[uid] = LiveStatus(
            uid=uid,
            is_live=(live_status == 1),
            uname=(item.get("uname") or None),
            title=(item.get("title") or None),
            room_id=str(item.get("room_id") or "") or None,
            online=max(0, int(item.get("online") or 0)),
        )

    return out
