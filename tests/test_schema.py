import sqlite3
import unittest

from tracker import db


class SchemaTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        db.init_schema(self.conn)
        db.seed_channels(self.conn)
        self.conn.execute(
            "INSERT INTO videos(video_id, channel_id, published_at, title) VALUES "
            "('v1','UCsJ6RuBiTVWRX156FVbeaGg','2026-12-01T00:00:00Z','테스트')"
        )

    def test_seven_channels(self):
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0], 7)
        filtered = {r[0] for r in self.conn.execute(
            "SELECT handle FROM channels WHERE title_filter_enabled=1")}
        self.assertEqual(filtered, {"@SBSBiz2021", "@sbsnews8"})

    def _pred(self, **kw):
        base = dict(video_id="v1", channel_id="UCsJ6RuBiTVWRX156FVbeaGg", subject="코스피",
                    metric="종가", direction="above", target_value=3000, made_at="2026-12-01",
                    deadline="2027-06-30", resolution_criteria="2027-06-30 종가 3000 이상")
        base.update(kw)
        cols = ",".join(base)
        self.conn.execute(f"INSERT INTO predictions({cols}) VALUES ({','.join('?'*len(base))})",
                          list(base.values()))

    def test_prediction_requires_deadline_and_criteria(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self._pred(deadline=None)
        with self.assertRaises(sqlite3.IntegrityError):
            self._pred(resolution_criteria=None)
        with self.assertRaises(sqlite3.IntegrityError):
            self._pred(direction="above", target_value=None)
        with self.assertRaises(sqlite3.IntegrityError):
            self._pred(direction="between", target_value=None)

    def test_hit_rate_view(self):
        self._pred()
        self._pred()
        self.conn.execute("INSERT INTO outcomes(prediction_id, actual_value, verdict) VALUES (1, 3100, 'hit')")
        self.conn.execute("INSERT INTO outcomes(prediction_id, actual_value, verdict) VALUES (2, 2900, 'miss')")
        row = self.conn.execute(
            "SELECT * FROM channel_hit_rate WHERE channel_id='UCsJ6RuBiTVWRX156FVbeaGg'").fetchone()
        self.assertEqual((row["predictions"], row["hits"], row["misses"], row["hit_rate"]), (2, 1, 1, 0.5))

    def test_title_filter(self):
        kw = self.conn.execute(
            "SELECT title_keywords FROM channels WHERE handle='@sbsnews8'").fetchone()[0]
        self.assertTrue(db.title_passes_filter("美 기준금리 동결", True, kw))
        self.assertFalse(db.title_passes_filter("주말 날씨 맑음", True, kw))
        self.assertTrue(db.title_passes_filter("아무 제목", False, None))


if __name__ == "__main__":
    unittest.main()
