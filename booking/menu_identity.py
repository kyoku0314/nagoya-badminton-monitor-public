import json,re,time,http.cookiejar,urllib.request,urllib.error,traceback
from collections import Counter,defaultdict
from pathlib import Path
from public_identity import normalized,fetch,NoRedirect,sync_playwright
from history import read_history_retry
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

def matrix_cells(page,day):
    from datetime import date,timedelta
    start=date.fromisoformat(day)
    tables=page.evaluate("""() => Array.from(document.querySelectorAll('table'), table =>
      Array.from(table.rows, row => Array.from(row.cells, cell => ({
        text: cell.innerText,
        links: Array.from(cell.querySelectorAll('a'), a => ({
          text: a.innerText, href: a.getAttribute('href'), onclick: a.getAttribute('onclick')
        }))
      })))
    )""")
    cells={}
    for table in tables:
        slots={}
        for row in table:
            for i,cell in enumerate(row):
                s=normalized(cell["text"])
                m=re.search(r"(\\d{1,2}):(\\d{2})[-−ー~～〜–—](\\d{1,2}):(\\d{2})",s)
                if m:
                    h,a,j,b=map(int,m.groups())
                    slots[i]=f"{h:02}:{a:02}-{j:02}:{b:02}"
            if not slots or len(row)<max(slots)+1: continue
            label=normalized(row[0]["text"])
            if not re.fullmatch(r"\\d{1,2}",label): continue
            weekday=normalized(row[1]["text"])
            dates=[start+timedelta(days=i) for i in range(14)]
            matches=[d for d in dates if d.day==int(label) and "月火水木金土日"[d.weekday()]==weekday]
            if len(matches)!=1: continue
            for i,slot in slots.items():
                cell=row[i]; value=normalized(cell["text"])
                status="AVAILABLE" if re.fullmatch(r"[1-9]\\d*",value) else "NO_VACANCY" if value in ("×","0") else "UNAVAILABLE_MARK" if value in ("-","−","ー","―","－") else "UNKNOWN"
                key=(matches[0].isoformat(),slot)
                item={"status":status,"count":int(value) if status=="AVAILABLE" else 0 if status=="NO_VACANCY" else None,"links":cell["links"]}
                if key in cells and cells[key]!=item: raise RuntimeError("MATRIX_CONFLICT")
                cells[key]=item
    return cells

def matrix_selftest():
    # Synthetic historical fixture transcribed from the user's screenshot, not live data.
    html="""<table><tr><td>12月</td><td></td><td>０９：００<br>－１２：００（午前）</td><td>１２：００<br>－１５：００（午後１）</td></tr>
    <tr><td>4</td><td>金</td><td><a href="javascript:void(0)">3</a></td><td>2</td></tr>
    <tr><td>5</td><td>土</td><td>×</td><td>－</td></tr></table>
    <table><tr><td>12月</td><td></td><td>１５：００<br>－１８：００（午後２）</td><td>１８：００<br>－２１：００（夜間）</td></tr>
    <tr><td>4</td><td>金</td><td>2</td><td>×</td></tr></table>"""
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
            assert cells[("2026-12-05",slots[0])]["status"]=="NO_VACANCY"
            assert cells[("2026-12-05",slots[1])]["status"]=="UNAVAILABLE_MARK"
            assert cells[("2026-12-04",slots[0])]["links"]
            print("OFFLINE MATRIX FIXTURE PASSED",flush=True)
        finally: browser.close()

