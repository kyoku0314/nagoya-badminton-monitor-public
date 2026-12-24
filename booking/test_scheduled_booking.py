import unittest,os,json,time
from pathlib import Path
from datetime import datetime
from unittest.mock import patch
import scheduled_booking as a


class ScheduledTests(unittest.TestCase):
    def setUp(self):
        self.cfg=json.loads(Path(__file__).with_name("config.json").read_text())
        self.cfg["scheduled_booking_enabled"]=True
        self.key=("2027-01-11","昭和SC第1競技場","09:00-12:00")
        self.row=dict(zip(("date","venue","time"),self.key),area="昭和区")
        def mock(name,**kwargs):
            p=patch.object(a,name,**kwargs)
            self.addCleanup(p.stop)
            return p.start()
        self.guard=mock("transport",return_value={"phase":"EMPTY","accepted":False})
        self.api=mock("single_booking",return_value=("VERIFIED_ONE",4))
        self.history=mock("read_history",return_value=({},set()))
        self.discord=mock("send_discord",return_value="123")
        mock("read_public_rows",return_value=[(*self.key[:2],"9999","01",self.key[2],self.key[1],"昭和区")])

    def run_slot(self,n=4):
        return a.book(self.row,self.cfg,n,time.monotonic()+5)

    def test_full_monitor_gate(self):
        env=dict(GITHUB_REPOSITORY="kyoku0314/nagoya-badminton-monitor-public",
                 GITHUB_EVENT_NAME="workflow_dispatch",GITHUB_REF="refs/heads/main",
                 GITHUB_RUN_ATTEMPT="1",BOOKING_MODE="AUTO",BOOKING_SUBMIT="YES",
                 BOOKING_RULES_CONFIRMED="YES",BOOKING_SINGLE_TEST="NO",
                 SINGLE_GUARD_TOKEN="fixture",DISCORD_WEBHOOK_URL="fixture")
        with patch.dict(os.environ,env,clear=True):
            self.assertFalse(a.scheduled(self.cfg))
            os.environ["FULL_MONITOR_BOOKING"]="YES"
            self.assertTrue(a.scheduled(self.cfg))
            os.environ["GITHUB_EVENT_NAME"]="push"
            self.assertFalse(a.scheduled(self.cfg))
            os.environ["GITHUB_EVENT_NAME"]="schedule"
            self.assertTrue(a.scheduled(self.cfg))
            os.environ["GITHUB_RUN_ATTEMPT"]="2"
            self.assertFalse(a.scheduled(self.cfg))

    def test_existing_slot_skips_all_counts(self):
        for count in (1,2,3,4):
            self.history.return_value=({self.key:count},set())
            self.assertEqual(self.run_slot(),0)
        self.api.assert_not_called()
        self.discord.assert_not_called()

    def test_empty_slot_books_once_and_notifies(self):
        self.assertEqual(self.run_slot(),1)
        self.api.assert_called_once()
        self.discord.assert_called_once()
        text=self.discord.call_args.args[0]["content"]
        for part in (*self.key,"周一","新增 1 面","共 1 面"):
            self.assertIn(part,text)

    def test_cancel_pending_conflict(self):
        for phase in ("SUPPRESSED","PENDING","CONFLICT"):
            self.guard.return_value["phase"]=phase
            self.assertEqual(self.run_slot(),0)
        self.api.assert_not_called()

    def test_observed_count_and_budget(self):
        self.api.return_value=("VERIFIED_ONE",1)
        self.assertEqual(self.run_slot(),1)
        self.api.return_value=("VERIFIED_ONE",4)
        self.assertEqual(self.run_slot(1),1)

    def test_unknown_stops(self):
        self.api.return_value=("STOP_UNVERIFIED",2)
        with self.assertRaises(RuntimeError):self.run_slot()
        self.discord.assert_not_called()
        self.api.assert_called_once()

    def test_missing_receipt_stops(self):
        self.discord.return_value=None
        with self.assertRaises(RuntimeError):self.run_slot()
        self.api.assert_called_once()

    def test_conflicting_venue(self):
        self.history.return_value=({(self.key[0],"other",self.key[2]):1},set())
        self.assertEqual(self.run_slot(),0)
        self.api.assert_not_called()

    @patch.dict(os.environ,GITHUB_RUN_ID="123")
    def test_current_scan(self):
        now=datetime(2027,1,8,10,tzinfo=a.JST)
        s=dict(date="2027-01-08",slots=[self.row],verified_dates=[self.key[0]],run_id="123",attempt="1")
        self.assertEqual(a.select(s,self.cfg,now),[self.row])
        self.assertEqual(a.select(dict(s,verified_dates=[]),self.cfg,now),[])
        with self.assertRaises(ValueError):a.select(dict(s,run_id="old"),self.cfg,now)
        self.assertFalse(a.scheduled(self.cfg))

if __name__=="__main__":unittest.main()
