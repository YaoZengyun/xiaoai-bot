import sys
import traceback
from pathlib import Path

# Ensure repo root is on sys.path
repo_root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(repo_root))

from src.config import load_config
from src.live_danmaku_sender import LiveDanmakuAutoSender

cfg = load_config(repo_root / 'config.yaml')
sender = LiveDanmakuAutoSender(cfg, None)
room_url = "https://live.bilibili.com/1786981491"
text = "[DEBUG] 测试API发送详细调试"

print("Loaded cookie (len):", len(cfg.live_danmaku_cookie or ""))

try:
    print("Calling send_via_api()...")
    resp = sender.send_via_api(room_url, text)
    print("send_via_api returned:", resp)
except Exception as e:
    print("send_via_api raised:")
    traceback.print_exc()

print("\n-- 进行更低层次的直接请求尝试（GET room -> POST api） --")
import requests

def parse_cookie(cstr: str) -> dict:
    out = {}
    for part in (cstr or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        out[k.strip()] = v.strip()
    return out

cookies = parse_cookie(cfg.live_danmaku_cookie or "")
sess = requests.Session()
for k, v in cookies.items():
    sess.cookies.set(k, v, domain=".bilibili.com")

headers = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
    ),
    "Referer": room_url,
}

try:
    r = sess.get(room_url, headers=headers, timeout=10)
    print("GET room status:", r.status_code)
    # print a short snippet of html to help detect login state
    print(r.text[:800].replace('\n', ' '))
except Exception as e:
    print("GET room failed:", e)

print('\n-- 检查全站 nav 接口以确认登录状态 --')
try:
    nav = sess.get('https://api.bilibili.com/x/web-interface/nav', headers=headers, timeout=10)
    print('nav status:', nav.status_code)
    try:
        print('nav json:', nav.json())
    except Exception:
        print('nav text:', nav.text[:400])
except Exception as e:
    print('nav failed:', e)

api_url = "https://api.live.bilibili.com/msg/send"
data = {
    "roomid": int(str(room_url).rsplit("/", 1)[-1].split("?")[0]),
    "msg": text,
    "mode": 1,
    "fontsize": 25,
    "color": 16777215,
    "bubble": 0,
    "csrf": cookies.get("bili_jct"),
    "csrf_token": cookies.get("bili_jct"),
}

try:
    rp = sess.post(api_url, data=data, headers=headers, timeout=10)
    print("POST api status:", rp.status_code)
    try:
        print("POST api json:", rp.json())
    except Exception:
        print("POST api text:", rp.text[:500])
except Exception as e:
    print("POST api failed:", e)

print("\n-- 再次尝试：添加 Origin + X-Requested-With 头 --")
headers2 = dict(headers)
headers2.update({
    "Origin": "https://live.bilibili.com",
    "X-Requested-With": "XMLHttpRequest",
    "Accept": "application/json, text/javascript, */*; q=0.01",
})
try:
    rp2 = sess.post(api_url, data=data, headers=headers2, timeout=10)
    print("POST2 status:", rp2.status_code)
    try:
        print("POST2 json:", rp2.json())
    except Exception:
        print("POST2 text:", rp2.text[:500])
except Exception as e:
    print("POST2 failed:", e)

print("Done.")
