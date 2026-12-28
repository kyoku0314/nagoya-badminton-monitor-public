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
        self.probe=Mock(side_effect=lambda day,v,t:dict(date=day,venue=v,time=t,
                        booking_authorized=False,fee_yen=1000,additional_yen=1000))
        self.scan=Mock()
        self.history=Mock(return_value=({},[]))
        fake={"monitor":SimpleNamespace(main=self.scan,JST=JST),
              "history":SimpleNamespace(read_history_retry=self.history,HistoryReadError=RuntimeError,norm=str),
              "confirmation_preview":SimpleNamespace(preview=self.probe),
              "live_booking":SimpleNamespace(overlaps=lambda a,b:a==b)}
        modules=patch.dict(sys.modules,fake)
        modules.start()
        self.addCleanup(modules.stop)
        sys.modules.pop("smart_live_test",None)
        import smart_live_test as smart
        self.smart=smart

    def exercise(self,slots,rows,age=0,*,args=()):
        dates=sorted({r["date"] for r in slots})
        self.scan.return_value=dict(date="2026-12-22",verified_dates=dates,slots=slots,failed_dates=[])
        data=export.build(rows,set(dates),Clock.now()-dt.timedelta(seconds=age))
        path=Mock()
        path.stat.return_value.st_size=1000
        path.read_text.return_value=json.dumps(data)
        stream=io.StringIO()
        with patch.object(export,"PATH",path), patch.object(dt,"datetime",Clock), patch.object(sys,"argv",["test",*args]), \
             patch.dict(os.environ,dict(GITHUB_RUN_ID="123",GITHUB_RUN_ATTEMPT="1",BOOKING_MODE="OFF",BOOKING_SUBMIT="NO",DISCORD_WEBHOOK_URL="https://invalid.example"),clear=True), \
             patch("urllib.request.urlopen") as send, redirect_stdout(stream):
            self.smart.main()
        return stream.getvalue()+"".join(json.loads(c.args[0].data)["content"] for c in send.call_args_list)

    def test_shared_conflict_blocks_before_confirmation(self):
        import monitor_desktop as desktop
        r=dict(vacancy("2026-12-25"),venue="昭和SC第1競技場")
        d,v,t=r["date"],r["venue"],r["time"]
        snapshot=dict(run_id="123",attempt="1",date="2026-12-22",slots=[r],verified_dates=[d],failed_dates=[])
        cell=dict(status="AVAILABLE",count=1,public_pair=["9999","98"])
        probe=dict(run_id="123",attempt="1",at=int(Clock.now().timestamp()),state="EVIDENCE",dates={d:{t:cell}})
        path=Mock()
        path.read_text.return_value=json.dumps({v:probe})
        old_read=Path.read_text
        def read(file,*args,**kwargs):
            if file.name=="booking_shared_run.json":
                return json.dumps(snapshot)
            return old_read(file,*args,**kwargs)
        with patch.object(desktop,"RUN_STATE",path), patch.object(Path,"read_text",read):
            out=self.exercise([r],[evidence(r)],args=["--shared"])
        self.assertIn("CODE_CONFLICT",out)
        self.assertIn("模拟总新增：0面",out)
        self.probe.assert_not_called()

    def test_cloud_status_only(self):
        row=vacancy("2026-12-25")
        self.history.return_value=({},[])
        transport=Mock()
        with patch.dict(sys.modules,{"remote_guard_test":SimpleNamespace(call=transport)}):
            sys.modules.pop("stable_guard",None)
            for state,expected in [(None,"CLEAR_REHEARSAL_ONLY"),
                    (dict(phase="pending",before=0),"BLOCKED"),
                    (dict(phase="confirmed",before=0),"BLOCKED")]:
                transport.return_value={"state":state}
                out=self.exercise([row],[evidence(row)],args=["--cloud-readonly"])
                self.assertIn(expected,out)
                self.assertIn("模拟总新增：0面",out)
            transport.return_value={"state":dict(phase="pending",before=3)}
            with self.assertRaises(ValueError):
                self.exercise([row],[evidence(row)],args=["--cloud-readonly"])
        self.assertEqual(transport.call_count,4)
        for action in transport.call_args_list:
            self.assertEqual(action.args[0],"/status")
            self.assertEqual(action.args[1]["before"],0)
        self.probe.assert_not_called()

    def test_changed_personal_history_stops_before_probe(self):
        row=vacancy("2026-12-25")
        self.history.side_effect=[({},[]),({(row["date"],row["venue"],row["time"]):1},[])]
        with self.assertRaisesRegex(RuntimeError,"records changed"):
            self.exercise([row],[evidence(row)])
        self.probe.assert_not_called()

    def test_desktop_links_and_cache(self):
        import monitor_desktop as desktop
        day,slot="2026-12-24","18:00-21:00"
        venue="昭和SC第1競技場"
        form=dict(sisetu="9999",kyocd="99",syumoku="024",rimd="20261224")
        def scan(forms):
            cells={(day,slot):dict(status="AVAILABLE",count=1,public_identities=forms)}
            return desktop.summarize(cells,"9999",{day},include_pairs=True)
        dates=scan([form])
        state=desktop.merge_state({}, {venue:dict(at=100,dates=dates)},110)
        cell=state[venue]["calendar"][day][slot]
        self.assertEqual(desktop.linked_pair(cell),("9999","99"))
        self.assertFalse(scan([form,dict(form,kyocd="98")]))
        self.assertFalse(scan([dict(form,rimd="20261225")]))
        self.assertFalse(scan([dict(form,syumoku="025")]))
        self.assertFalse(scan([dict(form,sisetu="8888")]))
        zero={day:{slot:dict(status="NO_VACANCY",count=0)}}
        merged=desktop.merge_state(state,{venue:dict(at=120,dates=zero)},130)
        self.assertNotIn("public_pair",merged[venue]["calendar"][day][slot])

    def test_current_run_comparison(self):
        import monitor_desktop as desktop
        r=dict(vacancy("2026-12-24"),venue="昭和SC第1競技場")
        d,v,t=r["date"],r["venue"],r["time"]
        snapshot=dict(run_id="123",attempt="1",slots=[r],verified_dates=[d])
        cell=dict(status="AVAILABLE",count=1,public_pair=["9999","99"])
        probe=dict(run_id="123",attempt="1",at=4999,state="EVIDENCE",dates={d:{t:cell}})
        def check():
            path=Mock()
            path.read_text.return_value=json.dumps({v:probe})
            with patch.object(desktop,"RUN_STATE",path), patch.dict(os.environ,GITHUB_RUN_ID="123",GITHUB_RUN_ATTEMPT="1"):
                return self.smart.desktop_checks(snapshot,[evidence(r)],5000).get((d,v,t))
        self.assertEqual(check(),"PUBLIC_MATCH")
        cell["public_pair"]=["9999","98"]
        self.assertEqual(check(),"CODE_CONFLICT")
        del cell["public_pair"]
        self.assertEqual(check(),"INCOMPLETE")
        cell.update(status="NO_VACANCY",count=0)
        self.assertEqual(check(),"VACANCY_CONFLICT")
        probe["attempt"]="2"
        self.assertIsNone(check())
        probe.update(attempt="1",at=3000)
        self.assertIsNone(check())

    def test_confirm_one_session_only(self):
        a,b,c=map(vacancy,("2026-12-25","2026-12-26","2026-12-27"))
        self.history.return_value=({(a["date"],a["venue"],a["time"]):3},[])
        out=self.exercise([a,b,c],[evidence(a),evidence(b),evidence(c)])
        self.assertIn("已有3面，达到上限",out)
        self.probe.assert_called_once_with(b["date"],b["venue"],b["time"])
        self.assertNotIn("使用料",out)
        self.assertNotIn("円",out)
        self.assertIn("模拟总新增：1面",out)
        self.assertIn("未核对确认页",out)

    def test_price_never_changes_court_budget(self):
        row=vacancy("2026-12-25")
        for price in (None,0,999999):
            self.probe.side_effect=lambda d,v,t:dict(date=d,venue=v,time=t,available=1,
                                                    booking_authorized=False,total_yen=price)
            out=self.exercise([row],[evidence(row)])
            self.assertIn("模拟总新增：1面",out)
            self.assertIn("最多可约1面",out)
            self.assertNotIn("円",out)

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

    def test_wrong_quantity(self):
        a=vacancy("2026-12-25")
        self.probe.side_effect=lambda d,v,t:dict(date=d,venue=v,time=t,requested=2,booking_authorized=False)
        self.assertIn("模拟总新增：0面",self.exercise([a],[evidence(a)]))

    def test_history_changed_during_preview(self):
        row=vacancy("2026-12-25")
        self.history.side_effect=[({},set()),({},set()),({(row["date"],row["venue"],row["time"]):1},set())]
        with self.assertRaisesRegex(RuntimeError,"changed during preview"):
            self.exercise([row],[evidence(row)])
        self.probe.assert_called_once()

    def test_confirmation_failure(self):
        a=vacancy("2026-12-25")
        self.probe.side_effect=SystemExit("stop")
        self.assertIn("模拟总新增：0面",self.exercise([a],[evidence(a)]))

if __name__=="__main__":
    unittest.main()
