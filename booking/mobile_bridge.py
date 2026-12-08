"""Anonymous mobile search evidence, never submits result forms."""
import json, re, urllib.request, urllib.parse, urllib.error, http.cookiejar, socket, time, errno, ssl
from datetime import date, timedelta
from pathlib import Path
from collections import defaultdict
from public_identity import extract, normalized, NoRedirect, sync_playwright
from monitor import BASE, HEADERS, Parser, valid_results

def fetch_public(opener,path,fields=None):
    if path not in ("sps04001","sps04002") or (path=="sps04002") != (fields is not None):
        raise RuntimeError("READONLY_PATH_DENIED")
    data=urllib.parse.urlencode(fields,encoding="shift_jis").encode("ascii") if fields is not None else None
    req=urllib.request.Request(BASE+path,data=data,headers=HEADERS)
    try:
        response=opener.open(req,timeout=25)
    except Exception as exc:
        raise PublicNetworkError(classify_error(exc,"connect")) from exc
    with response:
        try:
            return response.read().decode("shift_jis",errors="replace")
        except Exception as exc:
            raise PublicNetworkError(classify_error(exc,"read")) from exc

class PublicNetworkError(Exception):
    pass

def classify_error(exc,phase):
    if isinstance(exc,urllib.error.HTTPError): return "HTTP_"+str(exc.code)
    reason=exc.reason if isinstance(exc,urllib.error.URLError) else exc
    if isinstance(reason,socket.gaierror): return "DNS"
    if isinstance(reason,ssl.SSLError): return "TLS"
    if isinstance(reason,TimeoutError): return "READ_TIMEOUT" if phase=="read" else "OPEN_TIMEOUT"
    if isinstance(reason,OSError) and reason.errno in (errno.ECONNREFUSED,errno.ECONNRESET,errno.ENETUNREACH,errno.EHOSTUNREACH): return "CONNECTION"
    return "NETWORK_OTHER"

def retryable(code):
    return code in ("DNS","CONNECTION","OPEN_TIMEOUT","READ_TIMEOUT","HTTP_502","HTTP_503","HTTP_504")

SOURCE="sps04002"
TTL=7

def merge_cache(old,fresh,today):
    now=date.fromisoformat(today)
    records={}
    for item in old:
        if item["source"]!=SOURCE: raise ValueError("INVALID_MOBILE_SOURCE")
        observed=date.fromisoformat(item["observed"])
        row=tuple(item["row"])
        if len(row)!=7 or row[1]!=normalized(row[5]) or not re.fullmatch(r"[0-9]{4}",row[2]) or not re.fullmatch(r"[0-9]{2}",row[3]): raise ValueError("INVALID_MOBILE_ROW")
        date.fromisoformat(row[0])
        if observed>now: raise ValueError("FUTURE_MOBILE_EVIDENCE")
        if (now-observed).days<TTL:
            records[row]=max(records.get(row,""),item["observed"])
    for row in fresh:
        row=tuple(row)
        if len(row)!=7 or row[1]!=normalized(row[5]) or not re.fullmatch(r"[0-9]{4}",row[2]) or not re.fullmatch(r"[0-9]{2}",row[3]): continue
        records[row]=today
    return [{"source":SOURCE,"observed":v,"row":list(k)} for k,v in sorted(records.items())]

def monitor_hints(snapshot,missing):
    hints=defaultdict(set)
    if not isinstance(snapshot,dict): return hints
    for row in snapshot.values():
        if not isinstance(row,dict): continue
        d,n,s=(row.get(k) for k in ("date","venue","time"))
        if not all(isinstance(x,str) for x in (d,n,s)): continue
        try: date.fromisoformat(d)
        except ValueError: continue
        pair=(normalized(n),s)
        if pair in missing: hints[d].add(pair)
    return hints

def diagnostic_days(today):
    from site_calendar import query_days
    start=date.fromisoformat(today)
    return {d.isoformat() for d in query_days(start,lead=2) if 2<=(d-start).days<=30}

def import_shared(old,today,path=None,now=None):
    """Merge only fresh anonymous evidence, retaining its original JST observation day."""
    from monitor_identity_export import PATH, validate
    from datetime import datetime, timezone, timedelta
    path=PATH if path is None else path
    now=datetime.now(timezone.utc) if now is None else now
    active=merge_cache(old,[],today)
    try:
        if path.stat().st_size>2000000: raise ValueError("size")
        data=json.loads(path.read_text())
        rows=validate(data,now)
        observed=datetime.fromisoformat(data["observed"]).astimezone(timezone(timedelta(hours=9))).date().isoformat()
        records=[{"source":SOURCE,"observed":observed,"row":list(r)} for r in rows]
        active=merge_cache(active+records,[],today)
        print("PUBLIC MONITOR IDENTITY IMPORTED",len(rows),"net",len(active)-len(merge_cache(old,[],today)),flush=True)
        return active
    except (OSError,ValueError,TypeError,KeyError,OverflowError) as exc:
        print("PUBLIC MONITOR IDENTITY IGNORED",type(exc).__name__,flush=True)
        return active

