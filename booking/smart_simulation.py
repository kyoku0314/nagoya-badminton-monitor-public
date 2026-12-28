"""Offline simulation only. No credentials, network or live submission."""
from collections import Counter
from datetime import date
import re
import unicodedata

def conflict(session, venue, counts):
    def parse(s):
        m = re.fullmatch(r'(\d{4}-\d{2}-\d{2}) (\d{2}):(\d{2})-(\d{2}):(\d{2})', s)
        if not m:
            raise ValueError('Unverified session')
        d,h,m1,h2,m2 = m.groups()
        date.fromisoformat(d)
        h,m1,h2,m2 = map(int,(h,m1,h2,m2))
        a,b = h*60+m1,h2*60+m2
        if not (0 <= h < 24 and 0 <= h2 <= 24 and 0 <= m1 < 60 and 0 <= m2 < 60 and 0 <= a < b <= 1440):
            raise ValueError('Invalid session')
        return d,a,b
    d,a,b = parse(session)
    for (other,v),n in counts.items():
        if n > 0 and (v != venue or other != session):
            day,x,y = parse(other)
            if day == d and a < y and x < b:
                return True
    return False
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
        choices = {v:n for v,n in venues.items() if n > 0}
        for venue in sorted(choices, key=lambda v: (counts[(session,v)] == 0, -choices[v], v)):
            key = (session, venue)
            try:
                if conflict(session, venue, counts):
                    continue
            except ValueError:
                return list(results.items()), 'STOP_UNVERIFIED_SESSION'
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

def target_counter(target, baseline, restrictions=()):
    """Bind a series of reads to one target. No other booking may change."""
    def canonical(key):
        day,venue,slot=key
        name="".join(unicodedata.normalize("NFKC",venue).split())
        if not name or date.fromisoformat(day).isoformat()!=day:
            raise ValueError("INVALID_SESSION")
        conflict(day+" "+slot,name,{})  # validate exact time bounds
        return day,name,slot

    key=canonical(target)
    day,name,slot=key
    blocked=frozenset(map(canonical,restrictions))
    if key in blocked or conflict(day+" "+slot, name,
            {(d+" "+s,v):1 for d,v,s in blocked}):
        raise ValueError("RESTRICTED_SLOT")

    def normalized(rows):
        out={}
        for raw,n in rows.items():
            k=canonical(raw)
            if k in out or type(n) is not int or n<=0:
                raise ValueError("AMBIGUOUS_HISTORY")
            out[k]=n
        return out

    fixed=normalized(baseline)
    fixed.pop(key,None)
    if conflict(day+" "+slot,name,{(d+" "+s,v):n for (d,v,s),n in fixed.items()}):
        raise ValueError("OVERLAPPING_HISTORY")

    def count(rows, restricted=()):
        current=normalized(rows)
        n=current.pop(key,0)
        if current!=fixed or frozenset(map(canonical,restricted))!=blocked:
            raise ValueError("UNRELATED_HISTORY_CHANGED")
        return n
    return count


def topup_controller(read_history, query_free, submit_one, notify, lock, official_limit, *, remote=None, on_error=None):
    """Dependency-injected controller; only fake adapters are wired in tests."""
    if not lock.acquire(blocking=False):
        notify("STOP_BUSY")
        return "STOP_BUSY"
    try:
        if type(official_limit) is not int or official_limit < 1:
            raise ValueError("UNVERIFIED_LIMIT")
        cap = min(4, official_limit)
        def count():
            n = read_history()
            if type(n) is not int or n < 0:
                raise ValueError("UNVERIFIED_HISTORY")
            return n
        n = count()
        for _ in range(4):
            if n >= cap:
                notify(f"DONE_HISTORY_{n}")
                return "DONE"
            free = query_free()
            if type(free) is not int or free < 0:
                raise ValueError("UNVERIFIED_AVAILABILITY")
            if free == 0:
                notify(f"DONE_HISTORY_{n}")
                return "DONE"
            if count() != n:
                raise ValueError("PRECHECK_HISTORY_CHANGED")
            if remote is not None:
                if remote.begin(n) is not True:
                    raise ValueError("REMOTE_LOCK_REJECTED")
                if count()!=n:
                    raise ValueError("HISTORY_CHANGED_AFTER_LOCK")
            # Even a timeout may hide a successful write. Reconcile once,
            # but never clear a pending lock or retry an uncertain result.
            try:
                outcome = submit_one()
            except (Exception, SystemExit) as exc:
                if on_error: on_error(exc)
                outcome = "UNKNOWN"
            fresh = count()
            if outcome != "SUCCESS":
                notify("RECHECK_PLUS_ONE" if fresh == n+1 else "RECHECK_UNCONFIRMED")
                raise ValueError("UNKNOWN_RESULT")
            if fresh != n + 1:
                raise ValueError("HISTORY_MISMATCH")
            if remote is not None and remote.confirm(n, fresh) is not True:
                raise ValueError("REMOTE_CONFIRM_REJECTED")
            n = fresh
        notify(f"DONE_HISTORY_{n}")
        return "DONE"
    except Exception as exc:
        if on_error: on_error(exc)
        notify("STOP_UNVERIFIED: 禁止重试")
        return "STOP_UNVERIFIED"
    finally:
        lock.release()

