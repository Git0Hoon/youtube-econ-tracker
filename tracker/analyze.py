"""3단계: 대기 영상을 Gemini에 유튜브 URL로 보내 구조화 분석을 받아 DB에 저장.

- 일일 실행은 무료 등급 키(api_key_env, 기본 GEMINI_FREE_API_KEY): 공개 영상만, 하루 영상 8시간
  (daily_video_seconds). 결제 연결된 유료 키(GEMINI_API_KEY)는 밀린 영상 일괄 처리처럼 사용자가
  정한 경우에만 --paid --budget으로 쓴다(2026-12-11 결정). 날짜는 태평양 시간 기준.
  성공한 요청의 영상 길이와 추정 비용(usageMetadata 토큰 × 단가표)을 gemini_usage에 더하고,
  다음 영상이 남은 한도(시간 또는 daily_budget_usd)에 안 들어가면 deferred_quota로 다음 날에.
- 429는 분당 한도일 수 있어 백오프로 몇 번 다시 시도하고, 그래도 429면 그날은 멈춘다.
- 우선순위: channel_priority(작을수록 먼저, 기본 0) 묶음 순서. 같은 묶음 안에서는 채널별 순번제:
  가장 오래전에 분석된 채널부터 돌아가며 각 채널의 최신 영상을 하나씩.
  현재 SBS 외 5채널(0) → SBS Biz(1) → SBS 뉴스(2) (사용자 결정 2026-12-11).
- 새로 올라오는 영상만: max_age_hours(36)보다 오래 전에 올라온 대기 영상은 실행 때
  skipped_filter(status_note='stale')로 넘긴다. 8시간에 못 든 영상은 다음 날로 밀리지 않고 버려진다.
- 종목은 언급 맥락과 화자의 어조만 기록한다. 추천·매매 권유는 만들지 않는다.
- 팩트체크는 이 단계에서 하지 않는다(factcheck_status = not_checked). 리포트 단계에서 한다.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from . import db

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
PROMPT_VERSION = "v2"  # v2: 조건부 전망의 condition 분리
PACIFIC = ZoneInfo("America/Los_Angeles")

# (model, body) -> (http_status, json)
Call = Callable[[str, dict], "tuple[int, dict]"]


class QuotaExceeded(Exception):
    """Gemini가 429를 돌려줌: 오늘 한도 소진. 남은 영상은 다음 날."""


class GeminiUnavailable(Exception):
    """모든 모델이 503/네트워크 오류: 나중에 다시."""


@dataclass
class Settings:
    model: str = "gemini-3.8-flash"
    fallback_models: list = field(default_factory=lambda: ["gemini-3.6-flash"])
    api_key_env: str = "GEMINI_FREE_API_KEY"
    daily_video_seconds: int | None = 28800
    daily_budget_usd: float | None = None
    channel_priority: dict = field(default_factory=dict)
    max_age_hours: int | None = 36   # 이보다 오래 전에 올라온 대기 영상은 분석 안 함(skipped_filter, stale)  # channel_id → 묶음 번호(작을수록 먼저)
    # 모델 이름 접두어 → [{"from": 날짜, "input": $/1M, "output": $/1M}] (from이 늦은 것 우선)
    prices: dict = field(default_factory=dict)
    est_tokens_per_second: float = 92.0    # 저해상도 영상+오디오 실측 평균
    est_output_tokens: int = 6000          # 출력+생각 토큰 넉넉히
    media_resolution: str = "MEDIA_RESOLUTION_LOW"
    retries_per_model: int = 2
    retry_wait_seconds: int = 20
    rate_limit_retries: int = 3            # 429 재시도 횟수 (대기 30, 60, 120초)
    rate_limit_wait_seconds: int = 30

    @classmethod
    def from_config(cls, path=db.CHANNELS_CONFIG) -> "Settings":
        cfg = json.loads(path.read_text(encoding="utf-8")).get("analysis", {})
        return cls(**{k: v for k, v in cfg.items() if k in cls.__dataclass_fields__})


def http_call(model: str, body: dict, key_env: str = "GEMINI_FREE_API_KEY") -> tuple[int, dict]:
    key = os.environ.get(key_env)
    if not key:
        raise RuntimeError(f"{key_env} 환경변수가 없습니다.")
    req = urllib.request.Request(
        API.format(model=model), data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"error": {"message": raw[:500]}}


# ---------------------------------------------------------------- 프롬프트와 출력 형식

def _s(desc, **kw):
    return {"type": "string", "description": desc, **kw}


def _n(desc):
    return {"type": ["number", "null"], "description": desc}


RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": _s("영상 핵심 요약, 한국어 3~6문장"),
        "topics": {"type": "array", "items": {"type": "string"}, "description": "주요 주제 키워드"},
        "speakers": {"type": "array", "items": {"type": "string"},
                     "description": "출연자 이름과 소속(나오는 경우)"},
        "claims": {
            "type": "array",
            "description": "영상의 핵심 주장. 중요한 것부터 최대 12개",
            "items": {
                "type": "object",
                "properties": {
                    "timestamp_sec": {"type": ["integer", "null"], "description": "발언 시작 위치(초)"},
                    "speaker": _s("발언자"),
                    "claim": _s("주장 한 문장"),
                    "kind": _s("사실 진술인지 해석·의견인지 전망인지",
                               enum=["fact", "opinion", "prediction"]),
                    "evidence": _s("영상에서 제시한 근거. 없으면 빈 문자열"),
                    "evidence_rating": _s("근거의 질", enum=["strong", "moderate", "weak", "none"]),
                    "evidence_note": _s("근거를 그렇게 평가한 이유 한 문장"),
                    "checkable": {"type": "boolean",
                                  "description": "숫자·사건 등 외부 자료로 사실 확인이 가능한 주장인지"},
                },
                "required": ["timestamp_sec", "speaker", "claim", "kind", "evidence",
                             "evidence_rating", "evidence_note", "checkable"],
            },
        },
        "predictions": {
            "type": "array",
            "description": "측정 가능한 전망만. 대상·방향·기한·판정 기준을 세울 수 없으면 넣지 않는다",
            "items": {
                "type": "object",
                "properties": {
                    "claim_index": {"type": ["integer", "null"],
                                    "description": "근거가 되는 claims 배열의 0부터 시작하는 번호"},
                    "speaker": _s("전망한 사람"),
                    "subject": _s("대상 (예: 코스피, 삼성전자, 원/달러 환율, 미 기준금리)"),
                    "ticker_symbol": {"type": ["string", "null"],
                                      "description": "tickers 배열에 있는 대상이면 그 symbol"},
                    "metric": _s("측정 지표 (예: 종가, 상단금리, 전년 대비 상승률)"),
                    "direction": _s("up/down/flat은 발언 시점 대비, above/below는 기준값 대비, "
                                    "between은 구간", enum=["up", "down", "flat", "above", "below", "between"]),
                    "target_value": _n("above/below 기준값, 또는 up/down의 목표값"),
                    "target_low": _n("between 하단"),
                    "target_high": _n("between 상단"),
                    "unit": {"type": ["string", "null"], "description": "단위 (포인트, 원, %, 달러 등)"},
                    "baseline_value": _n("영상에서 말한 발언 시점 값. 모르면 null"),
                    "deadline": _s("판정 기한 YYYY-MM-DD"),
                    "deadline_inferred": {"type": "boolean",
                                          "description": "화자가 날짜를 직접 말하지 않아 추정했으면 true"},
                    "confidence": _s("화자의 확신 정도", enum=["high", "medium", "low"]),
                    "resolution_criteria": _s("제3자가 기한에 데이터로 적중 여부를 판정할 수 있는 한 문장"),
                    "quote": _s("원문 발언 그대로"),
                    "condition": {"type": ["string", "null"],
                                  "description": "'~하면', '~안착 시'처럼 전망에 붙은 전제 조건. 없으면 null"},
                },
                "required": ["claim_index", "speaker", "subject", "ticker_symbol", "metric",
                             "direction", "target_value", "target_low", "target_high", "unit",
                             "baseline_value", "deadline", "deadline_inferred", "confidence",
                             "resolution_criteria", "quote", "condition"],
            },
        },
        "tickers": {
            "type": "array",
            "description": "언급된 종목·지수·환율·금리·원자재·코인",
            "items": {
                "type": "object",
                "properties": {
                    "symbol": _s("KRX는 6자리 코드, 미국은 티커, 지수는 KOSPI/KOSDAQ/SPX/NDX, "
                                 "환율은 USDKRW 형식. 확실하지 않으면 이름 그대로"),
                    "market": _s("KRX, NASDAQ, NYSE, INDEX, FX, RATE, COMMODITY, CRYPTO, MACRO, OTHER"),
                    "name": _s("한국어 이름"),
                    "asset_type": _s("자산 종류", enum=["stock", "etf", "index", "fx", "rate",
                                                         "commodity", "crypto", "macro", "other"]),
                    "context": _s("어떤 맥락으로 언급됐는지 한 문장"),
                    "speaker_tone": _s("화자의 어조", enum=["positive", "negative", "neutral", "mixed"]),
                },
                "required": ["symbol", "market", "name", "asset_type", "context", "speaker_tone"],
            },
        },
        "promotional": {"type": "boolean",
                        "description": "유료 리딩방·회원 가입·특정 상품 판매 유도가 있는지"},
        "promotional_note": _s("있다면 무엇인지, 없으면 빈 문자열"),
    },
    "required": ["summary", "topics", "speakers", "claims", "predictions", "tickers",
                 "promotional", "promotional_note"],
}


def build_prompt(video: sqlite3.Row) -> str:
    pub_kst = (datetime.fromisoformat(video["published_at"].replace("Z", "+00:00"))
               .astimezone(ZoneInfo("Asia/Seoul")).date().isoformat())
    return f"""당신은 경제 유튜브 영상을 분석해 데이터로 정리하는 분석가다. 모든 텍스트는 한국어로 쓴다.
