from __future__ import annotations

import io
import hashlib
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time
from typing import Any, Optional
from urllib.parse import urlparse
import xml.etree.ElementTree as ET


class TiebaChatError(RuntimeError):
    pass


_APPIUM_SERVER_LOCK = threading.Lock()
_APPIUM_SERVER_PROCS: dict[str, subprocess.Popen[str]] = {}


def _extract_reconnect_targets(adb_output: str) -> list[str]:
    targets: list[str] = []
    for match in re.finditer(r"reconnecting\s+([\w.-]+)", adb_output or "", flags=re.IGNORECASE):
        target = match.group(1).strip()
        if target and target not in targets:
            targets.append(target)
    return targets


def _is_uia2_instrumentation_crash_error(err: Exception) -> bool:
    s = str(err)
    markers = [
        "instrumentation process is not running",
        "instrumentation process cannot be initialized",
        "cannot be initialized",
        "cannot be proxied to UiAutomator2 server",
        "InvalidContextError",
        "socket hang up",
    ]
    return any(m in s for m in markers)


def _ensure_appium_imports():
    try:
        from appium import webdriver  # noqa: F401  # type: ignore[import-not-found]
        from appium.options.android import UiAutomator2Options  # noqa: F401  # type: ignore[import-not-found]
        from appium.webdriver.common.appiumby import AppiumBy  # noqa: F401  # type: ignore[import-not-found]
        from selenium.webdriver.support.ui import WebDriverWait  # noqa: F401  # type: ignore[import-not-found]
    except Exception as e:
        raise TiebaChatError(
            "未安装 Appium Python 客户端，请先执行: pip install -r requirements.tieba.txt"
        ) from e


def _resolve_adb_path(adb_path: Optional[str]) -> Optional[str]:
    raw = (adb_path or "").strip().strip('"')
    if raw:
        p = Path(raw).expanduser()
        if p.is_file():
            return str(p)

    which_adb = shutil.which("adb")
    if which_adb:
        return which_adb

    for env in ["ANDROID_HOME", "ANDROID_SDK_ROOT", "ANDROID_SDK_HOME"]:
        base = os.environ.get(env)
        if not base:
            continue
        candidate = Path(base) / "platform-tools" / "adb.exe"
        if candidate.is_file():
            return str(candidate)

    # LDPlayer / 雷电模拟器常见路径
    candidates = [
        r"C:\Program Files\LDPlayer\LDPlayer9\adb.exe",
        r"C:\Program Files (x86)\LDPlayer\LDPlayer9\adb.exe",
        r"C:\Program Files\LDPlayer\LDPlayer4\adb.exe",
        r"C:\Program Files (x86)\LDPlayer\LDPlayer4\adb.exe",
        r"C:\Program Files\ldplayerbox\adb.exe",
        r"C:\Program Files (x86)\ldplayerbox\adb.exe",
        r"C:\Program Files\DNPlayerExt2\adb.exe",
        r"C:\Program Files (x86)\DNPlayerExt2\adb.exe",
    ]
    for path in candidates:
        if Path(path).is_file():
            return path

    return None


def _parse_host_port_from_url(url: str) -> tuple[str, int]:
    parsed = urlparse((url or "").strip())
    host = parsed.hostname or "127.0.0.1"
    if parsed.port is not None:
        port = parsed.port
    elif parsed.scheme == "https":
        port = 443
    else:
        port = 80
    return host, port


def _check_appium_server_reachable(appium_server_url: str, timeout_sec: float = 1.5) -> Optional[str]:
    try:
        host, port = _parse_host_port_from_url(appium_server_url)
        with socket.create_connection((host, port), timeout=timeout_sec):
            return None
    except Exception as e:
        return str(e)


def _format_appium_unreachable_error(appium_server_url: str, detail: str) -> str:
    return (
        f"无法连接 Appium 服务：{appium_server_url}。"
        "请确认 Appium Server 已启动、端口与配置一致，并且模拟器已就绪。"
        "可使用命令 appium --address 127.0.0.1 --port 4723 启动。"
        f" 原始错误：{detail}"
    )


def _resolve_windows_command(command_names: list[str]) -> tuple[list[str] | None, str | None]:
    for command_name in command_names:
        resolved = shutil.which(command_name)
        if not resolved:
            continue
        if os.name == "nt" and Path(resolved).suffix.lower() in {".bat", ".cmd"}:
            return ["cmd", "/c", resolved], resolved
        return [resolved], resolved
    return None, None


def _build_appium_start_args(appium_server_url: str) -> tuple[list[str] | None, str | None]:
    host, port = _parse_host_port_from_url(appium_server_url)

    appium_base_cmd, appium_cmd_path = _resolve_windows_command(["appium", "appium.cmd", "appium.exe"])
    if appium_base_cmd is not None:
        return appium_base_cmd + ["--address", host, "--port", str(port)], appium_cmd_path

    npx_base_cmd, npx_cmd_path = _resolve_windows_command(["npx", "npx.cmd", "npx.exe"])
    if npx_base_cmd is not None:
        return npx_base_cmd + ["appium", "--address", host, "--port", str(port)], npx_cmd_path

    return None, None


def _ensure_appium_server_running(appium_server_url: str, startup_timeout_sec: float = 30.0) -> Optional[str]:
    if _check_appium_server_reachable(appium_server_url, timeout_sec=0.8) is None:
        return None

    deadline = time.time() + max(5.0, float(startup_timeout_sec))

    with _APPIUM_SERVER_LOCK:
        proc = _APPIUM_SERVER_PROCS.get(appium_server_url)
        if proc is None or proc.poll() is not None:
            if proc is not None:
                _APPIUM_SERVER_PROCS.pop(appium_server_url, None)

            args, _ = _build_appium_start_args(appium_server_url)
            if args is None:
                return (
                    "未找到可用的 Appium 启动命令。请先安装 Node.js 与 Appium，"
                    "或将 appium/npx 加入 PATH 后重试。"
                )

            try:
                create_no_window = 0x08000000 if os.name == "nt" else 0
                env = os.environ.copy()
                env["PYTHONUTF8"] = "1"
                env["PYTHONIOENCODING"] = "utf-8"
                proc = subprocess.Popen(
                    args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    cwd=str(Path(__file__).resolve().parent.parent),
                    env=env,
                    creationflags=create_no_window,
                )
                _APPIUM_SERVER_PROCS[appium_server_url] = proc
            except Exception as e:
                return f"启动 Appium 失败：{e}"

    while time.time() < deadline:
        if _check_appium_server_reachable(appium_server_url, timeout_sec=0.8) is None:
            return None
        with _APPIUM_SERVER_LOCK:
            proc = _APPIUM_SERVER_PROCS.get(appium_server_url)
        if proc is not None and proc.poll() is not None:
            with _APPIUM_SERVER_LOCK:
                _APPIUM_SERVER_PROCS.pop(appium_server_url, None)
            return f"Appium 进程已退出，退出码：{proc.returncode}"
        time.sleep(0.5)

    return _check_appium_server_reachable(appium_server_url, timeout_sec=0.8) or "Appium 启动超时"


def _is_appium_connection_refused_error(err: Exception) -> bool:
    s = str(err)
    markers = [
        "Failed to establish a new connection",
        "Max retries exceeded with url: /session",
        "[WinError 10061]",
        "Connection refused",
    ]
    return any(m in s for m in markers)