class ReconciliationTests(unittest.TestCase):
    target=("2027-01-11","A館","09:00-12:00")
    adjacent=("2027-01-11","B館","12:00-15:00")

    def test_exact_delta(self):
        baseline={self.target:2,self.adjacent:1}
        count=target_counter(self.target,baseline)
        self.assertEqual(count({self.target:3,self.adjacent:1}),3)
        for rows in ({self.target:3},{self.target:3,self.adjacent:2}):
            with self.assertRaises(ValueError):
                count(rows)
        with self.assertRaises(ValueError):
            count(baseline,{self.adjacent})

    def test_partial_overlap_or_alias(self):
        for venue in ("A館","B館"):
            with self.assertRaises(ValueError):
                target_counter(self.target,{("2027-01-11",venue,"11:00-14:00"):1})
        with self.assertRaises(ValueError):
            target_counter(self.target,{self.target:1,("2027-01-11","Ａ館","09:00-12:00"):1})

    def test_unknown_result_reads_once_without_confirming(self):
        from threading import Lock
        from unittest.mock import Mock
        for error in (TimeoutError(),SystemExit(),None):
            remote=Mock()
            remote.begin.return_value=True
            history=Mock(side_effect=[2,2,2,3])
            submit=Mock(side_effect=error,return_value="UNKNOWN")
            notices=[]
            result=topup_controller(history,lambda:1,submit,notices.append,Lock(),4,remote=remote)
            self.assertEqual(result,"STOP_UNVERIFIED")
            self.assertEqual(history.call_count,4)
            self.assertIn("RECHECK_PLUS_ONE",notices)
            submit.assert_called_once()
            remote.confirm.assert_not_called()

    def test_changed_after_lock_stops(self):
        from threading import Lock
        from unittest.mock import Mock
        remote=Mock()
        remote.begin.return_value=True
        submit=Mock()
        result=topup_controller(Mock(side_effect=[2,2,3]),lambda:1,submit,lambda _:None,Lock(),4,remote=remote)
        self.assertEqual(result,"STOP_UNVERIFIED")
        submit.assert_not_called()
        remote.confirm.assert_not_called()


