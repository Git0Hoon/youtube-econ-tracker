"""새 영상 감지: 채널 업로드 재생목록(UU...)을 YouTube Data API로 조회해 DB에 없는 영상을 추가.

분류 규칙
- 라이브 예정/진행 중(liveBroadcastContent = upcoming/live), 길이가 아직 없는 영상(처리 중)
  → DB에 넣지 않는다. 다음 실행 때 끝난 영상으로 다시 잡힌다.
- 쇼츠 → skipped_filter / note 'shorts'
  API에 쇼츠 표시가 없으므로, 길이 shorts_max_seconds(180초) 이하이면서
  세로 화면(embed 높이 > 너비)이거나 제목·설명에 #shorts가 있으면 쇼츠로 본다.
  (7개 채널 최근 50개씩을 YouTube 쇼츠 재생목록과 대조해 일치 확인, 2026-12-05)
- 제목 필터 채널(SBS 두 곳)에서 경제 키워드 없음 → skipped_filter / note 'title_filter'
- 길이 max_duration_seconds(3시간) 초과 → skipped_filter / note 'too_long'
  (SBS 12시간 실시간 라이브 다시보기 등. Gemini 무료 한도 하루 8시간을 넘김)
- 공개가 아님 → skipped_private
- 나머지 → pending (3단계 Gemini 분석 대상)

쿼터: 채널당 실행 1회에 playlistItems 1 + videos 1 = 2 units (새 영상이 50개 이하일 때).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

from . import db

API = "https://www.googleapis.com/youtube/v3/"
Fetch = Callable[[str, dict], dict]


def http_fetch(endpoint: str, params: dict) -> dict:
    key = os.environ.get("YOUTUBE_API_KEY")
    if not key:
        raise RuntimeError("YOUTUBE_API_KEY 환경변수가 없습니다.")
    q = urllib.parse.urlencode({**params, "key": key})
    with urllib.request.urlopen(f"{API}{endpoint}?{q}", timeout=30) as r:
        return json.load(r)


_DUR = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?")


def parse_duration(s: str | None) -> int | None:
    m = _DUR.fullmatch(s or "")
    if not m or not any(m.groups()):
        return None
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + se


@dataclass
class Settings:
    initial_per_channel: int = 3
    shorts_max_seconds: int = 180
    max_duration_seconds: int = 10800
    max_pages: int = 4

    @classmethod
    def from_config(cls, path=db.CHANNELS_CONFIG) -> "Settings":
        cfg = json.loads(path.read_text(encoding="utf-8")).get("detection", {})
        return cls(**{k: v for k, v in cfg.items() if k in cls.__dataclass_fields__})


@dataclass
class Video:
    video_id: str
    published_at: str
    title: str
    duration_seconds: int | None
    privacy_status: str | None
    status: str | None          # None = 지금은 넣지 않음 (라이브/처리 중)
    note: str | None = None


def is_shorts(item: dict, duration: int | None, max_seconds: int) -> bool:
    if duration is None or duration > max_seconds:
        return False
    p = item.get("player", {})
    w, h = int(p.get("embedWidth") or 0), int(p.get("embedHeight") or 0)
    sn = item.get("snippet", {})
    text = (sn.get("title", "") + " " + sn.get("description", "")).lower()
    return (w > 0 and h > w) or "#shorts" in text


def classify(item: dict, channel: sqlite3.Row, s: Settings) -> Video:
    sn = item["snippet"]
    dur = parse_duration(item.get("contentDetails", {}).get("duration"))
    privacy = item.get("status", {}).get("privacyStatus")
    v = Video(item["id"], sn["publishedAt"], sn["title"], dur, privacy, "pending")
    live = sn.get("liveBroadcastContent", "none")
    if live in ("live", "upcoming"):
        v.status, v.note = None, live
    elif not dur:
        v.status, v.note = None, "processing"
    elif privacy != "public":
        v.status, v.note = "skipped_private", privacy
    elif is_shorts(item, dur, s.shorts_max_seconds):
        v.status, v.note = "skipped_filter", "shorts"
    elif not db.title_passes_filter(sn["title"], bool(channel["title_filter_enabled"]),
                                    channel["title_keywords"]):
        v.status, v.note = "skipped_filter", "title_filter"
    elif dur > s.max_duration_seconds:
        v.status, v.note = "skipped_filter", "too_long"
    return v


@dataclass
class ChannelResult:
    handle: str
    first_run: bool
    inserted: list[Video] = field(default_factory=list)
    waiting: list[Video] = field(default_factory=list)   # 라이브/처리 중
    hit_page_cap: bool = False
    api_units: int = 0


def detect_channel(conn: sqlite3.Connection, channel: sqlite3.Row, s: Settings,
                   fetch: Fetch = http_fetch, dry_run: bool = False) -> ChannelResult:
    cid = channel["channel_id"]
    known = {r[0] for r in conn.execute("SELECT video_id FROM videos WHERE channel_id=?", (cid,))}
    res = ChannelResult(channel["handle"], first_run=not known)
    page_token, pages, done = None, 0, False
    pending_kept = 0
    while not done:
        if pages >= s.max_pages:
            res.hit_page_cap = True
            break
        params = {"part": "contentDetails", "playlistId": channel["uploads_playlist_id"],
                  "maxResults": 50}
        if page_token:
            params["pageToken"] = page_token
        pl = fetch("playlistItems", params)
        pages += 1
        res.api_units += 1
        ids = [i["contentDetails"]["videoId"] for i in pl.get("items", [])]
        new_ids = []
        for vid in ids:
            if vid in known:
                done = True          # 업로드 목록은 최신순: 아는 영상부터는 이미 처리됨
                break
            new_ids.append(vid)
        if new_ids:
            vs = fetch("videos", {"part": "snippet,contentDetails,status,player",
                                  "id": ",".join(new_ids), "maxHeight": 360})
            res.api_units += 1
            by_id = {it["id"]: it for it in vs.get("items", [])}
            for vid in new_ids:
                if vid not in by_id:  # 삭제/비공개로 상세가 안 나오는 경우
                    continue
                v = classify(by_id[vid], channel, s)
                if v.status is None:
                    res.waiting.append(v)
                    continue
                res.inserted.append(v)
                if v.status == "pending":
                    pending_kept += 1
                if res.first_run and pending_kept >= s.initial_per_channel:
                    done = True      # 첫 실행은 최근 분석 대상 N개까지만 채움
                    break
        page_token = pl.get("nextPageToken")
        if not page_token:
            break
    if not dry_run:
        conn.executemany(
            """INSERT OR IGNORE INTO videos(video_id, channel_id, published_at, title,
                   duration_seconds, privacy_status, analysis_status, status_note)
               VALUES (?,?,?,?,?,?,?,?)""",
            [(v.video_id, cid, v.published_at, v.title, v.duration_seconds,
              v.privacy_status, v.status, v.note) for v in res.inserted])
        conn.commit()
    return res


def detect_all(conn: sqlite3.Connection, s: Settings | None = None, fetch: Fetch = http_fetch,
               dry_run: bool = False, handles: list[str] | None = None) -> list[ChannelResult]:
    s = s or Settings.from_config()
    rows = conn.execute("SELECT * FROM channels WHERE active=1 ORDER BY handle").fetchall()
    if handles:
        rows = [r for r in rows if r["handle"] in handles]
    return [detect_channel(conn, r, s, fetch, dry_run) for r in rows]
