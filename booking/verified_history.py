"""Advisory identity history only; never authorizes booking."""
from datetime import date
import re
from public_identity import normalized
from mobile_bridge import bridge

def key(venue,slot):
    return normalized(venue)+"|"+slot

def retain(records,venue,slot,today,mobile_rows,archive):
    item=records.get(key(venue,slot))
    if not item: return "TIMEOUT"
    if item.get("revoked"): return "CONFLICT"
    pair=tuple(item["pair"])
    age=(date.fromisoformat(today)-date.fromisoformat(item["verified_on"])).days
    if not 0<=age<7: return "EXPIRED_VERIFIED"
    if len(pair)!=2 or not re.fullmatch(r"[0-9]{4}",pair[0]) or not re.fullmatch(r"[0-9]{2}",pair[1]): return "CONFLICT"
    pairs,independent,conflict=bridge(mobile_rows,venue,slot,pair[0],[pair])
    if conflict or any(a[0]==pair[0] and ((a[2]==slot and a[3]!=pair[1]) or (a[2]!=slot and a[3]==pair[1])) for a in archive):
        item["revoked"]=True
        return "CONFLICT"
    return "STALE_VERIFIED" if independent else "EXPIRED_VERIFIED"

def daily_reuse(records,venue,slot,today,mobile_rows,archive):
    item=records.get(key(venue,slot))
    if not item or item.get("verified_on")!=today: return None
    state=retain(records,venue,slot,today,mobile_rows,archive)
    return state if state in ("STALE_VERIFIED","CONFLICT") else None

def update(records,venue,slot,state,pp,today):
    k=key(venue,slot)
    if state=="CONFLICT":
        if k in records: records[k]["revoked"]=True
    elif state=="VERIFIED" and len(pp)==1:
        pair=list(pp[0])
        old=records.get(k)
        if old and (old.get("revoked") or old["pair"]!=pair):
            old["revoked"]=True
            return "CONFLICT"
        records[k]={"venue":venue,"slot":slot,"pair":pair,"verified_on":today,"revoked":False,"booking_authorized":False}
    return state

def selftest():
    v="TEST"; s="18:00-21:00"; d="2026-12-03"; records={}
    row=(d,normalized(v),"1001","05",s,v,"AREA")
    assert update(records,v,s,"VERIFIED",[("1001","05")],d)=="VERIFIED"
    assert retain(records,v,s,d,[row],[])=="STALE_VERIFIED"
    assert retain(records,v,s,"2026-12-10",[row],[])=="EXPIRED_VERIFIED"
    assert retain(records,v,s,d,[],[])=="EXPIRED_VERIFIED"
    assert retain(records,v,s,d,[row],[("1001",d,s,"11")])=="CONFLICT"
    assert retain(records,v,s,d,[row],[])=="CONFLICT"
    assert update(records,v,s,"VERIFIED",[("1001","05")],d)=="CONFLICT"
    v="中村SC第1競技場"
    row=(d,normalized(v),"1001","05",s,v,"AREA")
    records={}
    update(records,v,s,"VERIFIED",[("1001","05")],d)
    assert daily_reuse(records,v,s,d,[row],[])=="STALE_VERIFIED"
    assert daily_reuse(records,v,s,"2026-12-04",[row],[]) is None
    assert daily_reuse(records,v,s,d,[row],[("1001",d,s,"11")])=="CONFLICT"
    v="TEST"; records={}
    row=(d,normalized(v),"1001","05",s,v,"AREA")
    update(records,v,s,"VERIFIED",[("1001","05")],d)
    assert daily_reuse(records,v,s,d,[row],[])=="STALE_VERIFIED"
    assert daily_reuse(records,v,s,d,[],[]) is None
    print("OFFLINE DAILY REUSE SAFETY PASSED",flush=True)
    print("OFFLINE VERIFIED TIMEOUT SAFETY PASSED",flush=True)
