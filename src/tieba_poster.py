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


def init_playwright_profile(user_data_dir: str, preferred_channel: str | None = None, open_url: str = "https://live.bilibili.com/") -> None:
    """打开一个持久化浏览器上下文，让用户在该 profile 下登录（用于长期登录弹幕发送）。

    使用示例：
        from src.tieba_poster import init_playwright_profile
        init_playwright_profile('.playwright_danmaku')
    """
    with sync_playwright() as p:
        ctx = _open_persistent_context(p, user_data_dir, preferred_channel=preferred_channel)
        page = ctx.new_page()

        page.goto(open_url, wait_until="domcontentloaded")
        page.wait_for_timeout(1500)

        print(f"请在打开的浏览器中为 profile {user_data_dir} 完成登录（如果需要）。")
        print("登录完成后，回到此终端按回车继续...")
        try:
            input()
        finally:
            ctx.close()


def _build_cookie_string_from_context(context: BrowserContext) -> str | None:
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


def build_bilibili_cookie_from_profile(user_data_dir: str, preferred_channel: str | None = None) -> str | None:
    """Extract Bilibili cookies from a persistent Playwright profile.

    Returns a cookie string if available, otherwise None.
    """
    with sync_playwright() as p:
        ctx = _open_persistent_context(p, user_data_dir, preferred_channel=preferred_channel)
        try:
            return _build_cookie_string_from_context(ctx)
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def _goto_bar_post_page(page: Page, tieba_name: str) -> None:
    # 用户可能传入“xxx吧”，实际 kw 需要去掉末尾“吧”。
    normalized = tieba_name.strip()
    if normalized.endswith("吧") and len(normalized) > 1:
        normalized = normalized[:-1]
    page.goto(f"https://tieba.baidu.com/f?kw={normalized}", wait_until="domcontentloaded")
    page.wait_for_timeout(1200)


def _iter_frames(page: Page):
    # 包含主 frame 与子 frame，避免新版页面把按钮放进 iframe 导致找不到。
    seen: set[int] = set()
    for frame in page.frames:
        fid = id(frame)
        if fid in seen:
            continue
        seen.add(fid)
        yield frame


def _click_first_visible_in_frames(page: Page, selectors: list[str], timeout_ms: int = 2000) -> bool:
    for frame in _iter_frames(page):
        for sel in selectors:
            try:
                loc = frame.locator(sel)
                if loc.count() == 0:
                    continue
                target = loc.first
                if not target.is_visible():
                    continue
                try:
                    target.scroll_into_view_if_needed()
                    target.click(timeout=timeout_ms)
                except Exception:
                    target.click(timeout=timeout_ms, force=True)
                page.wait_for_timeout(600)
                return True
            except Exception:
                continue
    return False


def _click_by_text_in_frames(page: Page, texts: list[str]) -> bool:
        for frame in _iter_frames(page):
                try:
                        clicked = frame.evaluate(
                                """(targets) => {
                                        const nodes = Array.from(document.querySelectorAll(
                                            'button,a,div[role="button"],span[role="button"],div,span'
                                        ));
                                        const isVisible = (el) => {
                                            const style = window.getComputedStyle(el);
                                            if (!style || style.display === 'none' || style.visibility === 'hidden') return false;
                                            const rect = el.getBoundingClientRect();
                                            return rect.width > 0 && rect.height > 0;
                                        };
                                        for (const t of targets) {
                                            for (const el of nodes) {
                                                const txt = (el.innerText || '').trim();
                                                if (!txt || txt.indexOf(t) === -1) continue;
                                                if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
                                                if (!isVisible(el)) continue;
                                                try { el.scrollIntoView({block: 'center'}); } catch (e) {}
                                                el.click();
                                                return true;
                                            }
                                        }
                                        return false;
                                }""",
                                texts,
                        )
                        if clicked:
                                page.wait_for_timeout(800)
                                return True
                except Exception:
                        continue
        return False


