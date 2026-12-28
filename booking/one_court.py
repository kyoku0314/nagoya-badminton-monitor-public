"""One court only. No scheduler or credentials in the public monitor."""
import json
import os
import sys
import secrets
import time
from datetime import date, datetime
from pathlib import Path
from threading import Lock
from zoneinfo import ZoneInfo

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from smart_simulation import target_counter, topup_controller
import booking_trace as trace


class OutsidePolicy(ValueError):
    def __init__(self, reason):
        super().__init__("Target outside booking policy")
        self.reason = reason


def policy(cfg, row, now):
    from site_calendar import is_holiday, year_end_closed, venue_closed
    from monitor_desktop import TARGETS
    day=date.fromisoformat(row["date"])
    ahead=(day-now.date()).days
    slot=row["time"]
    if cfg["courts_per_submission"]!=1 or not 1<=cfg["max_courts_per_session"]<=4:
        raise ValueError("Invalid court limit")
    if ahead < max(3,cfg["min_days_ahead"]):
        raise OutsidePolicy("LEAD")
    if ahead >= min(30,cfg["days_ahead"]):
        raise OutsidePolicy("RANGE")
    if now.hour<8 or year_end_closed(now.date()) or year_end_closed(day) or venue_closed(row["venue"],day):
        raise OutsidePolicy("CLOSED")
    if TARGETS.get(row["venue"])!=row["area"]:
        raise OutsidePolicy("VENUE")
    if row["area"] not in cfg["priority_areas"]:
        raise OutsidePolicy("AREA")
    if (slot not in {"09:00-12:00","12:00-15:00","15:00-18:00","18:00-21:00"}
            or (day.weekday()<5 and not is_holiday(day) and slot!="18:00-21:00")):
        raise OutsidePolicy("TIME")


def confirmed_pair(row, snapshot, mobile, checks, confirmation):
    from smart_live_test import public_pair
    day,venue,slot=(row[k] for k in ("date","venue","time"))
    pair=public_pair(row,mobile)
    if (day not in snapshot["verified_dates"] or checks.get((day,venue,slot))!="PUBLIC_MATCH"
            or not pair or confirmation.get("pair")!=pair
            or confirmation.get("key")!=(day,venue,slot)
            or type(confirmation.get("requested")) is not int or confirmation["requested"]!=1):
        raise ValueError("Unverified identity or quantity")
    return pair


class Guard:
    def __init__(self, key, pair, transport):
        day,_,slot=key
        def minutes(value):
            h,m=map(int,value.split(":"))
            return h*60+m
        a,b=map(minutes,slot.split("-"))
        self.base=dict(day=day,sh=pair[0],kyo=pair[1],start=a,end=b,
                       op=secrets.token_hex(16),quantity=1)
        self.transport=transport
        self.started=False

    def send(self, action, phase, n, **extra):
        body=dict(self.base,before=n,captured=int(time.time()*1000),**extra)
        reply=self.transport(action,body)
        return (reply.get("accepted") is True and reply.get("phase")==phase
                and reply.get("op")==self.base["op"])

    def begin(self,n):
        if self.started:
            return False
        trace.mark("BEGIN")
        self.started=True
        return self.send("/single/begin","pending",n)

    def confirm(self,n,fresh):
        trace.mark("CONFIRM")
        return self.started and fresh==n+1 and self.send("/single/verify","confirmed",n,ack=True,observed=fresh)


def drive(key, cap, read, submit, guard, *, expected=None):
    # The confirmation page is open. Reconcile every attempted write, even a timeout.
    trace.mark("FINAL")
    baseline,blocked=read()
    count=target_counter(key,baseline,blocked)
    initial=count(baseline,blocked)
    if expected is not None and (expected != 0 or initial != 0):
        return "HISTORY_CHANGED"
    if initial>=min(4,cap):
        return "CAP"
    def current():
        trace.mark("VERIFY" if attempted else "LOCKED" if guard.started else "FINAL")
        value=count(*read())
        if not attempted and value!=initial:
            raise ValueError("Initial count changed")
        return value
    attempted=False
    def once():
        nonlocal attempted
        if attempted:
            raise ValueError("Duplicate")
        attempted=True
        trace.mark("SUBMIT")
        return submit()
    status=topup_controller(current,lambda:1 if not attempted else 0,once,
                            lambda _:None,Lock(),initial+1,remote=guard,on_error=trace.remember)
    return "VERIFIED_ONE" if attempted and status=="DONE" else "STOP_UNVERIFIED"


