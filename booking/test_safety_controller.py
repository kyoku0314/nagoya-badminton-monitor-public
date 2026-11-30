import unittest
from unittest.mock import patch
from safety_controller import preflight,review_freeze

class Safety(unittest.TestCase):
    def setUp(self):
        self.now=1800000000000
        self.body=dict(complete=True,captured=self.now-1000,count=2)
        self.state=dict(frozen=False,count=2,captured=self.body["captured"])
        self.alerts=[]
        self.calls=[]
        self.config=patch("safety_controller.safety_config",return_value=True)
        self.config.start()
        self.addCleanup(self.config.stop)
    def transport(self,action,body):
        self.calls.append(action)
        return dict(accepted=True,eligible=False,state=self.state.copy())
    def runcheck(self,transport=None):
        r=preflight(self.body,transport or self.transport,self.alerts.append,clock=lambda:self.now/1000)
        self.assertIs(r["real_submit"],False)
        return r["decision"]
    def test_good(self):
        self.assertEqual(self.runcheck(),"REHEARSAL_ONLY")
        self.assertEqual(self.calls,["/sync/observe","/sync/status"])
    def test_invalid(self):
        for k,v in [("complete",False),("captured",self.now-120001),("captured",self.now+1),("count",4),("count",True)]:
            with self.subTest(k=k,v=v):
                original=self.body.copy()
                self.body[k]=v
                self.assertNotEqual(self.runcheck(),"REHEARSAL_ONLY")
                self.body=original
        self.assertEqual(self.calls,[])
        self.assertEqual(len(self.alerts),5)
    def test_disconnect(self):
        def fail(*args): raise TimeoutError()
        self.assertEqual(self.runcheck(fail),"CLOUD_OR_VALIDATION_FAILURE")
    def test_freeze(self):
        self.state["frozen"]=True
        self.assertEqual(self.runcheck(),"FROZEN_OR_MISMATCH")
    def test_state_change(self):
        def change(action,body):
            r=self.transport(action,body)
            if action=="/sync/status": r["state"]["frozen"]=True
            return r
        self.assertEqual(self.runcheck(change),"STATE_CHANGED")
    def test_malformed(self):
        self.assertEqual(self.runcheck(lambda *a:{}),"SYNC_REJECTED")
    def test_config(self):
        with patch("safety_controller.safety_config",return_value=False):
            self.assertEqual(self.runcheck(),"UNSAFE_CONFIG")
    def test_alert_failure(self):
        def fail(*a): raise TimeoutError()
        self.assertFalse(preflight(self.body,fail,fail,clock=lambda:self.now/1000)["real_submit"])
    def test_review(self):
        state=dict(frozen=True,reason="MANUAL_CHANGE",captured=self.now-5000,count=2)
        a=dict(complete=True,captured=self.now-3000,count=2,pending=False,ledger_match=True,day="2099-01-01",venue="fixture-A",slot="09:00-12:00")
        b={**a,"captured":self.now-1000}
        self.assertEqual(review_freeze(state,a,b,now=self.now,acknowledged=True),"MANUAL_REVIEW_REQUIRED_NO_UNLOCK")
        self.assertTrue(state["frozen"])
        for update in [{"pending":True},{"count":3},{"ledger_match":False},{"captured":a["captured"]},{"venue":"fixture-B"}]:
            self.assertEqual(review_freeze(state,a,{**b,**update},now=self.now,acknowledged=True),"REVIEW_DENIED")
        self.assertEqual(review_freeze(state,a,b,now=self.now),"REVIEW_DENIED")
if __name__=="__main__": unittest.main()
