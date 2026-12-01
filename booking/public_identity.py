import sys, re, time, http.cookiejar, urllib.request, json
from pathlib import Path
from collections import defaultdict, Counter
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from playwright.sync_api import sync_playwright
from history import read_history_retry, norm
from safety_controller import safety_config
from remote_guard_test import notify, NoRedirect, GuardError
from stable_guard import StableGuard
from safety_controller import preflight
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from monitor import Parser, fetch, valid_results
from browser_fallback import BrowserSession

FIELDS=("sh_cd","kyo_cd","sy_cd","ymd")
def normalized(s): return "".join(norm(s).split())

def extract(page,html,day):
    page.set_content(html,wait_until="domcontentloaded")
    forms=page.evaluate("""keys => [...document.forms].map(f => {
      const fields={};
      for(const k of keys) fields[k]=[...f.elements].filter(e=>e.name===k && e.type==='hidden').map(e=>e.value);
      // Use the smallest ancestor with exactly one coded result form and all labels.
      let block=f;
      while(block && block!==document.body){
        const forms=[...document.forms].filter(x=>block.contains(x) && x.elements.namedItem('sh_cd'));
        if(forms.length>1) break;
        const tokens=[];
        const walker=document.createTreeWalker(block,NodeFilter.SHOW_TEXT);
        while(walker.nextNode()){
          const n=walker.currentNode;
          if(!n.parentElement.closest('script,style,select,textarea,[hidden]') && n.parentElement.getClientRects().length && n.textContent.trim()) tokens.push(n.textContent.trim());
        }
        if(forms.length===1 && ['施設','地域','供用区分'].every(k=>tokens.some(t=>t.normalize('NFKC').trim()===k))) return {fields,tokens};
        block=block.parentElement;
      }
      return {fields,tokens:[]};
    })""",list(FIELDS))
    rows=[]
    for form in forms:
        values=form["fields"]
        if any(len(values[k])!=1 for k in FIELDS): continue
        sh,kyo,sy,ymd=(norm(values[k][0]) for k in FIELDS)
        if not all(re.fullmatch(r"[0-9A-Za-z_-]{1,32}",x) for x in (sh,kyo,sy)): continue
        if sy!="024" or re.sub(r"[-/]","",ymd)!=day.replace("-",""): continue
        result=visible_identity(form["tokens"])
        if result is None: continue
        name,area,slot=result
        rows.append((day,normalized(name),sh,kyo,slot,name,area))
    return rows

def visible_identity(tokens):
    tokens=[norm(x) for x in tokens]
    labels=("施設","地域","供用区分")
    if any(tokens.count(k)!=1 for k in labels): return None
    try:
        name,area,period=(tokens[tokens.index(k)+1] for k in labels)
    except IndexError: return None
    if any(not x or x in labels or x=="全地域" or len(x)>120 for x in (name,area,period)): return None
    times=re.findall(r"([0-9]{1,2}):([0-9]{2})\s*[-−ー~～〜–—]\s*([0-9]{1,2}):([0-9]{2})",period)
    if len(times)!=1: return None
    h,m,j,n=map(int,times[0])
    if not (0<=h<24 and 0<=j<=24 and 0<=m<60 and 0<=n<60 and (j<24 or n==0) and h*60+m<j*60+n): return None
    return name,area,f"{h:02}:{m:02}-{j:02}:{n:02}"

