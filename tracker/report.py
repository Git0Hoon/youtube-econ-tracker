"""4단계 리포트: 팩트체크 반영, 리포트 데이터 수집, Markdown/HTML 렌더링.

흐름
1. Claude가 '확인 필요' 주장을 웹으로 확인해 data/factchecks/YYYY-MM-DD.json 작성
   → apply_factchecks()로 claims에 반영
2. Claude가 '한눈에 보기'와 '채널 간 의견 비교'를 reports/editorial/YYYY-MM-DD.md에 작성
3. collect() + render_markdown()/render_html()로 reports/YYYY-MM-DD.md(.html) 생성
4. record()로 reports 테이블에 기록 → 다음 리포트는 그 이후 분석분만 다룸

종목 추천이나 매매 권유는 넣지 않는다. 언급 종목은 영상 속 맥락만 옮긴다.
"""
from __future__ import annotations

import html
import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field

STATUS_KO = {
    "true": "사실",
    "mostly_true": "대체로 사실",
    "mixed": "일부 사실",
    "false": "사실 아님",
    "unverifiable": "확인 불가",
    "not_checked": "미확인",
}
STATUS_ORDER = ["false", "mixed", "mostly_true", "true", "unverifiable"]
TONE_KO = {"positive": "긍정", "negative": "부정", "neutral": "중립", "mixed": "엇갈림", None: "-"}
RATING_KO = {"strong": "강함", "moderate": "보통", "weak": "약함", "none": "없음", None: "-"}
DIRECTION_KO = {"up": "상승", "down": "하락", "flat": "보합", "above": "이상", "below": "이하",
                "between": "구간"}
DISCLAIMER = ("유튜브 경제 채널들의 의견을 모아 검증한 판단 재료입니다. 종목은 영상에서 언급된 것을 정리했을 뿐 "
              "매수·매도 권유가 아니며, 투자 결정과 책임은 본인에게 있습니다.")


# ---------- 1. 팩트체크 반영 ----------

def apply_factchecks(conn: sqlite3.Connection, items: list[dict]) -> int:
    """[{claim_id, status, note, sources}] → claims 갱신. 반영한 개수를 돌려준다."""
    n = 0
    for it in items:
        status = it["status"]
        if status not in STATUS_KO:
            raise ValueError(f"알 수 없는 status: {status} (claim {it['claim_id']})")
        cur = conn.execute(
            "UPDATE claims SET factcheck_status=?, factcheck_note=?, factcheck_sources=? "
            "WHERE claim_id=?",
            (status, it.get("note") or None,
             json.dumps(it.get("sources") or [], ensure_ascii=False), it["claim_id"]),
        )
        n += cur.rowcount
    conn.commit()
    return n


# ---------- 2. 데이터 수집 ----------

@dataclass
class ReportData:
    report_date: str
    since: str | None
    cutoff_at: str | None
    videos: list[dict] = field(default_factory=list)
    checked: list[dict] = field(default_factory=list)      # 팩트체크한 주장
    unchecked_count: int = 0                                 # '확인 필요'로 남은 주장
    tickers: list[dict] = field(default_factory=list)       # 2개 이상 영상에서 언급
    predictions: list[dict] = field(default_factory=list)
    hit_rates: list[dict] = field(default_factory=list)


def last_cutoff(conn: sqlite3.Connection, before_date: str) -> str | None:
    row = conn.execute("SELECT MAX(cutoff_at) FROM reports WHERE report_date < ?",
                       (before_date,)).fetchone()
    return row[0]