채널: {video['channel_name']}
제목: {video['title']}
게시일(한국 시간): {pub_kst}

할 일
1. 영상 전체를 보고 요약한다.
2. 핵심 주장을 뽑고, 영상 안에서 제시한 근거만 보고 근거의 질을 평가한다.
   strong=구체적 데이터·출처, moderate=일부 데이터나 논리, weak=일화·느낌, none=근거 없음.
   사실 여부는 판단하지 말고, 외부 자료로 확인 가능한 주장인지만 checkable로 표시한다.
3. 전망은 나중에 데이터로 적중 여부를 판정할 수 있는 것만 넣는다.
   - 대상, 지표, 방향, 기한, 판정 기준이 모두 있어야 한다.
   - 기한은 게시일 기준으로 계산한다. "연말"은 그해 12월 31일, "다음 주"는 게시일+7일,
     "상반기"는 6월 30일. 기한을 말하지 않았으면 단기 표현("곧", "이번 달")은 게시일+30일,
     그 밖에는 게시일+90일로 정하고 deadline_inferred=true로 한다.
   - up/down은 발언 시점 대비라 baseline_value(영상에서 말한 현재값)나 target_value가 필요하다.
     둘 다 없으면 그 전망은 넣지 않는다.
   - "오를 수도 있다" 같은 가능성 나열, 조건만 있고 방향이 없는 말은 넣지 않는다.
   - "5만 6천 원에 안착하면 7만 원"처럼 전제가 붙은 전망은 전제를 condition에 따로 적고,
     direction/target은 결과 부분만 적는다. resolution_criteria에는 "조건이 기한까지 충족되지 않으면 판정 불가"를 덧붙인다.