NIGHT_TARGETS={normalized(n) for n in ("東SC第1競技場","瑞穂アリーナ第1競技場","天白SC第2競技場","昭和SC第1競技場","昭和SC第2競技場","天白SC第1競技場")}

def night_tasks(today,missing,coverage,snapshot,now):
    # Snapshot loader already enforces 30-minute source freshness.
    # Do not extend the lifetime of a task when reading the same snapshot again.
    queue=coverage.setdefault("_night_tasks",{})
    allowed=diagnostic_days(today)
    wanted={p for p in missing if p[0] in NIGHT_TARGETS and p[1]=="18:00-21:00"}
    for key,task in list(queue.items()):
        if task["date"] not in allowed or (task["venue"],task["slot"]) not in wanted or now>=task["expires"]:
            del queue[key]
    for d,pairs in monitor_hints(snapshot,wanted).items():
        if d not in allowed: continue
        for n,slot in pairs:
            key="|".join((d,n,slot))
            queue.setdefault(key,{"date":d,"venue":n,"slot":slot,"expires":now+1800,"retry_after":0})
    ready=defaultdict(set)
    for task in queue.values():
        if now>=task["retry_after"]:
            ready[task["date"]].add((task["venue"],task["slot"]))
    print("NIGHT TASK QUEUE",json.dumps({"pending":len(queue),"ready":sorted(ready)},ensure_ascii=False),flush=True)
    return ready

def finish_night_tasks(coverage,outcomes,fresh,now):
    queue=coverage.get("_night_tasks",{})
    observed={(r[0],r[1],r[4]) for r in fresh}
    for key,task in list(queue.items()):
        d=task["date"]
        if (d,task["venue"],task["slot"]) in observed or now>=task["expires"]:
            del queue[key]
        elif d in outcomes:
            task["retry_after"]=now+1800

def exact_auto_snapshot(snapshot,raw):
    if not raw: return snapshot
    keys=json.loads(raw)
    if not isinstance(keys,list) or not all(isinstance(k,str) for k in keys): raise ValueError("invalid auto targets")
    return {k:r for k,r in (snapshot or {}).items() if "|".join((r["date"],normalized(r["venue"]),r["time"])) in keys}

def evidence_gaps(today,old,anchors,verified,facility_names):
    names=defaultdict(set)
    for facility,name in facility_names:
        names[facility].add(normalized(name))
    mobile=defaultdict(set)
    desktop=defaultdict(set)
    for item in merge_cache(old,[],today):
        _,name,facility,code,slot,_,_=item["row"]
        mobile[(name,slot)].add((facility,code))
        names[facility].add(name)
    for facility,day,slot,code in anchors:
        if len(names[facility])==1:
            desktop[(next(iter(names[facility])),slot)].add((facility,code))
    result={}
    for name in ("東SC第1競技場","瑞穂アリーナ第1競技場","天白SC第2競技場","昭和SC第1競技場","昭和SC第2競技場","天白SC第1競技場","中村SC第1競技場"):
        p=(name,"18:00-21:00")
        m,d=mobile[p],desktop[p]
        record=verified.get("|".join(p),{})
        valid=record.get("revoked") is False and tuple(record.get("pair",[])) in m and m==d and len(m)==1
        try:
            valid=valid and 0<=(date.fromisoformat(today)-date.fromisoformat(record["verified_on"])).days<7
        except (KeyError,ValueError,TypeError):
            valid=False
        result[name]={"mobile":len(m),"desktop":len(d),"historical":bool(valid),"conflict":len(m)>1 or len(d)>1 or bool(m and d and m!=d)}
    return result

def venue_priority(name,coverage,today):
    base={"東SC第1競技場":100,"瑞穂アリーナ第1競技場":75,"天白SC第2競技場":65,"昭和SC第1競技場":50,"昭和SC第2競技場":50,"天白SC第1競技場":45,"中村SC第1競技場":20}.get(name,30)
    last=coverage.get("_venue_last_probe",{}).get(name)
    age=min(14,max(0,(date.fromisoformat(today)-date.fromisoformat(last)).days)) if last else 14
    gap=coverage.get('_venue_evidence_gaps',{}).get(name,{})
    if gap.get('historical'): return 5+age
    if gap and name.startswith(('瑞穂','天白','昭和')): base+=80
    return base+age*3

