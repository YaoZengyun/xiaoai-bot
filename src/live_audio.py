from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TYPE_CHECKING

import requests

if TYPE_CHECKING:
    from .config import AppConfig
    from .storage import StateStore


class LiveAudioError(RuntimeError):
    pass


@dataclass(frozen=True)
class LiveAudioSegment:
    uid: int
    captured_at: int
    room_title: str | None
    room_url: str | None
    transcript: str


_WHISPER_MODEL_CACHE: dict[tuple[str, str, str], Any] = {}
_WHISPER_MODEL_LOCK = threading.Lock()


def _normalize_text(text: str | None) -> str:
    return (text or "").strip()


def _is_live_audio_query(prompt: str, cfg: Any) -> bool:
    normalized = _normalize_text(prompt)
    if not normalized:
        return False
    lowered = normalized.lower()
    keywords = [str(x).strip() for x in list(getattr(cfg, "ai_live_audio_trigger_keywords", []) or []) if str(x).strip()]
    return any(keyword in lowered or keyword in normalized for keyword in keywords)


def is_live_audio_query(prompt: str, cfg: Any) -> bool:
    return _is_live_audio_query(prompt, cfg)


def _resolve_ffmpeg_path(cfg: Any) -> str:
    configured = _normalize_text(getattr(cfg, "live_audio_ffmpeg_path", "ffmpeg") or "ffmpeg")
    if shutil.which(configured):
        return configured
    if Path(configured).exists():
        return configured
    raise LiveAudioError(
        f"找不到 ffmpeg：{configured}。请先安装 ffmpeg，或在配置里把 live_audio_ffmpeg_path 指向可执行文件。"
    )


def _resolve_live_audio_log_path(cfg: Any) -> Path:
    configured = _normalize_text(getattr(cfg, "live_audio_log_path", "live_audio_log.txt") or "live_audio_log.txt")
    return Path(configured).expanduser()


def _resolve_room_play_url(room_id: str | int, cookie: str | None = None, timeout_sec: int = 15) -> str:
    rid = int(str(room_id).strip())
    session = requests.Session()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
        ),
        "Accept": "application/json",
        "Origin": "https://live.bilibili.com",
        "Referer": f"https://live.bilibili.com/{rid}",
    }
    if cookie and cookie.strip():
        headers["Cookie"] = cookie.strip()

    params = {
        "room_id": rid,
        "protocol": "0,1",
        "format": "0,1,2",
        "codec": "0,1",
        "qn": "10000",
        "platform": "web",
        "ptype": "8",
    }
    resp = session.get(
        "https://api.live.bilibili.com/xlive/web-room/v2/index/getRoomPlayInfo",
        params=params,
        headers=headers,
        timeout=timeout_sec,
    )
    if resp.status_code == 412:
        raise LiveAudioError("直播拉流接口触发风控(HTTP 412)，请检查 B 站 Cookie。")
    if resp.status_code != 200:
        raise LiveAudioError(f"直播拉流接口返回 HTTP {resp.status_code}: {resp.text[:200]}")

    obj = resp.json()
    code = obj.get("code") if isinstance(obj, dict) else None
    if not isinstance(obj, dict) or int(code if code is not None else -1) != 0:
        raise LiveAudioError(f"直播拉流接口返回异常：{str(obj)[:200]}")

    data = obj.get("data") or {}
    playurl_info = data.get("playurl_info") or {}
    playurl = playurl_info.get("playurl") or {}
    streams = playurl.get("stream") or []
    for stream in streams:
        formats = (stream or {}).get("format") or []
        for fmt in formats:
            codecs = (fmt or {}).get("codec") or []
            for codec in codecs:
                base_url = _normalize_text((codec or {}).get("base_url"))
                if not base_url:
                    continue
                for url_info in (codec or {}).get("url_info") or []:
                    host = _normalize_text((url_info or {}).get("host"))
                    extra = _normalize_text((url_info or {}).get("extra"))
                    if host and extra:
                        return f"{host}{base_url}{extra}"

                # Fallbacks: sometimes API returns full URLs in base_url,
                # or host/extra may be partially missing. Try sensible combinations.
                if base_url.startswith("http://") or base_url.startswith("https://"):
                    return base_url
                # try host + base_url when host present
                for url_info in (codec or {}).get("url_info") or []:
                    host = _normalize_text((url_info or {}).get("host"))
                    extra = _normalize_text((url_info or {}).get("extra"))
                    if host and not extra:
                        return f"{host}{base_url}"
                    if not host and extra:
                        return f"{base_url}{extra}"
                # Some responses include a direct url field
                direct_url = _normalize_text((codec or {}).get("url"))
                if direct_url:
                    return direct_url

    # Try alternative locations commonly seen in playurl responses
    # e.g. playurl.durl list
    durl_list = (playurl or {}).get("durl") or (playurl_info or {}).get("durl") or []
    for d in durl_list:
        url = _normalize_text((d or {}).get("url") or (d or {}).get("base_url"))
        if url:
            return url

    # Last resort: search the whole data dict for obvious URL-like strings
    def _find_first_url_like(obj: Any) -> str | None:
        if isinstance(obj, str):
            s = obj.strip()
            if s.startswith("http://") or s.startswith("https://"):
                return s
            return None
        if isinstance(obj, dict):
            for v in obj.values():
                found = _find_first_url_like(v)
                if found:
                    return found
        if isinstance(obj, list):
            for v in obj:
                found = _find_first_url_like(v)
                if found:
                    return found
        return None

    maybe = _find_first_url_like(playurl_info) or _find_first_url_like(data)
    if maybe:
        return maybe

    raise LiveAudioError("未能从直播接口解析到可用拉流地址。")


