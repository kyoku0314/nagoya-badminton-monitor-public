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

def cross_date_pairs(cells,slot,selected,day):
    # Same facility only. A linked cell anchors a code to a named time.
    anchors={}
    for cell in cells:
        for pair in public_pairs([cell],cell["slot"],selected):
            anchors.setdefault(cell["slot"],set()).add(tuple(pair))
    pairs=anchors.get(slot,set())
    if len(pairs)>1 or any(pairs & values for t,values in anchors.items() if t!=slot):
        return [],True
    target=[c for c in cells if c["date"]==day and c["slot"]==slot]
    if len(target)!=1 or len(pairs)!=1:
        return [],False
    pair=next(iter(pairs))
    matches=[f for f in target[0].get("date_public_forms",[]) if
        (f.get("sisetu"),f.get("kyocd"))==pair and f.get("syumoku")=="024"
        and f.get("rimd")==day.replace("-","")]
    if len(matches)>1: return [],True
    return [pair] if len(matches)==1 else [],False

def kita_reference_selftest():
    # Sanitized historical public calendar, 2026-12-08 through 2026-12-21.
    # Each anchor was an actual numeric link, not a form-index inference.
    observed=[
        ("2026-12-10","09:00-12:00","02"),
        ("2026-12-16","09:00-12:00","02"),
        ("2026-12-17","09:00-12:00","02"),
        ("2026-12-15","12:00-15:00","10"),
        ("2026-12-09","15:00-18:00","11"),
        ("2026-12-10","15:00-18:00","11"),
        ("2026-12-17","15:00-18:00","11"),
        ("2026-12-08","18:00-21:00","05"),
    ]
    def fields(day,code):
        return dict(sisetu="0901",syumoku="024",rimd=day.replace("-",""),kyocd=code)
    cells=[dict(date=d,slot=s,public_identities=[fields(d,k)]) for d,s,k in observed]
    day="2026-12-08"
    expected={"09:00-12:00":"02","12:00-15:00":"10","15:00-18:00":"11","18:00-21:00":"05"}
    forms=[fields(day,k) for k in expected.values()]
    for slot,code in expected.items():
        target=next((c for c in cells if c["date"]==day and c["slot"]==slot),None)
        if target is None:
            target=dict(date=day,slot=slot)
            cells.append(target)
        target["date_public_forms"]=forms
        pairs,conflict=cross_date_pairs(cells,slot,"0901",day)
        assert not conflict and pairs==[("0901",code)]
        assert reconcile(pairs,[],True)=="CANDIDATE"
        assert cross_date_pairs(cells,slot,"1401",day)==([],False)
    bad=dict(date="2026-12-09",slot="09:00-12:00",public_identities=[fields("2026-12-09","05")])
    assert cross_date_pairs(cells+[bad],"18:00-21:00","0901",day)==([],True)
    print("OFFLINE KITA FOUR SLOT REFERENCE PASSED")

def selftest():
    kita_reference_selftest()
    p=[("1401","05")]
    b=[("1401","05")]
    assert reconcile(p,b,True)=="CANDIDATE"
    assert reconcile(p,b,True,[(p[0],b[0])])=="VERIFIED"
    assert reconcile(p,b,True,[(p[0],("9999","05"))])=="CONFLICT"
    assert reconcile(p+[("1401","02")],b,True)=="CONFLICT"
    assert reconcile([],b,True)=="UNVERIFIED"
    assert reconcile(p,b,False)=="UNVERIFIED"
    assert public_pairs([{"slot":"18:00-21:00","date":"2026-12-04","date_public_forms":[{"sisetu":"1401","kyocd":"05"}]}],"18:00-21:00","1401")==[]
    # Sanitized evidence shape from public calendar: linked 0702 afternoon code 10.
    field={"sisetu":"0702","kyocd":"10","syumoku":"024","rimd":"20261209"}
    anchor={"date":"2026-12-09","slot":"12:00-15:00","public_identities":[field]}
    target={"date":"2026-12-04","slot":"12:00-15:00","date_public_forms":[dict(field,rimd="20261204")]}
    assert cross_date_pairs([anchor,target],target["slot"],"0702",target["date"])==([("0702","10")],False)
    assert cross_date_pairs([target],target["slot"],"0702",target["date"])==([],False)
    assert cross_date_pairs([anchor,target],target["slot"],"0261",target["date"])==([],False)
    conflict=dict(anchor,slot="15:00-18:00")
    assert cross_date_pairs([anchor,target,conflict],target["slot"],"0702",target["date"])==([],True)
    print("OFFLINE CROSS DATE SAFETY TEST PASSED")
    print("OFFLINE IDENTITY SAFETY TEST PASSED")

if __name__=="__main__": selftest()