def plan_days(today,targets,old,coverage,anchors,facility_names=None,snapshot=None,now=None,auto_targets=None,verified=None):
    now=time.time() if now is None else now
    start=date.fromisoformat(today)
    wanted={(normalized(n),s) for _,n,s in targets}
    active=merge_cache(old,[],today)
    covered_pairs={(x["row"][1],x["row"][4]) for x in active}
    missing=wanted-covered_pairs
    # Only today's unambiguous observations suppress independent refreshes.
    current={(x['row'][1],x['row'][4]) for x in active if x['observed']==today}
    pairs=defaultdict(set)
    for x in active:
        pairs[(x['row'][1],x['row'][4])].add(tuple(x['row'][2:4]))
    current={p for p in current if len(pairs[p])==1}
    verified=verified or {}
    coverage['_venue_evidence_gaps']=evidence_gaps(today,old,anchors,verified,facility_names or [])
    confirmed={p for p in current if verified.get("|".join(p),{}).get("verified_on")==today and verified.get("|".join(p),{}).get("revoked") is False and tuple(verified["|".join(p)].get("pair",[])) in pairs[p]}
    missing=wanted-current
    raw=auto_targets
    if raw:
        snapshot=exact_auto_snapshot(snapshot,raw)
        exact={(normalized(r["venue"]),r["time"]) for r in snapshot.values()}
        missing=exact-confirmed
        special=night_tasks(today,missing,coverage,snapshot,now)
        last=coverage.get("_mobile_probe_epoch",{})
        exact_dates={r["date"] for r in snapshot.values() if (normalized(r["venue"]),r["time"]) in missing}
        chosen=sorted((d for d in special if d in exact_dates and d in diagnostic_days(today) and now-last.get(d,0)>=1800),key=lambda d:(-max(venue_priority(n,coverage,today) for n,s in special[d]),d))[:7]
        print("NIGHT AUTO EXACT PLAN",json.dumps(chosen),flush=True)
        return chosen
    if not missing:
        print('MOBILE QUERY SKIPPED: all target pairs have current evidence',flush=True)
        return []
    hints=monitor_hints(snapshot,missing)
    special=night_tasks(today,missing,coverage,snapshot,now)
    # Only current snapshot hints may override a previous successful date probe.
    for d,pairs in special.items():
        if coverage.get('_mobile_outcomes',{}).get(d)!='ok': hints[d].update(pairs)
    # Existing observations of other slots identify promising dates, not target codes.
    nearby=defaultdict(set)
    for item in active:
        d,n,_,_,slot,_,_=item["row"]
        for pair in missing:
            if pair[0]==n and pair[1]!=slot:
                nearby[d].add(pair)

    attempts=coverage.get("_mobile_attempts",{})
    outcomes=coverage.get("_mobile_outcomes",{})
    scores=defaultdict(int)
    names=defaultdict(set)
    for facility,name in (facility_names or []):
        names[facility].add(normalized(name))
    for x in active:
        names[x["row"][2]].add(x["row"][1])
    east=(normalized("東SC第1競技場"),"18:00-21:00")
    direct_east=set()
    east_weekdays=set()
    for d,n,s in targets:
        if (normalized(n),s) in missing: scores[d]+=4
    for facility,d,s,code in anchors:
        if len(names[facility])==1 and (next(iter(names[facility])),s) in missing:
            scores[d]+=80 if facility=="1401" and s=="18:00-21:00" and code=="05" else 12
            if facility=="1401" and code=="05" and (next(iter(names[facility])),s)==east:
                direct_east.add(d)
                east_weekdays.add(date.fromisoformat(d).weekday())
    candidates=sorted(diagnostic_days(today))
    # A successful empty result is not proof of closure; cool it down for one day.
    empty=coverage.get("_mobile_empty",{})
    last=coverage.get("_mobile_probe_epoch",{})
    consumed=coverage.get("_mobile_hint_consumed",{})
    eligible=[]
    blocked={}
    for d in candidates:
        keys={"|".join(pair) for pair in hints.get(d,set())}
        new=keys-set(consumed.get(d,[]))
        if now-last.get(d,0)<1800:
            blocked[d]="30_MIN_COOLDOWN"
        elif (empty.get(d)==today or (attempts.get(d)==today and outcomes.get(d)=="ok")) and not new:
            blocked[d]="DAILY_COOLDOWN"
        else:
            eligible.append(d)
    print("MONITOR HINT MATCH",json.dumps({"status":"NO_MATCH" if not hints else "ELIGIBLE" if any(d in eligible for d in hints) else "FILTERED","matched":{d:sorted(p) for d,p in hints.items()},"blocked":{d:blocked.get(d,"OUTSIDE_WINDOW") for d in hints if d not in eligible}},ensure_ascii=False),flush=True)
    candidates=eligible
    for d in candidates:
        scores[d]+=sum(18 if n==east[0] else 8 for n,slot in nearby.get(d,set()))
    print("MOBILE EMPTY COOLDOWN",json.dumps(sorted(d for d in empty if empty[d]==today)),flush=True)
    weekdays=defaultdict(set)
    for d,n,s in targets:
        if (normalized(n),s) in missing:
            weekdays[date.fromisoformat(d).weekday()].add((normalized(n),s))
    for facility,d,s,code in anchors:
        if len(names[facility])==1 and (next(iter(names[facility])),s) in missing:
            weekdays[date.fromisoformat(d).weekday()].add((next(iter(names[facility])),s))
    # Public monitor hints are scheduling only, never identity evidence.
    for d,pairs in hints.items():
        scores[d]+=sum(venue_priority(n,coverage,today) for n,s in pairs)
    print("MONITOR HINTS",json.dumps({d:sorted(p) for d,p in hints.items() if d in candidates},ensure_ascii=False),flush=True)
    for d in candidates:
        weekday=date.fromisoformat(d).weekday()
        scores[d]+=len(weekdays[weekday])
        # Past explicit East evening links guide exploration by weekday only.
        if east in missing and weekday in east_weekdays: scores[d]+=16
    # Prefer untried dates; failed dates remain eligible after rotation.
    ranked=sorted(candidates,key=lambda d:(attempts.get(d,""),-scores[d],outcomes.get(d)=="ok",d))
    print("MOBILE EVIDENCE PRIORITIES",json.dumps({"missing":sorted(missing),"selected":[[d,scores[d]] for d in ranked[:7]]},ensure_ascii=False),flush=True)
    # Reserve at most two slots for previously failed, high-value dates.
    retry_dates=sorted((d for d in candidates if outcomes.get(d)=="failed" and scores[d]>0),key=lambda d:(-scores[d],attempts.get(d,""),d))[:2]
    # Reserve up to five slots for evidence-bearing dates; retain exploration capacity.
    valuable=sorted((d for d in candidates if scores[d]>0),key=lambda d:(-scores[d],attempts.get(d,""),outcomes.get(d)=="ok",d))
    # Reserve first request for explicit East evidence, then use positive
    # public vacancy hints before lower-quality weekday guesses. No cooldown bypass.
    east_dates=sorted((d for d in candidates if east in hints.get(d,set()) or d in direct_east),
                      key=lambda d:(east not in hints.get(d,set()),-scores[d],attempts.get(d,""),d))
    hinted_dates=sorted((d for d in candidates if hints.get(d)),key=lambda d:(-scores[d],attempts.get(d,""),d))
    special_dates=sorted((d for d in candidates if d in special),key=lambda d:(-scores[d],d))
    focused=list(dict.fromkeys(east_dates[:1]+special_dates+hinted_dates+east_dates[1:]+valuable+retry_dates))[:5]
    # Reduce exploration budget when some target pairs already have evidence.
    budget=7 if not (wanted & current) else min(7,max(2,len(missing)+1))
    chosen=list(dict.fromkeys(focused+ranked))[:budget]
    print("MOBILE TARGET PLAN",json.dumps({"east_direct":sorted(direct_east),"east_eligible":east_dates,
          "snapshot_eligible":hinted_dates,"focused":focused},ensure_ascii=False),flush=True)
    print("MOBILE FINAL PRIORITIES",json.dumps([[d,scores[d]] for d in chosen]),flush=True)
    print("MOBILE RETRY PRIORITY",json.dumps(retry_dates),flush=True)
    return chosen

