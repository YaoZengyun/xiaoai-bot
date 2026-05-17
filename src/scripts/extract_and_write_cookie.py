import sys
from pathlib import Path
# Ensure repo root on path
repo_root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(repo_root))

from src.config import load_config
import yaml
from playwright.sync_api import sync_playwright

cfg = load_config(repo_root / 'config.yaml')
user_data_dir = getattr(cfg, 'live_danmaku_user_data_dir', None) or getattr(cfg, 'playwright_user_data_dir', '.playwright')
print('Using user_data_dir:', user_data_dir)

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    # open persistent context using the user_data_dir
    try:
        context = p.chromium.launch_persistent_context(user_data_dir, headless=True)
    except Exception as e:
        print('launch_persistent_context failed:', e)
        browser.close()
        raise

    # go to a page to ensure cookies loaded
    page = context.new_page()
    page.goto('https://live.bilibili.com', wait_until='domcontentloaded', timeout=15000)
    cookies = context.cookies()
    # filter cookies for bilibili domains
    bil_cookies = [c for c in cookies if 'bilibili' in c.get('domain', '') or 'hdslb' in c.get('domain','')]
    cookie_str = '; '.join(f"{c['name']}={c['value']}" for c in bil_cookies)
    print('Extracted cookie length:', len(cookie_str))
    print('Sample:', cookie_str[:500])

    # write back to config.yaml
    cfg_path = repo_root / 'config.yaml'
    data = yaml.safe_load(cfg_path.read_text(encoding='utf-8')) or {}
    data['live_danmaku_cookie'] = cookie_str
    cfg_path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding='utf-8')
    print('Wrote cookie to', cfg_path)

    context.close()
    browser.close()
