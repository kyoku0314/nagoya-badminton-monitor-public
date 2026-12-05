import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from datetime import date, timedelta
from site_calendar import monitor_plan, query_days, year_end_closed


class CalendarTests(unittest.TestCase):
    def test_booking_script_imports(self):
        # Match Python's script startup: booking/ is first, and booking.py is
        # a module, so importing booking.site_calendar fails in this layout.
        subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, 'booking'); import booking; "
             "import menu_identity; import smart_live_test"],
            cwd=ROOT, check=True,
        )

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
        batches = []
        for stamp in (1, 2):
            batch = monitor_plan(today, {12, 1}, progress, set())
            self.assertEqual(len(batch), 38)
            self.assertEqual(len(set(batch)), len(batch))
            self.assertEqual(batch[:24], query_days(today)[:24])
            batches.append(set(batch))
            progress.update({d.isoformat(): stamp for d in batch})
        self.assertEqual(batches[0] | batches[1], set(query_days(today)))
        self.assertEqual(batches[0] & batches[1], set(query_days(today)[:24]))

    def test_missed_scan_resumes_oldest_half(self):
        today = date(2027, 3, 1)
        available = query_days(today)
        near, far = available[:30], available[30:]
        first = monitor_plan(today, {3, 4}, {}, {far[-1].isoformat()})
        self.assertIn(far[-1], first)
        progress = {d.isoformat(): 100 for d in first}
        second = monitor_plan(today, {3, 4}, progress, set())
        self.assertEqual(first[:30], near)
        self.assertEqual(second[:30], near)
        self.assertEqual(len(second[30:]), (len(far) + 1) // 2)
        self.assertEqual(set(first + second), set(available))

    def test_end_of_month_window_shrinks(self):
        today = date(2027, 1, 31)
        batch = monitor_plan(today, {1, 2}, {}, set())
        self.assertEqual(batch, query_days(today))
        self.assertEqual(len(batch), 29)


if __name__ == "__main__":
    unittest.main()