def _list_adb_online_devices(adb_path: Optional[str]) -> list[str]:
    adb_cmd = (adb_path or "adb").strip()
    if not adb_cmd:
        adb_cmd = "adb"
    try:
        p = subprocess.run(
            [adb_cmd, "devices"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=8,
        )
    except Exception:
        return []
    if p.returncode != 0:
        return []

    devices: list[str] = []
    for line in (p.stdout or "").splitlines():
        s = line.strip()
        if (not s) or s.lower().startswith("list of devices attached"):
            continue
        parts = s.split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append(parts[0])
    return devices


def _adb_connect_device(adb_path: Optional[str], target: str) -> bool:
    adb_cmd = (adb_path or "adb").strip()
    if not adb_cmd:
        adb_cmd = "adb"
    try:
        p = subprocess.run(
            [adb_cmd, "connect", target],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=12,
        )
    except Exception:
        return False

    out = f"{p.stdout or ''}\n{p.stderr or ''}".lower()
    if p.returncode == 0 and any(mark in out for mark in ["connected to", "already connected to", "already connected"]):
        return True
    return p.returncode == 0 and target in out


def _run_adb_command(adb_path: Optional[str], args: list[str], timeout_sec: int = 12) -> tuple[int, str]:
    adb_cmd = (adb_path or "adb").strip()
    if not adb_cmd:
        adb_cmd = "adb"
    try:
        p = subprocess.run(
            [adb_cmd, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
        )
    except Exception as e:
        return (1, str(e))
    out = (p.stdout or "") + (p.stderr or "")
    return (int(p.returncode), out.strip())


def _ensure_adb_server_started(adb_path: Optional[str]) -> None:
    adb_cmd = (adb_path or "adb").strip()
    if not adb_cmd:
        adb_cmd = "adb"
    try:
        subprocess.run(
            [adb_cmd, "start-server"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=8,
        )
    except Exception:
        pass


def _pick_available_device(target: Optional[str], online: list[str]) -> Optional[str]:
    if not online:
        return None

    want = (target or "").strip()
    if not want:
        return online[0]
    if want in online:
        return want

    emulator_online = [x for x in online if x.startswith("emulator-")]
    if want.startswith("127.0.0.1:") and len(emulator_online) == 1:
        return emulator_online[0]

    if len(online) == 1:
        return online[0]
    return None


def _ensure_device_ready_for_appium(adb_path: Optional[str], udid: Optional[str], wait_sec: int = 20) -> Optional[str]:
    resolved_adb_path = _resolve_adb_path(adb_path) or adb_path
    _ensure_adb_server_started(resolved_adb_path)
    target = (udid or "").strip()
    deadline = time.time() + max(3, int(wait_sec))
    fallback_targets: list[str] = []

    if target and (target.startswith("127.0.0.1:") or target.startswith("localhost:")):
        _adb_connect_device(resolved_adb_path, target)

    while time.time() < deadline:
        online = _list_adb_online_devices(resolved_adb_path)
        chosen = _pick_available_device(target, online)
        if chosen:
            return chosen
        time.sleep(1.0)

    online = _list_adb_online_devices(resolved_adb_path)
    chosen = _pick_available_device(target, online)
    if chosen:
        return chosen

    if target and (target.startswith("127.0.0.1:") or target.startswith("localhost:")):
        rc, out = _run_adb_command(resolved_adb_path or "adb", ["reconnect", "offline"], timeout_sec=12)
        if out:
            fallback_targets.extend(_extract_reconnect_targets(out))
        if _adb_connect_device(resolved_adb_path, target):
            online = _list_adb_online_devices(resolved_adb_path)
            chosen = _pick_available_device(target, online)
            if chosen:
                return chosen
        for fallback_target in fallback_targets:
            if fallback_target and fallback_target.startswith("emulator-"):
                chosen = _pick_available_device(fallback_target, online)
                if chosen:
                    return chosen
                return fallback_target

    if target:
        extra_hint = ""
        if online:
            extra_hint = f" 可用候选：{', '.join(online)}"
        raise TiebaChatError(
            f"未检测到目标设备：{target}。请确认模拟器/手机在线，并执行 adb devices 检查。"
            f" 当前在线设备：{', '.join(online) if online else '无'}。{extra_hint}"
        )
    raise TiebaChatError("未检测到任何在线 Android 设备。请先启动模拟器并确认 adb devices 可见。")


def _find_first_visible(driver, by_values: list[tuple[str, str]], timeout_sec: int = 8):
    end = time.time() + timeout_sec
    while time.time() < end:
        for by, value in by_values:
            try:
                elems = driver.find_elements(by, value)
                for el in elems:
                    if el.is_displayed():
                        return el
            except Exception:
                continue
        time.sleep(0.15)
    return None


def _click_text_if_exists(driver, text: str, timeout_sec: int = 5) -> bool:
    if not text:
        return False

    by_values = [
        ("-android uiautomator", f'new UiSelector().text("{text}")'),
        ("-android uiautomator", f'new UiSelector().textContains("{text}")'),
        ("-android uiautomator", f'new UiSelector().descriptionContains("{text}")'),
    ]
    el = _find_first_visible(driver, by_values, timeout_sec=timeout_sec)
    if not el:
        return False
    el.click()
    return True


def _norm_text(s: str) -> str:
    return "".join((s or "").split())


def _find_input_by_rect(driver, target_rect: dict | None):
    edits = driver.find_elements("class name", "android.widget.EditText")
    visible = [e for e in edits if e.is_displayed()]
    if not visible:
        return None

    if not isinstance(target_rect, dict):
        return visible[0]

    tx = int(target_rect.get("x", 0) or 0)
    ty = int(target_rect.get("y", 0) or 0)
    tw = int(target_rect.get("width", 0) or 0)
    th = int(target_rect.get("height", 0) or 0)
    tcx = tx + tw // 2
    tcy = ty + th // 2

    best = None
    best_dist = 10**9
    for e in visible:
        r = e.rect
        ex = int(r.get("x", 0) or 0)
        ey = int(r.get("y", 0) or 0)
        ew = int(r.get("width", 0) or 0)
        eh = int(r.get("height", 0) or 0)
        ecx = ex + ew // 2
        ecy = ey + eh // 2
        d = abs(ecx - tcx) + abs(ecy - tcy)
        if d < best_dist:
            best_dist = d
            best = e
    return best


def _is_input_empty_state(text: str) -> bool:
    t = _norm_text(text)
    empty_markers = {"", "发消息", "输入消息", "说点什么", "Aa", "Aa…"}
    return t in empty_markers


def _input_still_contains_typed(
    driver,
    input_rect: dict | None,
    typed_text: str,
    timeout_sec: int = 2,
) -> bool:
    """判断输入框是否仍保留待发送文本；用于避免发送后继续误点。"""
    typed_norm = _norm_text(typed_text)
    if not typed_norm:
        return False

    end = time.time() + timeout_sec
    while time.time() < end:
        try:
            target = _find_input_by_rect(driver, input_rect)
            if target is None:
                return False
            txt = _norm_text((target.get_attribute("text") or "").strip())
            if not txt or _is_input_empty_state(txt):
                return False
            if typed_norm in txt:
                return True
            return False
        except Exception:
            pass
        time.sleep(0.2)
    return False


def _verify_sent(driver, input_rect: dict | None, typed_text: str = "", timeout_sec: int = 10) -> bool:
    """发送成功判定：完成点击后，刚才写入的输入框应回到空状态。"""
    end = time.time() + timeout_sec
    typed_norm = _norm_text(typed_text)
    # 某些机型/模拟器发送后输入框清空有明显延迟，先给一小段缓冲。
    time.sleep(0.4)
    while time.time() < end:
        try:
            target = _find_input_by_rect(driver, input_rect)
            if target is None:
                # 输入框都不在了，通常说明页面切换/发送完成
                return True
            txt = (target.get_attribute("text") or "").strip()
            if _is_input_empty_state(txt):
                return True
            # 仍保留完整待发送文本则视为未发送
            if typed_norm and typed_norm in _norm_text(txt):
                time.sleep(0.35)
                continue
        except Exception:
            pass

        time.sleep(0.35)
    return False


def _collect_row_clickables(driver, row_right_start: int, row_top: int, row_bottom: int, size: dict):
    from appium.webdriver.common.appiumby import AppiumBy  # type: ignore[import-not-found]

    clickable = driver.find_elements(AppiumBy.ANDROID_UIAUTOMATOR, "new UiSelector().clickable(true)")
    out = []
    for el in clickable:
        if not el.is_displayed():
            continue
        rect = el.rect
        w = int(rect.get("width", 0) or 0)
        h = int(rect.get("height", 0) or 0)
        x = int(rect.get("x", 0) or 0)
        y = int(rect.get("y", 0) or 0)
        cx = x + w // 2
        cy = y + h // 2

        if w <= 0 or h <= 0:
            continue
        if w > int(size["width"] * 0.30) or h > int(size["height"] * 0.20):
            continue
        if not (cx >= row_right_start and row_top <= cy <= row_bottom):
            continue

        txt = (el.get_attribute("text") or "").strip()
        desc = (el.get_attribute("contentDescription") or "").strip()
        out.append((el, txt, desc, rect))
    return out


def _tap_send_by_color(
    driver,
    row_right_start: int,
    row_top: int,
    row_bottom: int,
    size: dict,
) -> bool:
    """通过颜色识别右侧发送按钮（蓝/青/绿高饱和区域）。"""
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except Exception:
        return False

    try:
        png = driver.get_screenshot_as_png()
        img = Image.open(io.BytesIO(png)).convert("HSV")
    except Exception:
        return False

    w, h = img.size
    if w <= 0 or h <= 0:
        return False

    # 将设备坐标映射到截图坐标
    sx = w / max(1, int(size.get("width", w)))
    sy = h / max(1, int(size.get("height", h)))

    x0 = max(0, min(w - 1, int(row_right_start * sx)))
    x1 = max(0, min(w - 1, int((size.get("width", w) - 1) * sx)))
    y0 = max(0, min(h - 1, int(row_top * sy)))
    y1 = max(0, min(h - 1, int(row_bottom * sy)))

    if x1 <= x0 or y1 <= y0:
        return False

    pix = img.load()
    cnt = 0
    sum_x = 0
    sum_y = 0

    # 采样步长 2，减少开销
    for yy in range(y0, y1 + 1, 2):
        for xx in range(x0, x1 + 1, 2):
            hh, ss, vv = pix[xx, yy]
            # PIL HSV: H in [0,255], S/V in [0,255]
            sat = ss / 255.0
            val = vv / 255.0
            # 蓝/青/绿发送按钮常见色相区间
            in_hue = (75 <= hh <= 145) or (145 <= hh <= 190)
            if in_hue and sat >= 0.35 and val >= 0.35:
                cnt += 1
                sum_x += xx
                sum_y += yy

    # 像素太少，认为未识别
    if cnt < 20:
        return False

    tx = int(sum_x / cnt)
    ty = int(sum_y / cnt)

    # 映射回设备坐标点击
    dx = int(tx / sx)
    dy = int(ty / sy)
    try:
        driver.execute_script("mobile: clickGesture", {"x": dx, "y": dy})
    except Exception:
        try:
            driver.tap([(dx, dy)], 100)
        except Exception:
            return False
    time.sleep(0.8)
    return True


def _tap_by_adb(adb_path: str, udid: Optional[str], x: int, y: int) -> bool:
    try:
        cmd = [adb_path]
        if udid:
            cmd.extend(["-s", udid])
        cmd.extend(["shell", "input", "tap", str(int(x)), str(int(y))])
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=8,
        )
        return p.returncode == 0
    except Exception:
        return False


def _tap_by_adb_multi(adb_path: str, udid: Optional[str], points: list[tuple[int, int]]) -> bool:
    for x, y in points:
        if _tap_by_adb(adb_path, udid, x, y):
            return True
    return False


def _dump_uiautomator_xml_by_adb(adb_path: Optional[str], udid: Optional[str]) -> str:
    adb_cmd = (adb_path or "adb").strip()
    if not adb_cmd:
        return ""

    base = [adb_cmd]
    if udid:
        base.extend(["-s", udid])

    # 先在设备侧生成 window_dump.xml，再读取内容，避免依赖 Appium UiAutomator2 会话。
    try:
        p1 = subprocess.run(
            base + ["shell", "uiautomator", "dump", "/sdcard/window_dump.xml"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=12,
        )
        if p1.returncode != 0:
            return ""

        p2 = subprocess.run(
            base + ["shell", "cat", "/sdcard/window_dump.xml"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=12,
        )
        if p2.returncode != 0:
            return ""

        xml_text = p2.stdout or ""
        idx = xml_text.find("<hierarchy")
        if idx >= 0:
            xml_text = xml_text[idx:]
        return xml_text.strip()
    except Exception:
        return ""


def _start_app_by_adb(
    adb_path: Optional[str],
    udid: Optional[str],
    app_package: str,
    app_activity: str,
) -> bool:
    adb_cmd = (adb_path or "adb").strip()
    if not adb_cmd:
        return False

    activity = (app_activity or "").strip()
    if activity and activity.startswith("."):
        component = f"{app_package}{activity}"
    else:
        component = activity

    try:
        cmd = [adb_cmd]
        if udid:
            cmd.extend(["-s", udid])
        cmd.extend(["shell", "am", "start", "-n", f"{app_package}/{component}"])
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=10,
        )
        return p.returncode == 0
    except Exception:
        return False


def _force_stop_app_by_adb(adb_path: Optional[str], udid: Optional[str], app_package: str) -> bool:
    adb_cmd = (adb_path or "adb").strip()
    if not adb_cmd:
        return False
    try:
        cmd = [adb_cmd]
        if udid:
            cmd.extend(["-s", udid])
        cmd.extend(["shell", "am", "force-stop", app_package])
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=8,
        )
        return p.returncode == 0
    except Exception:
        return False


def _build_qm_fingerprint(prefix: str, content: str, sender_id: Optional[str] = None) -> str:
    # 统一指纹：同一发送者+前缀+内容一致时视为同一条，避免不同用户同文案误去重。
    norm_prefix = (prefix or "").strip()
    norm_content = " ".join((content or "").split())
    norm_sender = _normalize_sender(sender_id) or ""
    raw = f"{norm_prefix}\n{norm_sender}\n{norm_content}"
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()


def _normalize_sender(sender: Optional[str]) -> Optional[str]:
    s = (sender or "").strip().strip("[]()（）")
    if not s:
        return None
    if len(s) > 32:
        s = s[:32]
    return s


def _split_sender_and_prefixed_content(raw_text: str, trigger: str) -> tuple[str, Optional[str]] | None:
    raw = (raw_text or "").strip().strip('"')
    if not raw:
        return None

    if raw.startswith(trigger):
        content = raw[len(trigger) :].lstrip(" ：:　\t")
        if not content:
            return None
        return (content, None)

    idx = raw.find(trigger)
    if idx <= 0:
        return None

    sender_part = raw[:idx].strip().rstrip("：:|- ")
    content = raw[idx + len(trigger) :].lstrip(" ：:　\t")
    if not content:
        return None
    return (content, _normalize_sender(sender_part))


def _split_notification_sender_and_message(raw_text: str) -> tuple[str, Optional[str]]:
    raw = (raw_text or "").strip().strip('"')
    if not raw:
        return ("", None)

    for sep in ("：", ":"):
        if sep not in raw:
            continue
        left, right = raw.split(sep, 1)
        sender = _normalize_sender(left)
        msg = (right or "").strip()
        if sender and msg:
            return (msg, sender)

    return (raw, None)


def _read_prefixed_message_from_notifications(
    adb_path: Optional[str],
    udid: Optional[str],
    prefix: str,
    extra_keywords: list[str] | None = None,
) -> tuple[str, str, Optional[str]] | None:
    """从系统通知中快速提取 QM 前缀消息（大小写敏感）。"""
    trigger = (prefix or "").strip()
    if not trigger:
        return None

    adb_cmd = (adb_path or "adb").strip()
    cmd = [adb_cmd]
    if udid:
        cmd.extend(["-s", udid])
    cmd.extend(["shell", "dumpsys", "notification", "--noredact"])

    try:
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=8,
        )
        if p.returncode != 0:
            return None
        output = p.stdout or ""
    except Exception:
        return None

    keywords = [k.strip() for k in (extra_keywords or []) if (k or "").strip()]
    candidates: list[tuple[str, Optional[str]]] = []
    for line in output.splitlines():
        s = line.strip()
        if "com.baidu.tieba" not in output and "tieba" not in output.lower():
            # 若整段里都看不到贴吧关键字，直接跳过（减少误命中）。
            return None

        m = re.search(r"(?:android\.text|tickerText)\s*=\s*(.+)$", s)
        if not m:
            continue
        txt = (m.group(1) or "").strip().strip('"')
        parsed = _split_sender_and_prefixed_content(txt, trigger) if trigger else None
        if parsed:
            candidates.append(parsed)
            continue

        if keywords:
            msg, sender = _split_notification_sender_and_message(txt)
            if msg and any(k in msg for k in keywords):
                candidates.append((msg, sender))

    if not candidates:
        return None

    content, sender_id = candidates[-1]
    fingerprint = _build_qm_fingerprint(trigger, content, sender_id=sender_id)
    return (fingerprint, content, sender_id)


def _extract_text_nodes_from_source(page_source: str) -> list[str]:
    out: list[str] = []
    if not page_source:
        return out
    try:
        root = ET.fromstring(page_source)
    except Exception:
        return out

    for node in root.iter():
        txt = (node.attrib.get("text") or "").strip()
        if not txt:
            continue
        if txt in {"消息", "聊天", "发消息", "输入消息", "发送"}:
            continue
        out.append(txt)
    return out


def _is_possible_sender_id(text: str, trigger: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    if len(t) > 32:
        return False
    if t.startswith(trigger):
        return False
    if t in {"消息", "聊天", "发消息", "输入消息", "发送", "吧"}:
        return False
    if re.fullmatch(r"\d{1,2}:\d{2}", t):
        return False
    if re.fullmatch(r"\d+", t):
        return False
    if "http://" in t or "https://" in t:
        return False
    return True


def _extract_latest_prefixed_message_with_sender(
    page_source: str,
    trigger: str,
) -> tuple[str, Optional[str]] | None:
    texts = _extract_text_nodes_from_source(page_source)
    if not texts:
        return None

    latest_idx = -1
    latest_raw = ""
    for i, txt in enumerate(texts):
        t = txt.strip()
        if t.startswith(trigger):
            latest_idx = i
            latest_raw = t

    if latest_idx < 0:
        return None

    content = latest_raw[len(trigger) :].lstrip(" ：:　\t")
    if not content:
        return None

    sender_id: Optional[str] = None
    for j in range(latest_idx - 1, max(-1, latest_idx - 8), -1):
        prev = (texts[j] or "").strip()
        if _is_possible_sender_id(prev, trigger):
            sender_id = _normalize_sender(prev)
            break

    return (content, sender_id)


def _extract_latest_trigger_message_with_sender(
    page_source: str,
    trigger: str,
    extra_keywords: list[str] | None = None,
) -> tuple[str, Optional[str]] | None:
    keywords = [k.strip() for k in (extra_keywords or []) if (k or "").strip()]

    # 先复用已有前缀匹配逻辑。
    pref = _extract_latest_prefixed_message_with_sender(page_source, trigger) if trigger else None
    if pref:
        return pref

    if not keywords:
        return None

    records = _extract_chat_records_from_source(page_source)
    if not records:
        return None

    for sender, msg in reversed(records):
        content = (msg or "").strip()
        if not content:
            continue
        if any(k in content for k in keywords):
            return (content, _normalize_sender(sender))
    return None


def read_latest_prefixed_chat_message(
    appium_server_url: str,
    device_name: Optional[str],
    platform_version: Optional[str],
    udid: Optional[str],
    adb_path: Optional[str],
    app_package: str,
    app_activity: str,
    tieba_name: str,
    channel_name: Optional[str],
    prefix: str,
    extra_keywords: list[str] | None = None,
    use_ui_fallback: bool = True,
) -> tuple[str, str, Optional[str]] | None:
    """读取聊天中最新一条以 prefix 开头的消息。

    返回 (fingerprint, content_without_prefix, sender_id_or_none) 或 None。
    """
    _ensure_appium_imports()
    from appium import webdriver  # type: ignore[import-not-found]
    from appium.options.android import UiAutomator2Options  # type: ignore[import-not-found]

    adb_path = _resolve_adb_path(adb_path) or adb_path

    trigger = (prefix or "").strip()
    keywords = [k.strip() for k in (extra_keywords or []) if (k or "").strip()]
    if (not trigger) and (not keywords):
        return None

    # 快速路径：优先尝试从系统通知读取触发消息。
    hit = _read_prefixed_message_from_notifications(
        adb_path=adb_path,
        udid=udid,
        prefix=trigger,
        extra_keywords=keywords,
    )
    if hit:
        return hit

    if not use_ui_fallback:
        return None

    reachability_error = _ensure_appium_server_running(appium_server_url)
    if reachability_error:
        raise TiebaChatError(_format_appium_unreachable_error(appium_server_url, reachability_error))

    active_udid = _ensure_device_ready_for_appium(adb_path=adb_path, udid=udid, wait_sec=20)

    options = UiAutomator2Options()
    options.set_capability("platformName", "Android")
    options.set_capability("automationName", "UiAutomator2")
    options.set_capability("deviceName", device_name or "Android Emulator")
    options.set_capability("appPackage", app_package)
    options.set_capability("appActivity", app_activity)
    options.set_capability("noReset", True)
    options.set_capability("newCommandTimeout", 120)
    options.set_capability("skipDeviceInitialization", True)
    options.set_capability("ignoreHiddenApiPolicyError", True)
    if platform_version:
        options.set_capability("platformVersion", platform_version)
    if active_udid:
        options.set_capability("udid", active_udid)

    for attempt in range(2):
        driver = None
        try:
            driver = webdriver.Remote(command_executor=appium_server_url, options=options)
            time.sleep(0.5)

            # 轻导航：尽量回到指定聊天会话
            normalized = tieba_name.strip()
            if normalized.endswith("吧") and len(normalized) > 1:
                normalized = normalized[:-1]

            _click_text_if_exists(driver, "消息", timeout_sec=1)
            _click_text_if_exists(driver, "聊天", timeout_sec=1)

            candidates = []
            if channel_name:
                candidates.append(channel_name)
            candidates.extend(
                [
                    f"{normalized}吧交流群组",
                    f"{normalized}交流群组",
                    f"{normalized}吧",
                    normalized,
                ]
            )
            for name in candidates:
                if _click_text_if_exists(driver, name, timeout_sec=1):
                    break

            parsed = _extract_latest_trigger_message_with_sender(
                driver.page_source,
                trigger,
                extra_keywords=keywords,
            )
            if not parsed:
                return None

            content, sender_id = parsed

            fingerprint = _build_qm_fingerprint(trigger, content, sender_id=sender_id)
            return (fingerprint, content, sender_id)
        except Exception as e:
            if _is_uia2_instrumentation_crash_error(e) and attempt == 0:
                # UiAutomator2 偶发崩溃时，重建会话后重试一次。
                time.sleep(1.0)
                continue
            if _is_uia2_instrumentation_crash_error(e):
                # 读取 QM 时若 UiAutomator2 崩溃，降级为本轮无命中，避免持续报错刷屏。
                return None
            if _is_appium_connection_refused_error(e):
                raise TiebaChatError(_format_appium_unreachable_error(appium_server_url, str(e))) from e
            raise TiebaChatError(f"读取聊天消息失败：{e}") from e
        finally:
            try:
                if driver is not None:
                    driver.quit()
            except Exception:
                pass

    return None


def read_latest_repeating_chat_message(
    appium_server_url: str,
    device_name: Optional[str],
    platform_version: Optional[str],
    udid: Optional[str],
    adb_path: Optional[str],
    app_package: str,
    app_activity: str,
    tieba_name: str,
    channel_name: Optional[str],
    min_repeat: int = 3,
) -> tuple[str, str, Optional[str], int] | None:
    """检测末尾是否出现连续复读。

    当可见聊天记录末尾出现同内容连续 >= min_repeat 条时，返回：
    (fingerprint, repeated_message, latest_sender_id_or_none, repeat_count)
    """
    threshold = max(3, int(min_repeat or 3))

    adb_path = _resolve_adb_path(adb_path) or adb_path

    # 优先用 ADB UI dump，避免频繁拉起 Appium 会话。
    active_udid = _ensure_device_ready_for_appium(adb_path=adb_path, udid=udid, wait_sec=20)
    adb_xml = _dump_uiautomator_xml_by_adb(adb_path=adb_path, udid=active_udid)
    records = _extract_chat_records_from_source(adb_xml)
    if not records:
        return None

    tail_msg = (records[-1][1] or "").strip()
    if not tail_msg:
        return None

    run: list[tuple[str, str]] = []
    for sender, msg in reversed(records):
        m = (msg or "").strip()
        if m != tail_msg:
            break
        run.append((sender, m))

    if len(run) < threshold:
        return None

    latest_sender = _normalize_sender(run[0][0]) if run and run[0][0] else None
    # 用末尾连续窗口构造指纹，避免同一轮复读被重复触发。
    window = records[-threshold:]
    basis = "|".join([f"{_normalize_sender(s)}::{(m or '').strip()}" for s, m in window])
    fingerprint = hashlib.sha1(f"repeat::{basis}".encode("utf-8", errors="ignore")).hexdigest()
    return (fingerprint, tail_msg, latest_sender, len(run))


def _extract_text_nodes_with_bounds(page_source: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    if not page_source:
        return out

    try:
        root = ET.fromstring(page_source)
    except Exception:
        return out

    for node in root.iter():
        txt = (node.attrib.get("text") or "").strip()
        if not txt:
            continue

        bounds = node.attrib.get("bounds") or ""
        y_center = 0
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
        if m:
            y1 = int(m.group(2))
            y2 = int(m.group(4))
            y_center = (y1 + y2) // 2

        out.append((y_center, txt))

    out.sort(key=lambda x: x[0])
    return out


def _is_ui_noise_text(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return True

    noise = {
        "消息",
        "聊天",
        "发消息",
        "输入消息",
        "发送",
        "返回",
        "更多",
        "贴吧",
        "吧",
        "表情",
        "语音",
        "加号",
    }
    if t in noise:
        return True
    if re.fullmatch(r"\d{1,2}:\d{2}", t):
        return True
    if t.startswith("http://") or t.startswith("https://"):
        return True
    return False


def _extract_chat_records_from_source(page_source: str) -> list[tuple[str, str]]:
    if not page_source:
        return []

    def _parse_bounds(bounds: str) -> tuple[int, int, int, int] | None:
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds or "")
        if not m:
            return None
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))

    def _iter_textviews(elem: ET.Element) -> list[tuple[str, int]]:
        out: list[tuple[str, int]] = []
        for n in elem.iter():
            if n.attrib.get("class") != "android.widget.TextView":
                continue
            txt = (n.attrib.get("text") or "").strip()
            if not txt:
                continue
            b = _parse_bounds(n.attrib.get("bounds") or "")
            y = ((b[1] + b[3]) // 2) if b else 0
            out.append((txt, y))
        out.sort(key=lambda x: x[1])
        return out

    try:
        root = ET.fromstring(page_source)
    except Exception:
        return []

    # 先找聊天消息列表 RecyclerView，再逐条解析子项，减少误把顶部/底部控件当消息。
    rv_nodes: list[ET.Element] = []
    for n in root.iter():
        if n.attrib.get("class") == "androidx.recyclerview.widget.RecyclerView":
            rv_nodes.append(n)

    records: list[tuple[str, str]] = []
    role_tags = {"管理员", "群主", "吧主"}

    for rv in rv_nodes:
        rv_bounds = _parse_bounds(rv.attrib.get("bounds") or "")
        if not rv_bounds:
            continue
        _, rv_y1, _, rv_y2 = rv_bounds
        # 聊天列表一般在中上区域，过滤底部快捷短语栏。
        if rv_y2 - rv_y1 < 300:
            continue

        for child in list(rv):
            cls = child.attrib.get("class") or ""
            if cls != "android.widget.FrameLayout":
                continue

            cb = _parse_bounds(child.attrib.get("bounds") or "")
            if not cb:
                continue
            _, cy1, _, cy2 = cb
            if cy2 <= rv_y1 or cy1 >= rv_y2:
                continue

            tvs = _iter_textviews(child)
            if not tvs:
                continue

            item_h = max(1, cy2 - cy1)
            split_y = cy1 + int(item_h * 0.34)

            top_texts = [t for t, y in tvs if y <= split_y]
            msg_texts = [t for t, y in tvs if y > split_y]

            if not msg_texts:
                continue

            sender_main = ""
            sender_role = ""
            for t in top_texts:
                ts = t.strip()
                if (not ts) or _is_ui_noise_text(ts):
                    continue
                if ts in role_tags:
                    sender_role = ts
                    continue
                sender_main = ts
                break

            sender = _normalize_sender(sender_main) or "未知用户"
            if sender_role and sender != "未知用户":
                sender = f"{sender}({sender_role})"

            msg_parts: list[str] = []
            for t in msg_texts:
                ts = t.strip()
                if (not ts) or _is_ui_noise_text(ts) or ts in role_tags:
                    continue
                msg_parts.append(ts)
            if not msg_parts:
                continue

            msg = " ".join(msg_parts)
            records.append((sender, msg))

    # 去重并保序
    deduped: list[tuple[str, str]] = []
    for rec in records:
        if deduped and deduped[-1] == rec:
            continue
        deduped.append(rec)
    return deduped


def _extract_all_visible_texts_from_source(page_source: str) -> list[str]:
    rows = _extract_text_nodes_with_bounds(page_source)
    if not rows:
        return []

    lines: list[str] = []
    for _, txt in rows:
        t = txt.strip()
        if not t:
            continue
        if lines and lines[-1] == t:
            continue
        lines.append(t)
    return lines


def export_visible_chat_messages(
    appium_server_url: str,
    device_name: Optional[str],
    platform_version: Optional[str],
    udid: Optional[str],
    adb_path: Optional[str],
    app_package: str,
    app_activity: str,
    tieba_name: str,
    channel_name: Optional[str],
) -> list[tuple[str, str]]:
    """导出当前可见聊天区域中的消息（best-effort）。

    返回 [(sender_id, message_text), ...]。
    """
    adb_path = _resolve_adb_path(adb_path) or adb_path
    # 用户名-消息配对优先依赖 ADB 的 UI dump，避免 Appium instrumentation 崩溃导致错配。
    active_udid = _ensure_device_ready_for_appium(adb_path=adb_path, udid=udid, wait_sec=20)

    for _ in range(3):
        adb_xml = _dump_uiautomator_xml_by_adb(adb_path=adb_path, udid=active_udid)
        if not adb_xml:
            time.sleep(0.6)
            continue
        adb_records = _extract_chat_records_from_source(adb_xml)
        if adb_records:
            return adb_records
        time.sleep(0.6)

    # ADB 识别不到时，回退一次 Appium 导航后再提取，提升可用性。
    _ensure_appium_imports()
    from appium import webdriver  # type: ignore[import-not-found]
    from appium.options.android import UiAutomator2Options  # type: ignore[import-not-found]

    reachability_error = _ensure_appium_server_running(appium_server_url)
    if reachability_error:
        raise TiebaChatError(
            "读取聊天消息列表失败：ADB 未识别到可配对数据，且 Appium 不可达。"
            + _format_appium_unreachable_error(appium_server_url, reachability_error)
        )

    options = UiAutomator2Options()
    options.set_capability("platformName", "Android")
    options.set_capability("automationName", "UiAutomator2")
    options.set_capability("deviceName", device_name or "Android Emulator")
    options.set_capability("appPackage", app_package)
    options.set_capability("appActivity", app_activity)
    options.set_capability("noReset", True)
    options.set_capability("newCommandTimeout", 120)
    options.set_capability("skipDeviceInitialization", True)
    options.set_capability("ignoreHiddenApiPolicyError", True)
    if platform_version:
        options.set_capability("platformVersion", platform_version)
    if active_udid:
        options.set_capability("udid", active_udid)

    driver = None
    try:
        driver = webdriver.Remote(command_executor=appium_server_url, options=options)
        time.sleep(0.5)

        normalized = tieba_name.strip()
        if normalized.endswith("吧") and len(normalized) > 1:
            normalized = normalized[:-1]

        _click_text_if_exists(driver, "消息", timeout_sec=2)
        _click_text_if_exists(driver, "聊天", timeout_sec=2)

        candidates = []
        if channel_name:
            candidates.append(channel_name)
        candidates.extend(
            [
                f"{normalized}吧交流群组",
                f"{normalized}交流群组",
                f"{normalized}吧",
                normalized,
            ]
        )
        for name in candidates:
            if _click_text_if_exists(driver, name, timeout_sec=1):
                break

        source = driver.page_source or ""
        records = _extract_chat_records_from_source(source)
        if records:
            return records
    except Exception as e:
        if _is_uia2_instrumentation_crash_error(e):
            raise TiebaChatError("读取聊天消息列表失败：UiAutomator2 崩溃，无法稳定提取用户名-消息配对。") from e
    finally:
        try:
            if driver is not None:
                driver.quit()
        except Exception:
            pass

    raise TiebaChatError("读取聊天消息列表失败：未识别到用户名-消息配对，请确认当前在聊天频道页面且消息列表可见。")


def export_visible_screen_texts(
    appium_server_url: str,
    device_name: Optional[str],
    platform_version: Optional[str],
    udid: Optional[str],
    adb_path: Optional[str],
    app_package: str,
    app_activity: str,
    tieba_name: str,
    channel_name: Optional[str],
) -> list[str]:
    """导出当前聊天页屏幕中可见文本（best-effort）。"""
    _ensure_appium_imports()
    from appium import webdriver  # type: ignore[import-not-found]
    from appium.options.android import UiAutomator2Options  # type: ignore[import-not-found]

    adb_path = _resolve_adb_path(adb_path) or adb_path

    reachability_error = _ensure_appium_server_running(appium_server_url)
    if reachability_error:
        raise TiebaChatError(_format_appium_unreachable_error(appium_server_url, reachability_error))

    active_udid = _ensure_device_ready_for_appium(adb_path=adb_path, udid=udid, wait_sec=20)

    # 优先走 ADB 的 UI 层级抓取，不依赖 UiAutomator2 instrumentation，会更稳。
    adb_xml = _dump_uiautomator_xml_by_adb(adb_path=adb_path, udid=active_udid)
    if adb_xml:
        adb_lines = _extract_all_visible_texts_from_source(adb_xml)
        if adb_lines:
            return adb_lines

    options = UiAutomator2Options()
    options.set_capability("platformName", "Android")
    options.set_capability("automationName", "UiAutomator2")
    options.set_capability("deviceName", device_name or "Android Emulator")
    options.set_capability("appPackage", app_package)
    options.set_capability("appActivity", app_activity)
    options.set_capability("noReset", True)
    options.set_capability("newCommandTimeout", 120)
    options.set_capability("skipDeviceInitialization", True)
    options.set_capability("ignoreHiddenApiPolicyError", True)
    if platform_version:
        options.set_capability("platformVersion", platform_version)
    if active_udid:
        options.set_capability("udid", active_udid)

    last_err: Exception | None = None
    for attempt in range(2):
        driver = None
        try:
            driver = webdriver.Remote(command_executor=appium_server_url, options=options)
            time.sleep(0.5)

            normalized = tieba_name.strip()
            if normalized.endswith("吧") and len(normalized) > 1:
                normalized = normalized[:-1]

            _click_text_if_exists(driver, "消息", timeout_sec=2)
            _click_text_if_exists(driver, "聊天", timeout_sec=2)

            candidates = []
            if channel_name:
                candidates.append(channel_name)
            candidates.extend(
                [
                    f"{normalized}吧交流群组",
                    f"{normalized}交流群组",
                    f"{normalized}吧",
                    normalized,
                ]
            )
            for name in candidates:
                if _click_text_if_exists(driver, name, timeout_sec=1):
                    break

            source = driver.page_source or ""
            return _extract_all_visible_texts_from_source(source)
        except Exception as e:
            last_err = e
            if _is_appium_connection_refused_error(e):
                raise TiebaChatError(_format_appium_unreachable_error(appium_server_url, str(e))) from e
            if _is_uia2_instrumentation_crash_error(e) and attempt == 0:
                _force_stop_app_by_adb(adb_path, active_udid, app_package)
                time.sleep(1.0)
                continue
            break
        finally:
            try:
                if driver is not None:
                    driver.quit()
            except Exception:
                pass

    raise TiebaChatError(f"读取屏幕文本失败：{last_err}")


def send_chat_message(
    appium_server_url: str,
    device_name: Optional[str],
    platform_version: Optional[str],
    udid: Optional[str],
    adb_path: Optional[str],
    send_tap_x: Optional[int],
    send_tap_y: Optional[int],
    send_tap_rx: Optional[float],
    send_tap_ry: Optional[float],
    app_package: str,
    app_activity: str,
    tieba_name: str,
    channel_name: Optional[str],
    message: str,
) -> None:
    """在贴吧 App 聊天频道发送消息（模拟器/Appium）。

    该函数会尽力自动导航；如果页面结构变化，请先手动进入频道后再调用。
    """

    _ensure_appium_imports()

    from appium import webdriver  # type: ignore[import-not-found]
    from appium.options.android import UiAutomator2Options  # type: ignore[import-not-found]
    from appium.webdriver.common.appiumby import AppiumBy  # type: ignore[import-not-found]

    if not message.strip():
        raise TiebaChatError("消息内容为空。")

    adb_path = _resolve_adb_path(adb_path) or adb_path

    reachability_error = _ensure_appium_server_running(appium_server_url)
    if reachability_error:
        raise TiebaChatError(_format_appium_unreachable_error(appium_server_url, reachability_error))

    active_udid = _ensure_device_ready_for_appium(adb_path=adb_path, udid=udid, wait_sec=20)

    options = UiAutomator2Options()
    options.set_capability("platformName", "Android")
    options.set_capability("automationName", "UiAutomator2")
    options.set_capability("deviceName", device_name or "Android Emulator")
    options.set_capability("appPackage", app_package)
    options.set_capability("appActivity", app_activity)
    options.set_capability("noReset", True)
    options.set_capability("newCommandTimeout", 120)
    options.set_capability("skipDeviceInitialization", True)
    options.set_capability("ignoreHiddenApiPolicyError", True)
    if platform_version:
        options.set_capability("platformVersion", platform_version)
    if active_udid:
        options.set_capability("udid", active_udid)

    driver = None
    last_create_err: Exception | None = None
    for attempt in range(3):
        try:
            driver = webdriver.Remote(command_executor=appium_server_url, options=options)
            break
        except Exception as e:
            last_create_err = e
            if _is_uia2_instrumentation_crash_error(e) and attempt < 2:
                _force_stop_app_by_adb(adb_path, active_udid, app_package)
                time.sleep(0.8 + attempt * 0.6)
                continue
            if _is_appium_connection_refused_error(e) and attempt < 2:
                time.sleep(0.8 + attempt * 0.6)
                continue
            if _is_appium_connection_refused_error(e):
                raise TiebaChatError(_format_appium_unreachable_error(appium_server_url, str(e))) from e
            if attempt < 2:
                time.sleep(0.8 + attempt * 0.6)
                continue
            raise

    if driver is None:
        raise TiebaChatError(f"创建 Appium 会话失败：{last_create_err}")

    try:
        time.sleep(0.6)

        # 快速路径：如果当前已在聊天会话，优先直接定位输入框并发送，减少导航耗时。
        input_candidates = [
            (AppiumBy.CLASS_NAME, "android.widget.EditText"),
            (AppiumBy.ANDROID_UIAUTOMATOR, 'new UiSelector().descriptionContains("输入")'),
            (AppiumBy.ANDROID_UIAUTOMATOR, 'new UiSelector().textContains("输入")'),
            (AppiumBy.ANDROID_UIAUTOMATOR, 'new UiSelector().descriptionContains("发消息")'),
            (AppiumBy.ANDROID_UIAUTOMATOR, 'new UiSelector().textContains("发消息")'),
            (AppiumBy.ANDROID_UIAUTOMATOR, 'new UiSelector().descriptionContains("说点什么")'),
            (AppiumBy.ANDROID_UIAUTOMATOR, 'new UiSelector().textContains("说点什么")'),
        ]
        input_el = _find_first_visible(driver, input_candidates, timeout_sec=2)

        # 尝试导航到消息 -> 聊天会话
        if not input_el:
            normalized = tieba_name.strip()
            if normalized.endswith("吧") and len(normalized) > 1:
                normalized = normalized[:-1]

            _click_text_if_exists(driver, "消息", timeout_sec=1)
            _click_text_if_exists(driver, "聊天", timeout_sec=1)

            conversation_candidates = []
            if channel_name:
                conversation_candidates.append(channel_name)
            conversation_candidates.extend(
                [
                    tieba_name.strip(),
                    f"{normalized}吧交流群组",
                    f"{normalized}交流群组",
                    f"{normalized}吧",
                    normalized,
                ]
            )

            for name in conversation_candidates:
                if _click_text_if_exists(driver, name, timeout_sec=1):
                    break

            # 找输入框
            input_el = _find_first_visible(driver, input_candidates, timeout_sec=8)

        # 慢速深度重试：用于页面加载慢/频道未及时进入的场景。
        if not input_el:
            normalized = tieba_name.strip()
            if normalized.endswith("吧") and len(normalized) > 1:
                normalized = normalized[:-1]

            _click_text_if_exists(driver, "消息", timeout_sec=3)
            _click_text_if_exists(driver, "聊天", timeout_sec=3)

            deep_candidates = []
            if channel_name:
                deep_candidates.extend(
                    [
                        channel_name.strip(),
                        channel_name.strip().replace("吧", ""),
                    ]
                )
            deep_candidates.extend(
                [
                    tieba_name.strip(),
                    normalized,
                    f"{normalized}吧",
                    f"{normalized}吧交流群组",
                    f"{normalized}交流群组",
                ]
            )

            seen: set[str] = set()
            for name in deep_candidates:
                n = (name or "").strip()
                if not n or n in seen:
                    continue
                seen.add(n)
                if _click_text_if_exists(driver, n, timeout_sec=3):
                    time.sleep(0.6)

            input_el = _find_first_visible(driver, input_candidates, timeout_sec=12)

        # 再兜底一层：若仍未定位输入框，尝试 adb 强制拉起贴吧后再次导航定位。
        if not input_el and _start_app_by_adb(adb_path, active_udid, app_package, app_activity):
            time.sleep(1.2)
            _click_text_if_exists(driver, "消息", timeout_sec=3)
            _click_text_if_exists(driver, "聊天", timeout_sec=3)

            normalized = tieba_name.strip()
            if normalized.endswith("吧") and len(normalized) > 1:
                normalized = normalized[:-1]

            final_candidates = []
            if channel_name:
                final_candidates.append(channel_name.strip())
            final_candidates.extend(
                [
                    tieba_name.strip(),
                    f"{normalized}吧交流群组",
                    f"{normalized}交流群组",
                    f"{normalized}吧",
                    normalized,
                ]
            )
            for name in final_candidates:
                if _click_text_if_exists(driver, name, timeout_sec=2):
                    time.sleep(0.5)

            input_el = _find_first_visible(driver, input_candidates, timeout_sec=10)

        if not input_el:
            raise TiebaChatError(
                "未找到聊天输入框。已执行强制拉起贴吧与重试导航，仍失败。"
            )

        write_ok = False
        active_input_rect = None
        typed_text = message.strip()

        # 写入增强：多轮激活输入栏 + send_keys/set_value 双通道写入 + 写入结果校验。
        for write_round in range(3):
            editable_pool = []
            try:
                edit_texts = driver.find_elements(AppiumBy.CLASS_NAME, "android.widget.EditText")
                for el in edit_texts:
                    if el.is_displayed():
                        editable_pool.append(el)
            except Exception:
                pass
            editable_pool.append(input_el)

            for el in editable_pool:
                try:
                    el.click()
                    try:
                        el.clear()
                    except Exception:
                        pass

                    # 先尝试 send_keys，失败再尝试 set_value。
                    wrote = False
                    try:
                        el.send_keys(message)
                        wrote = True
                    except Exception:
                        set_value = getattr(el, "set_value", None)
                        if callable(set_value):
                            try:
                                set_value(message)
                                wrote = True
                            except Exception:
                                wrote = False

                    if not wrote:
                        continue

                    active_input_rect = el.rect
                    # 长文本在输入框中可能被折叠/截断展示，不能仅用“完整包含”来判定写入成功。
                    current_text = ""
                    try:
                        current_text = (el.get_attribute("text") or "").strip()
                    except Exception:
                        current_text = ""

                    current_norm = _norm_text(current_text)
                    if current_norm and (not _is_input_empty_state(current_text)):
                        write_ok = True
                        break

                    if _input_still_contains_typed(
                        driver, active_input_rect, typed_text, timeout_sec=1
                    ):
                        write_ok = True
                        break
                except Exception:
                    continue

            if write_ok:
                break

            # 每轮失败后先点“发消息”入口和输入栏区域，强制激活后再重试。
            _click_text_if_exists(driver, "发消息", timeout_sec=1)
            _click_text_if_exists(driver, "输入消息", timeout_sec=1)
            _click_text_if_exists(driver, "说点什么", timeout_sec=1)
            try:
                size = driver.get_window_size()
                w = int(size.get("width", 0) or 0)
                h = int(size.get("height", 0) or 0)
                if isinstance(active_input_rect, dict):
                    tx = int(active_input_rect.get("x", 0) or 0) + int(
                        (active_input_rect.get("width", 0) or 0) / 2
                    )
                    ty = int(active_input_rect.get("y", 0) or 0) + int(
                        (active_input_rect.get("height", 0) or 0) / 2
                    )
                else:
                    tx = int(w * 0.28)
                    ty = int(h * 0.90)

                tx = max(10, min(max(10, w - 10), tx))
                ty = max(10, min(max(10, h - 10), ty))
                try:
                    driver.execute_script("mobile: clickGesture", {"x": tx, "y": ty})
                except Exception:
                    try:
                        driver.tap([(tx, ty)], 100)
                    except Exception:
                        pass
            except Exception:
                pass
            time.sleep(0.25)

        if not write_ok:
            raise TiebaChatError("未能写入聊天输入框（已自动二次激活输入框仍失败）。")

        # 先走语义化“发送”按钮，降低误点到表情/加号按钮的概率。
        adb_cmd = (adb_path or "adb").strip()

        # 优先按坐标发送：先用配置坐标（相对坐标优先，其次绝对坐标）。
        try:
            size = driver.get_window_size()
            pref_points: list[tuple[int, int]] = []
            use_relative = (
                send_tap_rx is not None
                and send_tap_ry is not None
                and 0.0 <= float(send_tap_rx) <= 1.0
                and 0.0 <= float(send_tap_ry) <= 1.0
            )
            if use_relative:
                px = int(size["width"] * float(send_tap_rx))
                py = int(size["height"] * float(send_tap_ry))
                px = max(10, min(int(size["width"]) - 10, px))
                py = max(10, min(int(size["height"]) - 10, py))
                pref_points.append((px, py))
                pref_points.extend([(px, py + 40), (px, py + 70), (px - 20, py), (px + 20, py)])
            elif send_tap_x is not None and send_tap_y is not None:
                px = int(send_tap_x)
                py = int(send_tap_y)
                pref_points.append((px, py))
                pref_points.extend([(px, py + 40), (px, py + 70), (px - 20, py), (px + 20, py)])

            if pref_points:
                # 先尝试 Appium 坐标点击
                x0, y0 = pref_points[0]
                try:
                    driver.execute_script("mobile: clickGesture", {"x": x0, "y": y0})
                except Exception:
                    try:
                        driver.tap([(x0, y0)], 100)
                    except Exception:
                        pass
                if _verify_sent(driver, active_input_rect, typed_text=typed_text, timeout_sec=10):
                    return
                if not _input_still_contains_typed(driver, active_input_rect, typed_text, timeout_sec=2):
                    return

                # Appium 坐标点击未成功则使用 adb 坐标多点兜底
                if adb_cmd and _tap_by_adb_multi(adb_cmd, active_udid, pref_points):
                    if _verify_sent(driver, active_input_rect, typed_text=typed_text, timeout_sec=10):
                        return
                    if not _input_still_contains_typed(driver, active_input_rect, typed_text, timeout_sec=2):
                        return
        except Exception:
            pass

        # 发送按钮
        send_candidates = [
            (AppiumBy.ANDROID_UIAUTOMATOR, 'new UiSelector().text("发送")'),
            (AppiumBy.ANDROID_UIAUTOMATOR, 'new UiSelector().textContains("发送")'),
            (AppiumBy.ANDROID_UIAUTOMATOR, 'new UiSelector().descriptionContains("发送")'),
            (AppiumBy.ANDROID_UIAUTOMATOR, 'new UiSelector().text("发 送")'),
            (AppiumBy.ANDROID_UIAUTOMATOR, 'new UiSelector().descriptionContains("发")'),
        ]
        send_el = _find_first_visible(driver, send_candidates, timeout_sec=2)
        if send_el:
            send_el.click()
            if _verify_sent(driver, active_input_rect, typed_text=typed_text, timeout_sec=10):
                return
            if not _input_still_contains_typed(driver, active_input_rect, typed_text, timeout_sec=2):
                return

        # 兜底：定位“输入框同一行右侧”的发送按钮，并排除表情/加号等控件。
        try:
            size = driver.get_window_size()
            candidates = []
            input_x = 0
            input_y = int(size["height"] * 0.80)
            input_w = int(size["width"] * 0.5)
            input_h = int(size["height"] * 0.08)
            if isinstance(active_input_rect, dict):
                input_x = int(active_input_rect.get("x", 0) or 0)
                input_y = int(active_input_rect.get("y", input_y) or input_y)
                input_w = int(active_input_rect.get("width", input_w) or input_w)
                input_h = int(active_input_rect.get("height", input_h) or input_h)

            row_top = max(0, input_y - int(input_h * 0.25))
            row_bottom = min(size["height"], input_y + int(input_h * 1.8))
            row_right_start = min(size["width"], input_x + input_w)

            row_clickables = _collect_row_clickables(driver, row_right_start, row_top, row_bottom, size)

            # 优先同一行中明确“发送”语义的按钮。
            send_like = []
            for el, txt, desc, rect in row_clickables:
                marker = f"{txt} {desc}"
                if "发送" in marker or marker.lower() == "send":
                    send_like.append((el, txt, desc, rect))
            if send_like:
                send_like.sort(key=lambda t: int((t[3] or {}).get("x", 0) or 0), reverse=True)
                send_like[0][0].click()
                if _verify_sent(driver, active_input_rect, typed_text=typed_text, timeout_sec=10):
                    return
                if not _input_still_contains_typed(driver, active_input_rect, typed_text, timeout_sec=2):
                    return

            for el, txt, desc, rect in row_clickables:
                marker = f"{txt} {desc}"
                if any(k in marker for k in ["表情", "emoji", "图片", "相机", "更多", "加号", "+"]):
                    continue
                candidates.append((el, rect))
            if candidates:
                # 优先最靠右，其次最靠近输入框行中心。
                row_center_y = (row_top + row_bottom) // 2
                candidates.sort(
                    key=lambda e: (
                        int((e[1] or {}).get("x", 0) or 0),
                        -abs((int((e[1] or {}).get("y", 0) or 0) + int((e[1] or {}).get("height", 0) or 0) // 2) - row_center_y),
                    ),
                    reverse=True,
                )
                for c, _ in candidates[:3]:
                    c.click()
                    if _verify_sent(driver, active_input_rect, typed_text=typed_text, timeout_sec=10):
                        return
                    if not _input_still_contains_typed(driver, active_input_rect, typed_text, timeout_sec=2):
                        return

            # 颜色识别：在输入框右侧同一行识别发送按钮色块后点击
            if _tap_send_by_color(driver, row_right_start, row_top, row_bottom, size):
                if _verify_sent(driver, active_input_rect, typed_text=typed_text, timeout_sec=10):
                    return
                if not _input_still_contains_typed(driver, active_input_rect, typed_text, timeout_sec=2):
                    return

            # 最后兜底：点输入框右侧同一行偏下位置，避免点击过高。
            x = int(min(size["width"] - 10, row_right_start + (size["width"] - row_right_start) * 0.8))
            y_target = row_bottom - max(6, input_h // 6)
            y = int(min(size["height"] - 10, max(row_top + 5, min(row_bottom - 5, y_target))))
            try:
                driver.execute_script("mobile: clickGesture", {"x": x, "y": y})
            except Exception:
                # 兼容旧驱动
                try:
                    driver.tap([(x, y)], 100)
                except Exception:
                    pass
            if _verify_sent(driver, active_input_rect, typed_text=typed_text, timeout_sec=10):
                return
            if not _input_still_contains_typed(driver, active_input_rect, typed_text, timeout_sec=2):
                return

            # 最后一层兜底：直接通过 adb 向模拟器下发点击命令。
            if adb_cmd:
                adb_points: list[tuple[int, int]] = []
                use_relative = (
                    send_tap_rx is not None
                    and send_tap_ry is not None
                    and 0.0 <= float(send_tap_rx) <= 1.0
                    and 0.0 <= float(send_tap_ry) <= 1.0
                )
                if use_relative:
                    base_x = int(size["width"] * float(send_tap_rx))
                    base_y = int(size["height"] * float(send_tap_ry))
                    base_x = max(10, min(int(size["width"]) - 10, base_x))
                    base_y = max(10, min(int(size["height"]) - 10, base_y))
                    adb_points.append((base_x, base_y))
                    adb_points.extend(
                        [
                            (base_x, base_y + 40),
                            (base_x, base_y + 70),
                            (base_x - 20, base_y),
                            (base_x + 20, base_y),
                            (base_x, base_y - 20),
                            (base_x, base_y + 20),
                        ]
                    )
                elif send_tap_x is not None and send_tap_y is not None:
                    adb_points.append((int(send_tap_x), int(send_tap_y)))
                    adb_points.extend(
                        [
                            (int(send_tap_x), int(send_tap_y) + 40),
                            (int(send_tap_x), int(send_tap_y) + 70),
                            (int(send_tap_x) - 20, int(send_tap_y)),
                            (int(send_tap_x) + 20, int(send_tap_y)),
                            (int(send_tap_x), int(send_tap_y) - 20),
                            (int(send_tap_x), int(send_tap_y) + 20),
                        ]
                    )
                else:
                    adb_points.extend(
                        [
                            (x, y),
                            (x, y + 35),
                            (x, y + 65),
                            (x - 25, y),
                            (x + 25, y),
                            (x, y - 25),
                            (x, y + 25),
                        ]
                    )

                if _tap_by_adb_multi(adb_cmd, active_udid, adb_points):
                    if _verify_sent(driver, active_input_rect, typed_text=typed_text, timeout_sec=10):
                        return
                    if not _input_still_contains_typed(driver, active_input_rect, typed_text, timeout_sec=2):
                        return
        except Exception:
            pass

        raise TiebaChatError("发送动作已执行，但未检测到消息成功发出（可能仍点到了非发送控件）。")

        time.sleep(1)
    finally:
        driver.quit()