def _capture_audio_chunk(
    cfg: Any,
    room_id: str | int,
    chunk_path: Path,
    chunk_sec: int,
    timeout_sec: int,
) -> None:
    play_url = _resolve_room_play_url(room_id, cookie=getattr(cfg, "bilibili_cookie", None), timeout_sec=timeout_sec)
    ffmpeg_path = _resolve_ffmpeg_path(cfg)
    headers = [
        "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
        f"Referer: https://live.bilibili.com/{int(str(room_id).strip())}",
        "Origin: https://live.bilibili.com",
    ]
    cookie = _normalize_text(getattr(cfg, "bilibili_cookie", None))
    if cookie:
        headers.append(f"Cookie: {cookie}")

    header_block = "\r\n".join(headers) + "\r\n"
    cmd = [
        ffmpeg_path,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-headers",
        header_block,
        "-i",
        play_url,
        "-t",
        str(max(5, int(chunk_sec))),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(chunk_path),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=max(30, int(chunk_sec) + 60),
    )
    if proc.returncode != 0:
        stderr = (proc.stderr or proc.stdout or "").strip()
        raise LiveAudioError(stderr[:400] or "ffmpeg 拉流失败。")


def _get_whisper_model(cfg: Any) -> Any:
    model_name = _normalize_text(getattr(cfg, "live_audio_whisper_model", "base") or "base")
    device = _normalize_text(getattr(cfg, "live_audio_whisper_device", "cpu") or "cpu")
    compute_type = _normalize_text(getattr(cfg, "live_audio_whisper_compute_type", "int8") or "int8")
    if device.lower() == "cpu" and compute_type.lower() == "float16":
        compute_type = "int8"
    key = (model_name, device, compute_type)
    with _WHISPER_MODEL_LOCK:
        model = _WHISPER_MODEL_CACHE.get(key)
        if model is not None:
            return model

        try:
            from faster_whisper import WhisperModel
        except Exception as e:
            raise LiveAudioError(
                "缺少 faster-whisper，请先安装 live audio 依赖后再启用直播音频转写。"
            ) from e

        try:
            model = WhisperModel(model_name, device=device, compute_type=compute_type)
        except ValueError as e:
            if device.lower() == "cpu" and compute_type.lower() != "int8":
                model = WhisperModel(model_name, device=device, compute_type="int8")
            else:
                raise LiveAudioError(f"Whisper 模型初始化失败：{e}") from e
        _WHISPER_MODEL_CACHE[key] = model
        return model


def _transcribe_audio_file(cfg: Any, audio_path: Path) -> str:
    model = _get_whisper_model(cfg)
    language = _normalize_text(getattr(cfg, "live_audio_whisper_language", "zh") or "zh")
    beam_size = max(1, int(getattr(cfg, "live_audio_whisper_beam_size", 1) or 1))
    segments, _info = model.transcribe(
        str(audio_path),
        language=language or None,
        vad_filter=True,
        beam_size=beam_size,
    )
    parts: list[str] = []
    for seg in segments:
        text = _normalize_text(getattr(seg, "text", ""))
        if text:
            parts.append(text)
    return "".join(parts).strip()


def _append_live_audio_log(cfg: Any, uid: int, captured_at: int, room_title: str | None, room_url: str | None, transcript: str) -> None:
    text = _normalize_text(transcript)
    if not text:
        return

    log_path = _resolve_live_audio_log_path(cfg)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(captured_at)))
    header = f"[{ts}] uid={uid} {room_title or ''}\n"
    body = f"{text}\n"
    if room_url:
        body += f"来源：{room_url}\n"
    body += "\n"

    with log_path.open("a", encoding="utf-8") as f:
        f.write(header)
        f.write(body)


