"""일일 리포트 생성. 사용:
  python scripts/build_report.py --date 2026-12-05            # 직전 리포트 이후 분석분으로 생성, 기록
  python scripts/build_report.py --date 2026-12-05 --no-record
편집 원고(한눈에 보기, 채널 간 의견 비교)는 reports/editorial/<날짜>.md 가 있으면 앞에 넣는다.
결과: reports/<날짜>.md, reports/<날짜>.html
  --private <md>를 주면 그 절을 넣은 발행용 HTML을 저장소 밖(--private-out)에 따로 만든다."""
import argparse
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tracker import db, report  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--date", default=datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d"))
ap.add_argument("--since", help="이 시각(UTC, 'YYYY-MM-DD HH:MM:SS') 이후 분석분. 기본은 직전 리포트 이후")
ap.add_argument("--no-record", action="store_true")
ap.add_argument("--db", default=str(db.DEFAULT_DB))
ap.add_argument("--private", help="저장소에 남기지 않을 절(예: 내 보유 종목) Markdown 파일. 발행용 HTML에만 넣는다")
ap.add_argument("--private-out", default=str(Path.home() / "report-private.html"), help="--private를 넣은 발행용 HTML 경로(저장소 밖)")
args = ap.parse_args()

conn = db.connect(args.db)
db.init_schema(conn)
data = report.collect(conn, args.date, since=args.since)
if not data.videos:
    print("새로 분석된 영상이 없어 리포트를 만들지 않습니다.")
    sys.exit(0)
ed_path = ROOT / "reports" / "editorial" / f"{args.date}.md"
editorial = ed_path.read_text(encoding="utf-8") if ed_path.exists() else ""
out = ROOT / "reports"
out.mkdir(exist_ok=True)
(out / f"{args.date}.md").write_text(report.render_markdown(data, editorial), encoding="utf-8")
(out / f"{args.date}.html").write_text(report.render_html(data, editorial), encoding="utf-8")
if args.private:
    priv = Path(args.private).read_text(encoding="utf-8")
    Path(args.private_out).write_text(report.render_html(data, editorial, priv), encoding="utf-8")
    print(f"발행용(보유 종목 포함) → {args.private_out}  ※ 저장소에 커밋하지 말 것")
if not args.no_record:
    report.record(conn, data, f"reports/{args.date}.md")
print(f"영상 {len(data.videos)}개, 팩트체크 {len(data.checked)}개, 미확인 {data.unchecked_count}개, "
      f"공통 종목 {len(data.tickers)}개, 전망 {len(data.predictions)}개 → reports/{args.date}.md/.html"
      f"{'' if editorial else ' (편집 원고 없음)'}")
