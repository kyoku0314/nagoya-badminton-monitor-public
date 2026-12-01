"""Pure offline evidence classification; never authorizes a booking."""
import re

def reconcile(public_pairs, booking_pairs, history_match, independent_bridge=()):
    public=set(map(tuple,public_pairs))
    booking=set(map(tuple,booking_pairs))
    bridge=set((tuple(a),tuple(b)) for a,b in independent_bridge)
    if len(public)>1 or len(booking)>1:
        return "CONFLICT"
    if not history_match or not public:
        return "UNVERIFIED"
    if booking and bridge:
        a,b=next(iter(public)),next(iter(booking))
        return "VERIFIED" if (a,b) in bridge and len(bridge)==1 else "CONFLICT"
    return "CANDIDATE"

def public_pairs(cells,slot,selected):
    # Only a link explicitly associated with its time cell proves a public slot code.
    return sorted({(f["sisetu"],f["kyocd"]) for c in cells if c["slot"]==slot
        for f in c.get("public_identities",[]) if f.get("sisetu")==selected
        and f.get("syumoku")=="024" and f.get("rimd")==c["date"].replace("-","")
        and re.fullmatch(r"[0-9]{2}",f.get("kyocd",""))})

def selftest():
    p=[("1401","05")]
    b=[("1401","05")]
    assert reconcile(p,b,True)=="CANDIDATE"
    assert reconcile(p,b,True,[(p[0],b[0])])=="VERIFIED"
    assert reconcile(p,b,True,[(p[0],("9999","05"))])=="CONFLICT"
    assert reconcile(p+[("1401","02")],b,True)=="CONFLICT"
    assert reconcile([],b,True)=="UNVERIFIED"
    assert reconcile(p,b,False)=="UNVERIFIED"
    assert public_pairs([{"slot":"18:00-21:00","date":"2026-12-04","date_public_forms":[{"sisetu":"1401","kyocd":"05"}]}],"18:00-21:00","1401")==[]
    print("OFFLINE IDENTITY SAFETY TEST PASSED")

if __name__=="__main__": selftest()
