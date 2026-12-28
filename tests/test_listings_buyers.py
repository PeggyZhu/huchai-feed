import unittest
from datetime import date, timedelta
from huchai.listings_buyers import buyer_index


class Buyers(unittest.TestCase):
    def test_weeks(self):
        first = date(2026, 12, 21)
        days = [first - timedelta(days=i) for i in range(14)]
        coverage = [d.isoformat() for d in days]
        rows = [(i, first + timedelta(days=d), d, "") for i, d in
                enumerate([0, -6, -6, -7, -13, -14, 1, -2])]
        labels = {i: dict(kind="明确求购", author=str(i), scope=1, seen=str(first))
                  for i in range(len(rows))}
        labels[2]["author"] = "1"
        labels[3].update(kind="泛求", scope=4)
        labels[4]["kind"] = "中介代求"
        labels[7]["kind"] = "出售"
        def run():
            return buyer_index(first, rows, labels, coverage, first + timedelta(days=1))
        self.assertEqual(run()[:4], [2, .3, 69.8, "升温"])
        labels[0]["seen"] = "2026-12-22"
        self.assertEqual(run()[3], "事后补录")
        coverage.pop()
        self.assertIsNone(run()[2])
        self.assertEqual(buyer_index(None, rows, labels, coverage, first)[3], "无触发")

    def test_historical_coverage(self):
        from huchai.listings_buyers import historical_index
        sample = {"name": "兰岭园", "slug": "caoyang"}
        doc = {"查询日": "2026-12-04", "小区": []}
        def status(day):
            return historical_index(sample, {"caoyang": [doc]}, None, [], {}, day)[3]
        self.assertEqual(status(date(2026, 8, 25)), "缺挂牌快照")
        self.assertEqual(status(date(2026, 12, 4)), "缺小区记录")
        doc["小区"].append({"小区": "兰岭园"})
        self.assertEqual(status(date(2026, 12, 4)), "无触发")
