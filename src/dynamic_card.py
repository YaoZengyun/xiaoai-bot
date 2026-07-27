"""B站动态分享卡片截图模块"""
from __future__ import annotations
import tempfile, os, time
from pathlib import Path


def capture_dynamic_card(
    dynamic_id: str,
    cookie: str | None = None,
    *,
    width: int = 480,
    timeout_ms: int = 25000,
) -> str | None:
    """用 Playwright 截取 B站动态页面，返回压缩后的 PNG 文件路径。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None

    url = f"https://t.bilibili.com/{dynamic_id}"
    raw_output = Path(tempfile.gettempdir()) / f"bili_dyn_raw_{dynamic_id}.png"
    compressed_output = Path(tempfile.gettempdir()) / f"bili_dyn_{dynamic_id}.jpg"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": width, "height": 900},
                device_scale_factor=1,  # 1x for smaller file
            )
            if cookie:
                context.add_cookies([
                    {"name": k.strip(), "value": v.strip(), "domain": ".bilibili.com", "path": "/"}
                    for part in cookie.split(";")
                    if "=" in part
                    for k, v in [part.strip().split("=", 1)]
                ])

            page = context.new_page()
            # 先访问 B站首页设置 cookie 域，再跳转目标页面
            page.goto("https://www.bilibili.com/", wait_until="domcontentloaded", timeout=15000)
            page.goto(url, wait_until="networkidle", timeout=timeout_ms)
            page.wait_for_timeout(2000)

            # 检测人机验证页面
            if "verify" in page.url.lower() or "captcha" in page.url.lower() or "geetest" in page.content().lower():
                print(f"[card] 遇到人机验证，跳过截图")
                browser.close()
                return None

            try:
                close_btn = page.locator("text=关闭").first
                if close_btn.is_visible():
                    close_btn.click(timeout=2000)
            except Exception:
                pass

            card_selectors = [
                ".bili-dyn-item",
                ".dyn-card",
                ".bili-dyn-content",
                "article",
                ".card",
            ]
            card = None
            for sel in card_selectors:
                try:
                    el = page.locator(sel).first
                    if el.count() > 0:
                        card = el
                        break
                except Exception:
                    continue

            if card:
                card.screenshot(path=str(raw_output))
            else:
                page.screenshot(path=str(raw_output), full_page=False)

            browser.close()

        # 压缩为 JPEG
        if raw_output.exists() and raw_output.stat().st_size > 0:
            try:
                from PIL import Image
                with Image.open(raw_output) as img:
                    if img.mode in ("RGBA", "P"):
                        img = img.convert("RGB")
                    img.save(compressed_output, "JPEG", quality=80, optimize=True)
                raw_output.unlink(missing_ok=True)
            except ImportError:
                # 没有 PIL，用 ffmpeg
                import subprocess
                subprocess.run(
                    ["ffmpeg", "-y", "-i", str(raw_output), "-q:v", "5", str(compressed_output)],
                    capture_output=True, timeout=15,
                )
                raw_output.unlink(missing_ok=True)

        if compressed_output.exists() and compressed_output.stat().st_size > 500:
            return str(compressed_output)
        elif raw_output.exists() and raw_output.stat().st_size > 500:
            return str(raw_output)
        return None
    except Exception as e:
        print(f"[card] 截图失败: {e}")
        return None
