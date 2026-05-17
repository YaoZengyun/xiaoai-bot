import sys
from pathlib import Path
repo_root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(repo_root))
from src.config import load_config
from playwright.sync_api import sync_playwright

cfg = load_config(repo_root / 'config.yaml')
user_data_dir = getattr(cfg, 'live_danmaku_user_data_dir', None) or getattr(cfg, 'playwright_user_data_dir', '.playwright')
room_url = 'https://live.bilibili.com/1786981491'
room_id = int(str(room_url).rsplit('/',1)[-1].split('?')[0])
text = '[PAGE_FETCH] 测试发送弹幕'
api_url = 'https://api.live.bilibili.com/msg/send'

with sync_playwright() as p:
    context = p.chromium.launch_persistent_context(user_data_dir, headless=True)
    page = context.new_page()
    page.goto(room_url, wait_until='domcontentloaded')
    # Run fetch inside page
    js = f"""
    (async () => {{
      const url = '{api_url}';
      const cookies = document.cookie.split(';').map(s=>s.trim()).filter(Boolean).reduce((o,s)=>{{let kv=s.split('='); o[kv[0]]=kv.slice(1).join('='); return o;}},{{}});
      const bili_jct = cookies['bili_jct'] || cookies['csrf'] || cookies['csrf_token'];
      const form = new URLSearchParams();
      form.append('roomid', '{room_id}');
      form.append('msg', '{text}');
      form.append('mode', '1');
      form.append('fontsize', '25');
      form.append('color', '16777215');
      form.append('bubble', '0');
      if (bili_jct) {{ form.append('csrf', bili_jct); form.append('csrf_token', bili_jct); }}
      try {{
        const hdrs = {{'Content-Type': 'application/x-www-form-urlencoded', 'X-Requested-With': 'XMLHttpRequest', 'Origin': 'https://live.bilibili.com'}};
        if (bili_jct) hdrs['x-csrf-token'] = bili_jct;
        const r = await fetch(url, {{
          method: 'POST',
          headers: hdrs,
          body: form.toString(),
          credentials: 'include'
        }});
        const txt = await r.text();
        return {{status: r.status, text: txt, used_csrf: !!bili_jct}};
      }} catch (e) {{ return {{error: String(e)}} }}
    }})()
    """
    res = page.evaluate(js)
    print('page fetch result:', res)
    context.close()