def collect(conn: sqlite3.Connection, report_date: str, since: str | None = None) -> ReportData:
    """since 이후(없으면 직전 리포트 cutoff 이후) 분석된 영상을 모은다. 영상당 최신 분석만."""
    if since is None:
        since = last_cutoff(conn, report_date)
    rows = conn.execute(
        """
        SELECT a.analysis_id, a.analyzed_at, a.summary, v.video_id, v.title, v.published_at,
               v.duration_seconds, c.name AS channel, c.channel_id
        FROM analyses a
        JOIN videos v ON v.video_id = a.video_id
        JOIN channels c ON c.channel_id = v.channel_id
        WHERE a.analysis_id = (SELECT MAX(analysis_id) FROM analyses a2 WHERE a2.video_id = a.video_id)
          AND (? IS NULL OR a.analyzed_at > ?)
        ORDER BY c.name, v.published_at
        """,
        (since, since),
    ).fetchall()
    data = ReportData(report_date=report_date, since=since,
                      cutoff_at=max((r["analyzed_at"] for r in rows), default=None))
    ids = [r["analysis_id"] for r in rows]
    if not ids:
        return data
    q = ",".join("?" * len(ids))

    claims = defaultdict(list)
    for c in conn.execute(
        f"SELECT * FROM claims WHERE analysis_id IN ({q}) ORDER BY analysis_id, timestamp_sec", ids
    ):
        claims[c["analysis_id"]].append(dict(c))
    vt = defaultdict(list)
    for t in conn.execute(
        f"""SELECT vt.analysis_id, t.symbol, t.name, t.asset_type, vt.context, vt.speaker_tone
            FROM video_tickers vt JOIN tickers t USING(ticker_id)
            WHERE vt.analysis_id IN ({q})""", ids
    ):
        vt[t["analysis_id"]].append(dict(t))

    by_ticker: dict[tuple, dict] = {}
    for r in rows:
        v = dict(r)
        v["claims"] = claims[r["analysis_id"]]
        v["tickers"] = vt[r["analysis_id"]]
        data.videos.append(v)
        for c in v["claims"]:
            if c["factcheck_status"] != "not_checked":
                c2 = dict(c, channel=v["channel"], title=v["title"], video_id=v["video_id"],
                          sources=json.loads(c["factcheck_sources"] or "[]"))
                data.checked.append(c2)
            elif c["factcheck_note"] == "확인 필요":
                data.unchecked_count += 1
        for t in v["tickers"]:
            e = by_ticker.setdefault((t["symbol"], t["name"]),
                                     {"symbol": t["symbol"], "name": t["name"],
                                      "asset_type": t["asset_type"], "mentions": []})
            e["mentions"].append({"channel": v["channel"], "title": v["title"],
                                  "tone": t["speaker_tone"], "context": t["context"]})

    data.checked.sort(key=lambda c: (STATUS_ORDER.index(c["factcheck_status"])
                                     if c["factcheck_status"] in STATUS_ORDER else 9, c["claim_id"]))
    data.tickers = sorted((e for e in by_ticker.values() if len(e["mentions"]) >= 2),
                          key=lambda e: (-len(e["mentions"]), e["name"]))
    data.predictions = [dict(p) for p in conn.execute(
        f"""SELECT p.*, c.name AS channel, v.title FROM predictions p
            JOIN videos v ON v.video_id = p.video_id JOIN channels c ON c.channel_id = p.channel_id
            WHERE p.video_id IN (SELECT video_id FROM analyses WHERE analysis_id IN ({q}))
            ORDER BY p.deadline""", ids)]
    data.hit_rates = [dict(h) for h in conn.execute(
        "SELECT * FROM channel_hit_rate WHERE predictions > 0 ORDER BY name")]
    return data


def record(conn: sqlite3.Connection, data: ReportData, path: str) -> None:
    if data.cutoff_at is None:
        return
    conn.execute(
        "INSERT INTO reports(report_date, cutoff_at, video_count, path) VALUES (?,?,?,?) "
        "ON CONFLICT(report_date) DO UPDATE SET cutoff_at=excluded.cutoff_at, "
        "video_count=excluded.video_count, path=excluded.path, generated_at=datetime('now')",
        (data.report_date, data.cutoff_at, len(data.videos), path),
    )
    conn.commit()


