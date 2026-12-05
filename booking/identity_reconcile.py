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

SLOTS={"09:00-12:00","12:00-15:00","15:00-18:00","18:00-21:00"}

def structural_candidate(cells,slot,selected,day):
    anchors={s:set(public_pairs(cells,s,selected)) for s in SLOTS}
    used=[p for values in anchors.values() for p in values]
    if any(len(v)>1 for v in anchors.values()) or len(used)!=len(set(used)):
        return [],True
    direct,conflict=cross_date_pairs(cells,slot,selected,day)
    if direct or conflict: return direct,conflict
    rows=[c for c in cells if c["date"]==day]
    if len(rows)!=4 or {c["slot"] for c in rows}!=SLOTS or slot not in SLOTS:
        return [],False
    sets=[]
    for row in rows:
        forms=row.get("date_public_forms",[])
        codes=[(f.get("sisetu"),f.get("kyocd")) for f in forms if f.get("sisetu")==selected and f.get("syumoku")=="024" and f.get("rimd")==day.replace("-","") and re.fullmatch(r"[0-9]{2}",f.get("kyocd",""))]
        if len(codes)!=len(set(codes)): return [],True
        if len(codes)!=4: return [],False
        sets.append(set(codes))
    if any(s!=sets[0] for s in sets): return [],True
    if not set(used)<=sets[0]: return [],True
    if len(used)!=3 or anchors[slot]: return [],False
    return sorted(sets[0]-set(used)),False

def structural_selftest():
    day="2026-12-04"
    mapping={"09:00-12:00":"02","12:00-15:00":"10","15:00-18:00":"11","18:00-21:00":"05"}
    def field(k): return dict(sisetu="1401",kyocd=k,syumoku="024",rimd="20261204")
    forms=[field(k) for k in mapping.values()]
    cells=[dict(date=day,slot=s,date_public_forms=forms,public_identities=[field(k)] if k!="05" else []) for s,k in mapping.items()]
    slot="18:00-21:00"
    assert structural_candidate(cells,slot,"1401",day)==([("1401","05")],False)
    assert structural_candidate(cells,slot,"0901",day)==([],False)
    assert structural_candidate(cells[1:],slot,"1401",day)==([],False)
    bad=dict(cells[0],public_identities=[field("10")])
    assert structural_candidate([bad]+cells[1:],slot,"1401",day)==([],True)
    print("OFFLINE STRUCTURAL CANDIDATE SAFETY PASSED")

def merge_public_anchors(cells, selected, archive):
    # Archive only explicit public links, never inferred candidates.
    from datetime import date
    rows={}
    for c in cells:
        for _,code in public_pairs([c],c["slot"],selected):
            if c["slot"] in SLOTS:
                rows[(selected,c["date"],c["slot"],code)]=True
    for row in archive:
        if not isinstance(row,list) or len(row)!=4: raise ValueError("INVALID_ARCHIVE")
        facility,day,slot,code=row
        if not re.fullmatch(r"[0-9]{4}",facility) or slot not in SLOTS or not re.fullmatch(r"[0-9]{2}",code): raise ValueError("INVALID_ARCHIVE")
        if date.fromisoformat(day).isoformat()!=day: raise ValueError("INVALID_ARCHIVE_DATE")
        rows[tuple(row)]=True
    merged=[dict(c,public_identities=list(c.get("public_identities",[]))) for c in cells]
    bykey={(c["date"],c["slot"]):c for c in merged}
    for facility,day,slot,code in rows:
        if facility!=selected: continue
        if (day,slot) not in bykey:
            c=dict(date=day,slot=slot,public_identities=[])
            merged.append(c)
            bykey[(day,slot)]=c
        c=bykey[(day,slot)]
        field=dict(sisetu=facility,rimd=day.replace("-",""),syumoku="024",kyocd=code)
        if field not in c["public_identities"]: c["public_identities"].append(field)
    return merged,[list(r) for r in sorted(rows)]

