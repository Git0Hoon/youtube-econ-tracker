"""YouTube Data API로 config/channels.json의 핸들↔채널ID가 맞는지 확인.
환경변수 YOUTUBE_API_KEY 필요. 키 값은 출력하지 않는다."""
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
key = os.environ.get("YOUTUBE_API_KEY")
if not key:
    sys.exit("YOUTUBE_API_KEY 환경변수가 없습니다.")

cfg = json.loads((ROOT / "config" / "channels.json").read_text(encoding="utf-8"))
bad = 0
for ch in cfg["channels"]:
    q = urllib.parse.urlencode({"part": "snippet", "forHandle": ch["handle"], "key": key})
    with urllib.request.urlopen(f"https://www.googleapis.com/youtube/v3/channels?{q}") as r:
        items = json.load(r).get("items", [])
    got = items[0]["id"] if items else None
    ok = got == ch["channel_id"]
    bad += not ok
    print(f"{'OK ' if ok else 'BAD'} {ch['handle']:<14} 설정={ch['channel_id']} API={got}")
sys.exit(1 if bad else 0)