# ---------- 3. 렌더링 ----------

def yt_link(video_id: str, sec: int | None = None) -> str:
    return f"https://youtu.be/{video_id}" + (f"?t={sec}" if sec else "")


def _mmss(sec: int | None) -> str:
    if sec is None:
        return ""
    return f"{sec // 60}:{sec % 60:02d}"


def _num(x: float) -> str:
    return f"{x:,.0f}" if float(x).is_integer() else f"{x:,g}"


def _pred_target(p: dict) -> str:
    unit = p.get("unit") or ""
    if p["direction"] == "between":
        return f"{_num(p['target_low'])}~{_num(p['target_high'])}{unit}"
    if p.get("target_value") is not None:
        return f"{_num(p['target_value'])}{unit} {DIRECTION_KO[p['direction']]}"
    return DIRECTION_KO[p["direction"]]


def _md_cell(s) -> str:
    return str(s or "").replace("|", "\\|").replace("\n", " ")


def render_markdown(data: ReportData, editorial_md: str = "") -> str:
    out = [f"# 유튜브 경제 채널 일일 리포트 · {data.report_date}", ""]
    chans = sorted({v["channel"] for v in data.videos})
    out.append(f"영상 {len(data.videos)}편 · 채널 {len(chans)}곳 · 팩트체크 {len(data.checked)}개")
    out += ["", f"> {DISCLAIMER}", ""]
    if editorial_md.strip():
        out += [editorial_md.strip(), ""]

    out += _md_factcheck(data)
    out += _md_details(data)
    return "\n".join(out).rstrip() + "\n"


def _flagged(data: ReportData) -> list[dict]:
    """리포트에 보여줄 팩트체크: 사실 아님·일부 사실만."""
    return [c for c in data.checked if c["factcheck_status"] in ("false", "mixed")]


def _fc_counts(data: ReportData) -> str:
    cnt = defaultdict(int)
    for c in data.checked:
        cnt[c["factcheck_status"]] += 1
    parts = [f"{STATUS_KO[k]} {cnt[k]}" for k in ("true", "mostly_true", "mixed", "false", "unverifiable") if cnt[k]]
    tail = f", 미확인 {data.unchecked_count}개는 다음으로" if data.unchecked_count else ""
    return f"주요 주장 {len(data.checked)}개 확인: " + ", ".join(parts) + tail


def _md_factcheck(data: ReportData) -> list[str]:
    out = ["## 팩트체크에서 걸린 주장", "", _fc_counts(data), ""]
    for c in _flagged(data):
        src = " ".join(f"[출처]({u})" for u in c["sources"][:1])
        out.append(f"- **{STATUS_KO[c['factcheck_status']]}** ({c['channel']}) {c['claim_text']} → "
                   f"{c['factcheck_note']} {src}".rstrip())
    return out + [""]


def _md_details(data: ReportData) -> list[str]:
    out = ["## 참고", ""]
    if data.predictions:
        out.append("적중률 추적용으로 기록한 전망:")
        for p in data.predictions:
            cond = f", 전제: {p['condition_text']}" if p["condition_text"] else ""
            out.append(f"- {p['channel']} · {p['subject']} {_pred_target(p)} · 기한 {p['deadline']}{cond}")
        out.append("")
    out.append(f"분석한 영상 {len(data.videos)}편: " + ", ".join(
        f"[{v['channel']}]({yt_link(v['video_id'])})" for v in data.videos))
    return out + [""]


# 간단한 Markdown → HTML (편집 원고용: 제목, 목록, 굵게, 링크, 문단)
_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_BOLD = re.compile(r"\*\*(.+?)\*\*")


def _inline(s: str) -> str:
    s = html.escape(s, quote=False)
    s = _LINK.sub(lambda m: f'<a href="{html.escape(m.group(2))}" target="_blank" rel="noopener">{m.group(1)}</a>', s)
    return _BOLD.sub(r"<strong>\1</strong>", s)


