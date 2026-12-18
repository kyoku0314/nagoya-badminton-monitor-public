"""One requested public date/facility probe; no login or booking submission."""
import datetime as dt
import http.cookiejar
import json
import os
from pathlib import Path
import time
import urllib.request

from site_calendar import JST, query_days, year_end_closed
from monitor_identity_export import validate, validate_row
from monitor_desktop import TARGETS, SLOTS, query_calendar, summarize
from public_identity import normalized, extract, NoRedirect, sync_playwright
from mobile_bridge import fetch_public, merge_cache, desktop_probe_allowed, record_slot_probe
from monitor import Parser, monitor_result_status
from identity_reconcile import public_pairs, merge_public_anchors

MOBILE = Path("public_mobile_evidence.json")
ANCHORS = Path("public_anchor_archive.json")
COVERAGE = Path("public_probe_coverage.json")
REPORT = Path("public_exact_target.json")
SHARED = Path("public_monitor_identity.json")


def read(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2)+"\n")


def mobile_rows(day, venue, now):
    # Reuse the latest actual monitor artifact when exact and fresh.
    try:
        data = read(SHARED, {})
        rows = [r for r in validate(data, now) if r[0] == day and r[1] == normalized(venue)]
        if rows:
            return rows, data["observed"], "monitor_artifact"
    except (OSError, ValueError, TypeError, KeyError):
        pass
    # Only one exact date's public search; no result-form submission.
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPCookieProcessor(jar))
    p = Parser()
    p.feed(fetch_public(opener,"sps04001"))
    d = dt.date.fromisoformat(day)
    if "syumoku" not in p.fields or d.month not in p.months:
        raise RuntimeError("TARGET_MONTH_NOT_OFFERED")
    fields = dict(p.fields,month=d.strftime("%m"),day=d.strftime("%d"),syumoku="024",
                  joken="1",kyoyo1="07",kyoyo2="00",chiiki="20",button="照会",
                  syumokunm="バドミントン",chiikinm="全地域",kyoyo1nm="全供用",kyoyo2nm="−−")
    html = fetch_public(opener,"sps04002",fields)
    p = Parser()
    p.feed(html)
    if monitor_result_status(p,d) != "confirmed":
        raise RuntimeError("MOBILE_RESULT_UNCONFIRMED")
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            ctx = browser.new_context(java_script_enabled=False)
            ctx.route("**/*",lambda route:route.abort())
            rows = [r for r in extract(ctx.new_page(),html,day)
                    if validate_row(r) and r[0]==day and r[1]==normalized(venue)]
        finally:
            browser.close()
    return sorted(set(rows)), now.isoformat(), "exact_public_mobile"


def slot_report(day, venue, rows, selected, cells):
    output = []
    summary = summarize(cells,selected,{day}) if selected else {}
    for slot in sorted(SLOTS):
        mobile = sorted({(r[2],r[3]) for r in rows if r[0]==day and r[1]==normalized(venue) and r[4]==slot})
        item = cells.get((day,slot),{})
        desktop = public_pairs([dict(item,date=day,slot=slot)],slot,selected) if selected else []
        availability = summary.get(day,{}).get(slot,{})
        if len(mobile)>1 or len(desktop)>1 or (mobile and desktop and mobile!=desktop) or (mobile and selected and mobile[0][0]!=selected):
            state="PUBLIC_CONFLICT"
        elif mobile and desktop and mobile==desktop:
            state="PUBLIC_DUAL_MATCH"
        elif mobile:
            state="MOBILE_ONLY"
        elif desktop:
            state="DESKTOP_ONLY"
        else:
            state="NO_EXACT_LINK"
        output.append({"slot":slot,"mobile_pairs":mobile,"desktop_pairs":desktop,
                       "desktop_status":availability.get("status","UNKNOWN"),
                       "count":availability.get("count"),"state":state})
    return output


def current_night_target(venue, now):
    """Require the current monitor snapshot and a matching dated public form."""
    allowed = {d.isoformat() for d in query_days(now, lead=2)}
    seen = read(Path("seen.json"), {})
    try:
        data = read(SHARED, {})
        rows = validate(data, now)
    except (KeyError, TypeError, ValueError, OSError, OverflowError):
        return None
    options = set()
    for r in rows:
        day, name, _, _, slot, raw, area = r
        if day not in allowed or name != normalized(venue) or slot != "18:00-21:00":
            continue
        entry = seen.get("|".join((day,area,raw,slot)), {})
        if entry.get("observed_at") == data["observed"]:
            options.add(day)
    return min(options, default=None)


