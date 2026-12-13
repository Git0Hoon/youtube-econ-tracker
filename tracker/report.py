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
    out += [f"> {DISCLAIMER}", ""]
    editorial_md = _strip_placeholder(editorial_md)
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


# 편집 원고의 '## @비공개: 제목' 줄 = 같은 제목의 비공개 절(예: 투자 후보, 내 보유 종목)이 들어갈 자리.
# 자리가 없는 비공개 절은 결론 바로 뒤. '우리 대응'은 늘 맨 앞.
SLOT_RE = re.compile(r"^@비공개\s*:\s*(.+)$")
PLAN_TITLE = "우리 대응"


def _strip_placeholder(md: str) -> str:
    return "\n".join(l for l in md.splitlines() if not (l.startswith("## ") and SLOT_RE.match(l[3:].strip())))


def analysis_info(data: ReportData) -> str:
    """분석 영상 수·채널·영상 길이(무료 한도 8시간 대비) 한 줄. 사용자 요청(2026-12-13)으로 맨 끝에만."""
    chans: dict[str, int] = defaultdict(int)
    for v in data.videos:
        chans[v["channel"]] += 1
    hours = sum(v.get("duration_seconds") or 0 for v in data.videos) / 3600
    per = ", ".join(f"{c} {n}" for c, n in sorted(chans.items(), key=lambda x: (-x[1], x[0])))
    return (f"영상 {len(data.videos)}편({per}), 영상 길이 합계 {hours:.1f}시간(무료 한도 하루 8시간), "
            f"팩트체크 {len(data.checked)}개")


def _md_details(data: ReportData) -> list[str]:
    out = ["## 참고", "", f"**분석 정보:** {analysis_info(data)}", ""]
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


def _tone_cls(s: str) -> str:
    s = s.split("(")[0] or s   # 괄호 속 '부정 0' 같은 세부 숫자에 색이 끌려가지 않게
    if re.search(r"사실 아님|부정|하락|약세|열세|위험|경계|조심", s):
        return "n"
    if re.search(r"긍정|상승|강세|확대|우세", s):
        return "a"
    return ""


def _table_cards(rows: list[list[str]]) -> str:
    """표 한 줄을 카드 한 장으로: 첫 칸 = 제목, 둘째 칸 = 배지, 나머지 = 항목명과 내용."""
    head = rows[0]
    body = [r for r in rows[1:] if not all(set(c) <= set("-: ") for c in r)]
    cards = []
    for r in body:
        r = r + [""] * (len(head) - len(r))
        badge = (f"<span class='grade {_tone_cls(r[1])}'>{_inline(r[1])}</span>" if len(r) > 1 and r[1] else "")
        rest = "".join(f"<p><span class='k'>{_inline(head[i])}</span> {_inline(r[i])}</p>"
                       for i in range(2, len(head)) if r[i])
        cards.append(f"<div class='card'><div class='hd'><h3>{_inline(r[0])}</h3>{badge}</div>{rest}</div>")
    return "<div class='cards'>" + "".join(cards) + "</div>"


