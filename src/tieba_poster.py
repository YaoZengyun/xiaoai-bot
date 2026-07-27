from __future__ import annotations

import re
import time
from pathlib import Path

from playwright.sync_api import BrowserContext, Error, Page, Playwright, sync_playwright


class TiebaPostError(RuntimeError):
    pass


def _ensure_dir(path: str | Path) -> None:
    Path(path).mkdir(parents=True, exist_ok=True)


def _open_persistent_context(p: Playwright, user_data_dir: str, preferred_channel: str | None = None) -> BrowserContext:
    _ensure_dir(user_data_dir)
    base_kwargs = {
        "user_data_dir": user_data_dir,
        "headless": False,
        "viewport": {"width": 1280, "height": 900},
    }

    channels: list[str | None] = [None]
    if preferred_channel:
        channels = [preferred_channel, None]

    # Fallback to system browsers to avoid downloading Playwright bundled Chromium.
    for ch in channels + ["msedge", "chrome"]:
        try:
            kwargs = dict(base_kwargs)
            if ch:
                kwargs["channel"] = ch
            return p.chromium.launch_persistent_context(**kwargs)
        except Error as e:
            msg = str(e)
            if "Executable doesn't exist" in msg or "Browser distribution" in msg:
                continue
            raise

    raise TiebaPostError("无法启动浏览器：未找到可用的 Playwright 或系统浏览器通道。")


def init_tieba_session(user_data_dir: str, preferred_channel: str | None = None) -> None:
    """打开贴吧登录页，让用户手动登录并保存会话。"""
    with sync_playwright() as p:
        ctx = _open_persistent_context(p, user_data_dir, preferred_channel=preferred_channel)
        page = ctx.new_page()

        # 贴吧首页/登录入口（页面会自行跳转到登录）
        page.goto("https://tieba.baidu.com/", wait_until="domcontentloaded")
        page.wait_for_timeout(1500)

        # 尝试判断是否已登录：页面上出现用户名/退出等元素可能随时变化
        # 这里不做强校验，主要让用户确认。
        print("请在打开的浏览器里完成贴吧登录（可能需要验证码）。")
        print("登录完成后，回到此终端按回车继续...")
        try:
            input()
        finally:
            ctx.close()


def _goto_bar_post_page(page: Page, tieba_name: str) -> None:
    # 用户可能传入“xxx吧”，实际 kw 需要去掉末尾“吧”。
    normalized = tieba_name.strip()
    if normalized.endswith("吧") and len(normalized) > 1:
        normalized = normalized[:-1]
    page.goto(f"https://tieba.baidu.com/f?kw={normalized}", wait_until="domcontentloaded")
    page.wait_for_timeout(1200)


def _try_click_post_button(page: Page) -> None:
    # 贴吧可能有“发帖”按钮，尝试多个选择器
    candidates = [
        "text=发贴",
        "text=发帖",
        "text=发表",
        "a:has-text('发贴')",
        "button:has-text('发贴')",
        "a:has-text('发帖')",
        "button:has-text('发帖')",
        "#j_head_focus_btn",
        ".j_head_post_btn",
    ]
    for sel in candidates:
        try:
            loc = page.locator(sel)
            if loc.count() > 0:
                loc.first.click(timeout=1500)
                page.wait_for_timeout(1000)
                return
        except Exception:
            continue


