import json
import unittest
from datetime import datetime

from tracker import analyze, db

CH = ["UCsJ6RuBiTVWRX156FVbeaGg", "UCaJdckl6MBdDPDf75Ec_bJA", "UC9OdxrtKsOxQCXpjNmaRMsw"]
NOW = datetime.fromisoformat("2026-12-05T12:00:00+00:00")


def payload(**over):
    d = {
        "summary": "요약", "topics": ["반도체"], "speakers": ["A"], "promotional": False,
        "promotional_note": "",
        "claims": [{"timestamp_sec": 10, "speaker": "A", "claim": "코스피가 오른다", "kind": "prediction",
                    "evidence": "수출 증가", "evidence_rating": "moderate", "evidence_note": "",
                    "checkable": True}],
        "tickers": [{"symbol": "KOSPI", "market": "index", "name": "코스피", "asset_type": "index",
                     "context": "전망", "speaker_tone": "positive"}],
        "predictions": [
            {"claim_index": 0, "speaker": "A", "subject": "코스피", "ticker_symbol": "KOSPI",
             "metric": "종가", "direction": "above", "target_value": 6000, "target_low": None,
             "target_high": None, "unit": "포인트", "baseline_value": 5200, "deadline": "2026-12-31",
             "deadline_inferred": False, "confidence": "high",
             "resolution_criteria": "12/31 종가 6000 이상", "quote": "6000 간다",
             "condition": "5500 돌파 시"},
            # 목표값 없는 above → 스키마 CHECK 위반으로 버려져야 함
            {"claim_index": None, "speaker": "A", "subject": "환율", "ticker_symbol": None,
             "metric": "종가", "direction": "above", "target_value": None, "target_low": None,
             "target_high": None, "unit": None, "baseline_value": None, "deadline": "2027-01-31",
             "deadline_inferred": True, "confidence": "low", "resolution_criteria": "x", "quote": ""},
        ],
    }
    d.update(over)
    return d


def ok(data):
    return 200, {"modelVersion": "gemini-test",
                 "candidates": [{"content": {"parts": [{"text": json.dumps(data, ensure_ascii=False)}]}}]}


class FakeGemini:
    def __init__(self, responses=None):
        self.responses, self.calls = list(responses or []), []

    def __call__(self, model, body):
        self.calls.append((model, body["contents"][0]["parts"][1]["file_data"]["file_uri"]))
        return self.responses.pop(0) if self.responses else ok(payload())


class AnalyzeTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        db.init_schema(self.conn)
        db.seed_channels(self.conn)
        self.s = analyze.Settings(daily_video_seconds=3600, retry_wait_seconds=0, max_age_hours=None)

    def add(self, vid, ch, pub, dur=600, status="pending"):
        self.conn.execute(
            "INSERT INTO videos(video_id, channel_id, published_at, title, duration_seconds, "
            "privacy_status, analysis_status) VALUES (?,?,?,?,?,'public',?)",
            (vid, ch, pub, vid, dur, status))

    def run_(self, call, **kw):
        return analyze.run(self.conn, self.s, call, now=NOW, sleep=lambda *_: None, log=lambda *_: None, **kw)

    def test_round_robin_newest_first(self):
        for i in range(3):
            self.add(f"a{i}", CH[0], f"2026-12-0{i + 1}T00:00:00Z")
        self.add("b0", CH[1], "2026-12-01T00:00:00Z")
        self.add("c0", CH[2], "2026-12-01T00:00:00Z")
        order = [r["video_id"] for r in analyze.queue(self.conn)]
        self.assertEqual(order[:3], sorted(["a2", "b0", "c0"], key=order.index))
        self.assertEqual(order[3:], ["a1", "a0"])

    def test_channel_analyzed_recently_goes_last(self):
        self.add("old", CH[0], "2026-11-01T00:00:00Z", status="done")
        self.conn.execute("INSERT INTO analyses(video_id, model, prompt_version, raw_response) "
                          "VALUES ('old','m','v1','{}')")
        self.add("a", CH[0], "2026-12-03T00:00:00Z")
        self.add("b", CH[1], "2026-12-01T00:00:00Z")
        self.assertEqual([r["video_id"] for r in analyze.queue(self.conn)], ["b", "a"])

    def test_store_and_usage(self):
        self.add("v1", CH[0], "2026-12-04T00:00:00Z")
        res = self.run_(FakeGemini())
        self.assertEqual(res[0].status, "done")
        self.assertEqual(res[0].counts["predictions"], 1)
        self.assertEqual(res[0].counts["dropped_predictions"], 1)
        p = self.conn.execute("SELECT * FROM predictions").fetchone()
        self.assertEqual((p["deadline"], p["made_at"], p["direction"]), ("2026-12-31", "2026-12-04", "above"))
        self.assertEqual(p["condition_text"], "5500 돌파 시")
        self.assertIsNotNone(p["ticker_id"])
        self.assertIsNotNone(p["claim_id"])
        self.assertEqual(self.conn.execute("SELECT market FROM tickers").fetchone()[0], "INDEX")
        self.assertEqual(analyze.used_seconds(self.conn, "2026-12-05"), 600)
        st = self.conn.execute("SELECT analysis_status FROM videos").fetchone()[0]
        self.assertEqual(st, "done")

    def test_quota_defers_when_not_fitting(self):
        self.add("big", CH[0], "2026-12-04T00:00:00Z", dur=3000)
        self.add("big2", CH[1], "2026-12-04T00:00:00Z", dur=3000)
        self.add("small", CH[2], "2026-12-03T00:00:00Z", dur=500)
        res = {r.video_id: r.status for r in self.run_(FakeGemini())}
        self.assertEqual(sorted(res.values()), ["deferred_quota", "done", "done"])
        self.assertLessEqual(analyze.used_seconds(self.conn, "2026-12-05"), 3600)

    def test_429_persistent_stops(self):
        self.add("a", CH[0], "2026-12-04T00:00:00Z")
        self.add("b", CH[1], "2026-12-04T00:00:00Z")
        q = (429, {"error": {"message": "quota"}})
        fake = FakeGemini([q] * (self.s.rate_limit_retries + 1))
        res = self.run_(fake)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].status, "deferred_quota")
        self.assertEqual(len(fake.calls), self.s.rate_limit_retries + 1)
        self.assertEqual(analyze.used_seconds(self.conn, "2026-12-05"), 0)

    def test_429_rate_limit_retries_then_succeeds(self):
        self.add("a", CH[0], "2026-12-04T00:00:00Z")
        waits = []
        fake = FakeGemini([(429, {"error": {"message": "rpm"}})] * 2)
        res = analyze.run(self.conn, self.s, fake, now=NOW, sleep=waits.append, log=lambda *_: None)
        self.assertEqual(res[0].status, "done")
        self.assertEqual(waits, [30, 60])

    def priced(self, **kw):
        return analyze.Settings(retry_wait_seconds=0, prices={
            "gemini-3.8-flash": [{"from": "2026-01-01", "input": 0.75, "output": 3.75},
                                 {"from": "2027-01-01", "input": 1.5, "output": 7.5}]}, **kw)

    def test_price_by_date(self):
        s = self.priced()
        u = {"promptTokenCount": 1_000_000, "candidatesTokenCount": 500_000, "thoughtsTokenCount": 500_000}
        self.assertAlmostEqual(analyze.cost_usd(s, "gemini-3.8-flash", "2026-12-31", u), 4.5)
        self.assertAlmostEqual(analyze.cost_usd(s, "gemini-3.8-flash-001", "2027-01-01", u), 9.0)
        # 모르는 모델은 가장 비싼 단가로
        self.assertAlmostEqual(analyze.cost_usd(s, "other", "2027-01-02", u), 9.0)

    def test_cost_recorded_and_budget_defers(self):
        s = self.priced(daily_budget_usd=0.5)
        self.s = s
        for i, c in enumerate(CH):
            self.add(f"v{i}", c, "2026-12-04T00:00:00Z", dur=3600)  # 1시간 ≈ $0.27
        def call(model, body):
            st, r = ok(payload())
            r["usageMetadata"] = {"promptTokenCount": 330_000, "candidatesTokenCount": 3000}
            return st, r
        res = self.run_(call)
        self.assertEqual([r.status for r in res], ["done", "deferred_quota", "deferred_quota"])
        self.assertAlmostEqual(analyze.used_cost(self.conn, "2026-12-05"), 0.25875)
        # 일괄 처리용 금액 지정: 그날 상한과 별개
        res = self.run_(call, budget_usd=1.0)
        self.assertEqual([r.status for r in res], ["done", "done"])

    def test_priority_tiers_before_round_robin(self):
        self.s.channel_priority = {CH[1]: 1, CH[2]: 2}
        self.add("c0", CH[2], "2026-12-05T00:00:00Z")
        self.add("b0", CH[1], "2026-12-05T00:00:00Z")
        self.add("a0", CH[0], "2026-12-01T00:00:00Z")
        self.add("a1", CH[0], "2026-12-02T00:00:00Z")
        self.add("b1", CH[1], "2026-12-04T00:00:00Z")
        order = [r["video_id"] for r in analyze.queue(self.conn, None, self.s.channel_priority)]
        self.assertEqual(order, ["a1", "a0", "b0", "b1", "c0"])

    def test_paid_key_usage_counted_separately(self):
        self.add("a", CH[0], "2026-12-04T00:00:00Z")
        self.s.api_key_env = "GEMINI_API_KEY"
        self.run_(FakeGemini())
        self.assertEqual(analyze.used_seconds(self.conn, "2026-12-05"), 0)
        self.assertEqual(analyze.used_seconds(self.conn, "2026-12-05/GEMINI_API_KEY"), 600)

    def test_default_uses_free_key_env(self):
        s = analyze.Settings.from_config()
        self.assertEqual((s.api_key_env, s.daily_video_seconds), ("GEMINI_FREE_API_KEY", 28800))

    def test_stale_pending_is_skipped(self):
        self.s.max_age_hours = 36
        self.add("old", CH[0], "2026-12-03T23:00:00Z")   # NOW(12/5 12:00Z)보다 37시간 전
        self.add("new", CH[1], "2026-12-04T13:00:00Z")
        res = self.run_(FakeGemini())
        self.assertEqual([r.video_id for r in res], ["new"])
        st = self.conn.execute("SELECT analysis_status, status_note FROM videos WHERE video_id='old'").fetchone()
        self.assertEqual(tuple(st), ("skipped_filter", "stale"))

    def test_stuck_analyzing_is_retried(self):
        self.add("a", CH[0], "2026-12-04T00:00:00Z", status="analyzing")
        self.assertEqual(self.run_(FakeGemini())[0].status, "done")

    def test_migration_adds_cost_column(self):
        conn = db.connect(":memory:")
        conn.executescript(db.SCHEMA.read_text(encoding="utf-8").replace(
            ",\n    cost_usd       REAL NOT NULL DEFAULT 0                -- v4: 유료 등급 추정 비용(달러)", ""))
        self.assertNotIn("cost_usd", {r[1] for r in conn.execute("PRAGMA table_info(gemini_usage)")})
        db.init_schema(conn)
        self.assertIn("cost_usd", {r[1] for r in conn.execute("PRAGMA table_info(gemini_usage)")})

    def test_503_falls_back_to_next_model(self):
        self.add("a", CH[0], "2026-12-04T00:00:00Z")
        busy = (503, {"error": {"message": "busy"}})
        fake = FakeGemini([busy, busy, ok(payload())])
        res = self.run_(fake)
        self.assertEqual(res[0].status, "done")
        self.assertEqual([c[0] for c in fake.calls], [self.s.model] * 2 + [self.s.fallback_models[0]])

    def test_bad_request_marks_failed_and_continues(self):
        self.add("a", CH[0], "2026-12-04T00:00:00Z")
        self.add("b", CH[1], "2026-12-04T00:00:00Z")
        res = self.run_(FakeGemini([(400, {"error": {"message": "bad video"}})]))
        self.assertEqual(sorted(r.status for r in res), ["done", "failed"])

    def test_dry_run_and_limit(self):
        for i, c in enumerate(CH):
            self.add(f"v{i}", c, "2026-12-04T00:00:00Z")
        fake = FakeGemini()
        res = self.run_(fake, dry_run=True, limit=2)
        self.assertEqual([r.status for r in res], ["planned", "planned"])
        self.assertEqual(fake.calls, [])

    def test_migration_adds_condition_column(self):
        conn = db.connect(":memory:")
        v1 = "\n".join(l for l in db.SCHEMA.read_text(encoding="utf-8").splitlines()
                       if "condition_text" not in l)
        conn.executescript(v1)  # v1 DB 흉내
        db.init_schema(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(predictions)")}
        self.assertIn("condition_text", cols)

    def test_usage_date_is_pacific(self):
        self.assertEqual(analyze.usage_date(datetime.fromisoformat("2026-12-05T07:00:00+00:00")),
                         "2026-12-04")


if __name__ == "__main__":
    unittest.main()
