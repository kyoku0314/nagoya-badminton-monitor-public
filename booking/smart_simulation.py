"""Offline simulation only. No credentials, network or live submission."""
from collections import Counter
from datetime import date
import unittest

def simulate(history, availability, limit, *, verified=True, outcomes=(), refreshes=(), prechecks=()):
    if not verified or type(limit) is not int or limit < 1:
        return [], "UNVERIFIED"
    cap = min(4, limit)
    counts = Counter(history)
    results = Counter()
    outcomes = iter(outcomes)
    refreshes = iter(refreshes)
    prechecks = iter(prechecks)
    submitted = set()
    for session, venues in sorted(availability.items()):
        existing = {v for (s,v), n in counts.items() if s == session and n > 0}
        if len(existing) > 1:
            continue
        choices = {v:n for v,n in venues.items() if n > 0 and (not existing or v in existing)}
        if not choices:
            continue
        venue = sorted(choices, key=lambda v: (-choices[v], v))[0]
        key = (session, venue)
        free = choices[venue]
        while counts[key] < cap and free > 0:
            if sum(results.values()) >= 4:
                return list(results.items()), "RUN_LIMIT"
            # Mock independent fresh read before each submission.
            check = next(prechecks, (counts[key], free, results[key]))
            if check is None or check[0] != counts[key]:
                return list(results.items()), "STOP_PRECHECK_HISTORY"
            if check[1] <= 0 or check[0] >= cap:
                break
            identity = (key, check[2])
            if identity in submitted:
                return list(results.items()), "STOP_DUPLICATE"
            submitted.add(identity)
            outcome = next(outcomes, "SUCCESS")
            if outcome != "SUCCESS":
                return list(results.items()), "STOP_" + outcome
            # Mock a fresh history and availability read after each single submission.
            expected = counts[key] + 1
            fresh = next(refreshes, (expected, check[1]-1))
            if fresh is None or fresh[0] != expected:
                return list(results.items()), "STOP_UNVERIFIED_HISTORY"
            counts[key] = fresh[0]
            free = fresh[1]
            results[key] += 1
            if fresh[1] <= 0 or counts[key] >= cap:
                break
    return list(results.items()), "DONE"

def notification(results, status="DONE"):
    if status.startswith("STOP_"):
        return f"⚠️ 智能预约模拟停止｜{status}｜预约记录或空场核对异常，禁止重试（未真实预约）"
    return "\n".join(f"🧪 模拟预约成功（未真实预约）\n{session} | {venue} | 已预约 {n} 面（模拟新增）"
                     for ((session,venue),n) in results)

class Tests(unittest.TestCase):
    def setUp(self):
        self.s = "2026-12-06 09:00-12:00"
        self.k = (self.s,"東SC")
        self.a = {self.s:{"東SC":5,"別館":2}}
    def test_seven_cases(self):
        for existing, free, expected in [(0,5,4),(1,3,3),(2,1,1),(2,4,2),(3,2,1),(4,3,0),(5,2,0)]:
            with self.subTest(existing=existing, free=free):
                result, status = simulate({self.k:existing},{self.s:{"東SC":free}},4)
                self.assertEqual(sum(n for _,n in result),expected)
    def test_precheck_empty(self):
        self.assertEqual(simulate({},self.a,4,prechecks=[(0,0,0)])[0],[])
    def test_precheck_changed(self):
        self.assertEqual(simulate({},self.a,4,prechecks=[(1,4,0)])[1],"STOP_PRECHECK_HISTORY")
    def test_duplicate(self):
        self.assertEqual(simulate({},self.a,4,prechecks=[(0,5,1),(1,4,1)])[1],"STOP_DUPLICATE")
    def test_new_availability_after_refresh(self):
        self.assertEqual(simulate({}, {self.s:{"東SC":1}},4,refreshes=[(1,3),(2,2),(3,1),(4,0)])[0],[(self.k,4)])
    def test_history_mismatch_notification(self):
        result,status=simulate({},self.a,4,refreshes=[(0,4)])
        self.assertIn("禁止重试",notification(result,status))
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
    def test_refresh_stops_when_empty(self):
        self.assertEqual(simulate({},self.a,4,refreshes=[(1,0)])[0],[(self.k,1)])
    def test_refresh_mismatch(self):
        self.assertEqual(simulate({},self.a,4,refreshes=[(0,4)])[1],"STOP_UNVERIFIED_HISTORY")
    def test_refresh_missing(self):
        self.assertEqual(simulate({},self.a,4,refreshes=[None])[0],[])
    def test_conflict(self):
        self.assertEqual(simulate({self.k:1,(self.s,"別館"):1},self.a,4)[0],[])

if __name__ == "__main__":
    unittest.main()
