"""Read-only automatic diagnostic gate; no account or booking operations."""
import json, os, unicodedata
from datetime import datetime, timezone, timedelta
from pathlib import Path
from public_snapshot import read_candidate
from site_calendar import query_days

TARGETS={"東SC第1競技場","瑞穂アリーナ第1競技場","天白SC第2競技場","昭和SC第1競技場","昭和SC第2競技場","天白SC第1競技場"}
def norm(s): return "".join(unicodedata.normalize("NFKC",s).split())
def decide(rows,state,now):
    today=now.astimezone(timezone(timedelta(hours=9))).date()
    allowed={d.isoformat() for d in query_days(today,lead=2) if (d-today).days<=30}
    keys=sorted({r["date"]+"|"+norm(r["venue"])+"|"+r["time"] for r in rows.values() if r["date"] in allowed and norm(r["venue"]) in TARGETS and r["time"]=="18:00-21:00"})
    if not keys: return False,"NO_TARGET"
    if now.timestamp()-state.get("last",0)<1800: return False,"COOLDOWN"
    return True,"TARGET"
def selftest():
    now=datetime(2026,12,7,10,tzinfo=timezone.utc)
    row={"date":"2026-12-10","venue":"東SC第1競技場","time":"18:00-21:00"}
    assert decide({"a":row},{},now)==(True,"TARGET")
    assert decide({"a":row,"b":row},{"last":now.timestamp()},now)==(False,"COOLDOWN")
    assert decide({"a":row},{"last":now.timestamp()},now+timedelta(minutes=30))[0]
    assert not decide({"a":dict(row,time="09:00-12:00")},{},now)[0]
    assert not decide({"a":dict(row,date="2026-12-29")},{},now)[0]
    assert not decide({}, {},now)[0]
    print("OFFLINE NIGHT AUTO GATE PASSED")
if __name__=="__main__":
    selftest()
    now=datetime.now(timezone.utc)
    p=Path("night_auto_state.json")
    state=json.loads(p.read_text()) if p.exists() else {}
    try: rows=read_candidate(Path("public_vacancy_snapshot.json"),now)
    except (OSError,ValueError,TypeError,KeyError): rows={}
    go,reason=decide(rows,state,now)
    print("NIGHT AUTO GATE",reason)
    if go: p.write_text(json.dumps({"last":now.timestamp()}))
    with open(os.environ["GITHUB_OUTPUT"],"a") as f: f.write("ready="+str(go).lower()+"\n")