4. 언급된 종목·지수·자산은 맥락과 화자의 어조만 기록한다. 당신의 투자 의견이나 추천은 쓰지 않는다.
5. 유료 리딩방, 회원 가입, 상품 판매 유도가 있으면 표시한다.
없는 항목은 빈 배열로 둔다. 영상에 없는 내용을 지어내지 않는다."""


def build_body(video: sqlite3.Row, s: Settings) -> dict:
    return {
        "contents": [{"parts": [
            {"text": build_prompt(video)},
            {"file_data": {"file_uri": f"https://www.youtube.com/watch?v={video['video_id']}"}},
        ]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseJsonSchema": RESPONSE_SCHEMA,
            "mediaResolution": s.media_resolution,
        },
    }


# ---------------------------------------------------------------- 한도와 순서

def usage_date(now: datetime | None = None) -> str:
    return (now or datetime.now(PACIFIC)).astimezone(PACIFIC).date().isoformat()


def price_for(s: Settings, model: str, day: str) -> dict | None:
    """그날 적용되는 단가. 가장 긴 접두어가 맞는 모델, 그 안에서 from <= day 중 가장 늦은 것."""
    keys = sorted((k for k in s.prices if model.startswith(k)), key=len, reverse=True)
    if not keys:
        return None
    rows = [r for r in s.prices[keys[0]] if r["from"] <= day]
    return max(rows, key=lambda r: r["from"]) if rows else None


def _fallback_price(s: Settings, day: str) -> dict:
    """모르는 모델이면 단가표에서 가장 비싼 값으로 계산(과소 추정 방지)."""
    rows = [r for v in s.prices.values() for r in v if r["from"] <= day] or [{"input": 0, "output": 0}]
    return {"input": max(r["input"] for r in rows), "output": max(r["output"] for r in rows)}


def cost_usd(s: Settings, model: str, day: str, usage: dict) -> float:
    p = price_for(s, model, day) or _fallback_price(s, day)
    inp = usage.get("promptTokenCount", 0)
    out = usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)
    return (inp * p["input"] + out * p["output"]) / 1e6


def estimate_cost(s: Settings, day: str, seconds: int) -> float:
    usage = {"promptTokenCount": int(seconds * s.est_tokens_per_second) + 600,
             "candidatesTokenCount": s.est_output_tokens}
    return cost_usd(s, s.model, day, usage)


def usage_key(s: Settings, day: str) -> str:
    """gemini_usage 행 이름. 무료 키는 날짜 그대로, 다른 키는 '날짜/키이름'으로 따로 센다
    (유료 키로 쓴 시간이 무료 키의 하루 8시간을 깎지 않게)."""
    return day if s.api_key_env == "GEMINI_FREE_API_KEY" else f"{day}/{s.api_key_env}"


def used_cost(conn: sqlite3.Connection, day: str) -> float:
    r = conn.execute("SELECT cost_usd FROM gemini_usage WHERE usage_date=?", (day,)).fetchone()
    return r[0] if r else 0.0


def used_seconds(conn: sqlite3.Connection, day: str) -> int:
    r = conn.execute("SELECT video_seconds FROM gemini_usage WHERE usage_date=?", (day,)).fetchone()
    return r[0] if r else 0


def add_usage(conn: sqlite3.Connection, day: str, seconds: int, cost: float = 0.0) -> None:
    conn.execute(
        """INSERT INTO gemini_usage(usage_date, video_seconds, requests, cost_usd) VALUES (?,?,1,?)
           ON CONFLICT(usage_date) DO UPDATE SET video_seconds = video_seconds + excluded.video_seconds,
                                                 requests = requests + 1,
                                                 cost_usd = cost_usd + excluded.cost_usd""",
        (day, seconds, cost))


def skip_stale(conn: sqlite3.Connection, s: Settings, now: datetime | None = None) -> int:
    """새로 올라오는 영상만 분석(사용자 결정 2026-12-11): 오래된 대기 영상은 건너뜀으로 표시."""
    if s.max_age_hours is None:
        return 0
    cutoff = ((now or datetime.now(PACIFIC)).astimezone(ZoneInfo("UTC"))
              - timedelta(hours=s.max_age_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cur = conn.execute(
        "UPDATE videos SET analysis_status='skipped_filter', status_note='stale' "
        "WHERE analysis_status IN ('pending','deferred_quota') AND published_at < ?", (cutoff,))
    conn.commit()
    return cur.rowcount


def queue(conn: sqlite3.Connection, video_ids: list[str] | None = None,
          priority: dict | None = None) -> list[sqlite3.Row]:
    """채널별 순번제 순서의 분석 대기열.
    채널 순서: 마지막 분석이 오래된(또는 없는) 채널부터. 채널 안: 최신 영상부터."""
    rows = conn.execute(
        """SELECT v.*, c.name AS channel_name,
                  (SELECT MAX(a.analyzed_at) FROM analyses a JOIN videos v2 USING(video_id)
                    WHERE v2.channel_id = v.channel_id) AS last_analyzed
             FROM videos v JOIN channels c USING(channel_id)
            WHERE v.analysis_status IN ('pending','deferred_quota') AND c.active = 1
              AND v.privacy_status = 'public'
            ORDER BY v.published_at DESC""").fetchall()
    if video_ids is not None:
        rows = [r for r in rows if r["video_id"] in video_ids]
    by_ch: dict[str, list] = {}
    for r in rows:
        by_ch.setdefault(r["channel_id"], []).append(r)
    priority = priority or {}
    out = []
    for tier in sorted({priority.get(c, 0) for c in by_ch}):
        group = {c: v for c, v in by_ch.items() if priority.get(c, 0) == tier}
        order = sorted(group, key=lambda c: (group[c][0]["last_analyzed"] or "", c))
        for i in range(max(len(v) for v in group.values())):
            out.extend(group[c][i] for c in order if i < len(group[c]))
    return out


# ---------------------------------------------------------------- 저장

def _add_days(d: str, n: int) -> str:
    return (datetime.fromisoformat(d) + timedelta(days=n)).date().isoformat()


def parse_response(resp: dict) -> dict:
    parts = resp["candidates"][0]["content"]["parts"]
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    return json.loads(text)


def _ticker_id(conn, t: dict) -> int:
    conn.execute(
        "INSERT OR IGNORE INTO tickers(symbol, market, name, asset_type) VALUES (?,?,?,?)",
        (t["symbol"].strip(), t["market"].strip().upper(), t["name"].strip(), t["asset_type"]))
    return conn.execute("SELECT ticker_id FROM tickers WHERE symbol=? AND market=?",
                        (t["symbol"].strip(), t["market"].strip().upper())).fetchone()[0]


def store(conn: sqlite3.Connection, video: sqlite3.Row, model: str, data: dict,
          raw: dict) -> dict:
    """분석 결과 저장. 스키마 제약을 어기는 전망은 버리고 개수를 돌려준다."""
    cur = conn.execute(
        """INSERT INTO analyses(video_id, model, prompt_version, summary, raw_response, video_seconds)
           VALUES (?,?,?,?,?,?)""",
        (video["video_id"], model, PROMPT_VERSION, data.get("summary"),
         json.dumps(raw, ensure_ascii=False), video["duration_seconds"]))
    aid = cur.lastrowid
    claim_ids = []
    for c in data.get("claims", []):
        cur = conn.execute(
            """INSERT INTO claims(analysis_id, video_id, timestamp_sec, speaker, claim_text,
                   evidence_text, evidence_rating, factcheck_status, factcheck_note)
               VALUES (?,?,?,?,?,?,?, 'not_checked', ?)""",
            (aid, video["video_id"], c.get("timestamp_sec"), c.get("speaker"), c["claim"],
             c.get("evidence") or None, c.get("evidence_rating"),
             "확인 필요" if c.get("checkable") else None))
        claim_ids.append(cur.lastrowid)
    tick = {}
    for t in data.get("tickers", []):
        try:
            tid = _ticker_id(conn, t)
        except (sqlite3.IntegrityError, KeyError, AttributeError):
            continue
        tick[t["symbol"].strip()] = tid
        conn.execute(
            """INSERT INTO video_tickers(video_id, ticker_id, analysis_id, context, speaker_tone)
               VALUES (?,?,?,?,?)
               ON CONFLICT(video_id, ticker_id) DO UPDATE SET analysis_id=excluded.analysis_id,
                   context=excluded.context, speaker_tone=excluded.speaker_tone""",
            (video["video_id"], tid, aid, t.get("context"), t.get("speaker_tone")))
    made_at = video["published_at"][:10]
    kept = dropped = 0
    for p in data.get("predictions", []):
        ci = p.get("claim_index")
        claim_id = claim_ids[ci] if isinstance(ci, int) and 0 <= ci < len(claim_ids) else None
        deadline = (p.get("deadline") or "")[:10]
        try:
            datetime.fromisoformat(deadline)
        except ValueError:
            deadline = _add_days(made_at, 90)
            p["deadline_inferred"] = True
        if deadline <= made_at:
            dropped += 1
            continue
        try:  # 제약 위반(IntegrityError)은 그 문장만 실패하고 트랜잭션은 유지됨
            conn.execute(
                """INSERT INTO predictions(video_id, channel_id, claim_id, ticker_id, subject, metric,
                       direction, target_value, target_low, target_high, unit, baseline_value,
                       baseline_date, made_at, deadline, deadline_inferred, confidence,
                       resolution_criteria, quote, condition_text)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (video["video_id"], video["channel_id"], claim_id,
                 tick.get((p.get("ticker_symbol") or "").strip()),
                 p["subject"], p["metric"], p["direction"], p.get("target_value"),
                 p.get("target_low"), p.get("target_high"), p.get("unit"), p.get("baseline_value"),
                 made_at if p.get("baseline_value") is not None else None, made_at, deadline,
                 1 if p.get("deadline_inferred") else 0, p.get("confidence"),
                 p["resolution_criteria"], p.get("quote"), p.get("condition") or None))
            kept += 1
        except (sqlite3.IntegrityError, KeyError):
            dropped += 1
    return {"analysis_id": aid, "claims": len(claim_ids), "tickers": len(tick),
            "predictions": kept, "dropped_predictions": dropped}


