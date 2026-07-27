from __future__ import annotations

import hashlib
import queue
import threading
import time
from typing import Any, Callable
import requests
import re

from playwright.sync_api import Error, Page, Playwright, sync_playwright

from .tieba_poster import _open_persistent_context


def _sanitize_ai_reply(text: str) -> str:
    """Simple post-processing to avoid targeting wrong recipients.

    Removes leading patterns like "给XXX：", "发给XXX：", or bracketed sender names at start.
    """
    if not text:
        return text
    s = text.strip()
    # remove leading "给xxx：" or "发给xxx："
    s = re.sub(r'^(?:给|发给)\s*[^:：,，\n\r]{1,40}[:：\s\-–—]+', '', s)
    # remove leading bracketed names like "[xxx] 内容" or "(xxx) 内容"
    s = re.sub(r'^[\[\(（][^\]\)）]{1,40}[\]\)）][\s:：,-–—]*', '', s)
    # collapse multiple lines to single line
    s = ' '.join(s.splitlines())
    return s.strip()


def _is_gibberish(text: str) -> bool:
    """Heuristic check for gibberish/garbled AI output.

    Returns True when the text contains too few Chinese characters relative to printable chars,
    or when overall printable ratio is very low.
    """
    if not text:
        return True
    # count printable non-space characters
    printable = [c for c in text if c.isprintable() and not c.isspace()]
    total = len(printable)
    if total == 0:
        return True
    # count Chinese characters in CJK Unified range
    chinese_count = len(re.findall(r"[\u4e00-\u9fff]", text))
    # if Chinese ratio is very low (<30%) consider gibberish for this use-case
    if chinese_count / total < 0.30:
        return True
    # if too many non-alphanumeric symbols (>60%) consider gibberish
    alnum_count = len([c for c in printable if c.isalnum()])
    if alnum_count / total < 0.40:
        return True
    return False


class LiveDanmakuError(RuntimeError):
    pass


def _normalize_text(text: str | None) -> str:
    return " ".join(str(text or "").split()).strip()


def _truncate_danmaku(text: str, max_chars: int) -> str:
    normalized = _normalize_text(text)
    if len(normalized) <= max_chars:
        return normalized
    return normalized[:max_chars].rstrip()


def _merge_cookie_strings(*cookie_strings: str | None) -> str | None:
    merged: dict[str, str] = {}
    for cookie_str in cookie_strings:
        normalized = _normalize_text(cookie_str)
        if not normalized:
            continue
        for part in normalized.split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k:
                merged[k] = v
    if not merged:
        return None
    return "; ".join(f"{k}={v}" for k, v in merged.items())


def _build_transcript_hash(uid: int, room_url: str, transcript: str) -> str:
    raw = f"{int(uid)}\n{_normalize_text(room_url)}\n{_normalize_text(transcript)}"
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()


def _iter_frames(page: Page):
    seen: set[int] = set()
    for frame in page.frames:
        fid = id(frame)
        if fid in seen:
            continue
        seen.add(fid)
        yield frame


def _find_first_visible(page: Page, selectors: list[str]):
    for frame in _iter_frames(page):
        for sel in selectors:
            try:
                loc = frame.locator(sel)
                if loc.count() == 0:
                    continue
                target = loc.first
                if target.is_visible():
                    return target
            except Exception:
                continue
    return None


def _click_first_visible(page: Page, selectors: list[str], timeout_ms: int = 1500) -> bool:
    target = _find_first_visible(page, selectors)
    if target is None:
        return False
    try:
        target.scroll_into_view_if_needed(timeout=timeout_ms)
    except Exception:
        pass
    try:
        target.click(timeout=timeout_ms)
        return True
    except Exception:
        try:
            target.click(timeout=timeout_ms, force=True)
            return True
        except Exception:
            return False


def _sync_danmaku_to_tieba_chat(cfg: Any, message: str) -> None:
    channel = _normalize_text(getattr(cfg, "tieba_channel", None))
    if not channel:
        return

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
        channel_name=channel,
        message=message,
    )