def query(day):
    d=date.fromisoformat(day)
    fields=dict(syumoku="024",joken="1",kyoyo1="07",kyoyo2="00",chiiki="20",button="照会",syumokunm="バドミントン",chiikinm="全地域",kyoyo1nm="全供用",kyoyo2nm="−−",month=d.strftime("%m"),day=d.strftime("%d"))
    def validated(html):
        p=Parser();p.feed(html)
        if not valid_results(p): raise RuntimeError("UNVERIFIED_RESULT")
        return html
    for attempt in range(2):
        try:
            opener=urllib.request.build_opener(NoRedirect(),urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            form=Parser();form.feed(fetch(opener,"sps04001"))
            if "syumoku" not in form.fields: raise RuntimeError("NO_FORM")
            return validated(fetch(opener,"sps04002",{**form.fields,**fields}))
        except Exception as e:
            print("HTTP public query failed",day,attempt+1,type(e).__name__,flush=True)
            time.sleep(2)
    browser=BrowserSession()
    try:
        # Existing read-only query helper; never click result forms.
        return validated(browser.query(d,fields))
    finally: browser.close()

def menu_probe():
    # GET only, no guessed form submissions or reservation actions.
    opener=urllib.request.build_opener(NoRedirect(),urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    html=fetch(opener,"sps05001")
    with sync_playwright() as p:
        browser=p.chromium.launch()
        try:
            context=browser.new_context(java_script_enabled=False)
            context.route("**/*",lambda route:route.abort())
            page=context.new_page()
            page.set_content(html,wait_until="domcontentloaded")
            menus=page.locator("select").evaluate_all("""xs=>xs.map(x=>({name:x.name,options:[...x.options].map(o=>({value:o.value,label:o.textContent.trim()}))}))""")
            for m in menus:
                if re.fullmatch(r"[A-Za-z0-9_]{1,40}",m["name"]):
                    print("PUBLIC MENU",m["name"],"options",len(m["options"]),flush=True)
                    if m["name"] in ("sh_cd","kyo_cd","sisetucd","kyoyo1","kyoyo2"):
                        print("PUBLIC MENU CANDIDATES",json.dumps([o for o in m["options"] if re.fullmatch(r"[0-9]{2,4}",o["value"])],ensure_ascii=False),flush=True)
            return len(menus)
        finally: browser.close()

def main():
    if not safety_config(): raise RuntimeError("UNSAFE_CONFIG")
    if datetime.now(ZoneInfo("Asia/Tokyo")).hour<8: raise RuntimeError("OFFICIAL_CLOSED")
    try: print("Public facility menu count:",menu_probe(),flush=True)
    except Exception as e: print("Menu probe unavailable:",type(e).__name__,flush=True)
    history=read_history_retry()
    rows=set(); successes=set()
    # Keep network browser outside the inert DOM parser's Playwright lifecycle.
    today=datetime.now(ZoneInfo('Asia/Tokyo')).date()
    days=[(today+timedelta(days=i)).isoformat() for i in range(30)]
    for day in days+days:
        if day in successes: continue
        try:
            html=query(day)
            with sync_playwright() as p:
                browser=p.chromium.launch()
                try:
                    context=browser.new_context(java_script_enabled=False)
                    context.route("**/*",lambda route:route.abort())
                    rows.update(extract(context.new_page(),html,day))
                finally: browser.close()
            successes.add(day)
        except Exception as e: print("Public query failed",day,type(e).__name__,flush=True)
        time.sleep(1)
    # Requery only unresolved history dates, with the existing verified public search.
    seen={(d,n,t) for d,n,sh,kyo,t,raw,area in rows}
    targets={d for d,v,t in history if d in days and (d,normalized(v),t) not in seen}
    print("Targeted read-only dates:",len(targets),flush=True)
    for day in sorted(targets):
        try:
            html=query(day)
            with sync_playwright() as p:
                browser=p.chromium.launch()
                try:
                    context=browser.new_context(java_script_enabled=False)
                    context.route("**/*",lambda route:route.abort())
                    rows.update(extract(context.new_page(),html,day))
                finally: browser.close()
        except Exception as e: print("Targeted query failed:",type(e).__name__,flush=True)
        time.sleep(1)
    fresh=read_history_retry()
    if history!=fresh:
        changed=sum(history.get(k)!=fresh.get(k) for k in history.keys()|fresh.keys())
        notify("⚠️ 官网预约记录变化｜"+str(changed)+"个时段｜停止联合演练｜未预约")
        raise RuntimeError("HISTORY_CHANGED")
    byname=defaultdict(set); reverse=defaultdict(set); exact=defaultdict(set)
    for day,name,sh,kyo,slot,raw,area in rows:
        byname[name].add(sh); reverse[sh].add(name)
        if slot: exact[(day,name,slot)].add((sh,kyo))
    dictionary=defaultdict(set)
    for day,name,sh,kyo,slot,raw,area in rows:
        dictionary[name].add((sh,kyo,slot,raw,area))
    for name,entries in sorted(dictionary.items()):
        print("PUBLIC VENUE",json.dumps({"name":name,"codes":sorted(entries)},ensure_ascii=False),flush=True)
    print("Public venue names:",len(dictionary),"name conflicts:",sum(len(x)>1 for x in byname.values()),"code conflicts:",sum(len(x)>1 for x in reverse.values()),flush=True)
    catalog=json.loads(Path(__file__).with_name("venue_catalog.json").read_text())
    known=defaultdict(set)
    age=(today-date.fromisoformat(catalog["observed_date"])).days
    print("Catalog age days:",age,flush=True)
    merged=defaultdict(dict)
    for entry in catalog["venues"]:
        for code in entry["codes"]:
            key=tuple(code)
            merged[entry["name"]][key]=entry.get("seen",{}).get("|".join(key),catalog["observed_date"])
    for name,entries in dictionary.items():
        for code in entries: merged[name][tuple(code)]=today.isoformat()
    for entry in catalog["venues"]:
        for sh,kyo,slot,raw,area in entry["codes"]:
            seen=merged[entry["name"]][(sh,kyo,slot,raw,area)]
            if 0<=(today-date.fromisoformat(seen)).days<=7: known[normalized(raw)].add((sh,kyo,slot))
    for name,entries in dictionary.items():
        for sh,kyo,slot,raw,area in entries:
            known[name].add((sh,kyo,slot))
    if len(successes)==len(days) and dictionary and all(len(v)==1 for v in byname.values()) and all(len(v)==1 for v in reverse.values()):
        # Public-only refreshed snapshot; no account data in the artifact.
        Path("venue_catalog_refresh.json").write_text(json.dumps({"observed_date":today.isoformat(),"venues":[{"name":name,"codes":sorted(entries),"seen":{"|".join(k):v for k,v in sorted(entries.items())}} for name,entries in sorted(merged.items())]},ensure_ascii=False,indent=2))
    # Cross-date evidence is advisory; no guessed slot codes.
    summary=Counter()
    joint=Counter()
    captured=int(time.time()*1000)
    for day,venue,slot in history:
        name=normalized(venue); ids=byname[name]; matches=exact[(day,name,slot)]
        status="BLOCKED_MISSING" if not ids else "BLOCKED_AMBIGUOUS" if len(ids)!=1 or any(len(reverse[i])!=1 for i in ids) or len(matches)>1 else "BLOCKED_SLOT_UNVERIFIED" if not matches else "CANDIDATE_EXACT_ONLY"
        candidates={(sh,kyo) for sh,kyo,t in known[name] if t==slot}
        if len(candidates)>1 or any(len({t for a,b,t in known[name] if (a,b)==pair})>1 for pair in candidates): status="BLOCKED_AMBIGUOUS"
        allcodes={sh for sh,kyo,t in known[name]}
        if status=="BLOCKED_SLOT_UNVERIFIED" and len(candidates)==1 and len(allcodes)==1 and allcodes==ids:
            status="CANDIDATE_CROSS_DATE_ONLY"
        summary[status]+=1
        if status.startswith("BLOCKED"):
            print("Unresolved identity:",status,flush=True)
        count=history[(day,venue,slot)]
        if status not in ("CANDIDATE_EXACT_ONLY","CANDIDATE_CROSS_DATE_ONLY") or type(count) is not int or not 0<=count<4:
            joint["BLOCKED_IDENTITY_OR_CAP"]+=1
            continue
        try:
            sh,kyo=next(iter(matches if status=="CANDIDATE_EXACT_ONLY" else candidates))
            # Check legacy and code-based synthetic identities, all count levels.
            guards=(StableGuard(day,venue,slot),StableGuard(day,"code-v2:"+sh+":"+kyo,slot))
            checks=[g.inspect(n) for g in guards for n in range(4)]
            cloud="CLEAR_REHEARSAL_ONLY" if all(x=="CLEAR_REHEARSAL_ONLY" for x in checks) else "BLOCKED"
            # Only real cloud /status; controller observation is local simulation.
            state={"count":count,"captured":captured,"frozen":cloud!="CLEAR_REHEARSAL_ONLY"}
            def local(action,body):
                if action=="/sync/observe": return {"accepted":True,"eligible":False,"state":state}
                if action=="/sync/status": return {"eligible":False,"state":state}
                raise RuntimeError("READ_ONLY")
            result=preflight({"complete":True,"count":count,"captured":captured},local,notify)
            if result["real_submit"] is not False: raise RuntimeError("UNSAFE")
            joint[result["decision"]]+=1
        except Exception as e:
            detail=str(e) if isinstance(e,GuardError) else ("MISSING_GUARD_ENV" if isinstance(e,KeyError) else type(e).__name__)
            print("Cloud check failed:",detail,flush=True)
            joint["BLOCKED_CLOUD"]+=1
            notify("⚠️ 编号联合演练云端核对失败｜未预约")
    if history!=read_history_retry():
        notify("⚠️ 联合演练期间官网记录变化｜停止｜未预约")
        raise RuntimeError("HISTORY_CHANGED_AFTER_GUARD")
    print('Read-only joint rehearsal:',dict(joint),flush=True)
    print("Public query success:",len(successes),"of",len(days),"history sessions:",len(history),"validated forms:",len(rows),"identity:",dict(summary),flush=True)
    notify("🧪 真实字段诊断｜查询成功"+str(len(successes))+"天｜"+str(dict(summary))+"｜全部禁止真实预约")
    if joint["BLOCKED_CLOUD"] or not joint["REHEARSAL_ONLY"] or any(k not in ("REHEARSAL_ONLY","BLOCKED_IDENTITY_OR_CAP") for k in joint): raise RuntimeError("JOINT_REHEARSAL_FAILED")
    if not rows: raise RuntimeError("NO_BOUND_IDENTITIES")
    if len(successes)!=len(days): raise RuntimeError("INCOMPLETE_PUBLIC_COVERAGE")
if __name__=="__main__":
    try: main()
    except Exception as e:
        print("Public identity diagnostic failed:",type(e).__name__,flush=True)
        try: notify("⚠️ 真实编号诊断失败｜未预约")
        except Exception: pass
        raise SystemExit(1) from None
