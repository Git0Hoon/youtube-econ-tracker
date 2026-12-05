"""대기 영상 Gemini 분석. 사용:
  python scripts/analyze_videos.py --dry-run          # 오늘 분석할 순서와 한도만 확인
  python scripts/analyze_videos.py --limit 3          # 순번제로 3개만
  python scripts/analyze_videos.py --video ID ...     # 특정 영상
환경변수 GEMINI_API_KEY 필요. 키 값은 출력하지 않는다."""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tracker import analyze, db  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--dry-run", action="store_true")
ap.add_argument("--limit", type=int)
ap.add_argument("--video", action="append")
ap.add_argument("--db", default=str(db.DEFAULT_DB))
args = ap.parse_args()

conn = db.connect(args.db)
db.init_schema(conn)
s = analyze.Settings.from_config()
day = analyze.usage_date()
print(f"사용일 {day}(태평양 시간) 사용 {analyze.used_seconds(conn, day) / 3600:.2f}시간 / "
      f"한도 {s.daily_video_seconds / 3600:.0f}시간, 모델 {s.model}")
results = analyze.run(conn, s, limit=args.limit, video_ids=args.video, dry_run=args.dry_run)
for r in results:
    extra = ""
    if r.counts:
        c = r.counts
        extra = (f" 주장 {c['claims']} 전망 {c['predictions']}"
                 f"{'(버림 ' + str(c['dropped_predictions']) + ')' if c['dropped_predictions'] else ''}"
                 f" 종목 {c['tickers']}")
    print(f"{r.status:<15} [{r.channel}] {r.title[:45]}{extra}{' / ' + r.note if r.note else ''}")
print(f"끝: 오늘 사용 {analyze.used_seconds(conn, day) / 3600:.2f}시간")