def _fill_post_form(page: Page, title: str, body: str) -> None:
    # 新版编辑器/旧版编辑器选择器差异较大，尽量兼容
    title_candidates = [
        "#tb-editor-title .ql-editor",
        "input[name='title']",
        "input[placeholder*='标题']",
        "textarea[placeholder*='标题']",
        "#title",
    ]
    body_candidates = [
        "#tb-editor-content .ql-editor",
        "textarea[name='content']",
        "textarea[placeholder*='内容']",
        "#ueditor_replace",
        "#content",
        "div[contenteditable='true']",
    ]

    title_filled = False
    for sel in title_candidates:
        try:
            loc = page.locator(sel)
            if loc.count() > 0:
                target = loc.first
                if target.get_attribute("contenteditable") == "true":
                    target.click(timeout=2000)
                    page.keyboard.press("Control+a")
                    page.keyboard.press("Backspace")
                    page.keyboard.type(title, delay=5)
                else:
                    target.fill(title, timeout=2000)
                title_filled = True
                break
        except Exception:
            continue

    body_filled = False
    for sel in body_candidates:
        try:
            loc = page.locator(sel)
            if loc.count() > 0:
                first = loc.first
                # contenteditable 用 type 更稳
                if first.get_attribute("contenteditable") == "true":
                    first.click(timeout=2000)
                    page.keyboard.press("Control+a")
                    page.keyboard.press("Backspace")
                    page.keyboard.type(body, delay=5)
                else:
                    first.fill(body, timeout=2000)
                body_filled = True
                break
        except Exception:
            continue

    # 部分贴吧新版入口没有标题输入框，只要正文可编辑就允许继续提交。
    if not body_filled:
        raise TiebaPostError(
            "未能定位贴吧发帖输入框（可能页面改版或未登录）。"
            "建议先运行 init-tieba-session 并确认能在浏览器里正常发帖。"
        )


def _click_submit(page: Page) -> None:
    # 提交按钮可能是“发表/发布/发帖”，页面改版多样，尝试多种策略并提供回退。
    candidates = [
        "text=发布到吧",
        "button:has-text('发布到吧')",
        "a:has-text('发布到吧')",
        "text=发表",
        "text=发布",
        "text=发贴",
        "text=发帖",
        "button:has-text('发表')",
        "button:has-text('发布')",
        "a:has-text('发表')",
        "#tb_editor_submit",
        "button.post-btn",
        "button.publish-btn",
        "button[aria-label*='发布']",
        "button[aria-label*='发表']",
        "button[type='submit']",
    ]

    last_err: Exception | None = None
    for sel in candidates:
        try:
            loc = page.locator(sel)
            if loc.count() > 0:
                target = loc.first
                try:
                    # 尝试常规点击
                    target.scroll_into_view_if_needed()
                    target.click(timeout=2500)
                    page.wait_for_timeout(2000)
                    return
                except Exception:
                    # 强制点击（可能被覆盖或不可见）
                    try:
                        target.click(timeout=2000, force=True)
                        page.wait_for_timeout(2000)
                        return
                    except Exception as e:
                        last_err = e
                        continue
        except Exception as e:
            last_err = e
            continue

    # 回退：尝试通过 JS 找到常见按钮并触发点击事件
    try:
        clicked = page.evaluate(
            """() => {
                const sel = [
                  'button.post-btn', 'button.publish-btn', '#tb_editor_submit',
                  "button[aria-label*='发布']", "button[aria-label*='发表']",
                  "button[type='submit']",
                ];
                for (const s of sel) { const el = document.querySelector(s); if (el) { el.click(); return true; } }
                // 试试包含文字的按钮
                const texts = ['发布到吧','发表','发布','发贴','发帖'];
                for (const t of texts) { const node = Array.from(document.querySelectorAll('button,a')).find(n => n.innerText && n.innerText.indexOf(t) !== -1); if (node) { node.click(); return true; } }
                return false;
              }"""
        )
        if clicked:
            page.wait_for_timeout(2000)
            return
    except Exception as e:
        last_err = e

    # 最后回退：尝试使用键盘提交（部分编辑器支持 Ctrl+Enter）
    try:
        page.keyboard.down('Control')
        page.keyboard.press('Enter')
        page.keyboard.up('Control')
        page.wait_for_timeout(1800)
        return
    except Exception as e:
        last_err = e

    raise TiebaPostError(f"未找到提交按钮（可能需要完善选择器或页面未进入发帖态）。最后错误：{last_err}")