def _save_debug_snapshot(page: Page, tag: str) -> tuple[str, str]:
    base = Path.cwd() / tag
    png_path = str(base.with_suffix(".png"))
    html_path = str(base.with_suffix(".html"))
    try:
        page.screenshot(path=png_path, full_page=True)
    except Exception:
        png_path = ""
    try:
        html = page.content()
        Path(html_path).write_text(html, encoding="utf-8")
    except Exception:
        html_path = ""
    return png_path, html_path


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
    if _click_first_visible_in_frames(page, candidates, timeout_ms=2200):
        return

    # 兼容按钮/链接 role
    role_candidates = ["发帖", "发贴", "发表"]
    for frame in _iter_frames(page):
        for text in role_candidates:
            try:
                btn = frame.get_by_role("button", name=re.compile(text))
                if btn.count() > 0 and btn.first.is_visible():
                    btn.first.click(timeout=2200)
                    page.wait_for_timeout(800)
                    return
            except Exception:
                continue
            try:
                link = frame.get_by_role("link", name=re.compile(text))
                if link.count() > 0 and link.first.is_visible():
                    link.first.click(timeout=2200)
                    page.wait_for_timeout(800)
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
        "button:has-text('发送')",
        "button:has-text('发')",
        "button[aria-label*='发布']",
        "button[aria-label*='发表']",
        "button[type='submit']",
    ]

    last_err: Exception | None = None
    if _click_first_visible_in_frames(page, candidates, timeout_ms=4000):
        return

    # 兼容 role=button 的文本匹配
    for frame in _iter_frames(page):
        for text in ["发布到吧", "发表", "发布", "发帖", "发贴"]:
            try:
                btn = frame.get_by_role("button", name=re.compile(text))
                if btn.count() > 0 and btn.first.is_visible():
                    btn.first.click(timeout=4000)
                    page.wait_for_timeout(1200)
                    return
            except Exception as e:
                last_err = e
                continue

    if _click_by_text_in_frames(page, ["发布到吧", "发布", "发表", "发帖", "发贴"]):
        return

    # 回退：尝试通过 JS 找到常见按钮并触发点击事件
    try:
        clicked = page.evaluate(
            """() => {
                const sel = [
                  'button.post-btn', 'button.publish-btn', '#tb_editor_submit',
                  "button[aria-label*='发布']", "button[aria-label*='发表']",
                  "button[type='submit']",
                ];
                                for (const s of sel) {
                                    const el = document.querySelector(s);
                                    if (!el) continue;
                                    try {
                                        el.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, view: window }));
                                        el.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, view: window }));
                                        el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window }));
                                    } catch (e) {}
                                    try { el.click(); } catch (e) {}
                                    const form = el.closest('form');
                                    if (form && form.requestSubmit) {
                                        try { form.requestSubmit(el); } catch (e) {
                                            try { form.requestSubmit(); } catch (e2) {}
                                        }
                                    }
                                    return true;
                                }
                // 试试包含文字的按钮
                const texts = ['发布到吧','发表','发布','发贴','发帖'];
                                for (const t of texts) {
                                    const node = Array.from(document.querySelectorAll('button,a')).find(n => n.innerText && n.innerText.indexOf(t) !== -1);
                                    if (!node) continue;
                                    try {
                                        node.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, view: window }));
                                        node.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, view: window }));
                                        node.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window }));
                                    } catch (e) {}
                                    try { node.click(); } catch (e) {}
                                    const form = node.closest('form');
                                    if (form && form.requestSubmit) {
                                        try { form.requestSubmit(node); } catch (e) {
                                            try { form.requestSubmit(); } catch (e2) {}
                                        }
                                    }
                                    return true;
                                }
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

    png_path, html_path = _save_debug_snapshot(page, f"tieba_post_debug_{int(time.time())}")
    extra = []
    if png_path:
        extra.append(f"png={png_path}")
    if html_path:
        extra.append(f"html={html_path}")
    extra_text = f" 调试快照：{', '.join(extra)}" if extra else ""
    raise TiebaPostError(
        f"未找到提交按钮（可能需要完善选择器或页面未进入发帖态）。最后错误：{last_err}.{extra_text}"
    )


def _wait_for_post_success(page: Page, title: str, body: str, timeout_sec: int = 20) -> bool:
    title_text = (title or "").strip()
    body_text = (body or "").strip()
    body_head = body_text[:80]
    deadline = time.time() + max(5, int(timeout_sec))
    start_url = (page.url or "").strip()
    success_markers = [
        "发表成功",
        "发布成功",
        "发帖成功",
        "提交成功",
        "帖子已发布",
        "回复成功",
    ]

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

    while time.time() < deadline:
        try:
            url = (page.url or "").lower()
            if start_url and page.url != start_url:
                if any(x in url for x in ["/p/", "/post/", "/thread/", "success", "view"]):
                    return True

            visible_text = page.locator("body").inner_text(timeout=1200)
            if any(marker in visible_text for marker in success_markers):
                return True

            title_still_present = False
            for sel in title_candidates:
                try:
                    loc = page.locator(sel)
                    if loc.count() == 0:
                        continue
                    txt = (loc.first.input_value(timeout=800) if loc.first.evaluate("el => 'value' in el") else loc.first.inner_text(timeout=800))
                    if title_text and title_text and title_text in (txt or ""):
                        title_still_present = True
                        break
                except Exception:
                    continue

            body_still_present = False
            for sel in body_candidates:
                try:
                    loc = page.locator(sel)
                    if loc.count() == 0:
                        continue
                    target = loc.first
                    txt = ""
                    try:
                        txt = target.input_value(timeout=800)
                    except Exception:
                        try:
                            txt = target.inner_text(timeout=800)
                        except Exception:
                            txt = ""
                    if body_head and body_head in (txt or ""):
                        body_still_present = True
                        break
                except Exception:
                    continue

            if (not title_still_present) and (not body_still_present):
                # 编辑内容已经消失，通常表示已提交并跳转/清空。
                return True
        except Exception:
            pass
        page.wait_for_timeout(800)

    return False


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


def _try_select_channel(page: Page, tieba_name: str, channel: str | None) -> None:
    def _normalized_bar_names() -> list[str]:
        names: list[str] = []
        for raw in [tieba_name, channel]:
            name = (raw or "").strip()
            if not name:
                continue
            names.append(name)
            if name.endswith("吧") and len(name) > 1:
                names.append(name[:-1])
        # 去重保序
        deduped: list[str] = []
        for name in names:
            if name and name not in deduped:
                deduped.append(name)
        return deduped

    bar_names = _normalized_bar_names()
    if not bar_names:
        return

    # 目标编辑器的“发布到吧”选择框：先输入，再从下拉结果里点选准确吧名。
    input_candidates = [
        "input[placeholder='选择吧']",
        "input.search-box",
        "#publisher-main-content input[placeholder*='吧']",
        "#publisher-main-content input[type='input']",
    ]
    for sel in input_candidates:
        try:
            loc = page.locator(sel)
            if loc.count() == 0:
                continue
            target = loc.first
            if not target.is_visible():
                continue

            for name in bar_names:
                try:
                    target.click(timeout=1500)
                except Exception:
                    pass

                # 直接给 Vue 输入框注值并派发 input/change，避免仅靠键盘事件失效。
                try:
                    target.evaluate(
                        """(el, value) => {
                            if (!el) return false;
                            const proto = Object.getPrototypeOf(el);
                            const desc = Object.getOwnPropertyDescriptor(proto, 'value');
                            if (desc && desc.set) {
                              desc.set.call(el, value);
                            } else {
                              el.value = value;
                            }
                            el.dispatchEvent(new Event('input', { bubbles: true }));
                            el.dispatchEvent(new Event('change', { bubbles: true }));
                            el.dispatchEvent(new KeyboardEvent('keyup', { bubbles: true, key: 'Enter' }));
                            return true;
                        }""",
                        name,
                    )
                except Exception:
                    try:
                        target.fill(name, timeout=1500)
                    except Exception:
                        try:
                            target.click(timeout=1500)
                            page.keyboard.press("Control+a")
                            page.keyboard.press("Backspace")
                            page.keyboard.type(name, delay=20)
                        except Exception:
                            continue

                page.wait_for_timeout(700)

                dropdown_candidates = [
                    f"#publisher-main-content .search-bottom:visible >> text={name}",
                    f"#publisher-main-content .search-bottom >> text={name}",
                    f"#publisher-main-content .forum-list >> text={name}",
                    f"#publisher-main-content >> text={name}",
                ]
                if _click_first_visible_in_frames(page, dropdown_candidates, timeout_ms=1800):
                    page.wait_for_timeout(700)
                    return

                # 某些版本直接回车即确认搜索结果。
                try:
                    page.keyboard.press("Enter")
                    page.wait_for_timeout(700)
                except Exception:
                    pass

                # 如果输入框的值已经变成目标吧名，也认为已选择成功。
                try:
                    current_value = (target.input_value(timeout=800) or "").strip()
                    if any(name == current_value or name in current_value for name in bar_names):
                        return
                except Exception:
                    pass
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
        try:
            _goto_bar_post_page(page, tieba_name)

            # 如果未登录，贴吧可能跳登录页；简单检测
            if re.search(r"passport|login", page.url, re.IGNORECASE):
                raise TiebaPostError("看起来未登录（被跳转到登录页）。请先运行 init-tieba-session。")

            _try_click_post_button(page)
            _fill_post_form(page, title=title, body=body)
            _upload_images(page, list(image_paths or []))

            _click_submit(page)

            if not _wait_for_post_success(page, title=title, body=body, timeout_sec=20):
                png_path, html_path = _save_debug_snapshot(page, f"tieba_post_failed_{int(time.time())}")
                extra = []
                if png_path:
                    extra.append(f"png={png_path}")
                if html_path:
                    extra.append(f"html={html_path}")
                extra_text = f" 调试快照：{', '.join(extra)}" if extra else ""
                raise TiebaPostError(f"已点击提交，但未观察到发帖成功结果。{extra_text}")

            # 给贴吧一点时间完成页面跳转和落库，避免过早关闭浏览器。
            page.wait_for_timeout(2500)
        finally:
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