def targeted(history,catalog,names):
    from public_identity import extract,query
    from monitor import BASE
    from urllib.parse import urlsplit,unquote_to_bytes
    known=defaultdict(set)
    for e in catalog["venues"]:
        for sh,kyo,slot,raw,area in e["codes"]: known[normalized(raw)].add(slot)
    targets=sorted(((d,n,t) for d,n,t in history if normalized(n) not in names or t not in known[normalized(n)]),key=lambda x:(normalized(x[1])!=normalized("東SC第1競技場"),x))
    matrix_status={}
    diagnostics=[]
    def facility_query(day,venue,slot):
        from datetime import date
        from urllib.parse import parse_qsl
        d=date.fromisoformat(day)
        entry=BASE+"sps05001"
        result_url=BASE+"sps05002"
        filter_keys=set("syorikbn area kana shselect sisetu smselect syumoku month day time virtline tran_div system1 system2".split())
        result_keys=set("sisetu syumoku page month day time virtline tran_div system1 system2 sisetunm syumokunm timenm rimon riday sub0".split())
        selected=None
        phase="entry"
        with sync_playwright() as p:
            browser=p.chromium.launch()
            try:
                ctx=browser.new_context(service_workers="block")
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
                    else: route.abort()
                ctx.route("**/*",intercept)
                page=ctx.new_page()
                page.goto(entry,wait_until="domcontentloaded",timeout=25000)
                phase="filter"
                with page.expect_navigation(url=entry,wait_until="domcontentloaded",timeout=25000) as nav:
                    page.locator("form[name=user] select[name=syumoku]").select_option("024")
                if not nav.value or nav.value.status!=200: raise RuntimeError("FILTER_HTTP_FAILED")
                user=page.locator("form[name=user]")
                if user.locator("select[name=syumoku]").input_value()!="024": raise RuntimeError("FILTER_UNVERIFIED")
                opts=user.locator("select[name=sisetu] option").evaluate_all("xs=>xs.map(o=>({value:o.value,label:o.textContent,disabled:o.disabled}))")
                matches=[o for o in opts if normalized(o["label"])==normalized(venue) and re.fullmatch(r"[0-9]{4}",o["value"]) and o["value"]!="0000" and not o["disabled"]]
                print("FACILITY OPTIONS",len(opts),"MATCHES",len(matches),flush=True)
                if len(matches)!=1: raise RuntimeError("FACILITY_NOT_UNIQUE")
                selected=matches[0]["value"]
                for name,value in (("sisetu",selected),("month",d.strftime("%m")),("day",d.strftime("%d")),("time","1")):
                    user.locator("select[name="+name+"]").select_option(value)
                phase="result"
                with page.expect_navigation(url=result_url,wait_until="domcontentloaded",timeout=25000) as nav:
                    page.evaluate("()=>Check()")
                if not nav.value or nav.value.status!=200: raise RuntimeError("RESULT_HTTP_FAILED")
                # Anonymous public query only. Keep evidence even when parsing fails.
                evidence={"response_html":nav.value.text(),"dom_html":page.content()}
                try:
                    import base64
                    evidence["screenshot_png_base64"]=base64.b64encode(page.screenshot(full_page=True,timeout=10000)).decode("ascii")
                except Exception:
                    evidence["screenshot_error"]=traceback.format_exc()
                diagnostics.append({"public_evidence":evidence})
                Path("public_facility_form.json").write_text(json.dumps(diagnostics,ensure_ascii=False,indent=2))
                cells=matrix_cells(page,day)
                cell=cells.get((day,slot),{"status":"MATRIX_PARSE_FAILED","count":None})
                matrix_status[(day,venue,slot)]=cell["status"]
                print("MATRIX TARGET",cell["status"],"count",cell["count"],"cells",len(cells),flush=True)
                # Capture public link wiring without clicking or interpreting positional arguments as IDs.
                wiring=page.evaluate("""()=>({scripts:[...document.scripts].map(s=>({src:s.getAttribute("src"),inline:s.src?"":s.textContent})),forms:[...document.forms].map(f=>({action:f.getAttribute("action"),fields:[...f.elements].map(e=>e.name)}))})""")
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
            finally: browser.close()
    # Reuse the existing verified date-query implementation, only for target dates.
    # No persistent cache is assumed to exist; share each fetched day across targets.
    rows_by_day={}
    results=[]
    for index,(day,venue,slot) in enumerate(targets):
        try:
            facility_rows=facility_query(day,venue,slot)
        except Exception as e:
            print("FACILITY QUERY FAILED",type(e).__name__,flush=True)
            traceback.print_exc()
            diagnostics.append({"traceback":traceback.format_exc()})
            Path("public_facility_form.json").write_text(json.dumps(diagnostics,ensure_ascii=False,indent=2))
            facility_rows=[]
        if not any(r[1]==normalized(venue) and r[4]==slot for r in facility_rows) and day not in rows_by_day:
            try:
                html=query(day)
                with sync_playwright() as p:
                    browser=p.chromium.launch()
                    try:
                        ctx=browser.new_context(java_script_enabled=False)
                        ctx.route("**/*",lambda route:route.abort())
                        rows_by_day[day]=extract(ctx.new_page(),html,day)
                    finally: browser.close()
            except Exception as e:
                print("DATE FALLBACK FAILED",type(e).__name__,flush=True)
                rows_by_day[day]=[]
        rows=facility_rows+rows_by_day.get(day,[])
        print("RESULT DIAGNOSTIC",len(rows),"venue matches",sum(r[1]==normalized(venue) for r in rows),"slot matches",sum(r[1]==normalized(venue) and r[4]==slot for r in rows),flush=True)
        matches=[r for r in rows if r[1]==normalized(venue) and r[4]==slot]
        pairs={(r[2],r[3]) for r in matches}
        if len(pairs)==1:
            sh,kyo=next(iter(pairs))
            if {r[2] for r in rows if r[1]==normalized(venue)}=={sh} and {r[1] for r in rows if r[2]==sh}=={normalized(venue)}:
                results.extend(matches)
                print("TARGET VERIFIED",index+1,flush=True)
                continue
        print("TARGET UNRESOLVED",index+1,flush=True)
        if matrix_status.get((day,venue,slot)) in ("NO_VACANCY","UNAVAILABLE_MARK"):
            print("MATRIX CONFIRMED UNAVAILABLE; identity remains unverified; continue",flush=True)
            continue
        if index==0 and matrix_status.get((day,venue,slot))!="AVAILABLE":
            print("PILOT FAILED; remaining targets not attempted",flush=True)
            break
    verified=len({(r[0],r[1],r[4]) for r in results})
    print("Targeted verification:",verified,"of",len(targets),flush=True)
    Path("public_target_identity.json").write_text(json.dumps(sorted({tuple(r[2:]) for r in results}),ensure_ascii=False,indent=2))
    if history!=read_history_retry(): raise RuntimeError("HISTORY_CHANGED_AFTER_TARGET")
    return verified,len(targets)

def main():
    if not safety_config(): raise RuntimeError("UNSAFE_CONFIG")
    matrix_selftest()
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
    if history!=read_history_retry(): raise RuntimeError("HISTORY_CHANGED")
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
    verified,total=targeted(history,catalog,names)
    notify("🧪 独立场馆只读核对｜"+str(verified)+"/"+str(total)+"｜未预约")
    if verified!=total: raise RuntimeError("TARGETS_UNRESOLVED")
if __name__=="__main__": main()