def build_live_audio_context(
    store: Any,
    cfg: Any,
    prompt: str,
    target_uids: list[int],
) -> tuple[str, str]:
    if not _is_live_audio_query(prompt, cfg):
        return "", "not-triggered"

    max_segments = max(1, int(getattr(cfg, "live_audio_context_segments", 6) or 6))
    max_chars = max(100, int(getattr(cfg, "live_audio_context_max_chars", 2000) or 2000))
    lines: list[str] = []
    matched = 0

    for uid in target_uids:
        try:
            rows = store.get_recent_live_audio_segments(uid, limit=max_segments)
        except Exception:
            rows = []
        if not rows:
            continue

        matched += 1
        lines.append(f"成员 UID {uid} 的最近直播音频转写：")
        for row in reversed(rows):
            # support legacy 4-tuple and new 5-tuple with file_path
            try:
                captured_at = int(row[0])
                room_title = row[1]
                room_url = row[2]
                transcript = str(row[3] or "")
            except Exception:
                continue
            captured_label = time.strftime("%H:%M:%S", time.localtime(int(captured_at)))
            title_text = _normalize_text(room_title) or "未命名直播间"
            transcript_text = _normalize_text(transcript)
            if not transcript_text:
                continue
            lines.append(f"- [{captured_label}] {title_text}")
            lines.append(f"  {transcript_text}")
            if room_url:
                lines.append(f"  来源：{room_url}")

    if not lines:
        return "", "no-transcript"

    context = "\n".join(lines)
    if len(context) > max_chars:
        context = context[-max_chars:]
    context = (
        "\n\n直播音频转写上下文：\n"
        "下面内容来自自动录制并转写的直播音频，可能有识别误差，请结合上下文判断。\n"
        f"{context}"
    )
    return context, f"matched-{matched}"


