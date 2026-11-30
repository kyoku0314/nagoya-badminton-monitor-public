import datetime as dt
import unittest
from booking import eligible, load_config, JST

class TestBookingSafety(unittest.TestCase):
    def setUp(self):
        self.config = load_config()
        self.today = dt.date(2026, 11, 30)

    def test_off_by_default(self):
        self.assertEqual(self.config["mode"], "OFF")

    def test_priority_weekday(self):
        self.assertTrue(eligible({"date":"2026-12-01","area":"昭和区","time":"18:00-21:00"},self.config,self.today))
        self.assertFalse(eligible({"date":"2026-12-01","area":"西区","time":"18:00-21:00"},self.config,self.today))
        self.assertFalse(eligible({"date":"2026-12-01","area":"昭和区","time":"12:00-15:00"},self.config,self.today))

    def test_weekend(self):
        self.assertTrue(eligible({"date":"2026-12-05","area":"熱田区","time":"09:00-12:00"},self.config,self.today))

    def test_horizon(self):
        self.assertFalse(eligible({"date":"2027-01-01","area":"熱田区","time":"18:00-21:00"},self.config,self.today))

if __name__ == "__main__":
    unittest.main()
