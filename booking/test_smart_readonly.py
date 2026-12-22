"""Offline check of candidate isolation. No browser, credentials or external delivery."""
import datetime as dt
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parent))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from site_calendar import JST
import monitor_identity_export as export

class Clock(dt.datetime):
    @classmethod
    def now(cls,tz=None):
        return cls(2026,12,22,22,0,tzinfo=JST)

def vacancy(day,slot="18:00-21:00"):
    return dict(date=day,venue="試験SC第1競技場",time=slot,area="昭和区")

def evidence(r):
    return [r["date"],r["venue"],"9999","99",r["time"],r["venue"],r["area"]]

class TestReadOnly(unittest.TestCase):
    def setUp(self):
        self.probe=Mock(return_value=1)
        self.scan=Mock()
        self.history=Mock(return_value=({},[]))
        fake={"monitor":SimpleNamespace(main=self.scan,JST=JST),
              "history":SimpleNamespace(read_history_retry=self.history,HistoryReadError=RuntimeError,norm=str),
              "live_booking":SimpleNamespace(single_booking=self.probe,overlaps=lambda a,b:a==b)}
        modules=patch.dict(sys.modules,fake)
        modules.start()
        self.addCleanup(modules.stop)
        sys.modules.pop("smart_live_test",None)
        import smart_live_test as smart
        self.smart=smart

    def exercise(self,slots,rows,age=0):
        dates=sorted({r["date"] for r in slots})
        self.scan.return_value=dict(date="2026-12-22",verified_dates=dates,slots=slots,failed_dates=[])
        data=export.build(rows,set(dates),Clock.now()-dt.timedelta(seconds=age))
        path=Mock()
        path.stat.return_value.st_size=1000
        path.read_text.return_value=json.dumps(data)
        stream=io.StringIO()
        with patch.object(export,"PATH",path), patch.object(dt,"datetime",Clock), patch.object(sys,"argv",["test"]), \
             patch.dict(os.environ,dict(BOOKING_MODE="OFF",BOOKING_SUBMIT="NO",DISCORD_WEBHOOK_URL="https://invalid.example"),clear=True), \
             patch("urllib.request.urlopen") as send, redirect_stdout(stream):
            self.smart.main()
        return stream.getvalue()+"".join(json.loads(c.args[0].data)["content"] for c in send.call_args_list)

    def test_confirm_one_session_only(self):
        a,b=vacancy("2026-12-25"),vacancy("2026-12-26")
        self.history.return_value=({(a["date"],a["venue"],a["time"]):3},[])
        out=self.exercise([a,b],[evidence(a),evidence(b)])
        self.probe.assert_called_once_with(real=False,probe=True,target=(a["date"],a["venue"],a["time"],"20","07"))
        self.assertIn("模拟总新增：1面",out)
        self.assertIn("未核对确认页",out)

    def test_two_days_ahead_evidence_only(self):
        a=vacancy("2026-12-24")
        self.assertIn("9999/99",self.exercise([a],[evidence(a)]))
        self.probe.assert_not_called()

    def test_missing_and_conflicting(self):
        a=vacancy("2026-12-25")
        x=evidence(a)
        y=x.copy()
        y[3]="98"
        for rows in ([],[x,y],[x,evidence(vacancy("2026-12-25","09:00-12:00"))]):
            self.exercise([a],rows)
        self.probe.assert_not_called()

    def test_stale_or_previous_scan(self):
        a=vacancy("2026-12-25")
        for age in (1,1801,-10):
            self.exercise([a],[evidence(a)],age)
        self.probe.assert_not_called()

    def test_holiday_daytime(self):
        a=vacancy("2027-01-11","09:00-12:00")
        self.exercise([a],[evidence(a)])
        self.probe.assert_called_once()

    def test_confirmation_failure(self):
        a=vacancy("2026-12-25")
        self.probe.side_effect=SystemExit("stop")
        self.assertIn("模拟总新增：0面",self.exercise([a],[evidence(a)]))

if __name__=="__main__":
    unittest.main()
