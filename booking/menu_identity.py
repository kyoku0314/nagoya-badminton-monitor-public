import json,re,time,http.cookiejar,urllib.request,urllib.error,traceback
from collections import Counter,defaultdict
from pathlib import Path
from public_identity import normalized,fetch,NoRedirect,sync_playwright
from site_calendar import query_days, year_end_closed
from history import read_history_retry, HistoryReadError, compare_history, comparison_selftest
from safety_controller import safety_config
from remote_guard_test import notify

def classify(menus,catalog,history):
    facilities=menus["sisetu"]
    byname=defaultdict(set)
    for o in facilities:
        if re.fullmatch(r"[0-9]{4}",o["value"]):
            byname[normalized(o["label"])].add(o["value"])
    known=defaultdict(set)
    for entry in catalog["venues"]:
        for sh,kyo,slot,raw,area in entry["codes"]:
            known[normalized(raw)].add((sh,kyo,slot))
    corroborated={n for n,rows in known.items() if len(byname[n])==1 and {r[0] for r in rows}==byname[n]}
    result=Counter()
    for day,venue,slot in history:
        n=normalized(venue)
        if n not in corroborated:
            result["BLOCKED_FACILITY_UNVERIFIED"]+=1
        elif len({(sh,kyo) for sh,kyo,t in known[n] if t==slot})!=1:
            result["BLOCKED_SLOT_UNVERIFIED"]+=1
        else:
            result["CATALOG_CANDIDATE_ONLY"]+=1
    return corroborated,result


def facility_fetch(opener,path,fields=None):
    import urllib.parse
    from monitor import BASE,HEADERS
    if path not in ("sps05001","sps05002"): raise RuntimeError("READONLY_PATH_DENIED")
    if path=="sps05002" and fields is None: raise RuntimeError("MISSING_QUERY")
    headers={**HEADERS,"Referer":BASE+"sps05001","Origin":"https://www.net.city.nagoya.jp"}
    data=urllib.parse.urlencode(fields,encoding="shift_jis").encode("ascii") if fields is not None else None
    req=urllib.request.Request(BASE+path,data=data,headers=headers)
    with opener.open(req,timeout=25) as response:
        if response.geturl()!=BASE+path: raise RuntimeError("UNEXPECTED_RESPONSE_URL")
        print("PUBLIC HTTP",path,response.status,flush=True)
        return response.read().decode("shift_jis",errors="replace")

def network_detail(exc):
    import urllib.error
    if isinstance(exc,urllib.error.HTTPError): return "HTTP_"+str(exc.code)
    if isinstance(exc,urllib.error.URLError):
        reason=exc.reason
        return "URL_REASON_"+type(reason).__name__+"_ERRNO_"+str(getattr(reason,"errno",None))
    return type(exc).__name__

def raw_public_forms(html):
    from html.parser import HTMLParser
    class Parser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.active=None
            self.forms={}
            self.invalid=set()
        def handle_starttag(self,tag,attrs):
            a=dict(attrs)
            if tag=="form":
                self.active=None
                name=a.get("name","")
                if re.fullmatch(r"SP05003\d+",name) and a.get("action","").lower() in ("sp05003","sps05003"):
                    if name in self.forms: self.invalid.add(name)
                    self.active=name
                    self.forms[name]={}
            elif tag=="input" and self.active and a.get("type","").lower()=="hidden" and a.get("name") in ("sisetu","kyocd","rimd","syumoku"):
                fields=self.forms[self.active]
                if a["name"] in fields: self.invalid.add(self.active)
                fields[a["name"]]=a.get("value","")
        def handle_endtag(self,tag):
            if tag=="form": self.active=None
    p=Parser()
    p.feed(html)
    return {n:f for n,f in p.forms.items() if n not in p.invalid and set(f)=={"sisetu","kyocd","rimd","syumoku"}}

def matrix_cells(page,day,raw_html=None):
    from datetime import date,timedelta
    import unicodedata
    start=date.fromisoformat(day)
    dates=[start+timedelta(days=i) for i in range(14)]
    data=page.evaluate("""() => ({
      tables:Array.from(document.querySelectorAll('table.AKITABLE, table'), t =>
        Array.from(t.rows,r=>Array.from(r.cells,c=>({text:c.textContent,links:Array.from(c.querySelectorAll('a'),a=>({href:a.getAttribute('href'),onclick:a.getAttribute('onclick')}))})))),
      forms:Array.from(document.querySelectorAll('form'),f=>({name:f.name,action:f.getAttribute('action'),fields:Object.fromEntries((()=>{const es=Array.from(f.elements); if(!es.length && f.parentElement?.matches('table.AKITABLE')) {for(let n=f.nextElementSibling;n && n.tagName==='INPUT';n=n.nextElementSibling) es.push(n);} return es;})().filter(e=>['sisetu','kyocd','rimd','syumoku'].includes(e.name)).map(e=>[e.name,e.value]))}))
    })""")
    forms={f["name"]:f["fields"] for f in data["forms"] if re.fullmatch(r"SP05003\d+",f["name"]) and (f["action"] or "").lower() in ("sp05003","sps05003")}
    if raw_html is not None: forms=raw_public_forms(raw_html)
    print("RAW PUBLIC FORMS",len(forms),flush=True)
    def norm(s): return re.sub(r"\s+","",unicodedata.normalize("NFKC",s))
    def slot(s):
        m=re.search(r"(\d{1,2}):(\d{2})[-−ー~～〜–—](\d{1,2}):(\d{2})",norm(s))
        return "%02d:%02d-%02d:%02d"%tuple(map(int,m.groups())) if m else None
    cells={}
    def put(d,t,c):
        v=norm(c["text"])
        status="AVAILABLE" if re.fullmatch(r"[1-9]\d*",v) else "NO_VACANCY" if v in ("×","0") else "UNAVAILABLE_MARK" if v in ("-","−","ー","―") else "UNPUBLISHED" if v=="=" else "UNKNOWN"
        if status=="UNKNOWN": return
        identities=[]
        for link in c["links"]:
            m=re.search(r"document\.(SP05003\d+)\.submit",str(link))
            if m and m.group(1) in forms:
                fields=forms[m.group(1)]
                if fields.get("rimd")==d.strftime("%Y%m%d") and fields.get("syumoku")=="024": identities.append(fields)
        item={"status":status,"count":int(v) if status=="AVAILABLE" else 0 if status=="NO_VACANCY" else None,"links":c["links"],"public_identities":identities}
        key=(d.isoformat(),t)
        if key in cells and cells[key]!=item: raise RuntimeError("MATRIX_CONFLICT")
        cells[key]=item
    for table in data["tables"]:
        if len(table)<2: continue
        # Desktop: date columns, time rows.
        for i,row in enumerate(table[:-1]):
            if not row or not re.fullmatch(r"\d{1,2}月",norm(row[0]["text"])): continue
            weekdays=table[i+1]
            columns={}
            for j,c in enumerate(row[1:],1):
                v=norm(c["text"])
                if not v.isdigit() or j>=len(weekdays): continue
                matches=[d for d in dates if d.day==int(v) and "月火水木金土日"[d.weekday()]==norm(weekdays[j]["text"])]
                if len(matches)==1: columns[j]=matches[0]
            for r in table[i+2:]:
                t=slot(r[0]["text"]) if r else None
                if t:
                    for j,d in columns.items():
                        if j<len(r): put(d,t,r[j])
        # Mobile: time columns, date rows.
        slots={}
        for row in table:
            for j,c in enumerate(row):
                t=slot(c["text"])
                if t: slots[j]=t
            if len(row)<2 or not norm(row[0]["text"]).isdigit(): continue
            matches=[d for d in dates if d.day==int(norm(row[0]["text"])) and "月火水木金土日"[d.weekday()]==norm(row[1]["text"])]
            if len(matches)==1:
                for j,t in slots.items():
                    if j<len(row): put(matches[0],t,row[j])
    # Corroborate public slot codes using explicitly linked cells on other dates.
    # Never assign a code based solely on form order or a date-only hidden form.
    # Hidden forms also exist for unavailable dates; retain separately from links.
    for (ds,t),item in cells.items():
        item["date_public_forms"]=[f for f in forms.values() if f.get("rimd")==ds.replace("-","") and f.get("syumoku")=="024"]
    return cells

