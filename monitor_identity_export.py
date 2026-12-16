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

def audit_catalog(catalog, today):
    """Historical catalog audit only; no candidate authorizes booking."""
    from collections import defaultdict
    result = {}
    for venue in catalog["venues"]:
        slots = defaultdict(set)
        observed = defaultdict(list)
        for sh,kyo,slot,raw,area in venue["codes"]:
            if re.fullmatch(r"[0-9]{4}",sh) and re.fullmatch(r"[0-9]{2}",kyo):
                slots[slot].add((sh,kyo))
                try:
                    stamp = date.fromisoformat(venue.get("seen",{}).get("|".join((sh,kyo,slot,raw,area)),""))
                    if stamp <= today:
                        observed[slot].append(stamp)
                except (ValueError, TypeError):
                    pass
        audit = {}
        for slot in sorted(SLOTS | set(slots)):
            pairs = slots[slot]
            collision = any(pairs & other for s,other in slots.items() if s != slot)
            latest = max(observed[slot],default=None)
            expired = latest is None or (today-latest).days >= 30
            audit[slot] = {"last_observed":latest.isoformat() if latest else None,
                           "recheck_required":bool(pairs) and expired,
                           "status":"CONFLICT" if len(pairs)>1 or collision else
                           ("EXPIRED_CANDIDATE" if expired else "HISTORICAL_CANDIDATE") if pairs else "NO_OBSERVATION",
                           "pairs":sorted(pairs)}
        result[venue["name"]] = audit
    return {"as_of":today.isoformat(),"catalog_observed":catalog.get("observed_date"),
            "booking_authorized":False,"venues":result}

def audit_selftest():
    catalog={"venues":[{"name":"test","codes":[["0702","10","12:00-15:00","test","天白区"]]}]}
    catalog["venues"][0]["seen"]={"0702|10|12:00-15:00|test|天白区":date.today().isoformat()}
    result=audit_catalog(catalog,date.today())
    assert not result["booking_authorized"]
    assert result["venues"]["test"]["12:00-15:00"]["status"]=="HISTORICAL_CANDIDATE"
    assert result["venues"]["test"]["18:00-21:00"]["status"]=="NO_OBSERVATION"
    from datetime import timedelta
    assert audit_catalog(catalog,date.today()+timedelta(days=30))["venues"]["test"]["12:00-15:00"]["status"]=="EXPIRED_CANDIDATE"
    catalog["venues"][0]["codes"].append(["0702","10","18:00-21:00","test","天白区"])
    assert audit_catalog(catalog,date.today())["venues"]["test"]["18:00-21:00"]["status"]=="CONFLICT"

if __name__=="__main__":
    selftest()
    audit_selftest()
    catalog_path=Path(__file__).resolve().parent/"booking"/"venue_catalog.json"
    print("HISTORICAL_IDENTITY_AUDIT",json.dumps(audit_catalog(json.loads(catalog_path.read_text(encoding="utf-8")),date.today()),ensure_ascii=False))