def md_to_html(md: str) -> str:
    out, in_list, para = [], False, []

    def flush():
        nonlocal para
        if para:
            out.append(f"<p>{_inline(' '.join(para))}</p>")
            para = []

    rows: list[list[str]] = []

    def flush_table():
        nonlocal rows
        if rows:
            head, body = rows[0], [r for r in rows[1:] if not all(set(c) <= set("-: ") for c in r)]
            out.append("<div class='scroll'><table class='stack'><thead><tr>" + "".join(f"<th>{_inline(c)}</th>" for c in head)
                       + "</tr></thead><tbody>" + "".join(
                           "<tr>" + "".join(f"<td data-l='{html.escape(head[i] if i < len(head) else '')}'>{_inline(c)}</td>"
                                            for i, c in enumerate(r)) + "</tr>" for r in body) + "</tbody></table></div>")
            rows = []

    for line in md.splitlines():
        st = line.strip()
        if st.startswith("|"):
            flush()
            rows.append([c.strip() for c in st.strip("|").split("|")])
            continue
        flush_table()
        if st.startswith("- "):
            flush()
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline(st[2:])}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if not st:
            flush()
        elif st.startswith("#"):
            flush()
            level = min(len(st) - len(st.lstrip("#")), 4)
            out.append(f"<h{level}>{_inline(st.lstrip('#').strip())}</h{level}>")
        else:
            para.append(st)
    flush()
    flush_table()
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


_CSS = """
/* VOICE 신문 경제면 데스크: 결론 먼저, 차분한 본문
   IDEA 조간 브리핑 지면
   PICTURE 판정 배지가 붙은 팩트체크 카드
   COLOUR 흰 바탕, 먹색, 울트라마린 강조 / 밤은 짙은 남색
   TYPE Spectral 제목 + Noto Sans KR 본문, 한 단 읽기 */
:root{color-scheme:light dark;--bg:light-dark(#ffffff,#0d0e18);--fg:light-dark(#14110f,#e8e8ee);
--mut:light-dark(#5b5f66,#a3a7b3);--line:light-dark(#e3e3e8,#262938);--card:light-dark(#f7f7f9,#151726);
--acc:light-dark(#1d2bd8,#8c96ff);--t:#2e7d4f;--mt:#5a8f3c;--mx:#b7791f;--f:#c0392b;--u:#7a7f87}
:root[data-theme=light]{color-scheme:light}:root[data-theme=dark]{color-scheme:dark}
*{box-sizing:border-box;min-width:0}body{margin:0;background:var(--bg);color:var(--fg);
font:16px/1.65 "Noto Sans KR",-apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Malgun Gothic",sans-serif;overflow-x:clip}
main{max-width:860px;margin:0 auto;padding:28px 18px 80px}
h1{font:600 clamp(28px,5vw,40px)/1.1 Spectral,"Noto Serif KR",serif;margin:.2em 0;text-wrap:balance}h2{font-size:1.25rem;margin:2.2em 0 .6em;padding-bottom:.3em;border-bottom:1px solid var(--line)}
h3{font-size:1.05rem;margin:1.6em 0 .4em}a{color:var(--acc)}
.meta{color:var(--mut);font-size:.92rem}.note{background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:10px 14px;color:var(--mut);font-size:.9rem;margin:14px 0}
nav{display:flex;flex-wrap:wrap;gap:6px;margin:16px 0}nav a{font-size:.85rem;padding:3px 10px;border:1px solid var(--line);
border-radius:99px;text-decoration:none;background:var(--card)}
.fc{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 14px;margin:8px 0}
.fc .claim{font-weight:600}.fc .why{color:var(--mut);font-size:.93rem;margin-top:4px}
.badge{display:inline-block;font-size:.75rem;font-weight:700;padding:1px 8px;border-radius:99px;color:#fff;margin-right:6px;vertical-align:1px}
.b-true{background:var(--t)}.b-mostly_true{background:var(--mt)}.b-mixed{background:var(--mx)}.b-false{background:var(--f)}.b-unverifiable{background:var(--u)}
.ch{color:var(--mut);font-size:.85rem}
td{overflow-wrap:anywhere}table{width:100%;border-collapse:collapse;font-size:.9rem;margin:8px 0}th,td{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}
th{color:var(--mut);font-weight:600}
details{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px 14px;margin:8px 0}
summary{cursor:pointer;font-weight:600}details ul{padding-left:1.1em}details li{margin:3px 0}
.scroll{overflow-x:auto}\n@media(max-width:600px){.stack thead{display:none}.stack tr{display:grid;padding-block:8px;border-bottom:1px solid var(--line)}.stack td{border:0;padding:2px 0}.stack td::before{content:attr(data-l)' · ';color:var(--mut);font-size:.8rem}}\n.tk li{margin:2px 0}.tone{font-size:.78rem;padding:0 6px;border-radius:4px;border:1px solid var(--line);color:var(--mut)}
"""


