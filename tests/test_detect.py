import unittest

from tracker import db, detect

SYUKA = "UCsJ6RuBiTVWRX156FVbeaGg"
SBS = "UCkinYTS9IHqOEwR1Sze2JTw"


def item(vid, title, dur="PT20M", live="none", w=640, h=360, privacy="public", pub="2026-12-01T00:00:00Z"):
    return {"id": vid, "snippet": {"title": title, "description": "", "publishedAt": pub,
                                   "liveBroadcastContent": live},
            "contentDetails": {"duration": dur}, "status": {"privacyStatus": privacy},
            "player": {"embedWidth": str(w), "embedHeight": str(h)}}


class FakeAPI:
    def __init__(self, items, page_size=50):
        self.items, self.page_size, self.calls = items, page_size, []

    def __call__(self, endpoint, params):
        self.calls.append(endpoint)
        if endpoint == "playlistItems":
            start = int(params.get("pageToken", 0))
            chunk = self.items[start:start + self.page_size]
            out = {"items": [{"contentDetails": {"videoId": i["id"]}} for i in chunk]}
            if start + self.page_size < len(self.items):
                out["nextPageToken"] = str(start + self.page_size)
            return out
        ids = params["id"].split(",")
        return {"items": [i for i in self.items if i["id"] in ids]}


class DetectTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        db.init_schema(self.conn)
        db.seed_channels(self.conn)
        self.s = detect.Settings(initial_per_channel=2)

    def ch(self, cid):
        return self.conn.execute("SELECT * FROM channels WHERE channel_id=?", (cid,)).fetchone()

    def statuses(self):
        return {r[0]: (r[1], r[2]) for r in self.conn.execute(
            "SELECT video_id, analysis_status, status_note FROM videos")}

    def test_parse_duration(self):
        self.assertEqual(detect.parse_duration("PT1H2M3S"), 3723)
        self.assertEqual(detect.parse_duration("P1DT1S"), 86401)
        self.assertEqual(detect.parse_duration("PT45S"), 45)
        self.assertEqual(detect.parse_duration("P0D"), 0)
        self.assertIsNone(detect.parse_duration(None))

    def test_classification(self):
        api = FakeAPI([
            item("live1", "라이브", dur="P0D", live="live"),
            item("up1", "예정", dur="P0D", live="upcoming"),
            item("sh1", "세로 쇼츠", dur="PT45S", w=203, h=360),
            item("sh2", "태그 쇼츠 #Shorts", dur="PT2M"),
            item("clip", "가로 짧은 영상", dur="PT50S"),
            item("long", "12시간 다시보기", dur="PT12H"),
            item("priv", "일부공개", privacy="unlisted"),
            item("vert_long", "세로지만 10분", dur="PT10M", w=203, h=360),
        ])
        self.s.initial_per_channel = 99
        r = detect.detect_channel(self.conn, self.ch(SYUKA), self.s, api)
        self.assertEqual({v.video_id for v in r.waiting}, {"live1", "up1"})
        self.assertEqual(self.statuses(), {
            "sh1": ("skipped_filter", "shorts"), "sh2": ("skipped_filter", "shorts"),
            "clip": ("pending", None), "long": ("skipped_filter", "too_long"),
            "priv": ("skipped_private", "unlisted"), "vert_long": ("pending", None)})

    def test_title_filter_only_on_sbs(self):
        items = [item("a", "코스피 급락"), item("b", "날씨 소식"), item("c", "환율 상승")]
        detect.detect_channel(self.conn, self.ch(SBS), self.s, FakeAPI(items))
        st = self.statuses()
        self.assertEqual(st["b"], ("skipped_filter", "title_filter"))
        self.assertEqual((st["a"][0], st["c"][0]), ("pending", "pending"))

    def test_first_run_limit_then_incremental(self):
        items = [item(f"v{i}", f"영상{i}") for i in range(10)]
        items.insert(1, item("s", "쇼츠", dur="PT30S", w=1, h=2))
        r = detect.detect_channel(self.conn, self.ch(SYUKA), self.s, FakeAPI(items))
        self.assertTrue(r.first_run)
        self.assertEqual([v.video_id for v in r.inserted], ["v0", "s", "v1"])
        # 새 영상 2개가 위에 올라온 뒤 다시 실행: 새 것만 추가, 아는 영상에서 멈춤
        api = FakeAPI([item("n1", "새1"), item("n2", "새2")] + items)
        r = detect.detect_channel(self.conn, self.ch(SYUKA), self.s, api)
        self.assertFalse(r.first_run)
        self.assertEqual([v.video_id for v in r.inserted], ["n1", "n2"])
        self.assertEqual(api.calls, ["playlistItems", "videos"])

    def test_no_new_videos_costs_one_unit(self):
        items = [item("v0", "a"), item("v1", "b")]
        detect.detect_channel(self.conn, self.ch(SYUKA), self.s, FakeAPI(items))
        api = FakeAPI(items)
        r = detect.detect_channel(self.conn, self.ch(SYUKA), self.s, api)
        self.assertEqual((r.inserted, api.calls), ([], ["playlistItems"]))

    def test_page_cap_and_dry_run(self):
        items = [item(f"v{i}", "x") for i in range(30)]
        self.conn.execute("INSERT INTO videos(video_id, channel_id, published_at, title) "
                          "VALUES ('old', ?, '2020-01-01', 'old')", (SYUKA,))
        s = detect.Settings(max_pages=2)
        r = detect.detect_channel(self.conn, self.ch(SYUKA), s, FakeAPI(items, page_size=10),
                                  dry_run=True)
        self.assertTrue(r.hit_page_cap)
        self.assertEqual(len(r.inserted), 20)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
