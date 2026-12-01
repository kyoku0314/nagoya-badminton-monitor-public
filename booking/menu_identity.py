import json,re,time,http.cookiejar,urllib.request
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


def targeted(history,catalog,names):
    from datetime import date
    from public_identity import extract
    known=defaultdict(set)
    for e in catalog["venues"]:
        for sh,kyo,slot,raw,area in e["codes"]: known[normalized(raw)].add(slot)
    targets=[(d,n,t) for d,n,t in history if normalized(n) not in names or t not in known[normalized(n)]]
    results=[]
    with sync_playwright() as p:
        browser=p.chromium.launch()
        try:
            for index,(day,venue,slot) in enumerate(sorted(targets)):
                stage="entry"
                before=len(results)
                ctx=browser.new_context(timezone_id="Asia/Tokyo")
                try:
                    def guard(route):
                        from urllib.parse import urlsplit
                        u=urlsplit(route.request.url)
                        if u.scheme=="https" and u.hostname=="www.net.city.nagoya.jp" and u.path in ("/cgi-bin/sps05001","/cgi-bin/sps05002") and route.request.method in ("GET","POST"):
                            route.continue_()
                        else: route.abort()
                    ctx.route("**/*",guard)
                    page=ctx.new_page()
                    page.set_default_timeout(12000)
                    page.on("dialog",lambda d:d.dismiss())
                    print("TARGET STAGE",index+1,stage,flush=True)
                    page.goto("https://www.net.city.nagoya.jp/cgi-bin/sps05001",wait_until="domcontentloaded")
                    stage="sport_filter"
                    print("TARGET STAGE",index+1,stage,flush=True)
                    with page.expect_navigation(wait_until="domcontentloaded",timeout=12000):
                        page.locator("form[name=user] select[name=syumoku]").select_option("024")
                    stage="filtered_menu"
                    print("TARGET STAGE",index+1,stage,flush=True)
                    options=page.locator("form[name=user] select[name=sisetu] option").evaluate_all("xs=>xs.map(o=>({value:o.value,label:o.textContent.trim()}))")
                    matches=[o for o in options if normalized(o["label"])==normalized(venue) and re.fullmatch(r"[0-9]{4}",o["value"]) and o["value"]!="0000"]
                    if len(matches)!=1: raise RuntimeError("FACILITY_NOT_UNIQUE")
                    stage="facility_filter"
                    print("TARGET STAGE",index+1,stage,flush=True)
                    page.locator("form[name=user] select[name=sisetu]").select_option(matches[0]["value"])
                    page.wait_for_load_state("domcontentloaded")
                    stage="date_fields"
                    print("TARGET STAGE",index+1,stage,flush=True)
                    d=date.fromisoformat(day)
                    for field,value in (("month",d.strftime("%m")),("day",d.strftime("%d")),("time","1")):
                        page.locator("form[name=user] select[name="+field+"]").select_option(value)
                    if page.locator("form[name=user] select[name=syumoku]").input_value()!="024": raise RuntimeError("SPORT_CHANGED")
                    stage="readonly_result"
                    print("TARGET STAGE",index+1,stage,flush=True)
                    if page.locator("form[name=entry] input[name=sub0]").input_value()!="0": raise RuntimeError("FORM_BUSY")
                    with page.expect_navigation(wait_until="domcontentloaded",timeout=12000):
                        page.locator("form[name=entry][action=sps05002] input[name=B1][type=button]").click()
                    if not page.url.endswith("/sps05002"): raise RuntimeError("WRONG_RESULT")
                    stage="extract_identity"
                    print("TARGET STAGE",index+1,stage,flush=True)
                    html=page.content()
                    inert=browser.new_context(java_script_enabled=False)
                    try:
                        inert.route("**/*",lambda r:r.abort())
                        rows=extract(inert.new_page(),html,day)
                    finally: inert.close()
                    matches=[r for r in rows if r[1]==normalized(venue) and r[4]==slot]
                    pairs={(r[2],r[3]) for r in matches}
                    if len(pairs)==1:
                        results.extend(matches)
                        print("TARGET VERIFIED",flush=True)
                    else: print("TARGET UNRESOLVED",flush=True)
                except Exception as e: print("TARGET BLOCKED",stage,type(e).__name__,flush=True)
                finally: ctx.close()
                if index==0 and len(results)==before:
                    print("PILOT FAILED; remaining targets not attempted",flush=True)
                    break
                time.sleep(1)
        finally: browser.close()
    print("Targeted verification:",len({(r[0],r[1],r[4]) for r in results}),"of",len(targets),flush=True)
    # Public codes only; omit private reservation dates.
    Path("public_target_identity.json").write_text(json.dumps(sorted({tuple(r[2:]) for r in results}),ensure_ascii=False,indent=2))
    if history!=read_history_retry(): raise RuntimeError("HISTORY_CHANGED_AFTER_TARGET")
    return len({(r[0],r[1],r[4]) for r in results}),len(targets)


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
