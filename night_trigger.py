"""Read-only automatic diagnostic gate; no account or booking operations."""
import json, os, unicodedata, math
from datetime import datetime, timezone, timedelta
from pathlib import Path
from public_snapshot import read_candidate
from site_calendar import query_days

TARGETS={"東SC第1競技場","瑞穂アリーナ第1競技場","天白SC第2競技場","昭和SC第1競技場","昭和SC第2競技場","天白SC第1競技場"}
def norm(s): return "".join(unicodedata.normalize("NFKC",s).split())
def validate_state(state,now):
    if not isinstance(state,dict): raise ValueError("INVALID_COOLDOWN_STATE")
    for value in (state.get("last",0), *state.get("targets",{}).values(), *state.get("sources",{}).values()):
        if type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=now.timestamp():
            raise ValueError("INVALID_COOLDOWN_TIMESTAMP")
    return state

def recheck(path,raw,now):
    keys=json.loads(raw)
    rows=read_candidate(path,now)
    allowed,_=eligible(rows,{},now)
    if not isinstance(keys,list) or not keys or not all(isinstance(k,str) for k in keys) or not set(keys)<=set(allowed):
        raise ValueError("AUTO_TARGET_RECHECK_FAILED")
    return keys

def eligible(rows,state,now,verified=None,source=None):
    validate_state(state,now)
    if source and source in state.get("sources",{}): return [],"SOURCE_REPLAY"
    today=now.astimezone(timezone(timedelta(hours=9))).date()
    allowed={d.isoformat() for d in query_days(today,lead=2) if (d-today).days<=30}
    keys=sorted({r["date"]+"|"+norm(r["venue"])+"|"+r["time"] for r in rows.values() if r["date"] in allowed and norm(r["venue"]) in TARGETS and r["time"]=="18:00-21:00"})
    verified=verified or {}
    keys=[k for k in keys if not (verified.get(k.split("|",1)[1],{}).get("verified_on")==today.isoformat() and verified.get(k.split("|",1)[1],{}).get("revoked") is False)]
    if not keys: return [],"NO_TARGET"
    if now.timestamp()-state.get("last",0)<1800: return [],"COOLDOWN"
    keys=[k for k in keys if now.timestamp()-state.get("targets",{}).get(k,0)>=1800]
    return keys,"TARGET" if keys else "COOLDOWN"

def decide(rows,state,now):
    keys,reason=eligible(rows,state,now)
    return bool(keys),reason
def selftest():
    now=datetime(2026,12,7,10,tzinfo=timezone.utc)
    row={"date":"2026-12-10","venue":"東SC第1競技場","time":"18:00-21:00"}
    assert decide({"a":row},{},now)==(True,"TARGET")
    assert decide({"a":row,"b":row},{"last":now.timestamp()},now)==(False,"COOLDOWN")
    assert decide({"a":row},{"last":now.timestamp()},now+timedelta(minutes=30))[0]
    assert not decide({"a":dict(row,time="09:00-12:00")},{},now)[0]
    assert not decide({"a":dict(row,date="2026-12-29")},{},now)[0]
    assert not decide({}, {},now)[0]
    k="2026-12-10|東SC第1競技場|18:00-21:00"
    assert eligible({"a":row,"b":row},{},now)[0]==[k]
    assert not eligible({"a":row},{"targets":{k:now.timestamp()}},now)[0]
    assert not eligible({"a":row},{},now,{"東SC第1競技場|18:00-21:00":{"verified_on":"2026-12-07","revoked":False}})[0]
    assert eligible({"a":row},{},now,{"東SC第1競技場|18:00-21:00":{"verified_on":"2026-12-06","revoked":False}})[0]
    assert eligible({"a":row},{"sources":{"123":now.timestamp()}},now+timedelta(hours=1),source="123")==([],"SOURCE_REPLAY")
    for bad in (float("nan"),-1,now.timestamp()+1):
        try: validate_state({"last":bad},now)
        except ValueError: pass
        else: raise AssertionError("invalid state accepted")
    print("OFFLINE NIGHT AUTO GATE PASSED")
if __name__=="__main__":
    selftest()
    now=datetime.now(timezone.utc)
    p=Path("night_auto_state.json")
    state=json.loads(p.read_text()) if p.exists() else {}
    try: rows=read_candidate(Path("public_vacancy_snapshot.json"),now)
    except (OSError,ValueError,TypeError,KeyError): rows={}
    v=Path("public_verified_history.json")
    verified=json.loads(v.read_text()) if v.exists() else {}
    source=os.environ.get("SOURCE_RUN")
    if not source or not source.isdigit(): raise ValueError("INVALID_SOURCE_RUN")
    keys,reason=eligible(rows,state,now,verified,source)
    go=bool(keys)
    print("NIGHT AUTO GATE",reason)
    if go:
        stamps={k:t for k,t in state.get("targets",{}).items() if now.timestamp()-t<1800}
        stamps.update({k:now.timestamp() for k in keys})
        sources={k:t for k,t in state.get("sources",{}).items() if now.timestamp()-t<86400*7}
        sources[source]=now.timestamp()
        p.write_text(json.dumps({"last":now.timestamp(),"targets":stamps,"sources":sources}))
    print("NIGHT AUTO TARGETS",json.dumps(keys,ensure_ascii=False))
    with open(os.environ["GITHUB_OUTPUT"],"a") as f: f.write("ready="+str(go).lower()+"\n"+"targets="+json.dumps(keys,ensure_ascii=False)+"\n")
