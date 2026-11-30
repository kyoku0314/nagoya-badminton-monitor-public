"""Offline simulation only. No credentials, network or live submission."""
from collections import Counter
from datetime import date
import unittest

def simulate(history, availability, limit, *, verified=True, outcomes=()):
    if not verified or type(limit) is not int or limit < 1:
        return [], "UNVERIFIED"
    cap = min(4, limit)
    counts = Counter(history)
    results = Counter()
    outcomes = iter(outcomes)
    for session, venues in sorted(availability.items()):
        existing = {v for (s,v), n in counts.items() if s == session and n > 0}
        if len(existing) > 1:
            continue
        choices = {v:n for v,n in venues.items() if n > 0 and (not existing or v in existing)}
        if not choices:
            continue
        venue = sorted(choices, key=lambda v: (-choices[v], v))[0]
        key = (session, venue)
        for _ in range(min(choices[venue], max(0,cap-counts[key]))):
            if sum(results.values()) >= 4:
                return list(results.items()), "RUN_LIMIT"
            outcome = next(outcomes, "SUCCESS")
            if outcome != "SUCCESS":
                return list(results.items()), "STOP_" + outcome
            # Simulated independent submission followed by verified history increment.
            counts[key] += 1
            results[key] += 1
    return list(results.items()), "DONE"

def notification(results):
    return "\n".join(f"🎫 预约成功（模拟） | {session} | {venue} | 已预约 {n} 面"
                     for ((session,venue),n) in results)

class Tests(unittest.TestCase):
    def setUp(self):
        self.s = "2026-12-06 09:00-12:00"
        self.k = (self.s,"東SC")
        self.a = {self.s:{"東SC":5,"別館":2}}
    def test_topup(self):
        self.assertEqual(simulate({self.k:3},self.a,4)[0],[(self.k,1)])
    def test_full(self):
        self.assertEqual(simulate({self.k:4},self.a,4)[0],[])
    def test_official_cap(self):
        self.assertEqual(simulate({},self.a,2)[0],[(self.k,2)])
    def test_unverified(self):
        self.assertEqual(simulate({},self.a,None)[0],[])
    def test_unknown(self):
        self.assertEqual(simulate({},self.a,4,outcomes=["SUCCESS","UNKNOWN"]), ([(self.k,1)],"STOP_UNKNOWN"))
    def test_same_venue(self):
        k=(self.s,"別館")
        self.assertEqual(simulate({k:1},self.a,4)[0],[(k,2)])
    def test_no_price(self):
        self.assertIn("已预约 4 面",notification(simulate({},self.a,4)[0]))
    def test_conflict(self):
        self.assertEqual(simulate({self.k:1,(self.s,"別館"):1},self.a,4)[0],[])

if __name__ == "__main__":
    unittest.main()
