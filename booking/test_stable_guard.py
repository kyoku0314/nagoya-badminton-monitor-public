import os, json, unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from stable_guard import StableGuard, session_id
from remote_guard_test import call

class Tests(unittest.TestCase):
    def test_identity(self):
        a=session_id("2099-01-01","東 ＳＣ","09:00-12:00",0)
        self.assertEqual(a,session_id("2099-01-01","東SC","09:00-12:00",0))
        for args in [("2099-01-02","東SC","09:00-12:00",0),("2099-01-01","西SC","09:00-12:00",0),("2099-01-01","東SC","12:00-15:00",0),("2099-01-01","東SC","09:00-12:00",1)]:
            self.assertNotEqual(a,session_id(*args))
        for n in (4,5,-1):
            with self.assertRaises(ValueError):
                session_id("2099-01-01","東SC","09:00-12:00",n)
    def test_readonly(self):
        calls=[]
        def fake(action,body):
            calls.append(action)
            return {"state":{"phase":"pending","before":0}}
        self.assertEqual(StableGuard("2099-01-01","TEST","09:00-12:00",fake).inspect(0),"BLOCKED")
        self.assertEqual(calls,["/status"])
        with self.assertRaises(ValueError):
            StableGuard("2099-01-01","TEST","09:00-12:00",lambda *a:{}).inspect(0)
    def test_cloud(self):
        cfg=json.loads(Path(__file__).with_name("config.json").read_text())
        self.assertEqual(cfg["mode"],"OFF")
        self.assertIs(cfg["single_live_test_enabled"],False)
        self.assertEqual(os.getenv("BOOKING_MODE"),"OFF")
        self.assertEqual(os.getenv("BOOKING_SUBMIT"),"NO")
        venue="SYNTHETIC-"+os.environ["GITHUB_RUN_ID"]+"-"+os.environ["GITHUB_RUN_ATTEMPT"]
        def guard():
            return StableGuard("2099-01-01",venue,"09:00-12:00")
        self.assertEqual(guard().inspect(0),"CLEAR_REHEARSAL_ONLY")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:call("/begin",guard().body(0))["accepted"],range(2)))
        self.assertEqual(sorted(results),[False,True])
        self.assertEqual(guard().inspect(0),"BLOCKED")
        self.assertFalse(call("/verify",{**guard().body(0),"ack":True,"observed":0})["accepted"])
        self.assertEqual(guard().inspect(0),"BLOCKED")
        self.assertTrue(call("/verify",{**guard().body(0),"ack":True,"observed":1})["accepted"])
        self.assertEqual(guard().inspect(0),"BLOCKED")
if __name__=="__main__":
    unittest.main()