def record_venue_probes(coverage,today,fresh,outcomes):
    stamps=coverage.setdefault("_venue_last_probe",{})
    for row in fresh:
        if outcomes.get(row[0])=="ok":
            stamps[row[1]]=max(today,stamps.get(row[1],""))
    return stamps

def cached_collect(days,today,coverage=None,snapshot=None):
    path=Path("public_mobile_evidence.json")
    old=json.loads(path.read_text()) if path.exists() else []
    outcomes={}
    from connection_circuit import Circuit
    circuit=Circuit(coverage if coverage is not None else {},"mobile",lambda: Path("public_probe_coverage.json").write_text(json.dumps(coverage,ensure_ascii=False,indent=2)) if coverage is not None else None)
    if circuit.state.get("until") and circuit.allow():
        print("MOBILE RECOVERY PROBE",days[0] if days else "NO_ELIGIBLE_DATE",flush=True)
    result_circuit=Circuit(coverage if coverage is not None else {},"mobile_result",circuit.save)
    fresh=collect(days,today,outcomes,circuit,result_circuit) if days else []
    if coverage is not None:
        record_venue_probes(coverage,today,fresh,outcomes)
        finish_night_tasks(coverage,outcomes,fresh,time.time())
        attempts=coverage.setdefault('_mobile_attempts',{})
        attempts.update({d:today for d in outcomes})
        stamps=coverage.setdefault("_mobile_probe_epoch",{})
        consumed=coverage.setdefault("_mobile_hint_consumed",{})
        all_pairs={(normalized(row["venue"]),row["time"]) for row in (snapshot or {}).values()}
        hints=monitor_hints(snapshot,all_pairs)
        for d in outcomes:
            stamps[d]=time.time()
            # Failed requests must not exhaust a valid vacancy hint; the 30-minute cooldown still applies.
            if outcomes[d]=="ok":
                consumed[d]=sorted(set(consumed.get(d,[]))|{"|".join(pair) for pair in hints.get(d,set())})
        coverage["_mobile_probe_epoch"]={d:v for d,v in stamps.items() if d>=today}
        coverage["_mobile_hint_consumed"]={d:v for d,v in consumed.items() if d>=today}
        previous=coverage.setdefault('_mobile_outcomes',{})
        previous.update(outcomes)
        empty=coverage.setdefault("_mobile_empty",{})
        for d,v in outcomes.items():
            if v=="ok":
                if not any(row[0]==d for row in fresh): empty[d]=today
                else: empty.pop(d,None)
        coverage["_mobile_empty"]={d:v for d,v in empty.items() if d>=today}
        coverage['_mobile_outcomes']={d:v for d,v in previous.items() if d>=today}
        coverage['_mobile_attempts']={d:v for d,v in attempts.items() if d>=today}
    merged=merge_cache(old,fresh,today)
    path.write_text(json.dumps(merged,ensure_ascii=False,indent=2))
    print("MOBILE CACHE",json.dumps({"before":len(old),"fresh":len(fresh),"active":len(merged),"expired":sum((date.fromisoformat(today)-date.fromisoformat(x["observed"])).days>=TTL for x in old)}),flush=True)
    return [tuple(x["row"]) for x in merged]

