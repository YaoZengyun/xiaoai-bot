from src.config import load_config
from src.tieba_poster import _open_persistent_context
from playwright.sync_api import sync_playwright
import json

cfg = load_config('config.yaml')
user_data_dir = cfg.live_danmaku_user_data_dir or cfg.playwright_user_data_dir or '.playwright_danmaku'
print('using profile:', user_data_dir)
with sync_playwright() as p:
    ctx = _open_persistent_context(p, user_data_dir, preferred_channel=cfg.playwright_channel)
    page = ctx.new_page()
    page.goto('https://live.bilibili.com/', wait_until='domcontentloaded')
    cookies = ctx.cookies()
    billic = [c for c in cookies if 'bili' in c.get('name','').lower() or 'sess' in c.get('name','').lower()]
    print('bili cookies:', json.dumps(billic, ensure_ascii=False))
    print('如果看到包含 SESSDATA/bili_jct 等 cookie 则为已登录；按回车继续以关闭浏览器。')
    try:
        input()
    finally:
        try:
            ctx.close()
        except Exception as e:
            print('close failed', e)