def matrix_selftest():
    # Sanitized reconstruction of actual desktop AKITABLE and SP05003 form structure.
    html="""<form name="SP050030" action="sp05003" method="post"><input name="sisetu" value="1401"><input name="kyocd" value="02"><input name="rimd" value="20261204"><input name="syumoku" value="024"></form>
    <table class="AKITABLE"><tr><td>12月</td><td>4</td><td>5</td><td>6</td></tr><tr><td></td><td>金</td><td>土</td><td>日</td></tr>
    <tr><td>０９：００−１２：００（午前）</td><td><a href="JavaScript:CheckReset();document.SP050030.submit();">3</a></td><td>×</td><td>＝</td></tr>
    <tr><td>１２：００−１５：００（午後１）</td><td>2</td><td>×</td><td>−</td></tr>
    <tr><td>１５：００−１８：００（午後２）</td><td>2</td><td>×</td><td>×</td></tr>
    <tr><td>１８：００−２１：００（夜間）</td><td>×</td><td>×</td><td>−</td></tr></table>"""
    with sync_playwright() as p:
        browser=p.chromium.launch()
        try:
            ctx=browser.new_context(java_script_enabled=False)
            ctx.route("**/*",lambda r:r.abort())
            page=ctx.new_page()
            page.set_content(html)
            cells=matrix_cells(page,"2026-12-04")
            slots=("09:00-12:00","12:00-15:00","15:00-18:00","18:00-21:00")
            assert [cells[("2026-12-04",s)]["count"] for s in slots]==[3,2,2,0]
            assert cells[("2026-12-04",slots[0])]["public_identities"][0]["sisetu"]=="1401"
            assert cells[("2026-12-06",slots[0])]["status"]=="UNPUBLISHED"
            assert cells[("2026-12-06",slots[1])]["status"]=="UNAVAILABLE_MARK"
            page.set_content("<table><tr><td>12月</td><td></td><td>09:00<br>−12:00</td></tr><tr><td>4</td><td>金</td><td>3</td></tr></table>")
            assert matrix_cells(page,"2026-12-04")[("2026-12-04",slots[0])]["count"]==3
            raw='<table class="AKITABLE"><form name="SP050030" action="sps05003"><input type="hidden" name="sisetu" value="1401"><input type="hidden" name="kyocd" value="02"><input type="hidden" name="rimd" value="20261204"><input type="hidden" name="syumoku" value="024"></form></table>'
            assert raw_public_forms(raw)["SP050030"]["kyocd"]=="02"
            assert raw_public_forms(raw+raw)=={}
            page.set_content(html)
            assert matrix_cells(page,"2026-12-04",raw)[("2026-12-04",slots[0])]["public_identities"][0]["kyocd"]=="02"
            assert not matrix_cells(page,"2026-12-04",raw)[("2026-12-04",slots[3])]["public_identities"]
            print("OFFLINE RAW HTML FORM TEST PASSED",flush=True)
            print("OFFLINE MATRIX FIXTURE PASSED",flush=True)
        finally: browser.close()