def main():
    if os.environ.get("BOOKING_MODE")!="OFF" or os.environ.get("BOOKING_SUBMIT")!="NO":
        raise RuntimeError("UNSAFE_BOOKING_CONFIG")
    if os.environ.get("NAGOYA_USER_ID") or os.environ.get("NAGOYA_PASSWORD"):
        raise RuntimeError("ACCOUNT_ACCESS_NOT_ALLOWED")
    now=dt.datetime.now(JST)
    day=os.environ["TARGET_DATE"]
    venue=os.environ["TARGET_VENUE"]
    automatic = day == "auto"
    if automatic:
        day = current_night_target(venue, now)
        if not day or year_end_closed(now.date()) or not 8 <= now.hour < 24:
            print("SKIP no current eligible night target during opening hours")
            return
    if venue not in TARGETS or dt.date.fromisoformat(day) not in query_days(now,lead=2):
        raise RuntimeError("TARGET_NOT_ALLOWED")
    if year_end_closed(now.date()) or not 8<=now.hour<24:
        raise RuntimeError("OFFICIAL_SYSTEM_CLOSED")
    today=now.date().isoformat()
    coverage=read(COVERAGE,{})
    archive=read(ANCHORS,[])
    old=read(MOBILE,[])
    if automatic and (not coverage or not archive or not old):
        raise RuntimeError("MISSING_PUBLIC_CACHE")
    report={"date":day,"venue":venue,"observed":now.isoformat(),"sport":"024",
            "booking_authorized":False,"mobile_state":"QUERY_FAILED","desktop_state":"NOT_RUN"}
    rows=[]
    try:
        rows, observed, source=mobile_rows(day,venue,now)
        observed_day=dt.datetime.fromisoformat(observed).astimezone(JST).date().isoformat()
        fresh=[{"row":list(r),"source":"sps04002","observed":observed_day} for r in rows]
        write(MOBILE,merge_cache(old+fresh,[],today))
        report.update(mobile_state="EXACT_ROWS" if rows else "NO_EXACT_ROWS",mobile_observed=observed,mobile_source=source,mobile_rows=rows)
    except Exception as exc:
        report["mobile_error"]=type(exc).__name__
    selected=None
    cells={}
    # One full calendar already covers all four slots. Honor per-slot daily
    # cooldown for Tenpaku 2; never evade a previous failed daily verification.
    stamp=time.time()
    if coverage.get("_connection_circuits",{}).get("desktop",{}).get("until",0)>stamp:
        report["desktop_state"]="CIRCUIT_COOLDOWN"
    elif all(desktop_probe_allowed(coverage,today,venue,s,stamp) for s in SLOTS):
        for slot in SLOTS:
            coverage.setdefault("_slot_desktop_attempt",{})[normalized(venue)+"|"+slot]={"date":today,"epoch":stamp}
        write(COVERAGE,coverage)
        try:
            selected,cells=query_calendar(venue,dt.date.fromisoformat(day),time.monotonic()+25)
            flat=[dict(v,date=d,slot=s) for (d,s),v in cells.items()]
            for slot in SLOTS:
                if public_pairs(flat,slot,selected):
                    record_slot_probe(coverage,today,venue,slot,"desktop")
            write(COVERAGE,coverage)
            _, archive=merge_public_anchors(flat,selected,archive)
            write(ANCHORS,archive)
            report.update(desktop_state="EXACT_CALENDAR" if any(d==day for d,s in cells) else "NO_EXACT_CALENDAR",desktop_facility=selected)
        except Exception as exc:
            report.update(desktop_state="QUERY_FAILED",desktop_error=type(exc).__name__)
    else:
        report["desktop_state"]="DAILY_COOLDOWN"
    report["slots"]=slot_report(day,venue,rows,selected,cells)
    write(REPORT,report)
    print("EXACT_PUBLIC_TARGET",json.dumps(report,ensure_ascii=False),flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as file:
            file.write("## Public exact target (no reservation)\n```json\n"+json.dumps(report,ensure_ascii=False,indent=2)+"\n```\n")
    if not rows and report["desktop_state"]!="EXACT_CALENDAR":
        raise RuntimeError("NO_EXACT_EVIDENCE")

if __name__=="__main__":
    main()