# ---------------------------------------------------------------- 실행

@dataclass
class Result:
    video_id: str
    channel: str
    title: str
    status: str               # done / failed / deferred_quota / planned
    model: str | None = None
    note: str | None = None
    counts: dict | None = None
    cost: float = 0.0


def request(video: sqlite3.Row, s: Settings, call: Call, sleep=time.sleep) -> tuple[str, dict]:
    body = build_body(video, s)
    last = ""
    limited = 0
    for model in [s.model, *s.fallback_models]:
        attempt = 0
        while attempt < s.retries_per_model:
            try:
                code, resp = call(model, body)
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                code, resp = 0, {"error": {"message": str(e)}}
            if code == 200:
                return model, resp
            msg = resp.get("error", {}).get("message", "")[:300]
            if code == 429:  # 분당 한도면 기다리면 풀림. 계속 429면 그날 한도로 보고 중단
                if limited >= s.rate_limit_retries:
                    raise QuotaExceeded(msg)
                sleep(s.rate_limit_wait_seconds * 2 ** limited)
                limited += 1
                continue
            if code in (0, 500, 502, 503, 504):
                last = f"{model} {code}: {msg}"
                attempt += 1
                if attempt < s.retries_per_model:
                    sleep(s.retry_wait_seconds * attempt)
                continue
            if code == 404:     # 모델 없음 → 다음 모델
                last = f"{model} 404: {msg}"
                break
            raise ValueError(f"{model} {code}: {msg}")  # 400 등: 이 영상 문제
    raise GeminiUnavailable(last)