def scheduled(cfg):
    return (cfg.get("scheduled_booking_enabled") is True and
            os.getenv("BOOKING_MODE")=="AUTO" and os.getenv("BOOKING_SUBMIT")=="YES" and
            os.getenv("BOOKING_RULES_CONFIRMED")=="YES" and os.getenv("BOOKING_SINGLE_TEST")=="NO" and
            (os.getenv("GITHUB_EVENT_NAME")=="schedule" or
             (os.getenv("GITHUB_EVENT_NAME")=="workflow_dispatch" and os.getenv("FULL_MONITOR_BOOKING")=="YES")) and
            os.getenv("GITHUB_RUN_ATTEMPT")=="1" and
            os.getenv("GITHUB_REF")=="refs/heads/main" and
            os.getenv("GITHUB_REPOSITORY")=="kyoku0314/nagoya-badminton-monitor-public" and
            bool(os.getenv("SINGLE_GUARD_TOKEN") and os.getenv("DISCORD_WEBHOOK_URL")))


def live_gate(key,pair):
    cfg=json.loads(Path(__file__).with_name("config.json").read_text())
    exact="|".join((*key,*pair))
    if scheduled(cfg) and os.getenv("AUTHORIZED_SINGLE_TARGET")==exact==os.getenv("FIXED_UNIT_TARGET"):
        return cfg
    if not (cfg["mode"]=="OFF" and cfg.get("single_live_test_enabled") is True
            and os.getenv("BOOKING_MODE")=="OFF" and os.getenv("BOOKING_SUBMIT")=="YES"
            and os.getenv("BOOKING_RULES_CONFIRMED")=="YES" and os.getenv("BOOKING_SINGLE_TEST")=="YES"
            and os.getenv("BOOKING_HISTORY_DRY_RUN")!="YES"
            and os.getenv("AUTHORIZED_SINGLE_TARGET")==exact and os.getenv("SINGLE_GUARD_TOKEN")):
        raise RuntimeError("Single target disabled")
    return cfg


def transport(action, body):
    return _post_guard(action,body,os.environ.get("SINGLE_GUARD_TOKEN"))


def _post_guard(action,body,token):
    from remote_guard_test import NoRedirect
    import urllib.request
    if not token or action not in ("/single/begin","/single/verify","/single/check","/single/status"):
        raise ValueError("Invalid operation")
    req=urllib.request.Request("https://nagoya-booking-guard.kyoku0314.workers.dev"+action,
        data=json.dumps(body).encode(),headers={"Content-Type":"application/json",
        "User-Agent":"NagoyaBookingGuard/1.0",
        "X-Booking-Mode":"scheduled" if os.getenv("BOOKING_MODE")=="AUTO" else "manual",
        "Authorization":"Bearer "+token})
    with urllib.request.build_opener(NoRedirect()).open(req,timeout=20) as resp:
        return json.load(resp)


def verify_disabled_guard():
    """Read-only authentication check. Never acquire or release a lock."""
    from urllib.error import HTTPError
    token=os.environ.get("SINGLE_GUARD_TOKEN")
    test=os.environ.get("GUARD_TOKEN")
    if not token or not test or token==test:
        raise RuntimeError("Separate guard credentials required")
    reply=transport("/single/check",{})
    if reply.get("authenticated") is not True or reply.get("enabled") is not False:
        raise RuntimeError("Guard not authenticated in disabled mode")
    try:
        _post_guard("/single/check",{},test)
    except HTTPError as exc:
        with exc:
            if exc.code==403 and exc.read(32)==b"Disabled":
                print("PRODUCTION_AUTH_HTTP 200 TEST_REJECTED_BY_WORKER 403 SUBMISSION_DISABLED")
                return
        raise
    raise RuntimeError("Test credential was not rejected")


def owned_codes(form):
    """The city page uses legacy table markup. Require one owned control per code."""
    fields=form.evaluate("""f=>Array.from(f.elements)
        .filter(e=>['ymd','sy_cd','sh_cd','kyo_cd'].includes(e.name))
        .map(e=>[e.name,e.type,e.disabled,e.value])""")
    import re
    codes={}
    patterns={"ymd":"[0-9]{8}","sy_cd":"024","sh_cd":"[0-9]{4}","kyo_cd":"[0-9]{2}"}
    for name,kind,disabled,value in fields:
        if (name not in patterns or name in codes or kind!="hidden" or disabled
                or not re.fullmatch(patterns[name],value)):
            raise ValueError("Unverified form identity")
        codes[name]=value
    if set(codes)!=set(patterns):
        raise ValueError("Incomplete form identity")
    return codes