def md_to_html(md: str, cards: bool = False) -> str:
    """cards=True면 표를 카드 묶음으로 그린다(섹션 본문용). 아니면 일반 표."""
    out, in_list, para = [], False, []

    def flush():
        nonlocal para
        if para:
            out.append(f"<p>{_inline(' '.join(para))}</p>")
            para = []

    rows: list[list[str]] = []

    def flush_table():
        nonlocal rows
        if rows and cards:
            out.append(_table_cards(rows))
            rows = []
        if rows:
            head, body = rows[0], [r for r in rows[1:] if not all(set(c) <= set("-: ") for c in r)]
            out.append("<div class='tw'><table><thead><tr>" + "".join(f"<th>{_inline(c)}</th>" for c in head)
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
        if st.startswith("!! "):  # 강조 배너: 대응 변경·실행일 알림
            flush()
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append(f"<div class='alert'>{_inline(st[3:])}</div>")
            continue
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
/* VOICE 증권사 리서치센터의 아침 하우스뷰: 결론과 숫자가 먼저 (사용자가 고른 12/6 페이지 구성)
   IDEA 하늘색 띠에 오늘의 결론, 아래로 판단(대응·섹터 순위·후보) 먼저, 근거는 그 아래
   PICTURE 섹터·종목·판정을 한 장씩 카드로
   COLOUR 하늘색 띠, 잉크 남색, 핵심 숫자는 주황 / 밤은 짙은 남색
   TYPE Outfit 숫자·제목 + Noto Sans KR 본문 */
:root{color-scheme:light dark;--bg:light-dark(#ffffff,#0b1726);--ink:light-dark(#10223a,#e8eef6);--sky:light-dark(#4fb3e8,#16466b);
--soft:light-dark(#eef6fc,#12233a);--line:light-dark(#d7e3ee,#24384f);--mute:light-dark(#4d6079,#9fb2c8);--or:#ff7a1a;
--neg:light-dark(#c2410c,#ff9d5c);--pos:light-dark(#0b6bb0,#7cc8f2)}
:root[data-theme=light]{color-scheme:light}:root[data-theme=dark]{color-scheme:dark}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.6 "Noto Sans KR",system-ui,sans-serif;overflow-x:clip;word-break:keep-all}
.band{padding:clamp(28px,4vw,56px) max(5vw,16px)}.wrap{max-width:1240px;margin:0 auto}
.top{background:var(--sky);color:light-dark(#10223a,#f2f7fc)}
.eyebrow{font:600 14px "Outfit","Noto Sans KR",sans-serif;letter-spacing:.02em;margin:0 0 10px;opacity:.85}
h1{font:700 clamp(28px,4.2vw,46px)/1.12 "Outfit","Noto Sans KR",sans-serif;margin:0 0 14px;text-wrap:balance}
h2{font:700 clamp(22px,2.6vw,30px)/1.2 "Outfit","Noto Sans KR",sans-serif;margin:0 0 14px;text-wrap:balance}
h3{font-size:19px;margin:0}h4{font-size:16px;margin:14px 0 4px}
.lead{max-width:70ch;font-size:17px;margin:0 0 18px}
.grid2{display:grid;grid-template-columns:minmax(0,1.15fr) minmax(0,1fr);gap:28px;align-items:start}
.alloc{background:light-dark(#ffffff,#0f2236);color:var(--ink);border-radius:14px;padding:20px}
.alloc table{width:100%;border-collapse:collapse;font-size:15px}
.alloc td,.alloc th{padding:6px 4px;border-bottom:1px solid var(--line);text-align:right}
.alloc td:first-child,.alloc th:first-child{text-align:left}.alloc th{font-weight:500;color:var(--mute)}
.big{font:700 clamp(30px,4vw,44px)/1 "Outfit",sans-serif;color:var(--or)}
.mid{font:700 26px/1 "Outfit",sans-serif}
.kpis{display:flex;flex-wrap:wrap;gap:18px 30px;margin:10px 0 14px}.kpis small{display:block;font-size:13px;color:var(--mute)}
.note{font-size:13px;color:var(--mute)}.top .note{color:inherit;opacity:.85}
nav.scroll{display:flex;gap:8px;overflow-x:auto;padding:12px max(5vw,16px);border-bottom:1px solid var(--line);background:var(--bg)}
nav.scroll a{flex:none;color:var(--ink);text-decoration:none;font-size:14px;padding:8px 12px;border:1px solid var(--line);border-radius:99px;min-height:40px;display:inline-flex;align-items:center}
a:focus-visible{outline:3px solid var(--or);outline-offset:2px}
@media(min-width:900px){nav.scroll{position:sticky;top:0;z-index:2}}
html{scroll-padding-top:72px}
.sec{border-top:1px solid var(--line)}
.prose{max-width:78ch}.prose p,.wide p{margin:8px 0}.wide>p,.wide>ul{max-width:78ch}.prose ul,.card ul{margin:6px 0;padding-left:1.2em}li{margin:3px 0}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,380px),1fr));gap:20px;margin:14px 0}
.card{border:1px solid var(--line);border-radius:14px;padding:20px;background:var(--bg)}
.hd{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;align-items:baseline;margin-bottom:8px}
.grade{font:600 13px "Outfit","Noto Sans KR",sans-serif;padding:3px 10px;border-radius:99px;background:var(--soft);white-space:nowrap}
.grade.a{background:var(--or);color:#10223a}.grade.n{background:var(--neg);color:#fff}
.card p{margin:8px 0}.k{display:inline-block;font-size:13px;font-weight:700;color:var(--mute);margin-right:4px}
.tw{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:14px;margin:10px 0}th,td{padding:6px 4px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{font-weight:500;color:var(--mute)}td{overflow-wrap:anywhere}
.cal{max-width:860px}.cal td{padding:10px 8px}
.cal td:first-child{white-space:nowrap;font-weight:700;font-family:"Outfit","Noto Sans KR",sans-serif;width:8em}
a{color:var(--pos)}
.alert{background:var(--or);color:#10223a;font-weight:700;border-radius:12px;padding:12px 16px;margin:12px 0;max-width:860px}
.alert a{color:#10223a}
details{border:1px solid var(--line);border-radius:14px;padding:12px 18px;margin:10px 0;max-width:860px}
summary{cursor:pointer;font-weight:700}
@media(max-width:600px){.grid2{grid-template-columns:1fr}.cal td:first-child{width:auto;white-space:normal}}
"""

_CAL_ITEM = re.compile(r"^\*\*(.+?)\*\*\s*[:：·-]?\s*(.*)$")
_SENT_END = re.compile(r"(?<=[.!?])\s+")


def _sections(md: str) -> list[tuple[str, str]]:
    """'## 제목' 단위로 자른다. 첫 제목 앞 내용은 제목 ''."""
    out, title, buf = [], "", []
    for line in md.splitlines():
        if line.startswith("## "):
            if title or "".join(buf).strip():
                out.append((title, "\n".join(buf)))
            title, buf = line[3:].strip(), []
        else:
            buf.append(line)
    if title or "".join(buf).strip():
        out.append((title, "\n".join(buf)))
    return out


def _plain(s: str) -> str:
    return _LINK.sub(r"\1", _BOLD.sub(r"\1", s)).strip()


def _cal_html(body: str) -> str | None:
    """'- **날짜** 내용' 목록이면 일정표로."""
    items = [l.strip()[2:] for l in body.splitlines() if l.strip().startswith("- ")]
    rows = [_CAL_ITEM.match(i) for i in items]
    if not items or not all(rows):
        return None
    return "<table class='cal'><tbody>" + "".join(
        f"<tr><td>{_inline(m.group(1))}</td><td>{_inline(m.group(2))}</td></tr>" for m in rows) + "</tbody></table>"


def _section_body(title: str, body: str) -> str:
    """섹션 본문: '###' 하위 절은 카드 묶음, 맨 위 표도 카드로, '일정' 섹션은 일정표로."""
    if "일정" in title:
        cal = _cal_html(body)
        if cal:
            return cal
    parts = re.split(r"^### +(.+)$", body, flags=re.M)
    intro, subs = parts[0], list(zip(parts[1::2], parts[2::2]))
    out = []
    if intro.strip():
        # 표(카드 묶음)가 있으면 글 폭 제한(prose)을 풀어 카드가 여러 줄로 나란히 놓이게
        has_table = any(l.strip().startswith("|") for l in intro.splitlines())
        out.append(f"<div class='{'wide' if has_table else 'prose'}'>{md_to_html(intro, cards=True)}</div>")
    if subs:
        out.append("<div class='cards'>" + "".join(
            f"<div class='card'><div class='hd'><h3>{_inline(h)}</h3></div>{md_to_html(b)}</div>" for h, b in subs)
                   + "</div>")
    return "".join(out)


def render_html(data: ReportData, editorial_md: str = "", private_md: str = "") -> str:
    """private_md: 저장소에 남기지 않는 절(예: '내 보유 종목'). 결론 바로 다음에 넣는다."""
    e = html.escape
    flagged = _flagged(data)
    secs = _sections(editorial_md) if editorial_md.strip() else []
    priv = [sb for sb in _sections(private_md) if sb[0]] if private_md.strip() else []

    # 상단 띠: 한 줄 결론의 첫 문장이 제목, 나머지가 리드
    concl = next((b for t, b in secs if "결론" in t), "")
    secs = [(t, b) for t, b in secs if "결론" not in t]
    # 비공개 절: '우리 대응'은 맨 앞, 나머지는 편집 원고의 '## @비공개: 제목' 자리(없으면 결론 바로 뒤)
    by_title = {t: (t, b) for t, b in priv}
    placed, merged = set(), []
    for t, b in secs:
        m = SLOT_RE.match(t)
        if m:
            name = m.group(1).strip()
            if name in by_title:
                merged.append(by_title[name])
                placed.add(name)
        else:
            merged.append((t, b))
    plan = [sb for sb in priv if PLAN_TITLE in sb[0]]
    loose = [sb for sb in priv if PLAN_TITLE not in sb[0] and sb[0] not in placed]
    secs = plan + loose + merged
    sents = _SENT_END.split(" ".join(l.strip() for l in concl.splitlines() if l.strip()), maxsplit=1)
    h1 = _plain(sents[0]) if sents and sents[0] else "경제 유튜브 일일 리포트"
    lead = f"<p class='lead'>{_inline(sents[1])}</p>" if len(sents) > 1 else ""

    p = [f"<!DOCTYPE html><html lang='ko'><head><meta charset='utf-8'>"
         f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
         f"<title>경제 유튜브 일일 리포트 {e(data.report_date)}</title>"
         "<link rel='preconnect' href='https://fonts.googleapis.com'>"
         "<link rel='stylesheet' href='https://fonts.googleapis.com/css2?family=Outfit:wght@500;600;700&family=Noto+Sans+KR:wght@400;500;700&display=swap'>"
         f"<style>{_CSS}</style></head><body>",
         # 분석 영상 수·한도는 첫 화면에 두지 않고 맨 끝 '참고'에 짧게(사용자 요청 2026-12-13)
         "<header class='band top'><div class='wrap'>",
         f"<p class='eyebrow'>경제 유튜브 일일 리포트 · {e(data.report_date)}</p>",
         f"<h1>{e(h1)}</h1>{lead}<p class='note'>{e(DISCLAIMER)}</p></div></header>"]

    nav = [(f"s{i}", t) for i, (t, _) in enumerate(secs) if t] + [("fc", "팩트체크"), ("ref", "참고")]
    p.append("<nav class='scroll' aria-label='섹션'>" + "".join(
        f"<a href='#{a}'>{e(_plain(t))}</a>" for a, t in nav) + "</nav><main>")
    for i, (t, b) in enumerate(secs):
        head = f"<h2>{_inline(t)}</h2>" if t else ""
        p.append(f"<section class='band sec' id='s{i}'><div class='wrap'>{head}{_section_body(t, b)}</div></section>")

    cards = []
    for c in flagged:
        st = c["factcheck_status"]
        src = "".join(f" · <a href='{e(u)}' target='_blank' rel='noopener'>출처</a>" for u in c["sources"][:1])
        cards.append(f"<div class='card'><div class='hd'><h3>{e(c['channel'])}</h3>"
                     f"<span class='grade {'n' if st == 'false' else ''}'>{STATUS_KO[st]}</span></div>"
                     f"<p><strong>{e(c['claim_text'])}</strong></p>"
                     f"<p class='note'>{e(c['factcheck_note'] or '')}{src}</p></div>")
    p.append(f"<section class='band sec' id='fc'><div class='wrap'><h2>팩트체크에서 걸린 주장</h2>"
             f"<p class='note'>{e(_fc_counts(data))}</p>"
             + (f"<div class='cards'>{''.join(cards)}</div>" if cards else "<p>사실 아님·일부 사실로 판정된 주장은 없습니다.</p>")
             + "</div></section>")

    preds = "".join(
        f"<li>{e(pr['channel'])} · {e(pr['subject'])} {e(_pred_target(pr))} · 기한 {e(pr['deadline'])}"
        f"{' · 전제: ' + e(pr['condition_text']) if pr['condition_text'] else ''}</li>" for pr in data.predictions)
    vids = "".join(f"<li>{e(v['channel'])} · <a href='{yt_link(v['video_id'])}' target='_blank' "
                   f"rel='noopener'>{e(v['title'])}</a></li>" for v in data.videos)
    p.append("<section class='band sec' id='ref'><div class='wrap'><h2>참고</h2>"
             f"<p class='note'>분석 정보: {e(analysis_info(data))}</p>")
    if preds:
        p.append(f"<details><summary>적중률 추적용으로 기록한 전망 {len(data.predictions)}개</summary><ul>{preds}</ul></details>")
    p.append(f"<details><summary>분석한 영상 {len(data.videos)}편</summary><ul>{vids}</ul></details>")
    p.append("</div></section></main></body></html>")
    return "\n".join(p)
