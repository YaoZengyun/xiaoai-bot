import sys
from pathlib import Path
repo_root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(repo_root))
from src.config import load_config
from playwright.sync_api import sync_playwright
import urllib.parse

cfg = load_config(repo_root / 'config.yaml')
user_data_dir = getattr(cfg, 'live_danmaku_user_data_dir', None) or getattr(cfg, 'playwright_user_data_dir', '.playwright')
room_url = 'https://live.bilibili.com/1786981491'
room_id = int(str(room_url).rsplit('/',1)[-1].split('?')[0])
text = '[PAGE_REQUEST] 测试发送弹幕'
api_url = 'https://api.live.bilibili.com/msg/send'

with sync_playwright() as p:
    context = p.chromium.launch_persistent_context(user_data_dir, headless=True)
    # ensure cookies loaded by opening a page
    page = context.new_page()
    page.goto(room_url, wait_until='domcontentloaded')
    # read bili_jct from document.cookie
    bili_jct = page.evaluate("() => document.cookie.split(';').map(s=>s.trim()).filter(Boolean).reduce((o,s)=>{let kv=s.split('='); o[kv[0]]=kv.slice(1).join('='); return o;},{})['bili_jct'] || null")
    print('bili_jct present:', bool(bili_jct))
    data = {
        'roomid': str(room_id),
        'msg': text,
        'mode': '1',
        'fontsize': '25',
        'color': '16777215',
        'bubble': '0',
        'csrf': bili_jct,
        'csrf_token': bili_jct,
    }
    headers = {
        'Content-Type': 'application/x-www-form-urlencoded',
        'Origin': 'https://live.bilibili.com',
        'X-Requested-With': 'XMLHttpRequest',
        'Referer': room_url,
    }
    if bili_jct:
        headers['x-csrf-token'] = bili_jct
    body = urllib.parse.urlencode(data)
    resp = context.request.post(api_url, data=body, headers=headers)
    print('status:', resp.status)
    try:
        print('json:', resp.json())
    except Exception:
        txt = resp.text()
        print('text:', txt[:1000])
    context.close()