def render_html(data: ReportData, editorial_md: str = "") -> str:
    e = html.escape
    chans = sorted({v["channel"] for v in data.videos})
    p = [f"<!DOCTYPE html><html lang='ko'><head><meta charset='utf-8'>"
         f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
         f"<title>경제 유튜브 일일 리포트 {e(data.report_date)}</title>"
         f"<link rel='stylesheet' href='https://fonts.googleapis.com/css2?family=Noto+Sans+KR:wght@400;600;700&family=Noto+Serif+KR:wght@600&family=Spectral:wght@600&display=swap'><style>{_CSS}</style></head><body><main>",
         f"<h1>경제 유튜브 일일 리포트</h1>",
         f"<div class='meta'>{e(data.report_date)} · 영상 {len(data.videos)}편 · 채널 {len(chans)}곳 · "
         f"팩트체크 {len(data.checked)}개</div>",
         f"<div class='note'>{e(DISCLAIMER)}</div>"]
    if editorial_md.strip():
        p.append(f"<section id='ed'>{md_to_html(editorial_md)}</section>")

    p.append(f"<h2 id='fc'>팩트체크에서 걸린 주장</h2><p class='meta'>{e(_fc_counts(data))}</p>")
    for c in _flagged(data):
        st = c["factcheck_status"]
        src = "".join(f" · <a href='{e(u)}' target='_blank' rel='noopener'>출처</a>" for u in c["sources"][:1])
        p.append(f"<div class='fc'><span class='badge b-{st}'>{STATUS_KO[st]}</span>"
                 f"<span class='ch'>{e(c['channel'])}</span>"
                 f"<div class='claim'>{e(c['claim_text'])}</div>"
                 f"<div class='why'>{e(c['factcheck_note'] or '')}{src}</div></div>")
    preds = "".join(
        f"<li>{e(pr['channel'])} · {e(pr['subject'])} {e(_pred_target(pr))} · 기한 {e(pr['deadline'])}"
        f"{' · 전제: ' + e(pr['condition_text']) if pr['condition_text'] else ''}</li>" for pr in data.predictions)
    vids = "".join(f"<li><span class='ch'>{e(v['channel'])}</span> <a href='{yt_link(v['video_id'])}' target='_blank' "
                   f"rel='noopener'>{e(v['title'])}</a></li>" for v in data.videos)
    p.append("<h2 id='ref'>참고</h2>")
    if preds:
        p.append(f"<details><summary>적중률 추적용으로 기록한 전망 {len(data.predictions)}개</summary><ul>{preds}</ul></details>")
    p.append(f"<details><summary>분석한 영상 {len(data.videos)}편</summary><ul>{vids}</ul></details>")
    p.append("</main></body></html>")
    return "\n".join(p)
