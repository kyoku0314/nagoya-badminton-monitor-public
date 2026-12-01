import json,re,time,http.cookiejar,urllib.request,urllib.error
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

def targeted(history,catalog,names):
    from datetime import date
    from public_identity import extract
    known=defaultdict(set)
    for e in catalog["venues"]:
        for sh,kyo,slot,raw,area in e["codes"]: known[normalized(raw)].add(slot)
    targets=[(d,n,t) for d,n,t in history if normalized(n) not in names or t not in known[normalized(n)]]
    results=[]
    def form(page,name,action):
        return page.evaluate("""([name,action])=>{
          const fs=[...document.forms].filter(f=>f.name===name && f.getAttribute('action')===action);
          if(fs.length!==1) throw Error('FORM_MISMATCH');
          const out={};
          for(const e of fs[0].elements){
            if(!e.name || !['hidden','select-one'].includes(e.type)) continue;
            if(Object.hasOwn(out,e.name)) throw Error('DUPLICATE_FIELD');
            out[e.name]=e.value;
          }
          return out;
        }""",[name,action])
    def options(page,name):
        return page.locator("form[name=user] select[name="+name+"] option").evaluate_all("xs=>xs.map(o=>({value:o.value,label:o.textContent,disabled:o.disabled}))")
    def choice(page,name,value):
        matches=[o for o in options(page,name) if o["value"]==value and not o["disabled"]]
        if len(matches)!=1: raise RuntimeError("OPTION_UNVERIFIED")
        return matches[0]
    with sync_playwright() as p:
        browser=p.chromium.launch()
        try:
            ctx=browser.new_context(java_script_enabled=False)
            ctx.route("**/*",lambda r:r.abort())
            page=ctx.new_page()
            for index,(day,venue,slot) in enumerate(sorted(targets)):
                stage="http_entry"
                before=len(results)
                for attempt in range(1,4):
                    print("TARGET ATTEMPT",index+1,attempt,flush=True)
                    try:
                        opener=urllib.request.build_opener(NoRedirect(),urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
                        print("TARGET STAGE",index+1,stage,flush=True)
                        page.set_content(facility_fetch(opener,"sps05001"),wait_until="domcontentloaded")
                        user=form(page,"user",None)
                        fields=form(page,"user1","sps05001")
                        if user.get("shselect")!="1" or user.get("smselect")!="1": raise RuntimeError("UNEXPECTED_INITIAL_MODE")
                        choice(page,"syumoku","024")
                        for k in ("syorikbn","area","kana","shselect","sisetu","smselect","syumoku","month","day","time"):
                            if k not in fields or k not in user: raise RuntimeError("MISSING_FILTER_FIELD")
                            fields[k]=user[k]
                        fields.update(syorikbn="05",shselect="2",smselect="3",syumoku="024")
                        stage="http_sport_filter"
                        print("TARGET STAGE",index+1,stage,flush=True)
                        page.set_content(facility_fetch(opener,"sps05001",fields),wait_until="domcontentloaded")
                        stage="filtered_facility"
                        print("TARGET STAGE",index+1,stage,flush=True)
                        user=form(page,"user",None)
                        if user.get("syumoku")!="024" or user.get("smselect") not in ("3","4"): raise RuntimeError("FILTER_NOT_CONFIRMED")
                        matches=[o for o in options(page,"sisetu") if normalized(o["label"])==normalized(venue) and re.fullmatch(r"[0-9]{4}",o["value"]) and o["value"]!="0000" and not o["disabled"]]
                        if len(matches)!=1: raise RuntimeError("FACILITY_NOT_UNIQUE")
                        facility=matches[0]
                        sport=choice(page,"syumoku","024")
                        d=date.fromisoformat(day)
                        month=choice(page,"month",d.strftime("%m"))["value"]
                        dom=choice(page,"day",d.strftime("%d"))["value"]
                        period=choice(page,"time","1")
                        fields=form(page,"entry","sps05002")
                        if fields.get("sub0")!="0": raise RuntimeError("FORM_BUSY")
                        updates=dict(sisetu=facility["value"],sisetunm=facility["label"],syumoku="024",syumokunm=sport["label"],page=" ",month=month,rimon=month,day=dom,riday=dom,time="1",timenm=period["label"][3:9])
                        if not updates.keys()<=fields.keys(): raise RuntimeError("MISSING_QUERY_FIELD")
                        fields.update(updates)
                        stage="http_readonly_result"
                        print("TARGET STAGE",index+1,stage,flush=True)
                        html=facility_fetch(opener,"sps05002",fields)
                        stage="extract_identity"
                        print("TARGET STAGE",index+1,stage,flush=True)
                        rows=extract(page,html,day)
                        print("PUBLIC RESULT CODED ROWS",len(rows),flush=True)
                        matches=[r for r in rows if r[1]==normalized(venue) and r[4]==slot]
                        pairs={(r[2],r[3]) for r in matches}
                        if len(pairs)==1:
                            results.extend(matches)
                            print("TARGET VERIFIED",flush=True)
                        else: print("TARGET UNRESOLVED",flush=True)
                    except (OSError, urllib.error.URLError) as e:
                        print("TARGET NETWORK",stage,network_detail(e),flush=True)
                        if attempt<3:
                            print("RETRY NEW COOKIE SESSION after 10s",flush=True)
                            time.sleep(10)
                            continue
                    except Exception as e:
                        print("TARGET BLOCKED",stage,network_detail(e),flush=True)
                    break
                if index==0 and len(results)==before:
                    print("PILOT FAILED; remaining targets not attempted",flush=True)
                    break
                time.sleep(1)
        finally: browser.close()
    verified=len({(r[0],r[1],r[4]) for r in results})
    print("Targeted verification:",verified,"of",len(targets),flush=True)
    Path("public_target_identity.json").write_text(json.dumps(sorted({tuple(r[2:]) for r in results}),ensure_ascii=False,indent=2))
    if history!=read_history_retry(): raise RuntimeError("HISTORY_CHANGED_AFTER_TARGET")
    return verified,len(targets)

def main():
    if not safety_config(): raise RuntimeError("UNSAFE_CONFIG")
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
