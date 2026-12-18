"""Public availability hints only; never booking identity or account data."""
import json
import re
from datetime import datetime, timezone, date
from pathlib import Path

PATH = Path("public_vacancy_snapshot.json")
KEYS = {"date", "venue", "time"}
SLOTS = {"09:00-12:00","12:00-15:00","15:00-18:00","18:00-21:00"}

def build(rows, verified_dates, observed):
    slots = []
    for row in rows:
        if row.get("date") not in verified_dates: continue
        if not all(isinstance(row.get(k), str) for k in KEYS): continue
        if row["time"] not in SLOTS: continue
        slots.append({k:row[k] for k in sorted(KEYS)})
    data={"schema":1,"observed":observed.isoformat(),"slots":slots}
    validate(data,observed)
    return data

def validate(data, now):
    if not isinstance(data,dict) or set(data)!={"schema","observed","slots"} or data["schema"]!=1: raise ValueError("schema")
    observed=datetime.fromisoformat(data["observed"])
    if observed.utcoffset() is None or now.utcoffset() is None: raise ValueError("timezone")
    age=(now-observed).total_seconds()
    print("PUBLIC SNAPSHOT AGE", observed.isoformat(), "seconds", round(age,1), "limit", 1800, flush=True)
    if age<0: raise ValueError("future")
    if age>1800: raise ValueError("stale")
    if not isinstance(data["slots"],list) or len(data["slots"])>10000: raise ValueError("slots")
    result={}
    for row in data["slots"]:
        if not isinstance(row,dict) or set(row)!=KEYS or not all(isinstance(v,str) for v in row.values()): raise ValueError("row")
        date.fromisoformat(row["date"])
        if row["time"] not in SLOTS or not 0<len(row["venue"])<=120 or any(ord(c)<32 for c in row["venue"]): raise ValueError("value")
        result["|".join(row[k] for k in sorted(KEYS))]=row
    return result

def read_candidate(path, now):
    if path.stat().st_size>2000000: raise ValueError("size")
    return validate(json.loads(path.read_text()),now)

def select_candidate(paths,now):
    best=None
    for path in paths:
        try:
            if path.stat().st_size>2000000: raise ValueError("size")
            data=json.loads(path.read_text())
            rows=validate(data,now)
            observed=datetime.fromisoformat(data["observed"])
            if best is None or observed>best[0]:
                best=(observed,path,rows)
        except (OSError,ValueError,TypeError,KeyError,OverflowError) as exc:
            reason=str(exc) if type(exc) is ValueError and str(exc) in {"schema","timezone","future","stale","slots","row","value","size"} else type(exc).__name__
            print("PUBLIC SNAPSHOT IGNORED",reason,flush=True)
    if best is not None:
        print("PUBLIC SNAPSHOT ACCEPTED",len(best[2]),flush=True)
        return best[1],best[2]
    return None,{}

def load():
    return select_candidate([PATH],datetime.now(timezone.utc))[1]

def selftest():
    from datetime import timedelta
    now=datetime.now(timezone.utc)
    row={"date":"2026-12-10","venue":"東SC第1競技場","time":"18:00-21:00","account":"never export"}
    data=build([row],{row["date"]},now)
    assert len(validate(data,now))==1 and "account" not in data["slots"][0]
    assert not build([row],set(),now)["slots"]
    for bad in (dict(data,observed=(now-timedelta(minutes=31)).isoformat()),dict(data,observed=(now+timedelta(seconds=1)).isoformat()),dict(data,slots=[row]),dict(data,slots=[None]),dict(data,observed=now.replace(tzinfo=None).isoformat()),dict(data,slots=[dict(data["slots"][0],time="invalid")])):
        try: validate(bad,now)
        except (ValueError,TypeError): pass
        else: raise AssertionError("invalid snapshot accepted")
    assert validate(data,now+timedelta(minutes=30))
    assert len(validate(dict(data,slots=data["slots"]*2),now))==1
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as tmp:
        a,b=Path(tmp)/"a.json",Path(tmp)/"b.json"
        a.write_text(json.dumps(dict(data,observed=(now-timedelta(minutes=31)).isoformat())))
        b.write_text(json.dumps(data))
        assert select_candidate([a,b],now)[0]==b
        assert select_candidate([a],now)==(None,{})
        a.write_text(json.dumps(dict(data,observed=(now-timedelta(minutes=10)).isoformat())))
        assert select_candidate([a,b],now)[0]==b
        assert select_candidate([b,a],now)[0]==b
        b.write_text(json.dumps(dict(data,observed=(now+timedelta(seconds=1)).isoformat())))
        assert select_candidate([b,a],now)[0]==a
    print("OFFLINE SNAPSHOT FALLBACK PASSED",flush=True)
    print("OFFLINE PUBLIC SNAPSHOT SAFETY PASSED",flush=True)

if __name__=="__main__": selftest()
