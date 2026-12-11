"""새 영상 감지. 사용: python scripts/detect_videos.py [--dry-run] [--db 경로] [--channel @핸들 ...]
환경변수 YOUTUBE_API_KEY 필요. 키 값은 출력하지 않는다."""
import argparse
import sys
import urllib.error
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tracker import db, detect  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--dry-run", action="store_true", help="DB에 쓰지 않고 결과만 출력")
ap.add_argument("--db", default=str(db.DEFAULT_DB))
ap.add_argument("--channel", action="append", help="특정 채널만 (@핸들, 여러 번 가능)")
args = ap.parse_args()

conn = db.connect(args.db)
db.init_schema(conn)
try:
    results = detect.detect_all(conn, dry_run=args.dry_run, handles=args.channel)
except urllib.error.HTTPError as e:
    sys.exit(f"YouTube API 오류 {e.code}: {e.read()[:300].decode('utf-8', 'replace')}")

units = 0
for r in results:
    units += r.api_units
    c = Counter(v.status if v.status != "skipped_filter" else f"skip:{v.note}" for v in r.inserted)
    mode = "첫 실행" if r.first_run else "증분"
    print(f"{r.handle:<14} [{mode}] 추가 {len(r.inserted)}개 {dict(c)}"
          f"{' 대기(라이브/처리중) ' + str(len(r.waiting)) if r.waiting else ''}"
          f"{' ⚠ 페이지 한도 도달, 더 오래된 새 영상이 남았을 수 있음' if r.hit_page_cap else ''}")
    for v in r.inserted:
        if v.status == "pending":
            print(f"    + {v.published_at[:10]} {v.duration_seconds // 60:>4}분  {v.title[:60]}")
pend = [v for r in results for v in r.inserted if v.status == "pending"]
print(f"분석 대기 {len(pend)}개, 합계 {sum(v.duration_seconds for v in pend) / 3600:.1f}시간 "
      f"(Gemini 하루 비용 상한은 config analysis.daily_budget_usd) / API 사용 {units} units{' / dry-run: 저장 안 함' if args.dry_run else ''}")