def _upload_images(page: Page, image_paths: list[str]) -> None:
    if not image_paths:
        return

    # 仅允许在图文发帖区域上传，避免误命中“发视频”模块中的封面上传控件。
    candidates = [
        ".image-post input[type='file'][accept*='image']:visible",
        "#publisher-main-content .image-post input[type='file'][accept*='image']:visible",
        ".image-post input[type='file']:visible",
    ]

    uploaded = False
    last_err: Exception | None = None
    for sel in candidates:
        try:
            loc = page.locator(sel)
            if loc.count() == 0:
                continue
            target = loc.first

            # 优先一次性上传；若控件不支持 multiple，再降级逐张上传。
            try:
                target.set_input_files(image_paths, timeout=8000)
                page.wait_for_timeout(900)
            except Exception:
                for path in image_paths:
                    # 某些页面上传后会重建 input 节点，需每次重新定位。
                    refresh = page.locator(sel)
                    current = refresh.first if refresh.count() > 0 else target
                    current.set_input_files(path, timeout=8000)
                    page.wait_for_timeout(700)
            uploaded = True
            break
        except Exception as e:
            last_err = e
            continue

    # 兜底：通过“图片”按钮触发文件选择器，由页面决定正确上传通道。
    if not uploaded:
        pic_btn_candidates = [
            ".image-post .action-btn:has-text('图片')",
            "#publisher-main-content .action-btn:has-text('图片')",
            ".action-btn:has-text('图片')",
        ]
        for btn_sel in pic_btn_candidates:
            try:
                btn = page.locator(btn_sel)
                if btn.count() == 0:
                    continue

                with page.expect_file_chooser(timeout=3000) as fc_info:
                    btn.first.click(timeout=1500)
                chooser = fc_info.value

                try:
                    chooser.set_files(image_paths)
                except Exception:
                    for path in image_paths:
                        with page.expect_file_chooser(timeout=3000) as fc_single:
                            btn.first.click(timeout=1500)
                        fc_single.value.set_files(path)
                        page.wait_for_timeout(700)

                page.wait_for_timeout(900)
                uploaded = True
                break
            except Exception as e:
                last_err = e
                continue

    if not uploaded:
        raise TiebaPostError(f"未能定位图片上传控件：{last_err}")


def _try_select_channel(page: Page, channel: str | None) -> None:
    if not channel:
        return

    name = channel.strip()
    if not name:
        return

    # 频道入口样式会变，先尝试常见可点击节点。
    candidates = [
        f"button:has-text('{name}')",
        f"a:has-text('{name}')",
        f"div[role='button']:has-text('{name}')",
        f"span:has-text('{name}')",
        f"text={name}",
    ]

    for sel in candidates:
        try:
            loc = page.locator(sel)
            if loc.count() == 0:
                continue
            target = loc.first
            if target.is_visible():
                target.click(timeout=1500)
                page.wait_for_timeout(400)
                return
        except Exception:
            continue


def post_new_thread(
    user_data_dir: str,
    tieba_name: str,
    title: str,
    body: str,
    image_paths: list[str] | None = None,
    channel: str | None = None,
    preferred_channel: str | None = None,
) -> None:
    """使用已保存的登录会话，在指定吧发一个新帖。"""
    with sync_playwright() as p:
        ctx = _open_persistent_context(p, user_data_dir, preferred_channel=preferred_channel)
        page = ctx.new_page()

        _goto_bar_post_page(page, tieba_name)

        # 如果未登录，贴吧可能跳登录页；简单检测
        if re.search(r"passport|login", page.url, re.IGNORECASE):
            ctx.close()
            raise TiebaPostError("看起来未登录（被跳转到登录页）。请先运行 init-tieba-session。")

        _try_click_post_button(page)
        _fill_post_form(page, title=title, body=body)
        _upload_images(page, list(image_paths or []))
        _try_select_channel(page, channel)

        _click_submit(page)

        # 简单等待跳转/提示
        page.wait_for_timeout(2000)
        ctx.close()


def smoke_check_session(user_data_dir: str, preferred_channel: str | None = None) -> str:
    """返回当前会话打开贴吧后的 URL，用于简单验证。"""
    with sync_playwright() as p:
        ctx = _open_persistent_context(p, user_data_dir, preferred_channel=preferred_channel)
        page = ctx.new_page()
        page.goto("https://tieba.baidu.com/", wait_until="domcontentloaded")
        page.wait_for_timeout(1200)
        url = page.url
        ctx.close()
        return url
