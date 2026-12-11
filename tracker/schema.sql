-- youtube-econ-tracker SQLite 스키마 (v2: predictions.condition_text, v3: reports)
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_version (
    version     INTEGER PRIMARY KEY,
    applied_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 추적 채널
CREATE TABLE IF NOT EXISTS channels (
    channel_id            TEXT PRIMARY KEY,              -- UC...
    handle                TEXT NOT NULL UNIQUE,          -- @syukaworld
    name                  TEXT NOT NULL,
    uploads_playlist_id   TEXT NOT NULL,                 -- UU... (새 영상 감지용)
    stance_note           TEXT,                          -- 성향 메모 (사람이 작성)
    title_filter_enabled  INTEGER NOT NULL DEFAULT 0 CHECK (title_filter_enabled IN (0,1)),
    title_keywords        TEXT,                          -- JSON 배열, 필터 켜진 채널만 사용
    active                INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
    added_at              TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 영상
CREATE TABLE IF NOT EXISTS videos (
    video_id          TEXT PRIMARY KEY,
    channel_id        TEXT NOT NULL REFERENCES channels(channel_id),
    published_at      TEXT NOT NULL,                     -- ISO8601 UTC
    title             TEXT NOT NULL,
    duration_seconds  INTEGER,
    privacy_status    TEXT,                              -- public만 분석 (Gemini 무료 등급)
    analysis_status   TEXT NOT NULL DEFAULT 'pending'
        CHECK (analysis_status IN ('pending','skipped_filter','skipped_private',
                                   'deferred_quota','analyzing','done','failed')),
    status_note       TEXT,
    discovered_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_videos_channel_pub ON videos(channel_id, published_at);
CREATE INDEX IF NOT EXISTS idx_videos_status ON videos(analysis_status);

-- Gemini 분석 결과 (영상당 여러 번 가능: 모델/프롬프트 버전별)
CREATE TABLE IF NOT EXISTS analyses (
    analysis_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id         TEXT NOT NULL REFERENCES videos(video_id),
    model            TEXT NOT NULL,                      -- 예: gemini-2.5-flash
    prompt_version   TEXT NOT NULL,
    summary          TEXT,
    raw_response     TEXT NOT NULL,                      -- Gemini 원본 JSON
    video_seconds    INTEGER,                            -- 무료 한도 계산용
    analyzed_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_analyses_video ON analyses(video_id);

-- 주장 단위 평가
CREATE TABLE IF NOT EXISTS claims (
    claim_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    analysis_id       INTEGER NOT NULL REFERENCES analyses(analysis_id) ON DELETE CASCADE,
    video_id          TEXT NOT NULL REFERENCES videos(video_id),
    timestamp_sec     INTEGER,
    speaker           TEXT,
    claim_text        TEXT NOT NULL,
    evidence_text     TEXT,                              -- 영상에서 제시한 근거
    evidence_rating   TEXT CHECK (evidence_rating IN ('strong','moderate','weak','none')),
    factcheck_status  TEXT NOT NULL DEFAULT 'not_checked'
        CHECK (factcheck_status IN ('true','mostly_true','mixed','false','unverifiable','not_checked')),
    factcheck_note    TEXT,
    factcheck_sources TEXT                               -- JSON 배열 (URL 등)
);
CREATE INDEX IF NOT EXISTS idx_claims_video ON claims(video_id);

-- 종목/지수/자산
CREATE TABLE IF NOT EXISTS tickers (
    ticker_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol      TEXT NOT NULL,                           -- 005930, NVDA, KOSPI, USDKRW
    market      TEXT NOT NULL,                           -- KRX, NASDAQ, INDEX, FX, CRYPTO, RATE ...
    name        TEXT NOT NULL,
    asset_type  TEXT NOT NULL CHECK (asset_type IN ('stock','etf','index','fx','rate','commodity','crypto','macro','other')),
    UNIQUE (symbol, market)
);

-- 영상별 언급 종목 (언급 맥락만 기록, 추천 아님)
CREATE TABLE IF NOT EXISTS video_tickers (
    video_id       TEXT NOT NULL REFERENCES videos(video_id),
    ticker_id      INTEGER NOT NULL REFERENCES tickers(ticker_id),
    analysis_id    INTEGER REFERENCES analyses(analysis_id) ON DELETE CASCADE,
    context        TEXT,                                 -- 어떤 맥락으로 언급됐는지
    speaker_tone   TEXT CHECK (speaker_tone IN ('positive','negative','neutral','mixed')),
    PRIMARY KEY (video_id, ticker_id)
);

-- 전망: 기한과 측정 가능한 판정 기준이 반드시 있어야 함
CREATE TABLE IF NOT EXISTS predictions (
    prediction_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id             TEXT NOT NULL REFERENCES videos(video_id),
    channel_id           TEXT NOT NULL REFERENCES channels(channel_id),
    claim_id             INTEGER REFERENCES claims(claim_id) ON DELETE SET NULL,  -- 근거 주장
    ticker_id            INTEGER REFERENCES tickers(ticker_id),
    subject              TEXT NOT NULL,                  -- 대상 (예: 코스피, 미 기준금리)
    metric               TEXT NOT NULL,                  -- 측정 지표 (예: 종가, 상단금리)
    direction            TEXT NOT NULL CHECK (direction IN ('up','down','flat','above','below','between')),
    target_value         REAL,                           -- above/below 기준값
    target_low           REAL,                           -- between 하단
    target_high          REAL,                           -- between 상단
    unit                 TEXT,
    baseline_value       REAL,                           -- 발언 시점 값 (up/down 판정용)
    baseline_date        TEXT,
    made_at              TEXT NOT NULL,                  -- 발언 시점 = 영상 게시일
    deadline             TEXT NOT NULL,                  -- 판정 기한 (YYYY-MM-DD)
    deadline_inferred    INTEGER NOT NULL DEFAULT 0 CHECK (deadline_inferred IN (0,1)),  -- "연말까지" 등 추정이면 1
    confidence           TEXT CHECK (confidence IN ('high','medium','low')),  -- 화자의 확신도
    resolution_criteria  TEXT NOT NULL,                  -- 사람이 읽을 판정 기준 한 문장
    quote                TEXT,                           -- 원문 발언
    condition_text       TEXT,                           -- 조건부 전망의 전제 (예: 5만6천원 안착 시). 기한까지 조건 미충족이면 unresolvable
    CHECK (direction NOT IN ('above','below') OR target_value IS NOT NULL),
    CHECK (direction <> 'between' OR (target_low IS NOT NULL AND target_high IS NOT NULL)),
    CHECK (direction NOT IN ('up','down','flat') OR baseline_value IS NOT NULL OR target_value IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_predictions_deadline ON predictions(deadline);
CREATE INDEX IF NOT EXISTS idx_predictions_channel ON predictions(channel_id);

-- 판정 결과
CREATE TABLE IF NOT EXISTS outcomes (
    prediction_id  INTEGER PRIMARY KEY REFERENCES predictions(prediction_id) ON DELETE CASCADE,
    actual_value   REAL,
    verdict        TEXT NOT NULL CHECK (verdict IN ('hit','miss','unresolvable')),
    resolved_at    TEXT NOT NULL DEFAULT (date('now')),
    data_source    TEXT,                                 -- 실제값 출처
    note           TEXT
);

-- Gemini 무료 등급 일일 사용량 (영상 8시간/일)
CREATE TABLE IF NOT EXISTS gemini_usage (
    usage_date     TEXT PRIMARY KEY,                     -- YYYY-MM-DD (Pacific 기준 리셋), 무료 키 외에는 'YYYY-MM-DD/키이름'
    video_seconds  INTEGER NOT NULL DEFAULT 0,
    requests       INTEGER NOT NULL DEFAULT 0,
    cost_usd       REAL NOT NULL DEFAULT 0                -- v4: 유료 등급 추정 비용(달러)
);

-- 발행한 리포트 (다음 리포트는 cutoff_at 이후 분석분만 다룸)
CREATE TABLE IF NOT EXISTS reports (
    report_date    TEXT PRIMARY KEY,                     -- YYYY-MM-DD (한국 시간)
    cutoff_at      TEXT NOT NULL,                        -- 포함한 분석의 마지막 analyzed_at
    video_count    INTEGER NOT NULL,
    path           TEXT NOT NULL,                        -- reports/YYYY-MM-DD.md
    generated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 채널별 적중률 뷰
CREATE VIEW IF NOT EXISTS channel_hit_rate AS
SELECT c.channel_id, c.name,
       COUNT(p.prediction_id)                                        AS predictions,
       SUM(o.verdict = 'hit')                                        AS hits,
       SUM(o.verdict = 'miss')                                       AS misses,
       SUM(o.verdict = 'unresolvable')                               AS unresolvable,
       SUM(o.prediction_id IS NULL AND p.prediction_id IS NOT NULL)  AS pending,
       ROUND(1.0 * SUM(o.verdict = 'hit') / NULLIF(SUM(o.verdict IN ('hit','miss')), 0), 3) AS hit_rate
FROM channels c
LEFT JOIN predictions p ON p.channel_id = c.channel_id
LEFT JOIN outcomes o    ON o.prediction_id = p.prediction_id
GROUP BY c.channel_id;

INSERT OR IGNORE INTO schema_version(version) VALUES (1);
INSERT OR IGNORE INTO schema_version(version) VALUES (2);
INSERT OR IGNORE INTO schema_version(version) VALUES (3);
INSERT OR IGNORE INTO schema_version(version) VALUES (4);
