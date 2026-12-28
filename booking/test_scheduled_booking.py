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

    def test_labels_paid_other_sports_and_unknown_format(self):
        from collections import Counter
        from datetime import date
        from history import record_reservation,HistoryReadError
        counts,blocked=Counter(),set()
        cells=["1","other","バドミントン","1月11日","18:00-21:00 （夜間）","2","","","使用料支払済","",""]
        def record(sport=True):
            record_reservation(cells,date(2026,12,28),counts,blocked,badminton=sport)
        record()
        evening=(self.key[0],"other","18:00-21:00")
        self.assertEqual(counts,{evening:2})
        self.assertEqual(blocked,{evening})
        cells[4]="12:00-15:00 (午後１)"
        record()
        self.assertIn((self.key[0],"other","12:00-15:00"),blocked)
        self.history.return_value=(counts,blocked)
        self.assertEqual(self.run_slot(),1)
        cells[2],cells[4],cells[5]="テニス","11:30-13:00",""
        record(False)
        self.assertEqual(len(counts),2)
        self.assertEqual(self.run_slot(),0)
        self.api.assert_called_once()
        for cells[4] in ("09:00-12:00(未知)","09:00-12:00 18:00-21:00","24:99-25:10"):
            with self.assertRaises(HistoryReadError):
                record(False)

    def test_same_slot_alternate_venue_and_later_time(self):
        rows=[self.row,dict(self.row,venue="other"),dict(self.row,time="18:00-21:00")]
        with patch.object(a,"book",return_value=1) as one:
            a.run_candidates(rows,self.cfg,time.monotonic()+5)
        self.assertEqual([c.args[0] for c in one.call_args_list],[rows[0],rows[2]])

    def test_cloud_confirmed_and_unknown_state_do_not_submit(self):
        self.guard.return_value["phase"]="CONFIRMED"
        self.assertEqual(self.run_slot(),0)
        self.guard.return_value["phase"]="UNEXPECTED"
        with self.assertRaisesRegex(ValueError,"GUARD_STATUS_INVALID"):
            self.run_slot()
        self.api.assert_not_called()

    def test_redacted_errors_and_dispatch_uncertainty(self):
        a.trace.start()
        a.trace.mark("HISTORY")
        self.assertEqual(a.trace.failure(ValueError("personal information")),("HISTORY","CHECK_FAILED",False))
        a.trace.start()
        a.trace.mark("SUBMIT")
        a.trace.remember(TimeoutError())
        a.trace.mark("VERIFY")
        self.assertEqual(a.trace.failure(RuntimeError()),("SUBMIT","TIMEOUT",True))
        a.trace.start()
        self.history.side_effect=RuntimeError("INVALID_RESERVATION_ROW")
        with self.assertRaises(RuntimeError) as error:
            self.run_slot()
        self.assertEqual(a.trace.failure(error.exception),("HISTORY","INVALID_RESERVATION_ROW",False))
        self.api.assert_not_called()
        self.history.assert_called_once()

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
