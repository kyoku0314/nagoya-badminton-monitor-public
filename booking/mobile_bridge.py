"""Anonymous mobile search evidence, never submits result forms."""
import json, re, urllib.request, urllib.parse, http.cookiejar
from datetime import date, timedelta
from collections import defaultdict
from public_identity import extract, normalized, NoRedirect, sync_playwright
from monitor import BASE, HEADERS, Parser, valid_results

def fetch_public(opener,path,fields=None):
    if path not in ("sps04001","sps04002") or (path=="sps04002") != (fields is not None):
        raise RuntimeError("READONLY_PATH_DENIED")
    data=urllib.parse.urlencode(fields,encoding="shift_jis").encode("ascii") if fields is not None else None
    req=urllib.request.Request(BASE+path,data=data,headers=HEADERS)
    with opener.open(req,timeout=25) as response:
        return response.read().decode("shift_jis",errors="replace")

def collect(days,today):
    rows=set()
    for day in sorted(set(days))[:7]:
        d=date.fromisoformat(day)
        if d<date.fromisoformat(today)+timedelta(days=2): continue
        try:
            opener=urllib.request.build_opener(NoRedirect(),urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            form=Parser()
            form.feed(fetch_public(opener,"sps04001"))
            if "syumoku" not in form.fields: raise RuntimeError("NO_FORM")
            fields=dict(syumoku="024",joken="1",kyoyo1="07",kyoyo2="00",chiiki="20",button="照会",syumokunm="バドミントン",chiikinm="全地域",kyoyo1nm="全供用",kyoyo2nm="−−",month=d.strftime("%m"),day=d.strftime("%d"))
            html=fetch_public(opener,"sps04002",{**form.fields,**fields})
            parser=Parser(); parser.feed(html)
            if not valid_results(parser): raise RuntimeError("UNVERIFIED_RESULT")
            with sync_playwright() as p:
                browser=p.chromium.launch()
                try:
                    ctx=browser.new_context(java_script_enabled=False)
                    ctx.route("**/*",lambda route:route.abort())
                    found=extract(ctx.new_page(),html,day)
                    rows.update(found)
                finally: browser.close()
            print("MOBILE BRIDGE QUERY",day,len(found),flush=True)
        except Exception as exc:
            print("MOBILE BRIDGE FAILED",day,type(exc).__name__,flush=True)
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
    n=normalized("TEST")
    r=("2026-12-06",n,"0702","11","15:00-18:00","TEST","AREA")
    assert bridge([r],"TEST",r[4],"0702",[("0702","11")])==([("0702","11")],[(("0702","11"),("0702","11"))],False)
    assert bridge([],"TEST",r[4],"0702",[("0702","11")])==([],[],False)
    assert bridge([r],"TEST",r[4],"0702",[("0702","05")])[2]
    assert bridge([r,(*r[:3],"05",*r[4:])],"TEST",r[4],"0702",[("0702","11")])[2]
    assert not bridge([r],"OTHER",r[4],"0702",[("0702","11")])[1]
    print("OFFLINE MOBILE BRIDGE SAFETY PASSED",flush=True)
