import unittest

from tracker import db, report

CH = "UCsJ6RuBiTVWRX156FVbeaGg"


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.conn = c = db.connect(":memory:")
        db.init_schema(c)
        db.seed_channels(c)
        for vid, at in (("v1", "2026-12-05 07:00:00"), ("v2", "2026-12-06 07:00:00")):
            c.execute("INSERT INTO videos(video_id, channel_id, published_at, title, duration_seconds, "
                      "analysis_status) VALUES (?,?,?,?,600,'done')", (vid, CH, "2026-12-04T00:00:00Z", vid))
            aid = c.execute("INSERT INTO analyses(video_id, model, prompt_version, summary, raw_response, "
                            "analyzed_at) VALUES (?,?,?,?,?,?)", (vid, "m", "v2", "요약", "{}", at)).lastrowid
            c.execute("INSERT INTO claims(analysis_id, video_id, timestamp_sec, claim_text, evidence_rating, "
                      "factcheck_note) VALUES (?,?,65,'코스피 5% 하락 | 마감','strong','확인 필요')", (aid, vid))
            c.execute("INSERT OR IGNORE INTO tickers(symbol, market, name, asset_type) "
                      "VALUES ('KOSPI','INDEX','코스피','index')")
            tid = c.execute("SELECT ticker_id FROM tickers WHERE symbol='KOSPI'").fetchone()[0]
            c.execute("INSERT INTO video_tickers(video_id, ticker_id, analysis_id, context, speaker_tone) "
                      "VALUES (?,?,?,?,?)", (vid, tid, aid, "급락", "negative"))
        c.commit()

    def test_apply_factchecks(self):
        n = report.apply_factchecks(self.conn, [{"claim_id": 1, "status": "true", "note": "확인",
                                                 "sources": ["https://example.com"]}])
        self.assertEqual(n, 1)
        with self.assertRaises(ValueError):
            report.apply_factchecks(self.conn, [{"claim_id": 1, "status": "wrong"}])

    def test_collect_and_cutoff(self):
        report.apply_factchecks(self.conn, [{"claim_id": 1, "status": "mixed", "note": "n", "sources": []}])
        d = report.collect(self.conn, "2026-12-05", since=None)
        self.assertEqual(len(d.videos), 2)
        self.assertEqual((len(d.checked), d.unchecked_count), (1, 1))
        self.assertEqual(d.tickers[0]["name"], "코스피")  # 2개 영상 공통
        # 첫 리포트를 v1까지로 기록하면 다음 리포트는 v2만
        d1 = report.collect(self.conn, "2026-12-05", since="2026-01-01 00:00:00")
        d1.cutoff_at = "2026-12-05 07:00:00"
        report.record(self.conn, d1, "reports/2026-12-05.md")
        d2 = report.collect(self.conn, "2026-12-06")
        self.assertEqual([v["video_id"] for v in d2.videos], ["v2"])

    def test_render(self):
        report.apply_factchecks(self.conn, [
            {"claim_id": 1, "status": "mixed", "note": "수치 틀림", "sources": ["https://s.x/1"]},
            {"claim_id": 2, "status": "true", "note": "맞음", "sources": []}])
        d = report.collect(self.conn, "2026-12-05")
        md = report.render_markdown(d, "## 한눈에 보기\n\n- 요점")
        self.assertIn("**일부 사실** (슈카월드)", md)   # 걸린 주장만 보여줌
        self.assertNotIn("맞음", md)
        self.assertIn("사실 1, 일부 사실 1", md)
        self.assertIn("https://youtu.be/v1", md)        # 출처 영상 목록
        self.assertIn("매수·매도 권유가 아니며", md)
        h = report.render_html(d, "## 한눈에 보기\n\n- **요점** [링크](https://a.b/c)\n\n| 섹터 | 분위기 |\n|---|---|\n| 반도체 | 긍정 |")
        self.assertIn("<h3>반도체</h3><span class='grade a'>긍정</span>", h)  # 표 → 섹터 카드
        self.assertIn("<a href='#fc'>팩트체크</a>", h)
        self.assertIn("<strong>요점</strong>", h)
        self.assertIn("href=\"https://a.b/c\"", h)
        self.assertTrue(h.startswith("<!DOCTYPE html>"))
        h2 = report.render_html(d, "## 한 줄 결론\n\n코스피는 관망. 반도체가 중심입니다.\n\n"
                                   "## 방향을 가를 일정\n\n- **12/10** FOMC 결과\n\n"
                                   "## 내 보유 종목\n\n### SMH\n\n- 채널 긍정 2편")
        self.assertIn("<h1>코스피는 관망.</h1><p class='lead'>반도체가 중심입니다.</p>", h2)
        self.assertIn("<table class='cal'><tbody><tr><td>12/10</td><td>FOMC 결과</td>", h2)
        self.assertIn("<div class='hd'><h3>SMH</h3></div>", h2)
        self.assertNotIn(">한 줄 결론<", h2)
        h3 = report.render_html(d, "## 한 줄 결론\n\n관망.\n\n## 지수 전망\n\n- 중립", "## 내 보유 종목\n\n### VOO\n\n- 언급 없음")
        self.assertLess(h3.index("내 보유 종목"), h3.index("지수 전망"))   # 결론 다음 맨 앞
        self.assertNotIn("VOO", report.render_markdown(d, "## 지수 전망"))
        self.assertIn("<div class='alert'><strong>실행일</strong> 1차</div>",
                      report.render_html(d, "", "## 우리 대응\n\n!! **실행일** 1차"))
        # 2026-12-13 구성: 영상 수는 첫 화면이 아니라 맨 끝, 비공개 절은 '@비공개' 자리에
        ed = "## 한 줄 결론\n\n반도체 우세.\n\n## 섹터 우세 순위\n\n- 1\n\n## @비공개: 투자 후보\n\n## 근거: 지수 전망\n\n- 중립\n\n## @비공개: 내 보유 종목"
        pv = "## 투자 후보\n\n### 후보\n\n- A\n\n## 우리 대응\n\n### 판단\n\n- 유지\n\n## 내 보유 종목\n\n### VOO\n\n- 없음"
        h4 = report.render_html(d, ed, pv)
        self.assertNotIn("오늘의 숫자", h4)
        self.assertLess(h4.index("우리 대응"), h4.index("섹터 우세 순위"))
        self.assertLess(h4.index("섹터 우세 순위"), h4.index("투자 후보"))
        self.assertLess(h4.index("투자 후보"), h4.index("근거: 지수 전망"))
        self.assertLess(h4.index("근거: 지수 전망"), h4.index("내 보유 종목"))
        self.assertGreater(h4.index("분석 정보"), h4.index("팩트체크에서 걸린 주장"))
        self.assertNotIn("@비공개", h4)
        md4 = report.render_markdown(d, ed)
        self.assertNotIn("@비공개", md4)
        self.assertGreater(md4.index("분석 정보"), md4.index("근거: 지수 전망"))


if __name__ == "__main__":
    unittest.main()
