"""Fixture-only tests for the one-court boundary, no official network access."""
import json
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch
from one_court import Guard,drive,policy,confirmed_pair,live_gate
from live_booking import single_booking
from site_calendar import JST

class Tests(unittest.TestCase):
    key=("2027-01-11","昭和SC第1競技場","09:00-12:00")
    def setUp(self):
        self.row=dict(zip(("date","venue","time"),self.key),area="昭和区")
        self.record=[self.key[0],self.key[1],"9999","99",self.key[2],self.key[1],"昭和区"]
        self.proof=dict(key=self.key,pair=("9999","99"),requested=1)
        self.cfg=json.loads(Path(__file__).with_name("config.json").read_text())
        self.actions=[]
        def transport(path,body):
            self.actions.append((path,body))
            return dict(accepted=True,op=body["op"],phase="pending" if path.endswith("begin") else "confirmed")
        self.guard=Guard(self.key,self.proof["pair"],transport)

    def test_owned_fields(self):
        from one_court import owned_codes
        values=[["ymd","hidden",False,"20270106"],["sh_cd","hidden",False,"0601"],
                ["kyo_cd","hidden",False,"05"],["sy_cd","hidden",False,"024"]]
        form=Mock()
        form.evaluate.return_value=values
        self.assertEqual(owned_codes(form)["sh_cd"],"0601")
        for case in (values[:-1],values+[values[0]],values[:-1]+[["sy_cd","hidden",True,"024"]],
                     values[:-1]+[["sy_cd","hidden",False,"025"]]):
            form.evaluate.return_value=case
            with self.assertRaises(ValueError):
                owned_codes(form)

    def test_fixed_unit_encoding(self):
        from one_court import valid_fixed_unit
        self.assertTrue(valid_fixed_unit("men=%81%40","Shift_JIS","\u3000"))
        self.assertTrue(valid_fixed_unit("men=%E3%80%80","UTF-8","\u3000"))
        self.assertTrue(valid_fixed_unit("men=","Shift_JIS",""))
        for data in ("men=%81","men=2","men=","men=%81%40&men=2","other=1","men=%FF"):
            self.assertFalse(valid_fixed_unit(data,"Shift_JIS","\u3000"))
        self.assertFalse(valid_fixed_unit("men=2","Shift_JIS","2"))
        self.assertFalse(valid_fixed_unit("men=%81%40","UTF-8","\u3000"))

    def test_cancellation_receipt(self):
        from read_only_roundtrip import cancellation_check
        now=datetime(2027,1,8,9,tzinfo=JST)
        target="|".join((*self.key,"9999","99"))
        empty=({},set())
        present=({self.key:1},set())
        for start,end,phase,ok in [(empty,empty,"SUPPRESSED",True),
                                   (present,empty,"SUPPRESSED",False),
                                   (empty,present,"SUPPRESSED",False),
                                   (empty,empty,"PENDING",False),
                                   (empty,empty,"EMPTY",False)]:
            with patch("read_only_roundtrip.history",side_effect=[start,end]), \
                 patch("one_court.verify_disabled_guard"), \
                 patch("one_court.transport",return_value=dict(phase=phase,accepted=False)) as api:
                if ok:
                    cancellation_check(target,now)
                else:
                    with self.assertRaises(RuntimeError):
                        cancellation_check(target,now)
                api.assert_called_once()
                self.assertEqual(api.call_args.args[0],"/single/status")

    def test_disabled(self):
        with patch.dict(os.environ,{"BOOKING_MODE":"OFF","BOOKING_SUBMIT":"NO"},clear=True):
            with self.assertRaises(RuntimeError):
                live_gate(self.key,self.proof["pair"])
            with patch("live_booking.sync_playwright") as pw:
                with self.assertRaises(SystemExit):
                    single_booking(real=True,target=(*self.key,"20","07"))
                pw.assert_not_called()

    def test_policy(self):
        policy(self.cfg,self.row,datetime(2027,1,8,9,tzinfo=JST))
        for row in (dict(self.row,date="2027-01-10"),dict(self.row,date="2027-01-12"),
                    dict(self.row,area="東区"),dict(self.row,venue="unknown")):
            with self.assertRaises(ValueError):
                policy(self.cfg,row,datetime(2027,1,8,9,tzinfo=JST))

    def test_proof(self):
        def validate(proof):
            return confirmed_pair(self.row,dict(verified_dates=[self.key[0]]),[self.record],
                                  {self.key:"PUBLIC_MATCH"},proof)
        with patch.dict("sys.modules",{"monitor":SimpleNamespace(main=None,JST=JST)}):
            self.assertEqual(validate(self.proof),("9999","99"))
            for change in [dict(requested=v) for v in (True,0,None,2)]+[dict(pair=("9999","98"))]:
                with self.assertRaises(ValueError):
                    validate(dict(self.proof,**change))

    def test_one_only(self):
        for initial in range(5):
            state={self.key:initial} if initial else {}
            def submit():
                state[self.key]=state.get(self.key,0)+1
                return "SUCCESS"
            guard=Guard(self.key,self.proof["pair"],self.guard.transport)
            f=Mock(side_effect=submit)
            self.actions.clear()
            status=drive(self.key,4,lambda:(dict(state),set()),f,guard)
            self.assertEqual(f.call_count,int(initial<4))
            self.assertEqual(status,"CAP" if initial==4 else "VERIFIED_ONE")
            self.assertEqual(len(self.actions),0 if initial==4 else 2)
            if initial<4:
                self.assertEqual(self.actions[0][1]["op"],self.actions[1][1]["op"])
                self.assertEqual(self.actions[1][1]["observed"],initial+1)

    def test_timeout(self):
        state={}
        def lost():
            state[self.key]=1
            raise TimeoutError()
        submit=Mock(side_effect=lost)
        self.assertEqual(drive(self.key,4,lambda:(dict(state),set()),submit,self.guard),"STOP_UNVERIFIED")
        submit.assert_called_once()
        self.assertEqual([a for a,b in self.actions],["/single/begin"])

    def test_manual_change_before_begin(self):
        read=Mock(side_effect=[({self.key:2},set()),({self.key:1},set())])
        submit=Mock()
        self.assertEqual(drive(self.key,4,read,submit,self.guard),"STOP_UNVERIFIED")
        submit.assert_not_called()
        self.assertFalse(self.actions)

if __name__=="__main__":
    unittest.main()