def budget_allows(elapsed,reused):
    return elapsed+(30 if reused else 55)<=150

def reuse_after_failure(code):
    # Transient network failures invalidate the opener, not all future sessions.
    # Invalid results and nonretryable HTTP failures disable reuse for this run.
    return retryable(code)

def collect(days,today,outcomes=None,circuit=None,result_circuit=None):
    rows=set()
    retries_left=2
    started=time.monotonic()
    opener=None
    form=None
    reuse_enabled=True
    allowed=diagnostic_days(today)
    for day in [d for d in dict.fromkeys(days) if d in allowed][:7]:
        d=date.fromisoformat(day)
        if d<date.fromisoformat(today)+timedelta(days=2): continue
        if not budget_allows(time.monotonic()-started, opener is not None and reuse_enabled):
            print("MOBILE BUDGET STOP",flush=True)
            break
        if circuit and not circuit.allow(): break
        if result_circuit and not result_circuit.allow(): break
        for attempt in range(2):
            if circuit and not circuit.allow(): break
            if not budget_allows(time.monotonic()-started, opener is not None and reuse_enabled): return sorted(rows)
            reused=opener is not None and reuse_enabled
            phase="entry"
            tick=time.monotonic()
            try:
                phase="entry"
                if not reused:
                    opener=urllib.request.build_opener(NoRedirect(),urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
                    form=Parser()
                    stage=time.monotonic()
                    form.feed(fetch_public(opener,"sps04001"))
                    print("MOBILE TIMING",day,"entry",round(time.monotonic()-stage,2),flush=True)
                else:
                    print("MOBILE SESSION REUSE TRIAL",day,flush=True)
                if "syumoku" not in form.fields: raise RuntimeError("NO_FORM")
                if d.month not in form.months:
                    print("MOBILE MONTH NOT OFFERED", day, flush=True)
                    break
                if circuit and not reused: circuit.success()
                fields=dict(syumoku="024",joken="1",kyoyo1="07",kyoyo2="00",chiiki="20",button="照会",syumokunm="バドミントン",chiikinm="全地域",kyoyo1nm="全供用",kyoyo2nm="−−",month=d.strftime("%m"),day=d.strftime("%d"))
                phase="result"
                stage=time.monotonic()
                html=fetch_public(opener,"sps04002",{**form.fields,**fields})
                print("MOBILE TIMING",day,"result",round(time.monotonic()-stage,2),flush=True)
                phase="parse"
                parser=Parser(); parser.feed(html)
                if not valid_results(parser): raise RuntimeError("UNVERIFIED_RESULT")
                stage=time.monotonic()
                with sync_playwright() as p:
                    browser=p.chromium.launch()
                    print("MOBILE TIMING",day,"browser_start",round(time.monotonic()-stage,2),flush=True)
                    stage=time.monotonic()
                    try:
                        ctx=browser.new_context(java_script_enabled=False)
                        ctx.route("**/*",lambda route:route.abort())
                        found=extract(ctx.new_page(),html,day)
                        rows.update(found)
                        print("MOBILE TIMING",day,"parse",round(time.monotonic()-stage,2),flush=True)
                    finally: browser.close()
                if result_circuit: result_circuit.success()
                if reused: print("MOBILE SESSION REUSE PARSED",day,flush=True)
                if not reuse_enabled: opener=None
                if outcomes is not None: outcomes[day]="ok"
                print("MOBILE BRIDGE QUERY",day,len(found),"seconds",round(time.monotonic()-tick,2),flush=True)
                break
            except Exception as exc:
                code=str(exc) if isinstance(exc,PublicNetworkError) else type(exc).__name__
                if circuit and phase=="entry": circuit.failure(code in ("OPEN_TIMEOUT","READ_TIMEOUT"))
                if result_circuit and phase=="result": result_circuit.failure(code in ("OPEN_TIMEOUT","READ_TIMEOUT"))
                if outcomes is not None: outcomes[day]="failed"
                if circuit and not circuit.allow(): return sorted(rows)
                if result_circuit and not result_circuit.allow():
                    print("MOBILE RESULT CIRCUIT STOP",day,code,flush=True)
                    return sorted(rows)
                print("MOBILE BRIDGE FAILED",day,phase,code,"attempt",attempt+1,"seconds",round(time.monotonic()-tick,2),flush=True)
                opener=None
                if reused:
                    reuse_enabled=reuse_after_failure(code)
                    print("MOBILE SESSION REUSE RESET" if reuse_enabled else "MOBILE SESSION REUSE DISABLED",code,flush=True)
                if attempt or not retries_left or not (retryable(code) or (reused and code=="RuntimeError")) or not budget_allows(time.monotonic()-started+2,False): break
                retries_left-=1
                print("MOBILE SESSION REBUILD",day,"remaining",retries_left,flush=True)
                time.sleep(2)
    return sorted(rows)

def bridge(rows,venue,slot,selected,public_pairs):
    name=normalized(venue)
    same=[r for r in rows if r[1]==name]
    pairs={(r[2],r[3]) for r in same if r[4]==slot}
    facilities={r[2] for r in same}
    reverse={r[1] for r in rows if r[2] in facilities}
    conflict=len(facilities)>1 or len(reverse)>1 or len(pairs)>1
    if any(len({r[4] for r in same if (r[2],r[3])==pair})>1 for pair in pairs): conflict=True
    if facilities and facilities!={selected}: conflict=True
    if conflict: return sorted(pairs),[],True
    # A fresh independently labeled mobile result must agree with the desktop candidate.
    if len(pairs)==1 and len(public_pairs)==1:
        a=tuple(public_pairs[0]); b=next(iter(pairs))
        if a!=b: return sorted(pairs),[],True
        return sorted(pairs),[(a,b)],False
    return sorted(pairs),[],False

def selftest():
    assert "2027-01-04" in diagnostic_days("2026-12-05")
    assert "2027-01-05" not in diagnostic_days("2026-12-05")
    assert "2027-01-30" not in diagnostic_days("2026-12-05")
    assert "2026-12-06" not in diagnostic_days("2026-12-05")
    assert "2026-12-29" not in diagnostic_days("2026-12-05")
    assert collect(["2027-01-30"],"2026-12-05")==[]
    from connection_circuit import Circuit
    clock=[1000]; state={}
    entry=Circuit(state,"mobile",clock=lambda:clock[0],simulated=True)
    result=Circuit(state,"mobile_result",clock=lambda:clock[0],simulated=True)
    result.failure(True); entry.success(); result.failure(True)
    assert entry.allow() and not result.allow()
    clock[0]+=300
    assert result.allow()
    result.failure(True)
    assert not result.allow()
    clock[0]+=300
    result.success()
    assert result.allow() and result.state["streak"]==0
    print("OFFLINE MOBILE DATE WINDOW AND RESULT CIRCUIT PASSED",flush=True)
    assert budget_allows(95,False) and not budget_allows(96,False)
    assert budget_allows(120,True) and not budget_allows(121,True)
    print("OFFLINE MOBILE BUDGET SAFETY PASSED",flush=True)
    n=normalized("TEST")
    r=("2026-12-06",n,"0702","11","15:00-18:00","TEST","AREA")
    assert bridge([r],"TEST",r[4],"0702",[("0702","11")])==([("0702","11")],[(("0702","11"),("0702","11"))],False)
    assert bridge([],"TEST",r[4],"0702",[("0702","11")])==([],[],False)
    assert bridge([r],"TEST",r[4],"0702",[("0702","05")])[2]
    assert bridge([r,(*r[:3],"05",*r[4:])],"TEST",r[4],"0702",[("0702","11")])[2]
    assert not bridge([r],"OTHER",r[4],"0702",[("0702","11")])[1]
    old=merge_cache([], [r], "2026-12-02")
    retained=merge_cache(old, [], "2026-12-03")
    assert retained==old
    assert bridge([tuple(x["row"]) for x in retained],"TEST",r[4],"0702",[("0702","11")])[1]
    assert merge_cache(old, [], "2026-12-09")==[]
    conflicting=merge_cache(old,[(*r[:3],"05",*r[4:])],"2026-12-03")
    assert bridge([tuple(x["row"]) for x in conflicting],"TEST",r[4],"0702",[("0702","11")])[2]
    first=plan_days("2026-12-03",[("2026-12-06","TEST",r[4])],[],{},[])
    second=plan_days("2026-12-03",[("2026-12-06","TEST",r[4])],[],{"_mobile_attempts":{d:"2026-12-03" for d in first}},[])
    assert len(first)==len(second)==7 and len(set(second)-set(first))>=3
    assert first[0]=="2026-12-06"
    assert "2026-12-06" not in plan_days("2026-12-03",[("2026-12-06","TEST",r[4])],[],{"_mobile_empty":{"2026-12-06":"2026-12-03"}},[])
    anchored=plan_days("2026-12-03",[("2026-12-06","TEST",r[4])],[],{},[("0702","2026-12-20",r[4],"11")],[("0702","TEST")])
    assert anchored[0]=="2026-12-20"
    ambiguous=plan_days("2026-12-03",[("2026-12-06","TEST",r[4])],[],{},[("0702","2026-12-20",r[4],"11")],[("0702","TEST"),("0702","OTHER")])
    assert ambiguous[0]=="2026-12-06"
    assert classify_error(urllib.error.URLError(socket.gaierror(-2,"test")),"connect")=="DNS"
    assert classify_error(TimeoutError(),"read")=="READ_TIMEOUT"
    assert classify_error(TimeoutError(),"connect")=="OPEN_TIMEOUT"
    assert classify_error(urllib.error.HTTPError("https://example.invalid",403,"test",{},None),"connect")=="HTTP_403"
    assert not retryable("HTTP_403") and not retryable("HTTP_429") and retryable("HTTP_503")
    hinted=plan_days("2026-12-03",[("2026-12-06","TEST",r[4])],[],{},[],snapshot={"a":{"date":"2026-12-25","venue":"TEST","time":r[4]}})
    assert hinted[0]=="2026-12-25"
    assert not monitor_hints({"a":{"date":"2026-12-25","venue":"OTHER","time":r[4]}},{(n,r[4])})
    snap={"a":{"date":"2026-12-25","venue":"TEST","time":r[4]}}
    cov={"_mobile_empty":{"2026-12-25":"2026-12-03"},"_mobile_probe_epoch":{"2026-12-25":10000}}
    assert "2026-12-25" not in plan_days("2026-12-03",[("2026-12-06","TEST",r[4])],[],cov,[],snapshot=snap,now=11000)
    assert plan_days("2026-12-03",[("2026-12-06","TEST",r[4])],[],cov,[],snapshot=snap,now=11800)[0]=="2026-12-25"
    cov["_mobile_hint_consumed"]={"2026-12-25":[n+"|"+r[4]]}
    assert "2026-12-25" not in plan_days("2026-12-03",[("2026-12-06","TEST",r[4])],[],cov,[],snapshot=snap,now=11800)
    assert plan_days("2026-12-03",[("2026-12-10","東SC第1競技場","18:00-21:00")],[],{},[("1401","2026-12-20","18:00-21:00","05")],[("1401","東SC第1競技場")],now=11800)[0]=="2026-12-20"
    # Regression: unresolved facilities may be absent from the verified catalog.
    night="18:00-21:00"
    east="東SC第1競技場"
    showa="昭和SC第2競技場"
    ts=[("2026-12-16",showa,night),("2026-12-10",east,night)]
    names=[("1401",east),("1502",showa)]
    linked=[("1401","2026-12-20",night,"05")]
    snap={"a":{"date":"2026-12-22","venue":showa,"time":night},
          "b":{"date":"2026-12-23","venue":east,"time":night}}
    planned=plan_days("2026-12-05",ts,[],{},linked,names,snap,now=20000)
    assert planned[:2]==["2026-12-23","2026-12-22"]
    blocked={"_mobile_probe_epoch":{"2026-12-23":19000}}
    planned=plan_days("2026-12-05",ts,[],blocked,linked,names,snap,now=20000)
    assert planned[:2]==["2026-12-20","2026-12-22"] and "2026-12-23" not in planned
    assert reuse_after_failure("READ_TIMEOUT") and not reuse_after_failure("HTTP_403") and not reuse_after_failure("RuntimeError")
    print("OFFLINE SNAPSHOT TARGET AND SESSION RESET REGRESSION PASSED",flush=True)
    print("OFFLINE EAST DIRECT ANCHOR PRIORITY PASSED",flush=True)
    print("OFFLINE NEW HINT COOLDOWN PASSED",flush=True)
    print("OFFLINE MONITOR HINT SAFETY PASSED",flush=True)
    print("OFFLINE MOBILE NETWORK CLASSIFICATION PASSED",flush=True)
    print("OFFLINE INDEPENDENT EVIDENCE PRIORITY PASSED",flush=True)
    print("OFFLINE MOBILE ROTATION PASSED",flush=True)
    print("OFFLINE MOBILE CACHE SAFETY PASSED",flush=True)
    print("OFFLINE MOBILE BRIDGE SAFETY PASSED",flush=True)


def shared_selftest():
    from tempfile import TemporaryDirectory
    from datetime import datetime, timezone, timedelta
    from monitor_identity_export import build
    now=datetime(2026,12,7,10,tzinfo=timezone.utc)
    today="2026-12-07"
    row=("2026-12-10",normalized("東SC第1競技場"),"1401","05","18:00-21:00","東SC第1競技場","東区")
    with TemporaryDirectory() as tmp:
        path=Path(tmp)/"shared.json"
        path.write_text(json.dumps(build([row,row],{row[0]},now)))
        old=[{"source":SOURCE,"observed":"2026-11-29","row":list(row)}]
        active=import_shared(old,today,path,now)
        assert len(active)==1 and active[0]["observed"]==today
        assert import_shared(active,today,path,now)==active
        assert import_shared([],today,path,now+timedelta(minutes=31))==[]
        assert plan_days(today,[(row[0],row[5],row[4])],active,{},[])==[]
        path.write_text("{}")
        assert import_shared(active,today,path,now)==active
    # Other-slot evidence may guide a query but cannot satisfy a night target.
    other=(*row[:3],"02","09:00-12:00",*row[5:])
    cache=merge_cache([], [other], today)
    assert plan_days(today,[(row[0],row[5],row[4])],cache,{},[])[0]==row[0]
    cov={}
    snap={"a":{"date":row[0],"venue":row[5],"time":row[4]}}
    wanted={(row[1],row[4])}
    assert night_tasks(today,wanted,cov,snap,10000)
    assert night_tasks(today,wanted,cov,snap,10001)
    assert len(cov["_night_tasks"])==1
    assert next(iter(cov["_night_tasks"].values()))["expires"]==11800
    finish_night_tasks(cov,{row[0]:"failed"},[],10002)
    assert not night_tasks(today,wanted,cov,snap,10003)
    assert not night_tasks(today,wanted,cov,{},11800)
    assert night_tasks(today,wanted,cov,snap,12000)
    finish_night_tasks(cov,{row[0]:"ok"},[row],12001)
    assert not cov["_night_tasks"]
    assert exact_auto_snapshot(snap,json.dumps(["|".join((row[0],row[1],row[4]))]))==snap
    assert exact_auto_snapshot(snap,"[]")=={}
    assert venue_priority("東SC第1競技場",{},today)>venue_priority("瑞穂アリーナ第1競技場",{},today)
    assert venue_priority("天白SC第2競技場",{},today)>venue_priority("天白SC第2競技場",{"_venue_last_probe":{"天白SC第2競技場":today}},today)
    assert plan_days(today,[],[],{},[],snapshot=snap,now=12000,auto_targets=json.dumps(["2026-12-29|東SC第1競技場|18:00-21:00"]))==[]
    print("OFFLINE VENUE PRIORITY PASSED",flush=True)
    print("OFFLINE NIGHT TASK QUEUE PASSED",flush=True)
    print("OFFLINE SHARED EARLY IMPORT PASSED",flush=True)
