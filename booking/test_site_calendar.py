import unittest
from datetime import date, timedelta
from site_calendar import monitor_plan, query_days, year_end_closed


class CalendarTests(unittest.TestCase):
    def test_next_month_end(self):
        for start, end in [(date(2026, 12, 1), date(2027, 1, 31)),
                           (date(2028, 1, 4), date(2028, 2, 29)),
                           (date(2027, 1, 4), date(2027, 2, 28))]:
            self.assertEqual(query_days(start)[-1], end)

    def test_annual_shutdown(self):
        for year in (2026, 2027, 2028):
            last_open = date(year, 12, 28)
            self.assertFalse(year_end_closed(last_open))
            self.assertFalse(year_end_closed(last_open + timedelta(days=7)))
            for offset in range(1, 7):
                closed = last_open + timedelta(days=offset)
                self.assertTrue(year_end_closed(closed))
                self.assertNotIn(closed, query_days(last_open))

    def test_month_not_offered_and_rotation(self):
        today = date(2026, 12, 5)
        self.assertTrue(all(d.month == 12 for d in monitor_plan(today, {12}, {}, set())))
        progress = {}
        for stamp in range(1, 4):
            batch = monitor_plan(today, {12, 1}, progress, set())
            self.assertEqual(len(batch), 30)
            self.assertEqual(batch[:7], query_days(today)[:7])
            progress.update({d.isoformat(): stamp for d in batch})
        self.assertEqual(set(progress), {d.isoformat() for d in query_days(today)})


if __name__ == "__main__":
    unittest.main()
