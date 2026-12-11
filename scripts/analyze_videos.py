"""대기 영상 Gemini 분석. 사용:
  python scripts/analyze_videos.py --dry-run          # 오늘 분석할 순서와 한도만 확인
  python scripts/analyze_videos.py --limit 3          # 순번제로 3개만
  python scripts/analyze_videos.py --video ID ...     # 특정 영상
  python scripts/analyze_videos.py --budget 8         # 그날 상한 대신 이번 실행에 8달러까지(밀린 영상 일괄)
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
ap.add_argument("--budget", type=float, help="이번 실행에 쓸 금액(달러). 그날 상한 대신 적용")
ap.add_argument("--only-deferred", action="store_true", help="deferred_quota 영상만")
ap.add_argument("--db", default=str(db.DEFAULT_DB))
args = ap.parse_args()

conn = db.connect(args.db)
db.init_schema(conn)
s = analyze.Settings.from_config()
day = analyze.usage_date()
cap = f"${args.budget:.2f}(이번 실행)" if args.budget is not None else (
    f"${s.daily_budget_usd:.2f}/일" if s.daily_budget_usd is not None else "없음")
print(f"사용일 {day}(태평양 시간) 오늘 {analyze.used_seconds(conn, day) / 3600:.2f}시간, "
      f"${analyze.used_cost(conn, day):.2f} 사용 / 비용 상한 {cap}, 모델 {s.model}")
ids = args.video
if args.only_deferred:
    ids = [r[0] for r in conn.execute("SELECT video_id FROM videos WHERE analysis_status='deferred_quota'")]
results = analyze.run(conn, s, limit=args.limit, video_ids=ids, dry_run=args.dry_run,
                      budget_usd=args.budget)
for r in results:
    extra = ""
    if r.counts:
        c = r.counts
        extra = (f" 주장 {c['claims']} 전망 {c['predictions']}"
                 f"{'(버림 ' + str(c['dropped_predictions']) + ')' if c['dropped_predictions'] else ''}"
                 f" 종목 {c['tickers']}")
    if r.cost:
        extra += f" ${r.cost:.3f}"
    print(f"{r.status:<15} [{r.channel}] {r.title[:45]}{extra}{' / ' + r.note if r.note else ''}")
print(f"끝: 오늘 사용 {analyze.used_seconds(conn, day) / 3600:.2f}시간, ${analyze.used_cost(conn, day):.2f}, "
      f"이번 실행 ${sum(r.cost for r in results):.2f}")