class Tests(unittest.TestCase):
    def test_controller(self):
        from threading import Lock
        for initial in range(6):
            with self.subTest(initial=initial):
                state = [initial]
                messages = []
                def submit():
                    state[0] += 1
                    return "SUCCESS"
                self.assertEqual(topup_controller(lambda:state[0],lambda:5,submit,messages.append,Lock(),4),"DONE")
                self.assertEqual(state[0],max(4,initial))
    def test_controller_busy(self):
        from threading import Lock
        lock = Lock()
        lock.acquire()
        self.assertEqual(topup_controller(lambda:0,lambda:4,lambda:self.fail("submitted"),lambda m:None,lock,4),"STOP_BUSY")
        lock.release()
    def test_controller_mismatch(self):
        from threading import Lock
        calls = []
        messages = []
        self.assertEqual(topup_controller(lambda:0,lambda:4,lambda:(calls.append(1) or "SUCCESS"),messages.append,Lock(),4),"STOP_UNVERIFIED")
        self.assertEqual(calls,[1])
        self.assertIn("禁止重试",messages[-1])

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
        self.assertEqual(simulate({}, {self.s:{"東SC":5}},4,prechecks=[(0,0,0)])[0],[])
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
        self.assertEqual(simulate({self.k:4},self.a,4)[0], [])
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
        self.assertEqual(simulate({}, {self.s:{"東SC":5}},4,refreshes=[(1,0)])[0],[(self.k,1)])
    def test_refresh_mismatch(self):
        self.assertEqual(simulate({},self.a,4,refreshes=[(0,4)])[1],"STOP_UNVERIFIED_HISTORY")
    def test_refresh_missing(self):
        self.assertEqual(simulate({},self.a,4,refreshes=[None])[0],[])
    def test_partial_overlap(self):
        self.assertEqual(simulate({self.k:1},{"2026-12-06 11:00-14:00":{"別館":4}},4)[0],[])
    def test_adjacent_allowed(self):
        self.assertEqual(sum(n for _,n in simulate({self.k:1},{"2026-12-06 12:00-15:00":{"別館":4}},4)[0]),4)
    def test_conflict(self):
        self.assertEqual(sum(n for _,n in simulate({self.k:1,(self.s,"別館"):1},self.a,4)[0]),0)

class JointSafetyTests(unittest.TestCase):
    def run_case(self, initial, free, outcomes=(), mismatch=False):
        from threading import Lock
        state=[initial,free]
        calls=[]
        notices=[]
        events=[]
        replies=iter(outcomes)
        def history():
            events.append("history")
            return state[0]
        def query():
            events.append("query")
            return state[1]
        def submit():
            events.append("submit")
            calls.append(1)
            result=next(replies,"SUCCESS")
            if result=="SUCCESS" and not mismatch:
                state[0]+=1
                state[1]-=1
            return result
        status=topup_controller(history,query,submit,notices.append,Lock(),4)
        return status,state,calls,notices,events

    def test_joint_initial_zero_to_five(self):
        for initial in range(6):
            with self.subTest(initial=initial):
                status,state,calls,notices,events=self.run_case(initial,8)
                self.assertEqual(status,"DONE")
                self.assertEqual(state[0],max(initial,4))
                self.assertEqual(len(calls),max(0,4-initial))
                for i,event in enumerate(events):
                    if event=="submit":
                        self.assertEqual(events[i-2:i+2],["query","history","submit","history"])

    def test_joint_limited_availability(self):
        for free in (0,1,2):
            status,state,calls,_,_=self.run_case(1,free)
            self.assertEqual((status,state[0],len(calls)),("DONE",1+free,free))

    def test_joint_failure_or_unknown_no_retry(self):
        for outcome in ("FAILURE","UNKNOWN"):
            status,state,calls,notices,_=self.run_case(0,8,["SUCCESS",outcome])
            self.assertEqual((status,state[0],len(calls)),("STOP_UNVERIFIED",1,2))
            self.assertIn("禁止重试",notices[-1])

    def test_joint_unconfirmed_history(self):
        status,state,calls,_,_=self.run_case(0,8,mismatch=True)
        self.assertEqual((status,state[0],len(calls)),("STOP_UNVERIFIED",0,1))

    def test_joint_overlap_and_duplicate(self):
        session="2026-12-06 09:00-12:00"
        key=(session,"A")
        for slot in ("09:00-12:00","11:00-14:00"):
            self.assertEqual(simulate({key:1},{"2026-12-06 "+slot:{"B":4}},4)[0],[])
        self.assertEqual(simulate({key:1},{session:{"A":4}},4)[0],[(key,3)])
        self.assertEqual(simulate({}, {session:{"A":4}},4,prechecks=[(0,4,7),(1,3,7)]), ([(key,1)],"STOP_DUPLICATE"))

    def test_safety_configuration(self):
        import os,json
        from pathlib import Path
        cfg=json.loads(Path(__file__).with_name("config.json").read_text())
        self.assertEqual(cfg["mode"],"OFF")
        self.assertIs(cfg["single_live_test_enabled"],False)
        self.assertEqual(os.getenv("BOOKING_MODE"),"OFF")
        self.assertEqual(os.getenv("BOOKING_SUBMIT"),"NO")

if __name__ == "__main__":
    unittest.main()
