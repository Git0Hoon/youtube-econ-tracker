"""SQLite 연결과 스키마 초기화."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "tracker.db"
SCHEMA = Path(__file__).with_name("schema.sql")
CHANNELS_CONFIG = ROOT / "config" / "channels.json"


def connect(path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """기존 DB에 새 열 추가 (CREATE TABLE IF NOT EXISTS는 열을 추가하지 않음)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(predictions)")}
    if cols and "condition_text" not in cols:  # v2
        conn.execute("ALTER TABLE predictions ADD COLUMN condition_text TEXT")
        conn.commit()
    cols = {r[1] for r in conn.execute("PRAGMA table_info(gemini_usage)")}
    if cols and "cost_usd" not in cols:  # v4
        conn.execute("ALTER TABLE gemini_usage ADD COLUMN cost_usd REAL NOT NULL DEFAULT 0")
        conn.commit()


def init_schema(conn: sqlite3.Connection) -> None:
    _migrate(conn)
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))


def seed_channels(conn: sqlite3.Connection, config_path: Path = CHANNELS_CONFIG) -> int:
    """config/channels.json 내용을 channels 테이블에 반영 (stance_note는 보존)."""
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    keywords = json.dumps(cfg["default_econ_keywords"], ensure_ascii=False)
    n = 0
    for ch in cfg["channels"]:
        cid = ch["channel_id"]
        conn.execute(
            """
            INSERT INTO channels (channel_id, handle, name, uploads_playlist_id,
                                  title_filter_enabled, title_keywords)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET
                handle = excluded.handle,
                name = excluded.name,
                uploads_playlist_id = excluded.uploads_playlist_id,
                title_filter_enabled = excluded.title_filter_enabled,
                title_keywords = excluded.title_keywords
            """,
            (
                cid,
                ch["handle"],
                ch["name"],
                "UU" + cid[2:],
                1 if ch.get("title_filter") else 0,
                keywords if ch.get("title_filter") else None,
            ),
        )
        n += 1
    conn.commit()
    return n


def title_passes_filter(title: str, filter_enabled: bool, keywords_json: str | None) -> bool:
    """제목 필터가 켜진 채널이면 경제 키워드가 하나라도 들어 있어야 통과."""
    if not filter_enabled:
        return True
    keywords = json.loads(keywords_json or "[]")
    low = title.lower()
    return any(k.lower() in low for k in keywords)
