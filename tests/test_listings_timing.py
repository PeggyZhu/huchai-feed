import unittest
from datetime import date, datetime, timezone

from huchai.listings_timing import episode, match


class TimingTests(unittest.TestCase):
    def test_calendar_and_review(self):
        first = date(2026, 12, 15)
        def note(day):
            return dict(id=str(day), timestamp=datetime(2026, 12, day, 0, tzinfo=timezone.utc).timestamp(),
                        seen="2026-12-27", review="征收项目已核")
        notes = [note(1), note(22), note(23), note(1)]
        self.assertEqual([r[-1] for r in match(notes, first, date(2026, 12, 27))],
                         ["征收项目已核", "征收项目已核", "后续讨论"])
        self.assertEqual(match(notes, first, first), [])
        self.assertEqual(match(notes, None, date(2026, 12, 27))[0][-1], "无触发")
        n = note(14)
        n["timestamp"] += 16 * 3600
        n["review"] = "传闻"
        self.assertEqual(match([n], first, date(2026, 12, 27))[0][2:], (0, "待复核"))
        n["timestamp"] *= 1000
        self.assertEqual(match([n], first, date(2026, 12, 27))[0][-1], "时间待核")

    def test_episode(self):
        self.assertIsNone(episode([("2026-12-01", False)]))
        self.assertEqual(episode([("2026-12-01", True), ("2026-12-05", True),
                                  ("2026-12-10", False)]), date(2026, 12, 1))
