"""DB 생성 + 채널 등록. 사용: python scripts/init_db.py [db경로]"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tracker import db  # noqa: E402

path = Path(sys.argv[1]) if len(sys.argv) > 1 else db.DEFAULT_DB
path.parent.mkdir(parents=True, exist_ok=True)
conn = db.connect(path)
db.init_schema(conn)
n = db.seed_channels(conn)
print(f"{path}: 스키마 적용, 채널 {n}개 등록")
for r in conn.execute("SELECT handle, channel_id, title_filter_enabled FROM channels ORDER BY handle"):
    print(f"  {r['handle']:<14} {r['channel_id']}  필터={'켜짐' if r['title_filter_enabled'] else '꺼짐'}")
