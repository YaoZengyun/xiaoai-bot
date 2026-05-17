import sys
from pathlib import Path

# Ensure project root is on sys.path
project_root = Path(__file__).resolve().parents[2]
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from src.config import load_config
from src.storage import StateStore
from src.live_danmaku_sender import LiveDanmakuAutoSender
from src.tieba_poster import _save_debug_snapshot

import sys

room = sys.argv[1] if len(sys.argv) > 1 else ''
if not room:
    print('usage: python send_test_danmaku.py <room_url>')
    sys.exit(2)

cfg = load_config('config.yaml')
store = StateStore(cfg.sqlite_path)

sender = LiveDanmakuAutoSender(cfg, store, ai_reply_fn=None)
try:
    # try API send first
    try:
        ok = sender.send_via_api(room, '测试弹幕：来自自动化测试 (API)')
        print('API 发送结果：', ok)
    except Exception as e:
        print('API 发送抛出：', e)
        # fallback to browser send
        try:
            page = sender._ensure_context()
            sender._send_to_room(room, '测试弹幕：来自自动化测试 (Browser)')
            print('浏览器发送完成')
        except Exception as e2:
            print('浏览器发送失败：', e2)
except Exception as e:
    try:
        png, html = _save_debug_snapshot(page, f"danmaku_debug_{int(time.time())}")
    except Exception:
        png = html = ''
    print('发送失败：', e)
    print('调试快照：', png or '无', html or '无')
finally:
    try:
        sender.stop()
    except Exception:
        pass
