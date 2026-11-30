"""Offline simulation only. No network, credentials or reservation submission."""
import datetime as dt
import json
import unittest
from booking import eligible, load_config

TARGET = {"area": "西区", "venue": "枇杷島SC第1競技場", "date": "2026-12-07", "time": "18:00-21:00"}
SUCCESS = "上記の内容で予約を受付けました。"

def simulate(slot, response, fee, extra, seen, config):
    if slot != TARGET:
        return {"status": "SKIPPED"}
    key = (slot["venue"], slot["date"], slot["time"])
    if key in seen:
        return {"status": "DUPLICATE"}
    if SUCCESS not in response:
        return {"status": "UNKNOWN", "retry": False}
    seen.add(key)
    return {"status": "SIMULATED_SUCCESS", **slot, "fee": fee, "extra": extra, "total": fee + extra, "submitted": False}

class SimulationTests(unittest.TestCase):
    def test_target(self):
        self.assertEqual(simulate(TARGET, SUCCESS, 1000, 1000, set(), {})["total"], 2000)
    def test_price_unlimited(self):
        self.assertEqual(simulate(TARGET, SUCCESS, 9000, 2000, set(), {})["total"], 11000)
    def test_duplicate(self):
        seen = set()
        simulate(TARGET, SUCCESS, 1000, 1000, seen, {})
        self.assertEqual(simulate(TARGET, SUCCESS, 1000, 1000, seen, {})["status"], "DUPLICATE")
    def test_unknown(self):
        self.assertFalse(simulate(TARGET, "", 1000, 1000, set(), {})["retry"])
    def test_other_slot(self):
        self.assertEqual(simulate(dict(TARGET, time="09:00-12:00"), SUCCESS, 1000, 1000, set(), {})["status"], "SKIPPED")
    def test_normal_rules(self):
        self.assertFalse(eligible(TARGET, load_config(), dt.date(2026, 11, 30)))

if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(SimulationTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)
    print(json.dumps(simulate(TARGET, SUCCESS, 1000, 1000, set(), {}), ensure_ascii=False))
