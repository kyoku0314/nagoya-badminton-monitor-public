import sys, re, time, http.cookiejar, urllib.request
from pathlib import Path
from collections import defaultdict, Counter
from datetime import datetime, date
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit, parse_qsl, urljoin
from playwright.sync_api import sync_playwright
from history import read_history_retry, norm
from safety_controller import safety_config
from remote_guard_test import notify, NoRedirect
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from monitor import Parser, fetch, valid_results, BASE

def normalized(s): return "".join(norm(s).split())

def inspect(page, html):
    page.set_content(html,wait_until="domcontentloaded")
    return page.evaluate("""() => ({
      menus: [...document.querySelectorAll('select')].map(s=>({name:s.name,options:[...s.options].map(o=>({label:o.label,value:o.value}))})),
      hidden: [...document.querySelectorAll('input[type=hidden][name]')].map(e=>e.name),
      links: [...document.querySelectorAll('a[href]')].map(a=>({label:a.innerText,href:a.getAttribute('href')}))
    })""")

def collect(meta, mapping, slots, shape):
    # Only public identifier-shaped names; never print unknown values or URLs.
    for menu in meta["menus"]:
        name=menu["name"].lower()
        shape["menu:"+name]+=1
        for opt in menu["options"]:
            value=opt["value"]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}",value): continue
            label=normalized(opt["label"])
            if not label: continue
            if name in ("facility_id","shisetsu","sisetu","arena_id"):
                mapping[label].add((name,value))
            elif name in ("kyoyo1","kyoyo2","slot_id"):
                slots[label].add((name,value))
    for name in meta["hidden"]:
        if re.fullmatch(r"[A-Za-z0-9_-]{1,40}",name): shape["hidden:"+name]+=1
    for link in meta["links"]:
        u=urlsplit(urljoin(BASE,link["href"]))
        if u.scheme!="https" or u.netloc!="www.net.city.nagoya.jp": continue
        params=parse_qsl(u.query)
        for key,value in params:
            if re.fullmatch(r"[A-Za-z0-9_-]{1,40}",key): shape["link:"+key]+=1
            if key in ("facility_id","shisetsu","sisetu","arena_id") and re.fullmatch(r"[A-Za-z0-9_-]{1,32}",value):
                mapping[normalized(link["label"])].add((key,value))

def main():
    if not safety_config(): raise RuntimeError("UNSAFE_CONFIG")
    now=datetime.now(ZoneInfo("Asia/Tokyo"))
    if now.hour<8: raise RuntimeError("OFFICIAL_CLOSED")
    history=read_history_retry()
    mapping=defaultdict(set); slots=defaultdict(set); shape=Counter()
    successes=0
    with sync_playwright() as p:
        browser=p.chromium.launch()
        try:
            context=browser.new_context(java_script_enabled=False)
            context.route("**/*",lambda route:route.abort())
            page=context.new_page()
            for day in sorted({d for d,v,s in history})[:15]:
                try:
                    opener=urllib.request.build_opener(NoRedirect(),urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
                    html=fetch(opener,"sps04001")
                    form=Parser(); form.feed(html)
                    if "syumoku" not in form.fields: raise RuntimeError("NO_FORM")
                    collect(inspect(page,html),mapping,slots,shape)
                    d=date.fromisoformat(day)
                    fields=dict(form.fields)
                    fields.update(syumoku="024",joken="1",kyoyo1="07",kyoyo2="00",chiiki="20",button="照会",syumokunm="バドミントン",chiikinm="全地域",kyoyo1nm="全供用",kyoyo2nm="−−",month=d.strftime("%m"),day=d.strftime("%d"))
                    html=fetch(opener,"sps04002",fields)
                    result=Parser(); result.feed(html)
                    if not valid_results(result): raise RuntimeError("UNVERIFIED_RESULT")
                    collect(inspect(page,html),mapping,slots,shape)
                    successes+=1
                except Exception as e: print("Public query failed:",type(e).__name__,flush=True)
                time.sleep(1)
        finally: browser.close()
    if history!=read_history_retry(): raise RuntimeError("HISTORY_CHANGED")
    reverse=defaultdict(set)
    for label,ids in mapping.items():
        for identity in ids: reverse[identity].add(label)
    summary=Counter()
    for day,venue,slot in history:
        ids=mapping.get(normalized(venue),set())
        status="BLOCKED_MISSING" if not ids else "BLOCKED_AMBIGUOUS" if len(ids)!=1 or any(len(reverse[i])!=1 for i in ids) else "CANDIDATE_ONLY"
        summary[status]+=1
    print("Public query success:",successes,"history sessions:",len(history),"identity:",dict(summary),"slot option labels:",len(slots),flush=True)
    print("Public field names:",dict(shape),flush=True)
    notify("🧪 公开查询编号诊断｜成功查询"+str(successes)+"天｜"+str(dict(summary))+"｜全部禁止真实预约")
    if not successes: raise RuntimeError("NO_VERIFIED_PUBLIC_RESULTS")
if __name__=="__main__":
    try: main()
    except Exception as e:
        print("Public identity diagnostic failed:",type(e).__name__,flush=True)
        raise SystemExit(1) from None