def archive_selftest():
    day="2026-12-10"
    slots=sorted(SLOTS)
    forms=[dict(sisetu="1401",rimd="20261210",syumoku="024",kyocd=k) for k in ("02","10","11","05")]
    cells=[dict(date=day,slot=s,date_public_forms=forms) for s in slots]
    archive=[["1401","2026-12-04",s,k] for s,k in zip(slots[:3],("02","10","11"))]
    merged,saved=merge_public_anchors(cells,"1401",archive)
    assert structural_candidate(merged,slots[3],"1401",day)==([("1401","05")],False)
    assert len(saved)==3
    merged,_=merge_public_anchors(cells,"1401",archive+[["1401","2026-12-05",slots[0],"10"]])
    assert structural_candidate(merged,slots[3],"1401",day)==([],True)
    merged,_=merge_public_anchors(cells,"1401",[["0901",d,s,k] for _,d,s,k in archive])
    assert structural_candidate(merged,slots[3],"1401",day)==([],False)
    print("OFFLINE PUBLIC ARCHIVE SAFETY PASSED")

def supplement_plan(day,today,slot,anchors,cells,selected,covered):
    from datetime import date,timedelta
    from collections import Counter
    now=date.fromisoformat(today)
    missing=SLOTS-{s for s in SLOTS if anchors.get(s)}
    if not missing: return []
    # Only actual linked cells contribute to weekday scores; no inferred IDs.
    observed={(c["date"],c["slot"]) for c in cells if public_pairs([c],c["slot"],selected)}
    scores=Counter(date.fromisoformat(d).weekday() for d,s in observed)
    blocked=set(covered)|{c["date"] for c in cells}
    options=[]
    from site_calendar import query_days
    available=query_days(now, lead=2)
    allowed={d.isoformat() for d in available}
    for start in available:
        offset=(start-now).days
        window={(start+timedelta(days=i)).isoformat() for i in range(14)}
        fresh=(window & allowed)-blocked
        if not fresh: continue
        score=sum(scores[date.fromisoformat(d).weekday()] for d in fresh)
        options.append((score,len(fresh),-offset,start.isoformat()))
    if not options: return []
    # Prefer fresh evidence even when fewer than seven uncovered dates remain.
    return [(max(options)[3],slot if slot in missing else sorted(missing)[0])]

def supplement_selftest():
    day="2026-12-16"
    today="2026-12-02"
    slot="18:00-21:00"
    from datetime import date,timedelta
    covered={(date.fromisoformat(today)+timedelta(days=i)).isoformat() for i in range(62)}
    assert supplement_plan(day,today,slot,{},[],"1001",covered)==[]
    p=supplement_plan(day,today,slot,{},[],"1001",set())
    assert p==[("2026-12-04",slot)]
    assert supplement_plan(day,today,slot,{s:[1] for s in SLOTS},[],"1001",set())==[]
    assert all(not ("2026-12-29"<=d<="2027-01-03") for d,s in supplement_plan(day,"2026-12-27",slot,{},[],"1001",set()))
    print("OFFLINE SUPPLEMENT PLAN SAFETY PASSED")

def cache_regression_selftest():
    day="2026-12-06"
    slot="15:00-18:00"
    forms=[dict(sisetu="0702",rimd="20261206",syumoku="024",kyocd=k) for k in ("02","05","10","11")]
    fresh=[dict(date=day,slot=s,date_public_forms=forms) for s in sorted(SLOTS)]
    old=[["0702","2026-12-20",slot,"11"]]
    assert structural_candidate(fresh,slot,"0702",day)==([],False)
    merged,saved=merge_public_anchors(fresh,"0702",old)
    assert structural_candidate(merged,slot,"0702",day)==([("0702","11")],False)
    assert saved==old
    merged,saved=merge_public_anchors(fresh,"0702",saved+old)
    assert saved==old
    assert structural_candidate(merged,slot,"0702",day)==([("0702","11")],False)
    merged,_=merge_public_anchors(fresh,"0702",old+[["0702","2026-12-21",slot,"05"]])
    assert structural_candidate(merged,slot,"0702",day)==([],True)
    print("OFFLINE CACHE REGRESSION SAFETY PASSED")

def selftest():
    cache_regression_selftest()
    supplement_selftest()
    archive_selftest()
    structural_selftest()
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

if __name__=="__main__":
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    selftest()
