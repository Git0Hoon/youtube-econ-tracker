"""네이버 증권 리서치(증권사 리포트) 목록과 요약을 모아 Markdown으로 출력한다.
리포트 본문 요약은 '기관 시각' 절을 쓸 때 참고하는 작업 자료라 저장소에 커밋하지 않는다(기본 출력은 /tmp).

  python scripts/fetch_naver_research.py --since 2026-12-07
  python scripts/fetch_naver_research.py --since 2026-12-07 --company-detail 005930,000660

엔드포인트(m.stock.naver.com/front-api, 로그인 불필요, 사용자 승인 2026-12-08):
  GET /research/list?category=<economy|invest|industry|company|debenture>&page=N&pageSize=N
  GET /research/end?category=<..>&researchId=<id>  → result.researchContent{content(HTML 요약), attachUrl(PDF)}
"""
import argparse
import html
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

BASE = "https://m.stock.naver.com/front-api"
UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)"
CATS = {"economy": "경제분석", "invest": "투자전략", "industry": "산업분석",
        "company": "종목분석", "debenture": "채권분석"}


def get(path: str, **params) -> dict:
    url = f"{BASE}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    if not data.get("isSuccess"):
        raise RuntimeError(f"{url}: {data.get('message')}")
    return data["result"]


def list_since(cat: str, since: str, max_pages: int = 5) -> list[dict]:
    out = []
    for page in range(1, max_pages + 1):
        items = get("/research/list", category=cat, page=page, pageSize=50)
        if not items:
            break
        out += [i for i in items if i["writeDate"] >= since]
        if items[-1]["writeDate"] < since:
            break
        time.sleep(0.3)
    return out


def html_to_text(s: str) -> str:
    s = re.sub(r"<br\s*/?>|</p>|</li>", "\n", s or "")
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return re.sub(r"\n{2,}", "\n", s).strip()


def detail(cat: str, rid: int) -> dict:
    c = get("/research/end", category=cat, researchId=rid).get("researchContent") or {}
    return {"text": html_to_text(c.get("content", "")), "pdf": c.get("attachUrl")}


def main() -> None:
    ap = argparse.ArgumentParser()
    yday = (datetime.now(ZoneInfo("Asia/Seoul")) - timedelta(days=1)).strftime("%Y-%m-%d")
    ap.add_argument("--since", default=yday, help="이 날짜(YYYY-MM-DD) 이후 작성분. 기본 어제")
    ap.add_argument("--categories", default="economy,invest,industry,company")
    ap.add_argument("--detail", default="economy,invest,industry", help="요약 본문까지 읽을 분류")
    ap.add_argument("--company-detail", default="", help="요약까지 읽을 종목코드(쉼표). 종목분석은 많아서 골라 읽는다")
    ap.add_argument("--max-chars", type=int, default=1200, help="리포트당 요약 최대 글자")
    ap.add_argument("--out", default="/tmp/naver_research.md")
    a = ap.parse_args()

    want_detail = set(a.detail.split(",")) - {""}
    codes = set(a.company_detail.split(",")) - {""}
    lines = [f"# 네이버 증권 리서치 ({a.since} 이후)\n"]
    total = 0
    for cat in a.categories.split(","):
        items = list_since(cat, a.since)
        total += len(items)
        lines.append(f"\n## {CATS.get(cat, cat)} ({len(items)}건)\n")
        for it in items:
            name = f"[{it['itemName']}({it['itemCode']})] " if it.get("itemName") else ""
            lines.append(f"- {it['writeDate']} {it['brokerName']} | {name}{it['title']} | {it['endUrl']}")
            if cat in want_detail or (cat == "company" and it.get("itemCode") in codes):
                try:
                    d = detail(cat, it["researchId"])
                except Exception as e:  # 한 건 실패로 전체를 멈추지 않는다
                    lines.append(f"  - (요약 못 읽음: {e})")
                    continue
                txt = d["text"][: a.max_chars]
                if txt:
                    lines.append("  > " + txt.replace("\n", "\n  > "))
                if d["pdf"]:
                    lines.append(f"  - PDF: {d['pdf']}")
                time.sleep(0.3)
    with open(a.out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"{total}건 → {a.out}")


if __name__ == "__main__":
    sys.exit(main())