def run(conn: sqlite3.Connection, s: Settings | None = None, call: Call = http_call,
        limit: int | None = None, video_ids: list[str] | None = None, dry_run: bool = False,
        now: datetime | None = None, sleep=time.sleep, log=print,
        budget_usd: float | None = None) -> list[Result]:
    """budget_usd를 주면 그날 상한 대신 '이번 실행에서 쓸 금액'으로 쓴다(밀린 영상 일괄 처리용)."""
    s = s or Settings.from_config()
    if call is http_call:
        call = lambda m, b: http_call(m, b, s.api_key_env)  # noqa: E731
    day = usage_date(now)
    ukey = usage_key(s, day)
    used = used_seconds(conn, ukey)
    if budget_usd is not None:
        budget, spent = budget_usd, 0.0
    else:
        budget, spent = s.daily_budget_usd, used_cost(conn, ukey)
    if not dry_run and not video_ids:
        n = skip_stale(conn, s, now)
        if n:
            log(f"{s.max_age_hours}시간보다 오래된 대기 영상 {n}개 건너뜀")
    if not dry_run:  # 지난 실행이 중간에 끊겨 'analyzing'에 남은 영상 되살리기
        conn.execute("UPDATE videos SET analysis_status='pending' WHERE analysis_status='analyzing'")
        conn.commit()
    results: list[Result] = []
    for v in queue(conn, video_ids, s.channel_priority):
        if limit is not None and sum(r.status in ("done", "failed", "planned") for r in results) >= limit:
            break
        r = Result(v["video_id"], v["channel_name"], v["title"], "planned")
        dur = v["duration_seconds"] or 0
        est = estimate_cost(s, day, dur)
        over_time = s.daily_video_seconds is not None and used + dur > s.daily_video_seconds
        over_cost = budget is not None and spent + est > budget
        if over_time or over_cost:
            r.status = "deferred_quota"
            r.note = (f"비용 상한 ${budget:.2f} 중 ${spent:.2f} 사용, 예상 ${est:.2f}" if over_cost
                      else f"오늘 {used // 60}분 사용, 남은 한도 부족")
            if not dry_run:
                conn.execute("UPDATE videos SET analysis_status='deferred_quota', status_note=? "
                             "WHERE video_id=?", (r.note, v["video_id"]))
                conn.commit()
            results.append(r)
            continue
        if dry_run:
            used += dur
            spent += est
            r.note = f"예상 ${est:.2f}"
            results.append(r)
            continue
        log(f"분석 중: [{v['channel_name']}] {v['title'][:50]} ({dur // 60}분)")
        conn.execute("UPDATE videos SET analysis_status='analyzing' WHERE video_id=?", (v["video_id"],))
        conn.commit()
        try:
            model, resp = request(v, s, call, sleep)
        except QuotaExceeded as e:
            conn.execute("UPDATE videos SET analysis_status='deferred_quota', status_note=? "
                         "WHERE video_id=?", (f"429: {e}"[:300], v["video_id"]))
            conn.commit()
            r.status, r.note = "deferred_quota", f"Gemini 429 한도 초과, 오늘은 중단: {e}"
            results.append(r)
            break
        except GeminiUnavailable as e:
            conn.execute("UPDATE videos SET analysis_status='pending', status_note=? WHERE video_id=?",
                         (f"unavailable: {e}"[:300], v["video_id"]))
            conn.commit()
            r.status, r.note = "pending", f"Gemini 응답 없음, 중단: {e}"
            results.append(r)
            break
        except ValueError as e:
            conn.execute("UPDATE videos SET analysis_status='failed', status_note=? WHERE video_id=?",
                         (str(e)[:300], v["video_id"]))
            conn.commit()
            r.status, r.note = "failed", str(e)
            results.append(r)
            continue
        # 성공한 요청은 결과 해석과 무관하게 한도에 반영
        r.model = resp.get("modelVersion") or model
        cost = cost_usd(s, r.model, day, resp.get("usageMetadata", {}))
        add_usage(conn, ukey, dur, cost)
        used += dur
        spent += cost
        r.cost = cost
        try:
            data = parse_response(resp)
            r.counts = store(conn, v, r.model, data, resp)
            conn.execute("UPDATE videos SET analysis_status='done', status_note=NULL WHERE video_id=?",
                         (v["video_id"],))
            r.status = "done"
        except (KeyError, IndexError, ValueError, TypeError) as e:
            conn.rollback()
            add_usage(conn, ukey, dur, cost)  # rollback으로 지워진 사용량 다시 기록
            conn.execute("UPDATE videos SET analysis_status='failed', status_note=? WHERE video_id=?",
                         (f"응답 해석 실패: {e}"[:300], v["video_id"]))
            r.status, r.note = "failed", f"응답 해석 실패: {e}"
        conn.commit()
        results.append(r)
    return results
