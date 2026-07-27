from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

import requests


class QQOneBotError(RuntimeError):
    pass


@dataclass
class QQChatMessage:
    message_id: str
    sender: str
    sender_user_id: str
    text: str
    ts: int


def _normalize_base_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        raise QQOneBotError("qq_onebot_url 不能为空。")
    return raw.rstrip("/")


def _build_headers(access_token: Optional[str]) -> dict[str, str]:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    token = (access_token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _call_action(
    onebot_url: str,
    action: str,
    payload: dict[str, Any],
    access_token: Optional[str],
    timeout_sec: int,
) -> dict[str, Any]:
    base = _normalize_base_url(onebot_url)
    endpoint = f"{base}/{action.lstrip('/')}"
    try:
        resp = requests.post(
            endpoint,
            json=payload,
            headers=_build_headers(access_token),
            timeout=max(3, int(timeout_sec)),
        )
    except Exception as e:
        raise QQOneBotError(f"调用 OneBot 接口失败(action={action})：{e}") from e

    if resp.status_code != 200:
        raise QQOneBotError(f"OneBot HTTP {resp.status_code}(action={action}): {resp.text[:300]}")

    try:
        obj = resp.json()
    except Exception:
        return {}

    if not isinstance(obj, dict):
        return {}

    status = str(obj.get("status") or "").lower()
    retcode = int(obj.get("retcode") or 0)
    if status not in {"", "ok"} and retcode != 0:
        raise QQOneBotError(f"OneBot 返回异常(action={action})：status={status} retcode={retcode} body={obj}")
    return obj


def _extract_text_from_message(message: Any) -> str:
    if isinstance(message, str):
        return message.strip()
    if isinstance(message, list):
        parts: list[str] = []
        for seg in message:
            if not isinstance(seg, dict):
                continue
            seg_type = str(seg.get("type") or "").strip().lower()
            data = seg.get("data") or {}
            if seg_type == "text":
                txt = str((data or {}).get("text") or "").strip()
                if txt:
                    parts.append(txt)
            elif seg_type:
                parts.append(f"[{seg_type}]")
        return " ".join([x for x in parts if x]).strip()
    if isinstance(message, dict):
        return _extract_text_from_message([message])
    return str(message or "").strip()


def _normalize_history_data(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("messages", "message", "list"):
            arr = data.get(key)
            if isinstance(arr, list):
                return [x for x in arr if isinstance(x, dict)]
    return []


def fetch_recent_qq_messages(
    onebot_url: str,
    group_id: Optional[int] = None,
    user_id: Optional[int] = None,
    access_token: Optional[str] = None,
    timeout_sec: int = 10,
    limit: int = 30,
) -> list[QQChatMessage]:
    gid = int(group_id) if group_id is not None else 0
    uid = int(user_id) if user_id is not None else 0
    if gid <= 0 and uid <= 0:
        raise QQOneBotError("请在配置中至少提供 qq_group_id 或 qq_user_id。")

    actions: list[tuple[str, dict[str, Any]]] = []
    if gid > 0:
        actions.append(("get_group_msg_history", {"group_id": gid, "count": max(1, int(limit))}))
        actions.append(("get_group_msg_history", {"group_id": gid}))
    else:
        actions.append(("get_friend_msg_history", {"user_id": uid, "count": max(1, int(limit))}))
        actions.append(("get_friend_msg_history", {"user_id": uid}))

    last_err: Exception | None = None
    raw_rows: list[dict[str, Any]] = []
    for action, payload in actions:
        try:
            obj = _call_action(onebot_url, action, payload, access_token, timeout_sec)
            rows = _normalize_history_data(obj.get("data"))
            if rows:
                raw_rows = rows
                break
        except Exception as e:
            last_err = e
            continue

    if (not raw_rows) and last_err is not None:
        raise QQOneBotError(f"读取 QQ 消息失败：{last_err}")

    out: list[QQChatMessage] = []
    for row in raw_rows:
        msg_id = str(row.get("message_id") or row.get("id") or row.get("message_seq") or "").strip()
        sender_obj = row.get("sender") or {}
        sender_uid = str(
            row.get("user_id")
            or (sender_obj.get("user_id") if isinstance(sender_obj, dict) else "")
            or ""
        ).strip()
        sender_name = ""
        if isinstance(sender_obj, dict):
            sender_name = str(sender_obj.get("card") or sender_obj.get("nickname") or "").strip()
        if not sender_name:
            sender_name = sender_uid or "未知用户"

        text = _extract_text_from_message(row.get("raw_message") or row.get("message") or "")
        if not text:
            continue

        try:
            ts = int(row.get("time") or 0)
        except Exception:
            ts = 0

        out.append(
            QQChatMessage(
                message_id=msg_id or f"msg_{len(out)+1}",
                sender=sender_name,
                sender_user_id=sender_uid,
                text=text,
                ts=ts,
            )
        )

    def _sort_key(m: QQChatMessage) -> tuple[int, int]:
        try:
            msg_num = int(m.message_id)
        except Exception:
            msg_num = 0
        return (int(m.ts or 0), msg_num)

    out.sort(key=_sort_key)
    if len(out) > max(1, int(limit)):
        out = out[-int(limit) :]
    return out


def send_qq_message(
    onebot_url: str,
    message: str,
    group_id: Optional[int] = None,
    user_id: Optional[int] = None,
    access_token: Optional[str] = None,
    timeout_sec: int = 10,
) -> None:
    text = (message or "").strip()
    if not text:
        raise QQOneBotError("消息为空，已跳过发送。")

    gid = int(group_id) if group_id is not None else 0
    uid = int(user_id) if user_id is not None else 0
    if gid <= 0 and uid <= 0:
        raise QQOneBotError("请在配置中至少提供 qq_group_id 或 qq_user_id。")

    base = _normalize_base_url(onebot_url)
    if gid > 0:
        endpoint = f"{base}/send_group_msg"
        payload = {"group_id": gid, "message": text}
    else:
        endpoint = f"{base}/send_private_msg"
        payload = {"user_id": uid, "message": text}

    headers = _build_headers(access_token)

    try:
        resp = requests.post(
            endpoint,
            json=payload,
            headers=headers,
            timeout=max(3, int(timeout_sec)),
        )
    except Exception as e:
        raise QQOneBotError(f"调用 OneBot 接口失败：{e}") from e

    if resp.status_code != 200:
        raise QQOneBotError(f"OneBot HTTP {resp.status_code}: {resp.text[:300]}")

    try:
        obj = resp.json()
    except Exception:
        # 部分实现返回空体或非 JSON，只要 HTTP 200 就视为成功。
        return

    if not isinstance(obj, dict):
        return

    # OneBot v11 通常使用 status=ok + retcode=0 判定成功。
    status = str(obj.get("status") or "").lower()
    retcode = int(obj.get("retcode") or 0)
    if status not in {"", "ok"} and retcode != 0:
        raise QQOneBotError(f"OneBot 返回异常：status={status} retcode={retcode} body={obj}")
