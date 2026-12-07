"""Anonymous public result evidence; no network or booking actions."""
import json
import re
from datetime import date, datetime
from pathlib import Path
import unicodedata

PATH = Path("public_monitor_identity.json")
SLOTS = {"09:00-12:00","12:00-15:00","15:00-18:00","18:00-21:00"}

def validate_row(row):
    if not isinstance(row,(tuple,list)) or len(row)!=7 or not all(isinstance(x,str) for x in row):
        return False
    day,name,sh,kyo,slot,raw,area=row
    try:
        if date.fromisoformat(day).isoformat()!=day: return False
    except ValueError: return False
    return (bool(re.fullmatch(r"[0-9]{4}",sh)) and bool(re.fullmatch(r"[0-9]{2}",kyo))
            and slot in SLOTS and name=="".join(unicodedata.normalize("NFKC",raw).split())
            and all(0<len(x)<=120 and not any(ord(c)<32 for c in x) for x in (name,raw,area)))

def build(rows, verified_dates, observed):
    return {"schema":1,"source":"sps04002","observed":observed.isoformat(),
            "rows":sorted({tuple(r) for r in rows if validate_row(r) and r[0] in verified_dates})}

def validate(data, now):
    if set(data)!={"schema","source","observed","rows"} or data["schema"]!=1 or data["source"]!="sps04002":
        raise ValueError("schema")
    observed=datetime.fromisoformat(data["observed"])
    if observed.utcoffset() is None or now.utcoffset() is None or not 0<=(now-observed).total_seconds()<=1800:
        raise ValueError("age")
    if not isinstance(data["rows"],list) or len(data["rows"])>10000 or not all(validate_row(r) for r in data["rows"]):
        raise ValueError("rows")
    return [tuple(r) for r in data["rows"]]

def selftest():
    from datetime import timezone,timedelta
    now=datetime.now(timezone.utc)
    row=("2026-12-10","東SC第1競技場","1401","05","18:00-21:00","東SC第1競技場","東区")
    data=build([row,row],{row[0]},now)
    assert validate(data,now)==[row]
    assert not build([row],set(),now)["rows"]
    assert not validate_row(row+("secret",))
    try: validate(data,now+timedelta(minutes=31))
    except ValueError: pass
    else: raise AssertionError("stale evidence")
    print("OFFLINE MONITOR IDENTITY EXPORT PASSED")

if __name__=="__main__": selftest()
