"""팩트체크 결과(JSON)를 claims에 반영. 사용:
  python scripts/apply_factchecks.py data/factchecks/2026-12-05.json
형식: [{"claim_id": 1, "status": "true|mostly_true|mixed|false|unverifiable", "note": "...", "sources": ["url"]}]"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tracker import db, report  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("file")
ap.add_argument("--db", default=str(db.DEFAULT_DB))
args = ap.parse_args()

conn = db.connect(args.db)
db.init_schema(conn)
items = json.loads(Path(args.file).read_text(encoding="utf-8"))
print(f"반영 {report.apply_factchecks(conn, items)}/{len(items)}개")