def from_page(page,pw,key):
    from smart_live_test import read_public_rows,desktop_checks
    from confirmation_preview import fields,clean,ROOT
    from history import read_history
    snapshot=json.loads(Path("booking_shared_run.json").read_text())
    if snapshot.get("date")!=datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat():
        raise ValueError("Wrong scan date")
    rows=[r for r in snapshot["slots"] if (r["date"],r["venue"],r["time"])==key]
    if len(rows)!=1:
        raise ValueError("Ambiguous target")
    row=rows[0]
    day,venue,slot=key
    def confirm():
        if page.url!=ROOT+"sp04003":
            raise ValueError("Unexpected origin")
        form=page.locator('form[name="user"][action="sp04004"]')
        if form.count()!=1 or form.evaluate("f=>[f.method,f.action]")!=["post",ROOT+"sp04004"]:
            raise ValueError("Unverified form")
        codes=owned_codes(form)
        if codes["ymd"]!=day.replace("-",""):
            raise ValueError("Date or sport mismatch")
        body=page.locator("body").inner_text()
        if not all(clean(x) in clean(body) for x in (venue,slot,"バドミントン")):
            raise ValueError("Confirmation mismatch")
        proof=dict(pair=(codes["sh_cd"],codes["kyo_cd"]),key=key,
                   requested=fields(body.splitlines())["requested"])
        mobile=read_public_rows()
        pair=confirmed_pair(row,snapshot,mobile,desktop_checks(snapshot,mobile,time.time()),proof)
        cfg=live_gate(key,pair)
        policy(cfg,row,datetime.now(ZoneInfo("Asia/Tokyo")))
        return pair,cfg

    trace.mark("FORM")
    pair,cfg=confirm()
    return guarded_submit(page,pw,key,confirm,pair,cfg)


def valid_fixed_unit(data,charset,original):
    """Match the original whitespace in the city form without lossy decoding."""
    from urllib.parse import parse_qs
    encoding={"shift_jis":"cp932","utf-8":"utf-8"}.get(charset.lower())
    if not encoding or original not in ("", " ", "\u3000"):
        return False
    try:
        return parse_qs(data,keep_blank_values=True,encoding=encoding,
                        errors="strict").get("men")==[original]
    except UnicodeError:
        return False


def guarded_submit(page,pw,key,confirm,pair,cfg):
    from history import read_history
    from confirmation_preview import ROOT
    day,venue,slot=key
    def submit():
        if confirm()!=(pair,cfg):
            raise ValueError("Changed confirmation")
        form=page.locator('form[name="user"][action="sp04004"]')
        fixed=os.getenv("FIXED_UNIT_TARGET")
        if fixed:
            charset=page.evaluate("document.characterSet")
            original=page.locator('input[name="men"]').input_value()
        page.route("**/*",lambda route:route.abort())
        page.locator('input[name=id][type=text]').fill(os.environ["NAGOYA_USER_ID"])
        page.locator('input[name=pass][type=password]').fill(os.environ["NAGOYA_PASSWORD"])
        sent=False
        def allow_once(route):
            nonlocal sent
            r=route.request
            if sent or r.method!="POST" or r.url!=ROOT+"sp04004" or r.frame!=page.main_frame or not r.is_navigation_request():
                return route.abort()
            from urllib.parse import parse_qs
            payload=parse_qs(r.post_data or "",keep_blank_values=True)
            expected=dict(ymd=day.replace("-",""),sh_cd=pair[0],kyo_cd=pair[1],sy_cd="024")
            if any(payload.get(k)!=[v] for k,v in expected.items()):
                return route.abort()
            if fixed and not valid_fixed_unit(r.post_data or "",charset,original):
                return route.abort()
            print("SINGLE_POST_DISPATCH",flush=True)
            sent=True
            trace.dispatched()
            return route.continue_()
        page.route(ROOT+"sp04004",allow_once)
        page.on("dialog",lambda d:d.accept() if d.type=="confirm" and d.message=="予約しますか？" else d.dismiss())
        page.locator('a[href*="Check()"] img.sp031a').click(timeout=10000)
        page.wait_for_url(ROOT+"sp04004",timeout=15000)
        if sent and "上記の内容で予約を受付けました。" in page.locator("body").inner_text():
            return "SUCCESS"
        return "UNKNOWN"
    return drive(key,cfg["max_courts_per_session"],
                 lambda:read_history(include_eligibility=True,playwright=pw),
                 submit,Guard(key,pair,transport),
                 expected=int(os.environ["EXPECTED_BEFORE"]) if scheduled(cfg) else None)

