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
    from public_identity import extract,query
    from monitor import BASE
    from urllib.parse import urlsplit,unquote_to_bytes
    known=defaultdict(set)
    for e in catalog["venues"]:
        for sh,kyo,slot,raw,area in e["codes"]: known[normalized(raw)].add(slot)
    targets=sorted((d,n,t) for d,n,t in history if normalized(n) not in names or t not in known[normalized(n)])
    if targets:
        # Observe the actual browser-generated request; block every submission.
        with sync_playwright() as p:
            browser=p.chromium.launch()
            try:
                ctx=browser.new_context()
                entry=BASE+"sps05001"
                def intercept(route):
                    req=route.request
                    if req.url==entry and req.method=="GET":
                        route.continue_()
                        return
                    if req.is_navigation_request() or req.method!="GET":
                        raw=req.post_data_buffer or b""
                        pairs=raw.split(b"&") if raw else urlsplit(req.url).query.encode("ascii").split(b"&")
                        keys=[x.split(b"=",1)[0].decode("ascii",errors="replace") for x in pairs if x]
                        encoded=b"".join(unquote_to_bytes(x.split(b"=",1)[-1]) for x in pairs if x)
                        encodings=[]
                        for enc in ("utf-8","shift_jis","cp932"):
                            try: encoded.decode(enc); encodings.append(enc)
                            except UnicodeError: pass
                        print("BROWSER REQUEST BLOCKED",req.method,urlsplit(req.url).path,"fields",keys,"encoding candidates",encodings,"content-type",req.headers.get("content-type"),flush=True)
                    route.abort()
                ctx.route("**/*",intercept)
                page=ctx.new_page()
                page.goto(entry,wait_until="domcontentloaded",timeout=25000)
                print("BROWSER FORM METADATA",page.evaluate("""()=>({charset:document.characterSet,forms:[...document.forms].map(f=>({name:f.name,method:f.method,action:f.getAttribute('action'),acceptCharset:f.acceptCharset,hidden:[...f.elements].filter(e=>e.type==='hidden').map(e=>e.name)})),scripts:[...document.scripts].map(s=>({src:s.getAttribute('src'),inline:s.src?'':s.textContent}))})"""),flush=True)
                loc=page.locator("form[name=user] select[name=syumoku]")
                if loc.count()!=1: raise RuntimeError("SPORT_CONTROL_UNVERIFIED")
                loc.select_option("024",timeout=5000)
                page.wait_for_timeout(1500)
            except Exception as e:
                print("BROWSER CAPTURE",type(e).__name__,flush=True)
            finally: browser.close()
    # Reuse the existing verified date-query implementation, only for target dates.
    # No persistent cache is assumed to exist; share each fetched day across targets.
    rows_by_day={}
    results=[]
    for index,(day,venue,slot) in enumerate(targets):
        if day not in rows_by_day:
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
        rows=rows_by_day[day]
        matches=[r for r in rows if r[1]==normalized(venue) and r[4]==slot]
        pairs={(r[2],r[3]) for r in matches}
        if len(pairs)==1:
            sh,kyo=next(iter(pairs))
            if {r[2] for r in rows if r[1]==normalized(venue)}=={sh} and {r[1] for r in rows if r[2]==sh}=={normalized(venue)}:
                results.extend(matches)
                print("TARGET VERIFIED",index+1,flush=True)
                continue
        print("TARGET UNRESOLVED",index+1,flush=True)
        if index==0:
            print("PILOT FAILED; remaining targets not attempted",flush=True)
            break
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