def targeted(history,catalog,names,menu_facilities=()):
    import os
    from public_identity import extract,query
    from monitor import BASE
    from urllib.parse import urlsplit,unquote_to_bytes
    known=defaultdict(set)
    for e in catalog["venues"]:
        for sh,kyo,slot,raw,area in e["codes"]: known[normalized(raw)].add(slot)
    targets=sorted((d,n,t) for d,n,t in history if normalized(n) not in names or t not in known[normalized(n)])
    from mobile_bridge import cached_collect,bridge,selftest as bridge_selftest
    from datetime import datetime
    from zoneinfo import ZoneInfo
    bridge_selftest()
    from datetime import date,timedelta
    now=datetime.now(ZoneInfo("Asia/Tokyo"))
    today=now.date()
    targets=[target for target in targets if not year_end_closed(date.fromisoformat(target[0]))]
    allowed_days={d.isoformat() for d in query_days(now, lead=2)}
    from mobile_bridge import plan_days, import_shared, shared_selftest
    shared_selftest()
    from verified_history import retain,update,daily_reuse,selftest as verified_selftest
    import copy
    verified_selftest()
    verified_path=Path("public_verified_history.json")
    verified_records=json.loads(verified_path.read_text()) if verified_path.exists() else {}
    # Recheck expiring verified history even if the catalog already knows the slot.
    # Keep this limited to actual current account-history targets, never guessed IDs.
    for target in history:
        day,name,slot=target
        item=verified_records.get(normalized(name)+"|"+slot,{})
        if not item or day not in allowed_days or target in targets: continue
        try: due=(today-date.fromisoformat(item["verified_on"])).days>=6
        except (ValueError,KeyError,TypeError): due=True
        if due or item.get("revoked"): targets.append(target)
    coverage_path=Path("public_probe_coverage.json")
    coverage=json.loads(coverage_path.read_text()) if coverage_path.exists() else {}
    archive_path=Path("public_anchor_archive.json")
    archive=json.loads(archive_path.read_text()) if archive_path.exists() else []
    mobile_path=Path("public_mobile_evidence.json")
    old_mobile=json.loads(mobile_path.read_text()) if mobile_path.exists() else []
    pre_shared=old_mobile
    old_mobile=import_shared(old_mobile,today.isoformat())
    mobile_path.write_text(json.dumps(old_mobile,ensure_ascii=False,indent=2))
    # Planning only: include labels from the current public menu, not just the
    # already-verified catalog. Observed selections below came from run 47447433461.
    # They cannot promote an identity; conflicts remain excluded by the planner.
    facility_names=[(sh,raw) for e in catalog["venues"] for sh,kyo,slot,raw,area in e["codes"]]
    facility_names.extend((o["value"],o["label"]) for o in menu_facilities
                          if re.fullmatch(r"[0-9]{4}",o["value"]) and o["value"]!="0000")
    facility_names.extend([("1401","東SC第1競技場"),("0261","瑞穂アリーナ第1競技場"),
                           ("1501","昭和SC第1競技場"),("1502","昭和SC第2競技場"),
                           ("0701","天白SC第1競技場")])
    from public_snapshot import load, selftest as snapshot_selftest
    snapshot_selftest()
    monitor_snapshot=load()
    print("MONITOR SNAPSHOT HINT ONLY",len(monitor_snapshot) if isinstance(monitor_snapshot,dict) else 0,flush=True)
    from mobile_bridge import (venue_priority, slot_evidence_plan, order_desktop_targets,
                               record_slot_probe, exact_auto_snapshot, slot_priority, desktop_probe_allowed)
    focus_names=("東SC第1競技場","瑞穂アリーナ第1競技場","天白SC第2競技場","昭和SC第1競技場","昭和SC第2競技場","天白SC第1競技場","中村SC第1競技場")
    print("VENUE PRIORITY RESTORED",json.dumps({"scores":sorted([(n,venue_priority(n,coverage,today.isoformat())) for n in focus_names],key=lambda x:-x[1]),"last_probe":coverage.get("_venue_last_probe",{}),"mobile":len(old_mobile),"anchors":len(archive),"verified":len(verified_records)},ensure_ascii=False),flush=True)
    raw_auto=os.environ.get("NIGHT_AUTO_TARGETS")
    wanted={(normalized(n),s) for _,n,s in targets}
    mobile_scope=({(normalized(r["venue"]),r["time"]) for r in exact_auto_snapshot(monitor_snapshot,raw_auto).values()}
                  if raw_auto else wanted)
    prior_plan=slot_evidence_plan(today.isoformat(),mobile_scope,pre_shared,archive,verified_records,facility_names)
    shared_plan=slot_evidence_plan(today.isoformat(),mobile_scope,old_mobile,archive,verified_records,facility_names)
    mobile_reused=sum(not v["mobile_needed"] for v in shared_plan.values())
    shared_reused=sum(prior_plan[k]["mobile_needed"] and not v["mobile_needed"] for k,v in shared_plan.items())
    # Shared data is fresh anonymous linked evidence, not the vacancy hint itself.
    for k,v in shared_plan.items():
        if k in prior_plan and v["mobile_observed"] and v["mobile_observed"]!=prior_plan[k]["mobile_observed"]:
            n,slot=k.split("|",1)
            record_slot_probe(coverage,v["mobile_observed"],n,slot,"mobile")
    days=plan_days(today.isoformat(),targets,old_mobile,coverage,archive,facility_names,monitor_snapshot,auto_targets=raw_auto,verified=verified_records)
    print("MOBILE ROTATION PLAN",json.dumps(days),flush=True)
    mobile_rows=cached_collect(days,today.isoformat(),coverage,monitor_snapshot)
    coverage_path.write_text(json.dumps(coverage,ensure_ascii=False,indent=2))
    print("MOBILE BRIDGE TOTAL",len(mobile_rows),flush=True)
    # Simulate a timeout using a copy of the actual restored record, never a live submission.
    venue="中村SC第1競技場"
    slot="18:00-21:00"
    from verified_history import key as verified_key
    if verified_key(venue,slot) in verified_records:
        snapshot=copy.deepcopy(verified_records)
        simulated=retain(snapshot,venue,slot,today.isoformat(),mobile_rows,archive)
        print("SIMULATED VERIFIED TIMEOUT",simulated,"booking_authorized",False,flush=True)
        assert simulated in ("STALE_VERIFIED","EXPIRED_VERIFIED","CONFLICT")
    else:
        print("SIMULATED VERIFIED TIMEOUT SKIPPED NO RECORD",flush=True)
    matrix_status={}
    diagnostics=[]
    identity_reports=[]
    calendar_cache={}
    query_counts=Counter(mobile_evidence_reused=mobile_reused,shared_query_targets_saved=shared_reused)
    archive_path=Path('public_anchor_archive.json')
    archive=json.loads(archive_path.read_text()) if archive_path.exists() else []
    initial_anchors={tuple(row) for row in archive}
    print("PUBLIC ANCHOR BASELINE",len(initial_anchors),flush=True)
    coverage_path=Path("public_probe_coverage.json")
    coverage=json.loads(coverage_path.read_text()) if coverage_path.exists() else {}
    from connection_circuit import Circuit,CircuitOpen,selftest as circuit_selftest
    from monitor_desktop import open_entry, check_form_response, share_desktop_pause
    circuit_selftest()
    share_desktop_pause(coverage,time.time())
    desktop_circuit=Circuit(coverage,"desktop",lambda:coverage_path.write_text(json.dumps(coverage,ensure_ascii=False,indent=2)))
    active_mobile=json.loads(mobile_path.read_text())
    plans=slot_evidence_plan(today.isoformat(),wanted,active_mobile,archive,verified_records,facility_names)
    targets=order_desktop_targets(targets,plans,coverage,today.isoformat())
    coverage["_slot_evidence_state"]=plans
    print("DESKTOP GAP ORDER",json.dumps([{"date":d,"venue":v,"slot":s,"score":slot_priority(normalized(v),s,coverage,today.isoformat(),plans),"plan":plans[normalized(v)+"|"+s]} for d,v,s in targets],ensure_ascii=False),flush=True)
    def facility_query(day,venue,slot):
        if not desktop_circuit.allow(): raise CircuitOpen("DESKTOP_COOLDOWN")
        from datetime import date
        from urllib.parse import parse_qsl
        d=date.fromisoformat(day)
        entry=BASE+"sps05001"
        result_url=BASE+"sps05002"
        filter_keys=set("syorikbn area kana shselect sisetu smselect syumoku month day time virtline tran_div system1 system2".split())
        result_keys=set("sisetu syumoku page month day time virtline tran_div system1 system2 sisetunm syumokunm timenm rimon riday sub0".split())
        selected=None
        phase="entry"
        trace={}
        started=time.monotonic()
        deadline=started+25
        def limit():
            ms=int((deadline-time.monotonic())*1000)
            if ms<=0: raise TimeoutError("DESKTOP_DIAGNOSTIC_BUDGET")
            return ms
        with sync_playwright() as p:
            browser=p.chromium.launch(timeout=limit())
            try:
                ctx=browser.new_context(service_workers="block",locale="ja-JP",timezone_id="Asia/Tokyo")
                def intercept(route):
                    req=route.request
                    allowed=False
                    if phase=="entry" and req.url==entry and req.method=="GET" and req.is_navigation_request():
                        allowed=True
                    elif req.method=="POST" and req.is_navigation_request() and req.headers.get("content-type","").split(";")[0]=="application/x-www-form-urlencoded":
                        try:
                            pairs=parse_qsl((req.post_data_buffer or b"").decode("ascii"),keep_blank_values=True,encoding="cp932",errors="strict",strict_parsing=True)
                            fields=dict(pairs)
                            unique=len(fields)==len(pairs)
                            if phase=="filter" and req.url==entry:
                                allowed=unique and fields.keys()==filter_keys and fields.get("syorikbn")=="05" and fields.get("syumoku")=="024" and fields.get("shselect")=="2" and fields.get("smselect")=="3"
                            elif phase=="result" and req.url==result_url:
                                allowed=unique and fields.keys()==result_keys and fields.get("sisetu")==selected and fields.get("syumoku")=="024" and fields.get("month")==d.strftime("%m") and fields.get("day")==d.strftime("%d") and fields.get("rimon")==fields.get("month") and fields.get("riday")==fields.get("day") and fields.get("time")=="1" and fields.get("sub0")=="0" and not fields.get("page","").strip()
                            print("READONLY REQUEST",phase,req.method,urlsplit(req.url).path,"allowed",allowed,"fields",sorted(fields),flush=True)
                        except Exception as e:
                            print("REQUEST VALIDATION FAILED",type(e).__name__,flush=True)
                    if allowed: route.continue_()
                    else:
                        if req.is_navigation_request(): trace["reason"]="navigation_rejected"
                        route.abort()
                ctx.route("**/*",intercept)
                page=open_entry(ctx,deadline,trace)
                page.set_default_timeout(limit())
                desktop_circuit.success()
                print("PUBLIC CONNECTION ENTRY",venue,round(time.monotonic()-started,2),"cookie_count",len(ctx.cookies()),flush=True)
                phase="filter"
                with page.expect_navigation(url=entry,wait_until="domcontentloaded",timeout=limit()) as nav:
                    page.locator("form[name=user] select[name=syumoku]").select_option("024",timeout=limit())
                check_form_response(nav.value,trace)
                page.set_default_timeout(limit())
                print("PUBLIC CONNECTION FILTER",venue,round(time.monotonic()-started,2),flush=True)
                user=page.locator("form[name=user]")
                if user.locator("select[name=syumoku]").input_value()!="024": raise RuntimeError("FILTER_UNVERIFIED")
                opts=user.locator("select[name=sisetu] option").evaluate_all("xs=>xs.map(o=>({value:o.value,label:o.textContent,disabled:o.disabled}))")
                matches=[o for o in opts if normalized(o["label"])==normalized(venue) and re.fullmatch(r"[0-9]{4}",o["value"]) and o["value"]!="0000" and not o["disabled"]]
                print("FACILITY OPTIONS",len(opts),"MATCHES",len(matches),flush=True)
                if len(matches)!=1: raise RuntimeError("FACILITY_NOT_UNIQUE")
                selected=matches[0]["value"]
                months=user.locator("select[name=month] option:enabled").evaluate_all("xs=>xs.map(o=>o.value)")
                if d.strftime("%m") not in months: raise RuntimeError("MONTH_NOT_OFFERED")
                for name,value in (("sisetu",selected),("month",d.strftime("%m")),("day",d.strftime("%d")),("time","1")):
                    user.locator("select[name="+name+"]").select_option(value,timeout=limit())
                phase="result"
                with page.expect_navigation(url=result_url,wait_until="domcontentloaded",timeout=limit()) as nav:
                    page.evaluate("()=>Check()")
                check_form_response(nav.value,trace)
                page.set_default_timeout(limit())
                print("PUBLIC CONNECTION RESULT",venue,round(time.monotonic()-started,2),flush=True)
                # Anonymous public query only. Keep evidence even when parsing fails.
                evidence={"response_html":nav.value.text(),"dom_html":page.content()}
                try:
                    import base64
                    evidence["screenshot_png_base64"]=base64.b64encode(page.screenshot(full_page=True,timeout=min(10000,limit()))).decode("ascii")
                except Exception:
                    evidence["screenshot_error"]=traceback.format_exc()
                diagnostics.append({"public_evidence":evidence})
                Path("public_facility_form.json").write_text(json.dumps(diagnostics,ensure_ascii=False,indent=2))
                cells=matrix_cells(page,day,evidence["response_html"])
                cell=cells.get((day,slot),{"status":"MATRIX_PARSE_FAILED","count":None})
                matrix_status[(day,venue,slot)]=cell["status"]
                print("MATRIX TARGET",cell["status"],"count",cell["count"],"cells",len(cells),flush=True)
                # Capture public link wiring without clicking or interpreting positional arguments as IDs.
                wiring=page.evaluate("""()=>({scripts:[...document.scripts].map(s=>({src:s.getAttribute("src"),inline:s.src?"":s.textContent})),forms:[...document.forms].map(f=>({action:f.getAttribute("action"),fields:[...f.elements].map(e=>e.name)}))})""")
                calendar_cache[(day,normalized(venue))]=(cells,selected)
                from identity_reconcile import public_pairs
                raw_cells=[{"date":k[0],"slot":k[1],**v} for k,v in cells.items()]
                for observed_slot in {k[1] for k in cells}:
                    if public_pairs(raw_cells,observed_slot,selected):
                        record_slot_probe(coverage,today.isoformat(),venue,observed_slot,"desktop")
                coverage_path.write_text(json.dumps(coverage,ensure_ascii=False,indent=2))
                diagnostics.append({"cells":[{"date":k[0],"slot":k[1],**v} for k,v in sorted(cells.items())],"wiring":wiring})
                Path("public_facility_form.json").write_text(json.dumps(diagnostics,ensure_ascii=False,indent=2))
                html=page.content()
                coded=page.locator("form:has(input[name=sh_cd])").count()
                body=page.locator("body").inner_text()
                print("FACILITY RESULT coded forms",coded,"no vacancy marker",bool(re.search(r"空きがありません|空き施設がありません|該当する施設がありません",body)),flush=True)
                inert=browser.new_context(java_script_enabled=False)
                inert.route("**/*",lambda r:r.abort())
                rows=extract(inert.new_page(),html,day)
                print("FACILITY PARSED",len(rows),"venue matches",sum(r[1]==normalized(venue) for r in rows),"slot matches",sum(r[1]==normalized(venue) and r[4]==slot for r in rows),flush=True)
                return rows
            except Exception as exc:
                if phase=="entry": desktop_circuit.failure(type(exc).__name__=="TimeoutError")
                if share_desktop_pause(coverage,time.time(),trace):
                    desktop_circuit.save()
                print("PUBLIC CONNECTION DIAGNOSTIC",venue,day,phase,type(exc).__name__,flush=True)
                raise
            finally: browser.close()
    # A public calendar can validate facility/slot metadata even with no vacancies.
    # Do not claim these are booking-system sh_cd/kyo_cd until separately reconciled.
    supplement_seen=set()
    public_verified=[]
    public_pending=[]
    attempted_slots=set()
    desktop_attempts=coverage.setdefault("_slot_desktop_attempt",{})
    # One bounded public probe. A live monitor target takes precedence over
    # the existing far-date pilot, without adding an account-history target.
    from mobile_bridge import current_public_probe, mizuho_public_probe
    pilot=current_public_probe(today.isoformat(),monitor_snapshot,raw_auto,active_mobile,
                               archive,verified_records,facility_names,allowed_days,coverage,time.time())
    pilot_key="_monitor_public_probe"
    if not pilot:
        pilot=mizuho_public_probe(today.isoformat(),active_mobile,archive,verified_records,facility_names,allowed_days,coverage,time.time())
        pilot_key="_mizuho_public_probe"
    pilot_result=None
    if pilot and desktop_circuit.allow():
        (day,venue,slot),mobile_pair=pilot
        slot_key=verified_key(venue,slot)
        attempted_slots.add(slot_key)
        desktop_attempts[slot_key]={"date":today.isoformat(),"epoch":time.time()}
        coverage_path.write_text(json.dumps(coverage,ensure_ascii=False,indent=2))
        print("TARGETED PUBLIC DESKTOP PROBE",day,venue,slot,flush=True)
        pilot_result={"date":day,"venue":venue,"slot":slot,"state":"QUERY_FAILED","booking_authorized":False}
        try:
            query_counts["network_attempts"]+=1
            facility_query(day,venue,slot)
            query_counts["network_queries"]+=1
            raw,selected=calendar_cache[(day,normalized(venue))]
            from identity_reconcile import public_pairs,merge_public_anchors
            flat=[{"date":k[0],"slot":k[1],**v} for k,v in raw.items()]
            direct=public_pairs([c for c in flat if c["date"]==day],slot,selected)
            _,archive=merge_public_anchors(flat,selected,archive)
            archive_path.write_text(json.dumps(archive,ensure_ascii=False,indent=2))
            pilot_result["desktop_pairs"]=direct
            pilot_result["mobile_pair"]=mobile_pair
            pilot_result["state"]=("PUBLIC_DUAL_MATCH" if direct==[mobile_pair] else
                                   "PUBLIC_CONFLICT" if direct or selected!=mobile_pair[0] else "NO_EXACT_LINK")
        except Exception as exc:
            calendar_cache.pop((day,normalized(venue)),None)
            pilot_result["error"]=type(exc).__name__
        coverage[pilot_key]=pilot_result
        coverage_path.write_text(json.dumps(coverage,ensure_ascii=False,indent=2))
        diagnostics.append({"targeted_public_probe":pilot_result})
        print("TARGETED PUBLIC DESKTOP RESULT",json.dumps(pilot_result,ensure_ascii=False),flush=True)
        # No update to verified_history from a public-only target.
    for index,(day,venue,slot) in enumerate(targets):
        slot_key=verified_key(venue,slot)
        plan=slot_evidence_plan(today.isoformat(),{(normalized(venue),slot)},active_mobile,archive,verified_records,facility_names)[slot_key]
        reused=daily_reuse(verified_records,venue,slot,today.isoformat(),mobile_rows,archive)
        if plan["conflict"] and reused!="CONFLICT":
            reused=None
        if not reused and plan["reuse"]:
            reused=retain(verified_records,venue,slot,today.isoformat(),mobile_rows,archive)
            if reused not in ("STALE_VERIFIED","CONFLICT"): reused=None
        if reused:
            query_counts[reused]+=1
            query_counts["desktop_targets_reused"]+=1
            identity_reports.append(dict(date=day,venue=venue,slot=slot,state=reused,booking_authorized=False))
            public_pending.append((day,venue,slot,"DAILY_REUSE_NO_LIVE_AVAILABILITY"))
            print("DAILY IDENTITY REUSE",venue,slot,reused,flush=True)
            continue
        if not plan["desktop_needed"]:
            state="WAIT_MOBILE_EVIDENCE"
            query_counts["desktop_targets_reused"]+=1
            query_counts[state]+=1
            identity_reports.append(dict(date=day,venue=venue,slot=slot,state=state,booking_authorized=False))
            public_pending.append((day,venue,slot,state))
            print("DESKTOP DEFERRED MOBILE GAP",venue,slot,flush=True)
            continue
        # Reuse only an actual in-run calendar window containing the requested slot.
        key=(day,normalized(venue))
        if key not in calendar_cache:
            for (cached_day,cached_name),(cells,selected) in list(calendar_cache.items()):
                if cached_name==key[1] and (day,slot) in cells:
                    calendar_cache[key]=(cells,selected)
                    break
        if key not in calendar_cache:
            if not desktop_circuit.allow():
                state="DEFERRED_CIRCUIT"
                query_counts[state]+=1
                public_pending.append((day,venue,slot,state))
                identity_reports.append(dict(date=day,venue=venue,slot=slot,state=state,booking_authorized=False))
                continue
            if slot_key in attempted_slots or not desktop_probe_allowed(coverage,today.isoformat(),venue,slot,time.time()):
                query_counts["desktop_targets_cooldown"]+=1
                state="DEFERRED_SLOT_COOLDOWN"
                identity_reports.append(dict(date=day,venue=venue,slot=slot,state=state,booking_authorized=False))
                public_pending.append((day,venue,slot,state))
                print("DESKTOP SLOT COOLDOWN",venue,slot,flush=True)
                continue
            attempted_slots.add(slot_key)
            desktop_attempts[slot_key]={"date":today.isoformat(),"epoch":time.time()}
            coverage_path.write_text(json.dumps(coverage,ensure_ascii=False,indent=2))
        try:
            key=(day,normalized(venue))
            if key not in calendar_cache:
                query_counts["network_attempts"]+=1
                try:
                    facility_query(day,venue,slot)
                except Exception:
                    calendar_cache.pop(key,None)
                    raise
                query_counts["network_queries"]+=1
            else:
                query_counts["cache_hits"]+=1
            cells,selected=calendar_cache[key]
            matrix_status[(day,venue,slot)]=cells.get((day,slot),{}).get("status","MATRIX_PARSE_FAILED")
            from identity_reconcile import cross_date_pairs,reconcile,structural_candidate,merge_public_anchors
            flat=[{"date":k[0],"slot":k[1],**v} for k,v in sorted(cells.items())]
            flat,archive=merge_public_anchors(flat,selected,archive)
            archive_path.write_text(json.dumps(archive,ensure_ascii=False,indent=2))
            from identity_reconcile import public_pairs
            anchors={t:public_pairs(flat,t,selected) for t in sorted({x["slot"] for x in flat})}
            target_cells=[x for x in flat if x["date"]==day and x["slot"]==slot]
            target_forms=[f for x in target_cells for f in x.get("date_public_forms",[]) if f.get("sisetu")==selected and f.get("syumoku")=="024" and f.get("rimd")==day.replace("-","")]
            pp,conflict=structural_candidate(flat,slot,selected,day)
            # At most one fresh window per facility per run; stop on no new evidence.
            if not conflict and (not pp or (not anchors.get(slot) and not bridge(mobile_rows,venue,slot,selected,pp)[1])) and normalized(venue) in {normalized(n) for n in ("東SC第1競技場","瑞穂アリーナ第1競技場","天白SC第1競技場","昭和SC第1競技場","昭和SC第2競技場")} and selected not in supplement_seen:
                from datetime import datetime
                from zoneinfo import ZoneInfo
                from identity_reconcile import supplement_plan
                supplement_seen.add(selected)
                supplement_today=datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat()
                failed_windows=coverage.setdefault("_desktop_failed_windows",{})
                recent_failed={d for d,v in failed_windows.get(selected,{}).items() if v==supplement_today}
                covered=set(coverage.get(selected,[]))|recent_failed
                from mobile_bridge import monitor_hints
                hints=monitor_hints(monitor_snapshot,{(normalized(venue),slot)})
                extra_dates=supplement_plan(day,supplement_today,slot,anchors,flat,selected,covered)
                cooldown=coverage.setdefault("_target_probe_cooldown",{})
                from time import time as epoch
                consumed=coverage.setdefault("_desktop_hint_consumed",{})
                hinted=[d for d in sorted(hints) if d in allowed_days]
                def probe_key(d,s): return "|".join((selected,d,s))
                eligible=[d for d in hinted if probe_key(d,slot) not in consumed and epoch()-cooldown.get(probe_key(d,slot),0)>=1800 and (d,normalized(venue)) not in calendar_cache]
                print("DESKTOP HINT MATCH",venue,json.dumps({"matched":hinted,"eligible":eligible,"status":"NO_MATCH" if not hints else "ELIGIBLE" if eligible else "FILTERED"}),flush=True)
                if eligible: extra_dates=[(eligible[0],slot)]
                extra_dates=[(d,s) for d,s in extra_dates if epoch()-cooldown.get(probe_key(d,s),0)>=1800]
                for extra_day,probe_slot in extra_dates:
                    if conflict or (pp and bridge(mobile_rows,venue,slot,selected,pp)[1]) or query_counts["supplement_attempts"]>=5 or not desktop_circuit.allow(): break
                    extra_key=(extra_day,normalized(venue))
                    print("SUPPLEMENT PUBLIC CALENDAR",venue,extra_day,"priority",probe_slot,"missing",sorted(t for t,a in anchors.items() if not a),flush=True)
                    try:
                        query_counts["supplement_attempts"]+=1
                        cooldown["|".join((selected,extra_day,probe_slot))]=epoch()
                        if extra_day in eligible and probe_slot==slot: consumed[probe_key(extra_day,probe_slot)]=supplement_today
                        coverage_path.write_text(json.dumps(coverage,ensure_ascii=False,indent=2))
                        if extra_key not in calendar_cache: facility_query(extra_day,venue,probe_slot)
                        extra_cells,extra_selected=calendar_cache[extra_key]
                        if extra_selected!=selected: raise ValueError("SUPPLEMENT_FACILITY_CONFLICT")
                        extra_flat=[{"date":k[0],"slot":k[1],**v} for k,v in extra_cells.items()]
                        old_count=len(archive)
                        _,archive=merge_public_anchors(extra_flat,selected,archive)
                        query_counts["supplement_new_anchors"]+=len(archive)-old_count
                        archive_path.write_text(json.dumps(archive,ensure_ascii=False,indent=2))
                        flat,archive=merge_public_anchors([{"date":k[0],"slot":k[1],**v} for k,v in cells.items()],selected,archive)
                        anchors={t:public_pairs(flat,t,selected) for t in sorted({x["slot"] for x in flat})}
                        pp,conflict=structural_candidate(flat,slot,selected,day)
                        covered=set(coverage.get(selected,[]))
                        covered.update(k[0] for k in extra_cells)
                        coverage[selected]=sorted(d for d in covered if d>=supplement_today)
                        coverage_path.write_text(json.dumps(coverage,ensure_ascii=False,indent=2))
                        query_counts["supplement_success"]+=1
                        if len(archive)==old_count:
                            cooldown["|".join((selected,extra_day,probe_slot))]=epoch()
                            coverage_path.write_text(json.dumps(coverage,ensure_ascii=False,indent=2))
                            print("SUPPLEMENT STOP NO NEW EVIDENCE",venue,flush=True)
                        print("SUPPLEMENT RESULT",len(extra_cells),"anchors",json.dumps(anchors),flush=True)
                    except Exception as exc:
                        query_counts["supplement_failed"]+=1
                        failed_windows.setdefault(selected,{})[extra_day]=supplement_today
                        coverage_path.write_text(json.dumps(coverage,ensure_ascii=False,indent=2))
                        if isinstance(exc,ValueError): pp,conflict=[],True
                        print("SUPPLEMENT FAILED",type(exc).__name__,flush=True)

            reason=("CONFLICT" if conflict else ("MATCHED" if anchors.get(slot) else "STRUCTURAL_CANDIDATE") if pp else "TARGET_CELL_MISSING" if not target_cells else "NO_LINK_ANCHOR" if not anchors.get(slot) else "TARGET_FORM_MISMATCH")
            evidence_stats={"venue":venue,"date":day,"slot":slot,"selected":selected,"cells":len(flat),"linked_cells":sum(bool(x.get("public_identities")) for x in flat),"anchors":anchors,"target_form_count":len(target_forms),"target_codes":sorted({f.get("kyocd","") for f in target_forms}),"reason":reason}
            evidence_stats["linked_dates_for_target_slot"] = sorted({
                c["date"] for c in flat if c["slot"] == slot and public_pairs([c], slot, selected)
            })
            print("VENUE EVIDENCE",json.dumps(evidence_stats,ensure_ascii=False),flush=True)
            diagnostics.append({"venue_evidence":evidence_stats})
            query_counts["evidence_"+reason]+=1
            bp=sorted({(sh,kyo) for e in catalog["venues"] for sh,kyo,t,raw,area in e["codes"] if normalized(raw)==normalized(venue) and t==slot})
            fresh_bp,independent,bridge_conflict=bridge(mobile_rows,venue,slot,selected,pp)
            if normalized(venue) in {normalized("昭和SC第1競技場"),normalized("昭和SC第2競技場")}:
                print("SHOWA INDEPENDENT EVIDENCE",json.dumps({"venue":venue,"desktop_anchors":anchors,"mobile_slots":sorted({(r[4],r[2],r[3]) for r in mobile_rows if r[1]==normalized(venue)}),"target_slot":slot},ensure_ascii=False),flush=True)
            # Historical catalog is advisory, but contradictions block verification.
            if bp and fresh_bp and set(bp)!=set(fresh_bp): bridge_conflict=True
            state="CONFLICT" if conflict or bridge_conflict or plan["conflict"] else reconcile(pp,fresh_bp or bp,(day,venue,slot) in history,independent)
            state=update(verified_records,venue,slot,state,pp,today.isoformat())
            print("MOBILE BRIDGE EVIDENCE",json.dumps({"venue":venue,"slot":slot,"fresh_pairs":fresh_bp,"independent":independent,"conflict":bridge_conflict},ensure_ascii=False),flush=True)
            identity_reports.append({"date":day,"venue":venue,"slot":slot,"public_pairs":pp,"booking_candidates":bp,"fresh_mobile_pairs":fresh_bp,"independent_bridge":independent,"state":state,"booking_authorized":False})
            print("IDENTITY STATE",state,flush=True)
            diagnostics.append({"identity_reports":identity_reports.copy()})
            Path("public_facility_form.json").write_text(json.dumps(diagnostics,ensure_ascii=False,indent=2))

            query_counts[state]+=1
        except Exception as e:
            print("FACILITY QUERY FAILED",type(e).__name__,flush=True)
            traceback.print_exc()
            diagnostics.append({"traceback":traceback.format_exc()})
            Path("public_facility_form.json").write_text(json.dumps(diagnostics,ensure_ascii=False,indent=2))
            failure="DEFERRED_CIRCUIT" if isinstance(e,CircuitOpen) else "TIMEOUT" if type(e).__name__=="TimeoutError" else "QUERY_FAILED"
            query_counts[failure]+=1
            if failure in ("TIMEOUT","DEFERRED_CIRCUIT"):
                historical=retain(verified_records,venue,slot,today.isoformat(),mobile_rows,archive)
                if historical!="TIMEOUT": query_counts[historical]+=1
                print("HISTORICAL IDENTITY",json.dumps({"venue":venue,"slot":slot,"state":historical,"booking_authorized":False},ensure_ascii=False),flush=True)
                diagnostics.append({"historical_identity":{"venue":venue,"slot":slot,"state":historical,"booking_authorized":False}})
            print("VENUE EVIDENCE",json.dumps({"venue":venue,"date":day,"slot":slot,"reason":failure},ensure_ascii=False),flush=True)
            public_pending.append((day,venue,slot,failure))
            continue
        # The legacy date search only emits available slots; do not retry it for ×.
        status=matrix_status.get((day,venue,slot),"MATRIX_PARSE_FAILED")
        public_pending.append((day,venue,slot,status))
        print("PUBLIC SLOT",index+1,"status",status,flush=True)
    # Persist only public linked evidence in the existing diagnostic artifact.
    # Do not reuse historical availability or authorize booking.
    diagnostics.append({"public_anchor_archive":[x["venue_evidence"] for x in diagnostics if "venue_evidence" in x]})
    Path("public_facility_form.json").write_text(json.dumps(diagnostics,ensure_ascii=False,indent=2))
    # Commit verified history only after the final account-history check.
    pending_verified=verified_records
    print("VERIFIED HISTORY",len(verified_records),flush=True)
    verified=query_counts['VERIFIED']
    print("Public target dispositions:",len(identity_reports),"of",len(targets),flush=True)
    print("Fresh identity verification:",verified,"of",len(targets),flush=True)
    print("Historical advisory identities:",query_counts["STALE_VERIFIED"],flush=True)
    Path("public_target_identity.json").write_text(json.dumps(
        [{"date":d,"venue":v,"slot":s,"status":status,
          "booking_identity_verified":any(r["date"]==d and r["venue"]==v and r["slot"]==s and r["state"]=="VERIFIED" for r in identity_reports),"booking_authorized":False} for d,v,s,status in public_pending],
        ensure_ascii=False,indent=2))

    final_anchors={tuple(row) for row in archive}
    lost=initial_anchors-final_anchors
    print("PUBLIC ANCHOR COMPARISON",json.dumps({"before":len(initial_anchors),"after":len(final_anchors),"added":len(final_anchors-initial_anchors),"lost":len(lost)}),flush=True)
    if lost: raise RuntimeError("PUBLIC_ANCHOR_LOSS")
    print("IDENTITY SUMMARY",dict(query_counts),flush=True)
    try:

        def simulated_timeout():
            raise HistoryReadError("SIMULATED_FINAL_HISTORY_TIMEOUT")
        final_history_check(history,simulated_timeout if os.environ.get("SIMULATE_FINAL_HISTORY_TIMEOUT")=="YES" else lambda: read_history_retry(attempts=2,diagnostic=True))
    except (HistoryReadError,RuntimeError) as exc:
        path=Path("public_target_identity.json")
        rows=json.loads(path.read_text())
        for row in rows:
            row["booking_identity_verified"]=False
            row["booking_authorized"]=False
            row["history_recheck"]="FAILED"
        path.write_text(json.dumps(rows,ensure_ascii=False,indent=2))
        # Diagnostics must not publish a newly verified identity after a failed check.
        for report in identity_reports:
            if report["state"]=="VERIFIED": report["state"]="PENDING_HISTORY_RECHECK"
        Path("public_facility_form.json").write_text(json.dumps(diagnostics,ensure_ascii=False,indent=2))
        Path("public_evidence_checkpoint.ok").write_text("public-only")
        print("FINAL HISTORY RECHECK FAILED",type(exc).__name__,"simulated",os.environ.get("SIMULATE_FINAL_HISTORY_TIMEOUT")=="YES",flush=True)
        try: notify("⚠️ 只读身份诊断安全停止｜最终预约历史复核失败｜公开证据保留｜未授权预约")
        except Exception: print("HISTORY FAILURE NOTIFICATION FAILED",flush=True)
        raise
    verified_path.write_text(json.dumps(pending_verified,ensure_ascii=False,indent=2))
    print("FINAL HISTORY RECHECK PASSED",flush=True)
    print("IDENTITY COVERAGE",json.dumps({"fresh":verified,"historical_advisory":query_counts["STALE_VERIFIED"],"total_targets":len(targets),"booking_authorized":False}),flush=True)
    Path("public_evidence_checkpoint.ok").write_text("public-only")
    print("CONNECTION CIRCUITS",json.dumps(coverage.get("_connection_circuits",{})),flush=True)
    from mobile_bridge import evidence_gaps
    gaps=evidence_gaps(today.isoformat(),json.loads(mobile_path.read_text()),archive,verified_records,facility_names)
    coverage["_venue_evidence_gaps"]=gaps
    coverage["_slot_evidence_state"]=slot_evidence_plan(today.isoformat(),wanted|{(n,"18:00-21:00") for n in focus_names},json.loads(mobile_path.read_text()),archive,verified_records,facility_names)
    savings={k:query_counts[k] for k in ("mobile_evidence_reused","shared_query_targets_saved","desktop_targets_reused","desktop_targets_cooldown","cache_hits")}
    coverage["_last_identity_savings"]={"date":today.isoformat(),**savings}
    print("IDENTITY QUERY SAVINGS",json.dumps(savings),flush=True)
    coverage_path.write_text(json.dumps(coverage,ensure_ascii=False,indent=2))
    totals={"historical":sum(g["historical"] for g in gaps.values()),"mobile_missing":sum(g["mobile"]==0 for g in gaps.values()),"desktop_missing":sum(g["desktop"]==0 for g in gaps.values()),"conflict":sum(g["conflict"] for g in gaps.values())}
    print("VENUE GAP SUMMARY",json.dumps({"totals":totals,"venues":gaps,"last_probe":coverage.get("_venue_last_probe",{})},ensure_ascii=False),flush=True)
    venue_progress=[]
    for name in ("東SC第1競技場","瑞穂アリーナ第1競技場","天白SC第2競技場","昭和SC第1競技場","昭和SC第2競技場","天白SC第1競技場","中村SC第1競技場"):
        reports=[r for r in identity_reports if normalized(r["venue"])==name and r["slot"]=="18:00-21:00"]
        states=sorted({r["state"] for r in reports})
        venue_progress.append(name+"｜"+("/".join(states) if states else "本轮未复核")+"｜累计 "+("有效历史" if gaps[name]["historical"] else "待补证")+"｜手机/电脑 "+str(gaps[name]["mobile"])+"/"+str(gaps[name]["desktop"])+"｜评分 "+str(slot_priority(name,"18:00-21:00",coverage,today.isoformat(),coverage["_slot_evidence_state"]))+"｜夜间手机/电脑证据 "+coverage.get("_slot_last_probe",{}).get(name+"|18:00-21:00",{}).get("mobile","无")+"/"+coverage.get("_slot_last_probe",{}).get(name+"|18:00-21:00",{}).get("desktop","无"))
    if pilot_result and pilot_key=="_mizuho_public_probe":
        notify("🔎 瑞穂专项只读补证｜"+pilot_result["date"]+" "+pilot_result["slot"]+"｜"+pilot_result["state"]+"｜未预约")
    notify("📋 夜间场馆身份进度｜未预约\n累计双端一致历史 "+str(totals["historical"])+"/7｜手机缺证 "+str(totals["mobile_missing"])+"｜电脑缺证 "+str(totals["desktop_missing"])+"｜冲突 "+str(totals["conflict"])+"\n"+"\n".join(venue_progress))
    notify("♻️ 补证查询复用｜未预约\n手机版有效证据复用目标 "+str(savings["mobile_evidence_reused"])+"（其中本轮监控共享补证 "+str(savings["shared_query_targets_saved"])+"）｜电脑版免重复查验目标 "+str(savings["desktop_targets_reused"])+"｜时段冷却延后 "+str(savings["desktop_targets_cooldown"])+"｜本轮日历缓存复用 "+str(savings["cache_hits"])+"\n以上为目标/缓存次数，不是估算的HTTP请求数量。")
    auto_keys=json.loads(os.environ.get("NIGHT_AUTO_TARGETS") or "[]")
    if auto_keys:
        summary=[]
        for key in auto_keys:
            day,venue,slot=key.split("|")
            states=[r["state"] for r in identity_reports if r["date"]==day and normalized(r["venue"])==venue and r["slot"]==slot]
            public=""
            if pilot_result and (pilot_result["date"],pilot_result["venue"],pilot_result["slot"])==(day,venue,slot):
                public="｜公开双端 "+pilot_result["state"]
            cached=any((r[0],r[1],r[4])==(day,venue,slot) for r in mobile_rows)
            mobile="已有证据" if cached else "已计划" if day in days else "未计划"
            summary.append(day+" "+venue+" "+slot+public+"｜身份结果 "+("/".join(sorted(set(states))) or "未复核")+"｜手机版 "+mobile)
        notify("🔎 自动专项补证｜未预约\n"+"\n".join(summary)[:1500]+"\n本轮正式验证 "+str(query_counts["VERIFIED"])+"/"+str(len(targets)))
    notify("🧪 只读身份诊断｜已处理目标 "+str(len(identity_reports))+"/"+str(len(targets))+"｜超时 "+str(query_counts["TIMEOUT"])+"｜其他失败 "+str(query_counts["QUERY_FAILED"])+"｜候选 "+str(query_counts["CANDIDATE"])+"｜冲突 "+str(query_counts["CONFLICT"])+"｜未验证 "+str(query_counts["UNVERIFIED"])+"｜本轮验证 "+str(query_counts["VERIFIED"])+"｜历史验证复用(非实时) "+str(query_counts["STALE_VERIFIED"])+"｜缓存复用 "+str(query_counts["cache_hits"])+"｜补查 "+str(query_counts["supplement_success"])+"/"+str(query_counts["supplement_attempts"])+"｜新增公开证据 "+str(query_counts["supplement_new_anchors"])+"｜熔断延后 "+str(query_counts["DEFERRED_CIRCUIT"])+"｜连接状态 "+json.dumps(coverage.get("_connection_circuits",{}))+"｜未预约")
    return verified,len(targets)