class LiveAudioMonitor:
    def __init__(self, cfg: Any, store: Any, segment_callback: Any | None = None) -> None:
        self.cfg = cfg
        self.store = store
        self._segment_callback = segment_callback
        self._lock = threading.Lock()
        self._room_state: dict[int, dict[str, Any]] = {}
        self._stop_events: dict[int, threading.Event] = {}
        self._threads: dict[int, threading.Thread] = {}
        self._enabled = bool(getattr(cfg, "enable_live_audio_summary", False))

        if not self._enabled:
            return

        _resolve_ffmpeg_path(cfg)
        _get_whisper_model(cfg)

    def update_live_room(
        self,
        uid: int,
        is_live: bool,
        room_url: str | None,
        room_title: str | None,
        display_name: str | None,
        now_ts: int,
    ) -> None:
        if not self._enabled:
            return

        if not is_live:
            self.stop_live_room(uid)
            return

        normalized_url = _normalize_text(room_url)
        normalized_title = _normalize_text(room_title)
        normalized_display = _normalize_text(display_name) or str(uid)

        with self._lock:
            # detect previous room url to decide whether to restart worker
            prev_state = self._room_state.get(uid)
            prev_room_url = prev_state.get("room_url") if prev_state is not None else None

            # update state first so snapshot readers get new values
            self._room_state[uid] = {
                "room_url": normalized_url,
                "room_title": normalized_title,
                "display_name": normalized_display,
                "updated_at": int(now_ts),
            }

            thread = self._threads.get(uid)
            # if a worker already exists
            if thread is not None and thread.is_alive():
                # if room url unchanged, keep running worker
                if (prev_room_url or "") == (normalized_url or ""):
                    return
                # room changed: signal old worker to stop and fall through to start a new one
                stop_event = self._stop_events.get(uid)
                if stop_event is not None:
                    try:
                        stop_event.set()
                    except Exception:
                        pass

            # start a fresh worker for the (new) room
            stop_event = threading.Event()
            self._stop_events[uid] = stop_event
            thread = threading.Thread(target=self._worker, args=(uid, stop_event), daemon=True)
            self._threads[uid] = thread
            thread.start()

    def stop_live_room(self, uid: int) -> None:
        if not self._enabled:
            return

        with self._lock:
            stop_event = self._stop_events.get(uid)
            if stop_event is not None:
                stop_event.set()
            self._room_state.pop(uid, None)

    def stop_all(self) -> None:
        if not self._enabled:
            return

        with self._lock:
            events = list(self._stop_events.values())
            self._room_state.clear()
        for event in events:
            event.set()

    def _snapshot_room(self, uid: int) -> dict[str, Any] | None:
        with self._lock:
            state = self._room_state.get(uid)
            if state is None:
                return None
            return dict(state)

    def _worker(self, uid: int, stop_event: threading.Event) -> None:
        chunk_sec = max(10, int(getattr(self.cfg, "live_audio_segment_sec", 30) or 30))
        gap_sec = max(0.0, float(getattr(self.cfg, "live_audio_gap_sec", 2.0) or 0.0))
        room_idle_sec = max(5.0, float(getattr(self.cfg, "live_audio_room_idle_sec", 15.0) or 15.0))
        timeout_sec = max(15, int(getattr(self.cfg, "live_audio_room_timeout_sec", 25) or 25))
        retention_hours = max(1, int(getattr(self.cfg, "live_audio_retention_hours", 12) or 12))
        prune_before_gap = retention_hours * 3600

        while not stop_event.is_set():
            snapshot = self._snapshot_room(uid)
            if snapshot is None or not snapshot.get("room_url"):
                if stop_event.wait(room_idle_sec):
                    break
                continue

            room_url = str(snapshot.get("room_url") or "").strip()
            room_title = str(snapshot.get("room_title") or "").strip() or None
            display_name = str(snapshot.get("display_name") or uid).strip() or str(uid)

            tmp_dir = Path(tempfile.mkdtemp(prefix=f"live_audio_{uid}_"))
            chunk_path = tmp_dir / f"chunk_{int(time.time())}.wav"
            try:
                self._capture_and_store_chunk(uid, room_url, room_title, display_name, chunk_path, chunk_sec, timeout_sec)
            except Exception as e:
                print(f"[live-audio] uid={uid} 处理失败：{e}")
                if stop_event.wait(room_idle_sec):
                    break
            else:
                try:
                    self.store.delete_live_audio_segments_before(uid, int(time.time()) - prune_before_gap)
                except Exception:
                    pass
                if gap_sec > 0 and stop_event.wait(gap_sec):
                    break
            finally:
                try:
                    if chunk_path.exists():
                        chunk_path.unlink()
                except Exception:
                    pass
                try:
                    tmp_dir.rmdir()
                except Exception:
                    pass

        with self._lock:
            self._room_state.pop(uid, None)
            self._stop_events.pop(uid, None)
            self._threads.pop(uid, None)

    def _capture_and_store_chunk(
        self,
        uid: int,
        room_url: str,
        room_title: str | None,
        display_name: str,
        chunk_path: Path,
        chunk_sec: int,
        timeout_sec: int,
    ) -> None:
        if not room_url:
            return

        room_id = room_url.rsplit("/", 1)[-1].strip()
        if not room_id:
            raise LiveAudioError("直播间地址中未解析到 room_id。")

        _capture_audio_chunk(self.cfg, room_id, chunk_path, chunk_sec, timeout_sec)
        transcript = _transcribe_audio_file(self.cfg, chunk_path)
        if not transcript:
            return

        captured_at = int(time.time())
        try:
            # archive the raw chunk into a date-based directory if configured
            try:
                archive_base = _normalize_text(getattr(self.cfg, "live_audio_archive_dir", "")) or None
                archived_path = None
                if archive_base:
                    from datetime import datetime

                    date_part = datetime.fromtimestamp(captured_at).strftime("%Y-%m-%d")
                    dest_dir = Path(archive_base) / date_part / str(uid)
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest_file = dest_dir / f"chunk_{captured_at}.wav"
                    try:
                        chunk_path.replace(dest_file)
                        archived_path = str(dest_file)
                    except Exception:
                        try:
                            # fallback to copy
                            shutil.copy2(chunk_path, dest_file)
                            archived_path = str(dest_file)
                        except Exception:
                            archived_path = None

            except Exception:
                archived_path = None

            self.store.append_live_audio_segment(
                uid=uid,
                captured_at=captured_at,
                room_title=room_title or display_name,
                room_url=room_url,
                transcript=transcript,
                file_path=archived_path,
            )
            _append_live_audio_log(self.cfg, uid, captured_at, room_title or display_name, room_url, transcript)
            if self._segment_callback is not None:
                try:
                    self._segment_callback(
                        uid=uid,
                        captured_at=captured_at,
                        room_title=room_title or display_name,
                        room_url=room_url,
                        display_name=display_name,
                        transcript=transcript,
                    )
                except Exception as e:
                    print(f"[live-audio] uid={uid} 弹幕回调失败：{e}")
        except Exception as e:
            raise LiveAudioError(f"保存直播音频转写失败：{e}") from e

        preview = transcript[:120] + ("..." if len(transcript) > 120 else "")
        print(f"[live-audio] uid={uid} 已记录转写：{preview}")
