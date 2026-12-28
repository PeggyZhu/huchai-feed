import unittest
from datetime import date, timedelta

from huchai.listings_speculation import heat


class SpeculationTests(unittest.TestCase):
    def test_scope_and_boundaries(self):
        first = date(2026, 12, 15)
        rows = [(str(d), first + timedelta(days=d), d, "排除") for d in (-15, -14, 7, 8)]
        labels = {key: dict(kind="求购带拆迁标签", scope=4, seen="2026-12-24")
                  for key, *_ in rows}
        self.assertEqual(heat(None, rows, labels, first)[0], "不适用")
        self.assertEqual(heat(first, rows, labels, first)[0], 0)
        labels["7"]["kind"] = "动迁房属性待核"
        end = date(2026, 12, 25)
        self.assertEqual(heat(first, rows, labels, end),
                         [0.125, "2026-12-01", "—", "2026-12-22", 0, "完整"])
        labels["7"].update(kind="出售炒作预期", scope=1)
        self.assertEqual(heat(first, rows, labels, end)[0], 2.125)
        labels["-14"].update(kind="求购预期", scope=1)
        self.assertEqual(heat(first, rows, labels, end)[0], 3.0)
        labels["7"]["scope"] = 0
        with self.assertRaises(ValueError):
            heat(first, rows, labels, end)