def fresh_single(page,pw,key,*,rehearse=False):
    """Use same-session city confirmation and a new independent desktop lookup."""
    from confirmation_preview import clean,ROOT
    from monitor_desktop import query_calendar,summarize,linked_pair,TARGETS
    from history import read_history
    day,venue,slot=key
    row=dict(date=day,venue=venue,time=slot,area=TARGETS[venue])
    trace.mark("DESKTOP")
    selected,cells=query_calendar(venue,date.fromisoformat(day),time.monotonic()+25,
                                  shared_browser=page.context.browser)
    cell=summarize(cells,selected,{day},include_pairs=True).get(day,{}).get(slot)
    pair=linked_pair(cell)
    if not pair or cell["count"]<1:
        raise ValueError("No desktop vacancy")
    print("DESKTOP_AVAILABLE",cell["count"],flush=True)
    expiry=time.monotonic()+120
    def confirm():
        if time.monotonic()>expiry or page.url!=ROOT+"sp04003":
            raise ValueError("Expired or unexpected form")
        form=page.locator('form[name="user"][action="sp04004"]')
        if form.count()!=1 or form.evaluate("f=>[f.method,f.action]")!=["post",ROOT+"sp04004"]:
            raise ValueError("Unverified form")
        codes=owned_codes(form)
        if codes["ymd"]!=day.replace("-","") or (codes["sh_cd"],codes["kyo_cd"])!=pair:
            raise ValueError("Crosscheck mismatch")
        exact="|".join((*key,*pair))
        if os.getenv("AUTHORIZED_SINGLE_TARGET")!=exact:
            raise ValueError("Outside exact target")
        body=page.locator("body").inner_text()
        d=date.fromisoformat(day)
        if not all(clean(v) in clean(body) for v in (venue,slot,"バドミントン",f"{d.month}月{d.day}日")):
            raise ValueError("Details changed")
        # An empty hidden field is allowed only for this explicitly attested
        # fixed-unit form. A selectable or conflicting quantity always stops.
        men=form.evaluate("""f=>Array.from(f.elements).filter(e=>e.name==='men').map(e=>[e.type,e.value.trim(),e.disabled])""")
        if rehearse:
            print("UNIT_CHECK",men==[["hidden","",False]],page.locator("select").count(),os.getenv("FIXED_UNIT_TARGET")==exact,flush=True)
        if (men!=[["hidden","",False]] or page.locator("select").count()
            or os.getenv("FIXED_UNIT_TARGET")!=exact
            or any(x in clean(body) for x in ("申込面数","利用面数","予約面数","使用面数","申請面数"))):
            raise ValueError("Unexpected quantity controls")
        cfg=json.loads(Path(__file__).with_name("config.json").read_text()) if rehearse else live_gate(key,pair)
        if rehearse and os.getenv("REHEARSE_OTHER_AREA")=="YES":
            cfg["priority_areas"].append(row["area"])
        policy(cfg,row,datetime.now(ZoneInfo("Asia/Tokyo")))
        for selector in ('input[name=id][type=text]','input[name=pass][type=password]'):
            loc=page.locator(selector)
            if loc.count()!=1 or not loc.evaluate("e=>e.form===document.forms.user"):
                raise ValueError("Unexpected login field")
        return pair,cfg
    trace.mark("FORM")
    pair,cfg=confirm()
    print("DUAL_MATCH FIXED_UNIT_ATTESTED",flush=True)
    if rehearse:
        records,blocked=read_history(include_eligibility=True,playwright=pw)
        if target_counter(key,records,blocked)(records,blocked)>=cfg["max_courts_per_session"]:
            raise ValueError("Cap")
        return "REHEARSAL_OK"
    outcome=guarded_submit(page,pw,key,confirm,pair,cfg)
    return (outcome,cell["count"]) if scheduled(cfg) else outcome