def final_history_check(expected,reader):
    if not compare_history(expected,reader()): raise RuntimeError("HISTORY_CHANGED_AFTER_TARGET")

def final_history_selftest():
    final_history_check({1:1},lambda:{1:1})
    try: final_history_check({1:1},lambda:{2:1})
    except RuntimeError: pass
    else: raise AssertionError("history mismatch accepted")
    def fail(): raise HistoryReadError("test")
    try: final_history_check({1:1},fail)
    except HistoryReadError: pass
    else: raise AssertionError("history failure accepted")
    print("OFFLINE FINAL HISTORY SAFETY PASSED",flush=True)

def main():
    if not safety_config(): raise RuntimeError("UNSAFE_CONFIG")
    from datetime import datetime
    from zoneinfo import ZoneInfo
    if year_end_closed(datetime.now(ZoneInfo("Asia/Tokyo")).date()):
        print("Scheduled year-end closure (JST); skipping official site.")
        return
    comparison_selftest()
    final_history_selftest()
    matrix_selftest()
    from identity_reconcile import selftest
    selftest()
    opener=urllib.request.build_opener(NoRedirect(),urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    html=fetch(opener,"sps05001")
    with sync_playwright() as p:
        browser=p.chromium.launch()
        try:
            ctx=browser.new_context(java_script_enabled=False)
            ctx.route("**/*",lambda route:route.abort())
            page=ctx.new_page()
            page.set_content(html,wait_until="domcontentloaded")
            menus={}
            for name in ("sisetu","syumoku","time"):
                loc=page.locator("select[name="+name+"]")
                if loc.count()!=1: raise RuntimeError("MENU_MISSING_OR_DUPLICATE")
                menus[name]=loc.evaluate("""x=>[...x.options].map(o=>({value:o.value,label:o.textContent.trim()}))""")
                if not menus[name]: raise RuntimeError("EMPTY_MENU")
                print("PUBLIC MENU",name,len(menus[name]),flush=True)
        finally: browser.close()
    sports=[o for o in menus["syumoku"] if normalized(o["label"])=="バドミントン"]
    if len(sports)!=1: raise RuntimeError("SPORT_UNVERIFIED")
    print("PUBLIC BADMINTON OPTION",json.dumps(sports,ensure_ascii=False),flush=True)
    print("PUBLIC TIME OPTIONS",json.dumps(menus["time"],ensure_ascii=False),flush=True)
    Path("public_menu_options.json").write_text(json.dumps(menus,ensure_ascii=False,indent=2))
    catalog=json.loads(Path(__file__).with_name("venue_catalog.json").read_text())
    history=read_history_retry()
    names,result=classify(menus,catalog,history)
    if not compare_history(history,read_history_retry()): raise RuntimeError("HISTORY_CHANGED")
    # Inspect actual form wiring before enabling a facility-specific query.
    with sync_playwright() as p:
        browser=p.chromium.launch()
        try:
            ctx=browser.new_context(java_script_enabled=False)
            ctx.route("**/*",lambda route:route.abort())
            page=ctx.new_page()
            page.set_content(html,wait_until="domcontentloaded")
            structure=page.evaluate("""()=>[...document.forms].filter(f=>f.elements.namedItem('sisetu')||f.elements.namedItem('syumoku')).map(f=>({action:f.getAttribute('action'),method:f.method,fields:[...f.elements].map(e=>({name:e.name,type:e.type,onclick:e.getAttribute('onclick'),onchange:e.getAttribute('onchange'),value:null}))}))""")
            Path("public_facility_form.json").write_text(json.dumps(structure,ensure_ascii=False,indent=2))
            print("Facility query form count:",len(structure),flush=True)
            # Capture public form wiring only, without account data or network submissions.
            wiring=page.evaluate("""()=>({
              scripts:[...document.scripts].map(s=>({src:s.getAttribute('src'),inline:s.src?'':s.textContent})),
              controls:[...document.querySelectorAll('[onclick],[onchange]')].map(e=>({tag:e.tagName,name:e.name||'',label:(e.innerText||e.value||'').slice(0,100),onclick:e.getAttribute('onclick'),onchange:e.getAttribute('onchange')})),
              forms:[...document.forms].map(f=>({name:f.name,action:f.getAttribute('action'),method:f.method,hidden:[...f.elements].filter(e=>e.type==='hidden').map(e=>({name:e.name,value:['syorikbn','shselect','smselect','sisetu','syumoku','time','tran_div','virtline'].includes(e.name)?e.value:null}))}))
            })""")
            Path("public_facility_form.json").write_text(json.dumps({"structure":structure,"wiring":wiring},ensure_ascii=False,indent=2))
            print("Public form wiring captured; no form submitted",flush=True)
            # Do not submit guessed actions. Public form wiring must be validated first.
            known=defaultdict(set)
            for e in catalog["venues"]:
                for sh,kyo,slot,raw,area in e["codes"]: known[normalized(raw)].add(slot)
            targets=[(d,n,t) for d,n,t in history if normalized(n) not in names or t not in known[normalized(n)]]
            print("Targeted unresolved sessions:",len(targets),flush=True)
            print("Targeted query dispatch: GUARDED_PILOT",flush=True)
        finally: browser.close()
    print("Corroborated public facility names:",len(names),flush=True)
    print("History identity diagnostic:",dict(result),flush=True)
    verified,total=targeted(history,catalog,names,menus["sisetu"])

    if verified!=total: print("INCOMPLETE_BOOKING_IDENTITIES: advisory only; real booking remains disabled",flush=True)
if __name__=="__main__": main()