def _build_cookie_string_from_context(context: Any) -> str | None:
    try:
        cookies = context.cookies()
    except Exception:
        return None

    allowed_names = {"SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid"}
    collected: list[tuple[str, str]] = []
    for cookie in cookies or []:
        try:
            name = str(cookie.get("name") or "").strip()
            value = str(cookie.get("value") or "").strip()
            domain = str(cookie.get("domain") or "").lower()
        except Exception:
            continue
        if not name or not value:
            continue
        if name in allowed_names or "bilibili" in domain or "hdslb" in domain:
            collected.append((name, value))

    if not collected:
        return None
    return "; ".join(f"{k}={v}" for k, v in collected)


class LiveDanmakuAutoSender:
    def __init__(
        self,
        cfg: Any,
        store: Any,
        ai_reply_fn: Callable[..., str] | None = None,
        log_fn: Callable[[str], None] | None = None,
        risk_callback: Callable[[str], bool] | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self._ai_reply_fn = ai_reply_fn
        self._enabled = bool(getattr(cfg, "enable_live_danmaku_auto_send", False))
        self._queue: "queue.Queue[dict[str, Any] | None]" = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._playwright = None
        self._context = None
        self._page: Page | None = None
        self._context_lock = threading.Lock()
        self._min_interval_sec = max(0, int(getattr(cfg, "live_danmaku_min_interval_sec", 90) or 90))
        self._min_transcript_chars = max(1, int(getattr(cfg, "live_danmaku_min_transcript_chars", 10) or 10))
        self._max_chars = max(4, int(getattr(cfg, "live_danmaku_max_chars", 18) or 18))
        self._ai_timeout_sec = max(5, int(getattr(cfg, "live_danmaku_ai_timeout_sec", 15) or 15))
        self._ai_retries = max(1, int(getattr(cfg, "live_danmaku_ai_retries", 1) or 1))
        self._use_api = bool(getattr(cfg, "live_danmaku_use_api", True))
        self._cookie_str = _merge_cookie_strings(
            getattr(cfg, "bilibili_cookie", None),
            getattr(cfg, "live_danmaku_cookie", None),
        )
        try:
            if self._cookie_str:
                cfg.live_danmaku_cookie = self._cookie_str
        except Exception:
            pass
        self._log_fn = log_fn
        # risk_callback(reason_str) -> bool (True = user confirmed continue / fallback, False = abort)
        self._risk_callback = risk_callback

        if self._enabled:
            self._thread = threading.Thread(target=self._worker, daemon=True)
            self._thread.start()

    def _log(self, message: str) -> None:
        text = _normalize_text(message)
        if not text:
            return
        line = f"[live-danmaku] {text}"
        if self._log_fn is not None:
            try:
                self._log_fn(line)
                return
            except Exception:
                pass
        print(line)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def enqueue(
        self,
        uid: int,
        captured_at: int,
        room_title: str | None,
        room_url: str | None,
        transcript: str,
        display_name: str | None = None,
    ) -> None:
        if not self._enabled:
            return
        payload = {
            "uid": int(uid),
            "captured_at": int(captured_at),
            "room_title": _normalize_text(room_title),
            "room_url": _normalize_text(room_url),
            "transcript": _normalize_text(transcript),
            "display_name": _normalize_text(display_name),
        }
        if not payload["transcript"]:
            return
        self._queue.put(payload)

    def stop(self) -> None:
        self._stop_event.set()
        if self._enabled:
            self._queue.put(None)
        with self._context_lock:
            try:
                if self._context is not None:
                    self._context.close()
            except Exception:
                pass
            try:
                if self._playwright is not None:
                    self._playwright.stop()
            except Exception:
                pass
            self._context = None
            self._page = None
            self._playwright = None

    def _worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if item is None:
                    continue
                self._process_item(item)
            except Exception as e:
                msg = str(e).strip() or repr(e)
                self._log(f"处理失败：{msg}")
            finally:
                try:
                    self._queue.task_done()
                except Exception:
                    pass

    def _process_item(self, item: dict[str, Any]) -> None:
        transcript = _normalize_text(item.get("transcript"))
        if len(transcript) < self._min_transcript_chars:
            self._log(f"跳过：转写长度不足({len(transcript)}<{self._min_transcript_chars})")
            return

        uid = int(item.get("uid") or 0)
        room_url = _normalize_text(item.get("room_url"))
        room_title = _normalize_text(item.get("room_title"))
        display_name = _normalize_text(item.get("display_name")) or str(uid)
        transcript_hash = _build_transcript_hash(uid, room_url, transcript)

        if self.store.has_live_danmaku_event(uid, transcript_hash):
            self._log(f"跳过：uid={uid} 转写已发送过")
            return

        last_sent_at = self.store.get_latest_live_danmaku_sent_at(uid)
        now_ts = int(time.time())
        if last_sent_at is not None and now_ts - int(last_sent_at) < self._min_interval_sec:
            self._log(f"跳过：uid={uid} 距上次发送未到间隔({now_ts - int(last_sent_at)}s<{self._min_interval_sec}s)")
            return

        candidate = self._build_candidate_text(display_name, room_title, transcript)
        candidate = _truncate_danmaku(candidate, self._max_chars)
        if not candidate:
            self._log(f"跳过：uid={uid} 未生成可发送弹幕")
            return

        sent = False
        self._log(f"发送中：uid={uid} 文本={candidate}")
        if self._use_api and not self._cookie_str:
            try:
                self._ensure_context()
                self._sync_cookie_from_context()
            except Exception:
                pass
        # prefer API sending when enabled and cookie provided
        if self._use_api and self._cookie_str:
            try:
                sent = self.send_via_api(room_url, candidate)
            except Exception as e:
                self._log(f"API 发送失败，回退到浏览器方式：{e}")

        if not sent:
            self._send_to_room(room_url, candidate)
        try:
            _sync_danmaku_to_tieba_chat(self.cfg, candidate)
        except Exception as e:
            self._log(f"同步到贴吧频道失败：{e}")
        room_id = room_url.rsplit("/", 1)[-1].strip() or None
        self.store.mark_live_danmaku_event(uid, room_id, transcript_hash, candidate, now_ts)
        self._log(f"uid={uid} 已发送：{candidate}")

    def _build_candidate_text(self, display_name: str, room_title: str, transcript: str) -> str:
        ai_prompt = str(getattr(self.cfg, "live_danmaku_ai_prompt", "") or "").strip()
        if self._ai_reply_fn is not None and bool(getattr(self.cfg, "live_danmaku_ai_enabled", True)) and ai_prompt:
            user_message = (
                f"直播间标题：{room_title or ''}\n"
                f"主播名称：{display_name}\n"
                f"直播转写内容：{transcript}\n\n"
                "请根据以上信息生成一条适合发送给主播的短弹幕（面向主播或与直播内容相关），"
                "不要提到其他观众的昵称或将消息定向给观众。"
                "只输出弹幕正文，若不适合发送请仅输出空字符串。"
            )
            try:
                reply = self._ai_reply_fn(
                    self.cfg,
                    user_message,
                    recent_messages=None,
                    timeout_override_sec=self._ai_timeout_sec,
                    retries_override=self._ai_retries,
                )
                cleaned = _normalize_text(reply)
                # remove leading directional phrases like "给xxx：" or "发给xxx："
                cleaned = _sanitize_ai_reply(cleaned)
                # log original and cleaned for diagnostics
                try:
                    self._log(f"AI 原始回复: {reply!r} -> 清洗后: {cleaned!r}")
                except Exception:
                    pass
                # detect gibberish and refuse to send if detected
                try:
                    if _is_gibberish(cleaned):
                        self._log("AI 回复判定为乱码/非中文主内容，已丢弃。")
                        return ""
                except Exception:
                    pass
                return cleaned
            except Exception as e:
                self._log(f"AI 生成失败，改用规则判断：{e}")

        return self._heuristic_candidate(transcript)

    def _heuristic_candidate(self, transcript: str) -> str:
        text = _normalize_text(transcript)
        if not text:
            return ""
        lowered = text.lower()
        positive_keywords = ["666", "笑死", "好家伙", "牛", "稳了", "太强了", "有点东西", "神了", "绝了", "好听"]
        if any(keyword in text or keyword in lowered for keyword in positive_keywords):
            return text
        if "?" in text or "？" in text:
            return "有点意思"
        if len(text) <= max(self._max_chars, 12):
            return text
        return ""




    def _ensure_context(self):
        with self._context_lock:
            if self._context is not None and self._page is not None:
                return self._page
            # prefer dedicated danmaku profile for long-term login if provided
            user_data_dir = getattr(self.cfg, "live_danmaku_user_data_dir", None) or getattr(self.cfg, "playwright_user_data_dir", ".playwright")
            preferred_channel = getattr(self.cfg, "playwright_channel", None)
            try:
                self._playwright = sync_playwright().start()
                self._context = _open_persistent_context(self._playwright, user_data_dir, preferred_channel=preferred_channel)
                if self._cookie_str:
                    try:
                        self._context.add_cookies([
                            {"name": k, "value": v, "domain": ".bilibili.com", "path": "/"}
                            for k, v in self._parse_cookie(self._cookie_str).items()
                        ])
                    except Exception:
                        pass
                self._sync_cookie_from_context()
                self._page = self._context.new_page()
                return self._page
            except Error as e:
                raise LiveDanmakuError(f"无法启动浏览器：{e}") from e

    def _handle_detected_risk(self, reason: str) -> bool:
        """Handle detected risk condition.

        If a `risk_callback` is configured, call it with `reason` and return its boolean result.
        Otherwise log the reason and return False (do not continue).
        """
        try:
            self._log(f"检测到风控/异常：{reason}")
        except Exception:
            pass
        if self._risk_callback is None:
            return False
        try:
            return bool(self._risk_callback(reason))
        except Exception:
            return False

    def _sync_cookie_from_context(self) -> None:
        if self._context is None:
            return
        if self._cookie_str and "SESSDATA=" in self._cookie_str and "bili_jct=" in self._cookie_str:
            return
        cookie_str = _build_cookie_string_from_context(self._context)
        if not cookie_str:
            return
        self._cookie_str = cookie_str
        try:
            self.cfg.live_danmaku_cookie = cookie_str
        except Exception:
            pass

    def _send_to_room(self, room_url: str, text: str) -> None:
        target = _normalize_text(room_url)
        if not target:
            raise LiveDanmakuError("直播间地址为空。")

        page = self._ensure_context()
        if page is None:
            raise LiveDanmakuError("浏览器页面初始化失败。")

        try:
            page.goto(target, wait_until="domcontentloaded")
            page.wait_for_timeout(2500)
        except Exception as e:
            raise LiveDanmakuError(f"打开直播间失败：{e}") from e

        # if redirected to login, trigger risk handler
        try:
            current_url = (page.url or "").lower()
        except Exception:
            current_url = ""
        if current_url and ("passport.bilibili.com" in current_url or "account.bilibili.com" in current_url):
            if not self._handle_detected_risk(f"页面跳转至登录: {current_url}"):
                raise LiveDanmakuError("检测到登录页，可能需要先完成登录。")

        # basic heuristic: scan page HTML for common risk/verification keywords
        try:
            try:
                content = (page.content() or "").lower()
            except Exception:
                content = ""
            if content:
                risk_keywords = [
                    "验证码",
                    "滑块",
                    "请验证",
                    "风控",
                    "人机",
                    "异常",
                    "行为异常",
                    "限制",
                    "封禁",
                    "请求过于频繁",
                    "检测到异常",
                    "请先验证",
                    "账号异常",
                    "please verify",
                    "verify",
                    "captcha",
                    "geetest",
                ]
                for kw in risk_keywords:
                    if kw in content:
                        if not self._handle_detected_risk(f"页面包含关键词: {kw}"):
                            raise LiveDanmakuError("检测到可能的风控页面或验证要求，请人工处理后重试。")
                        break
        except LiveDanmakuError:
            raise
        except Exception:
            pass

        input_candidates = [
            "textarea",
            "textarea[placeholder*='发']",
            "textarea[placeholder*='弹幕']",
            "input[placeholder*='发']",
            "input[placeholder*='弹幕']",
            "div[contenteditable='true']",
            "div[contenteditable='true'][role='textbox']",
            "[role='textbox']",
            "[aria-label*='弹幕']",
        ]
        input_el = _find_first_visible(page, input_candidates)
        if input_el is None:
            raise LiveDanmakuError("未找到直播间弹幕输入框，可能需要先手动登录、更新 cookie，或页面结构已变化。")

        try:
            input_el.click(timeout=2000)
        except Exception:
            try:
                input_el.click(timeout=2000, force=True)
            except Exception as e:
                raise LiveDanmakuError(f"无法聚焦输入框：{e}") from e

        try:
            if input_el.get_attribute("contenteditable") == "true":
                page.keyboard.press("Control+a")
                page.keyboard.press("Backspace")
                page.keyboard.type(text, delay=10)
            else:
                try:
                    input_el.fill(text, timeout=2000)
                except Exception:
                    page.keyboard.type(text, delay=10)
        except Exception as e:
            raise LiveDanmakuError(f"输入弹幕失败：{e}") from e

        sent = _click_first_visible(page, [
            "button:has-text('发送')",
            "text=发送",
            "button:has-text('发射')",
        ], timeout_ms=2000)
        if not sent:
            try:
                page.keyboard.press("Enter")
                sent = True
            except Exception:
                sent = False

        if not sent:
            raise LiveDanmakuError("未能点击发送按钮，也未能通过回车发送弹幕。")

        page.wait_for_timeout(800)

    def _parse_cookie(self, cookie_str: str) -> dict:
        out = {}
        for part in cookie_str.split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k:
                out[k] = v
        return out

    def send_via_api(self, room_url: str, text: str, allow_risk_callback: bool = True) -> bool:
        """Attempt to send danmaku via Bilibili HTTP API using configured cookie.

        Returns True on success, False otherwise.
        """
        if not room_url or not text:
            return False

        # extract room id
        try:
            room_id = str(room_url).rsplit("/", 1)[-1].split("?")[0]
            room_id = int(room_id)
        except Exception:
            raise LiveDanmakuError("无法从 room_url 解析 room_id。")

        cookies = self._parse_cookie(self._cookie_str or "") if self._cookie_str else {}
        sess = requests.Session()
        # set cookies into session
        for k, v in cookies.items():
            sess.cookies.set(k, v, domain=".bilibili.com")

        # CSRF token is typically in bili_jct
        csrf = cookies.get("bili_jct") or cookies.get("csrf") or cookies.get("csrf_token")
        if not csrf:
            raise LiveDanmakuError("未在 Cookie 中找到 bili_jct（CSRF），无法使用 API 发送弹幕。")

        api_url = "https://api.live.bilibili.com/msg/send"
        data = {
            "roomid": int(room_id),
            "msg": str(text),
            "mode": 1,
            "fontsize": 25,
            "color": 16777215,
            "bubble": 0,
            "rnd": int(time.time()),
            "csrf": csrf,
            "csrf_token": csrf,
        }
        headers = {
            "Referer": room_url,
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
            ),
        }

        try:
            resp = sess.post(api_url, data=data, headers=headers, timeout=10)
        except Exception as e:
            raise LiveDanmakuError(f"HTTP 请求失败：{e}") from e

        if resp.status_code != 200:
            raise LiveDanmakuError(f"API 返回 HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            obj = resp.json()
        except Exception:
            raise LiveDanmakuError(f"API 返回非 JSON 响应: {resp.text[:200]}")

        code = int(obj.get("code") if isinstance(obj, dict) and obj.get("code") is not None else -1)
        if code != 0:
            if code == -101:
                refreshed_cookie = _merge_cookie_strings(
                    getattr(self.cfg, "live_danmaku_cookie", None),
                    getattr(self.cfg, "bilibili_cookie", None),
                )
                if refreshed_cookie and refreshed_cookie != self._cookie_str:
                    self._cookie_str = refreshed_cookie
                    try:
                        self.cfg.live_danmaku_cookie = refreshed_cookie
                    except Exception:
                        pass
                    return self.send_via_api(room_url, text, allow_risk_callback=allow_risk_callback)
                if allow_risk_callback and self._handle_detected_risk("API 返回 -101 (未登录或 Cookie 失效)"):
                    try:
                        self._ensure_context()
                        self._sync_cookie_from_context()
                    except Exception:
                        pass
                    if self._cookie_str:
                        return self.send_via_api(room_url, text, allow_risk_callback=False)
                    return False
            # for other non-zero codes, allow a risk handler to intervene
            msg_text = None
            try:
                if isinstance(obj, dict):
                    msg_text = str(obj.get("msg") or obj.get("message") or obj)
                else:
                    msg_text = str(obj)
            except Exception:
                msg_text = str(obj)
            if allow_risk_callback and self._handle_detected_risk(f"API 返回 code={code} msg={msg_text}"):
                try:
                    self._ensure_context()
                    self._sync_cookie_from_context()
                except Exception:
                    pass
                if self._cookie_str:
                    return self.send_via_api(room_url, text, allow_risk_callback=False)
                # user chose to continue / fallback -> return False to let browser send be attempted
                return False
            raise LiveDanmakuError(f"API 发送失败，返回: {obj}")

        return True
