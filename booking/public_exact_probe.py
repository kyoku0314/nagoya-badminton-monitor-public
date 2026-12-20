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
from monitor_desktop import TARGETS, SLOTS, SHOWA, query_calendar, summarize, share_desktop_pause
from public_identity import normalized, extract, NoRedirect, sync_playwright
from mobile_bridge import (fetch_public, merge_cache, desktop_probe_allowed, record_slot_probe,
                           evidence_gaps, import_shared)
from monitor import Parser, monitor_result_status, slot_active
from identity_reconcile import public_pairs, merge_public_anchors

MOBILE = Path("public_mobile_evidence.json")
ANCHORS = Path("public_anchor_archive.json")
COVERAGE = Path("public_probe_coverage.json")
REPORT = Path("public_exact_target.json")
SHARED = Path("public_monitor_identity.json")
NIGHT = "18:00-21:00"
DIRTY = Path("public_gap_changed")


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
        elif mobile and desktop and mobile==desktop and availability.get("status")=="AVAILABLE":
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


def current_night_rows(now):
    """Public inquiry includes near dates. It cannot enter a booking flow."""
    allowed = {d.isoformat() for d in query_days(now)}
    seen = read(Path("seen.json"), {})
    try:
        data = read(SHARED, {})
        rows = validate(data, now)
    except (KeyError, TypeError, ValueError, OSError, OverflowError):
        return []
    options = []
    for r in rows:
        day, name, _, _, slot, raw, area = r
        if (day not in allowed or slot != NIGHT or not slot_active(day,slot,now)
                or name not in TARGETS or area != TARGETS[name]):
            continue
        entry = seen.get("|".join((day,area,raw,slot)), {})
        if entry.get("observed_at") == data["observed"]:
            options.append(r)
    return sorted(options)


def current_night_target(venue, now):
    return next((r[0] for r in current_night_rows(now) if r[1]==normalized(venue)), None)


def catalog_names():
    catalog=read(Path(__file__).with_name("venue_catalog.json"),{"venues":[]})
    return [(sh,raw) for venue in catalog["venues"] for sh,_,_,raw,_ in venue["codes"]]


def public_gaps(now, mobile, archive):
    """Compare public evidence only. Never read a user's account or promote identities."""
    gaps=evidence_gaps(now.date().isoformat(),mobile,archive,{},catalog_names())
    return {name:{k:v[k] for k in ("mobile","desktop","conflict")} for name,v in gaps.items()}


def showa_audit(now, mobile, archive, coverage, gaps):
    """Explain the two public links. An archive date is a court date, not a fetch time."""
    today = now.astimezone(JST).date()
    active = merge_cache(mobile, [], today.isoformat())
    result = {}
    for venue in SHOWA:
        gap = gaps[venue]
        items = [i for i in active if validate_row(i["row"]) and i["row"][1] == venue
                 and i["row"][4] == NIGHT and i["row"][6] == TARGETS[venue]]
        pairs = {tuple(i["row"][2:4]) for i in items}
        mobile_days = {i["row"][0] for i in items}
        desktop_days = {day for sh, day, slot, code in archive
                        if slot == NIGHT and (sh, code) in pairs}
        observed = max((i["observed"] for i in items), default=None)
        probe = coverage.get("_slot_last_probe", {}).get(venue+"|"+NIGHT, {}).get("desktop")
        def age(stamp):
            try:
                value = (today-dt.date.fromisoformat(stamp)).days
                return value if value >= 0 else None
            except (TypeError, ValueError):
                return None
        matched = (not gap["conflict"] and gap["mobile"] == gap["desktop"] == 1
                   and len(pairs) == 1 and bool(desktop_days))
        due = [side for side, stamp in (("mobile",observed),("desktop",probe))
               if age(stamp) is None or age(stamp) >= 6]
        result[venue] = {
            "state": "CONFLICT" if gap["conflict"] else "MATCH" if matched else "GAP",
            "pair": list(next(iter(pairs))) if matched else None,
            "mobile_observed": observed, "last_desktop_probe": probe if age(probe) is not None else None,
            "mobile_court_dates": sorted(mobile_days), "desktop_court_dates": sorted(desktop_days),
            "same_court_dates": sorted(mobile_days & desktop_days), "review_due": due,
        }
    return result


def select_night_gap(now, rows, mobile, archive, coverage):
    """One missing desktop link at most, requiring exact current mobile evidence."""
    if (not 8<=now.hour<24 or year_end_closed(now.date())
            or coverage.get("_connection_circuits",{}).get("desktop",{}).get("until",0)>now.timestamp()):
        return None
    today=now.date().isoformat()
    gaps=public_gaps(now,mobile,archive)
    showa=showa_audit(now,mobile,archive,coverage,gaps)
    candidates=[]
    for day,name,sh,code,slot,raw,area in rows:
        g=gaps.get(name)
        if not g or g["conflict"] or g["mobile"]!=1:
            continue
        renew = g["desktop"] != 0
        if renew:
            audit=showa.get(name)
            last=coverage.get("_slot_desktop_attempt",{}).get(name+"|"+slot,{})
            if (not audit or audit["state"]!="MATCH" or "desktop" not in audit["review_due"]
                    or last.get("date")==today):
                continue
        if slot != NIGHT or area != TARGETS.get(name):
            continue
        if not desktop_probe_allowed(coverage,today,name,slot,now.timestamp()):
            continue
        if not any(i["observed"]==today and tuple(i["row"])==(day,name,sh,code,slot,raw,area)
                   for i in mobile):
            continue
        candidates.append((renew, name not in SHOWA, day, name))
    return min(candidates)[2:] if candidates else None


def auto_plan(now, coverage, archive, old):
    if not 8<=now.hour<24 or year_end_closed(now.date()):
        return None,old
    today=now.date().isoformat()
    # Import the monitor's validated, dated forms even when no desktop
    # query is needed. In particular, Showa 2 already has a desktop link.
    active=import_shared(old,today,path=SHARED,now=now)
    return select_night_gap(now,current_night_rows(now),active,archive,coverage),active


def publish_gaps(now, mobile, archive, coverage):
    gaps=public_gaps(now,mobile,archive)
    matched=sum(g["mobile"]==g["desktop"]==1 and not g["conflict"] for g in gaps.values())
    print("PUBLIC_NIGHT_LINKS",matched,"of",len(gaps),json.dumps(gaps,ensure_ascii=False),flush=True)
    showa = showa_audit(now,mobile,archive,coverage,gaps)
    write(Path("showa_night_evidence.json"), {"at":now.isoformat(),"sport":"024","slot":NIGHT,
                                             "booking_authorized":False,"venues":showa})
    print("SHOWA_NIGHT_AUDIT",json.dumps(showa,ensure_ascii=False),flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as f:
            f.write(f"## 18–21 点公开编号核对 · {matched}/{len(gaps)} 馆双端一致\n\n")
            f.write("场馆 | 手机 | 电脑 | 状态\n---|---|---|---\n")
            for name,g in gaps.items():
                state="冲突待核对" if g["conflict"] else "一致" if g["mobile"]==g["desktop"]==1 else "待补查"
                f.write(f"{name} | {g['mobile']} | {g['desktop']} | {state}\n")
            f.write("\n仅用于公开场馆编号核对。历史链接不代表当前有空场，也不授权预约。\n")
            f.write("\n### 昭和两馆夜间证据\n\n|场馆|双端公开编号|手机观察日|电脑复核日|共同场次日期数|待复核端|\n"
                    "|---|---|---|---|---:|---|\n")
            for name, value in showa.items():
                link="/".join(value["pair"]) if value["pair"] else value["state"]
                sides="、".join("手机" if s=="mobile" else "电脑" for s in value["review_due"])
                f.write(f"|{name}|{link}|{value['mobile_observed'] or '未知'}|"
                        f"{value['last_desktop_probe'] or '未知'}|{len(value['same_court_dates'])}|{sides or '无'}|\n")
    return gaps


def import_previous(report, venue, now, coverage, archive, old):
    """Carry linked identifiers across runners. Never replay vacancy counts."""
    if (not report or report.get("venue") != venue or report.get("sport") != "024"
            or report.get("booking_authorized") is not False
            or report.get("desktop_state") not in {"EXACT_CALENDAR","NO_EXACT_CALENDAR","QUERY_FAILED"}):
        return archive
    observed = dt.datetime.fromisoformat(report["observed"])
    if (observed.utcoffset() is None or observed > now
            or observed.astimezone(JST).date() != now.date()):
        return archive
    today = now.date().isoformat()
    attempts = coverage.setdefault("_slot_desktop_attempt",{})
    for slot in SLOTS:
        key = normalized(venue)+"|"+slot
        if attempts.get(key,{}).get("epoch",0) < observed.timestamp():
            attempts[key] = {"date":today, "epoch":observed.timestamp()}
    if report["desktop_state"]!="EXACT_CALENDAR":
        return archive
    day = report["date"]
    if day not in {d.isoformat() for d in query_days(now)}:
        return archive
    active = merge_cache(old,[],today)
    linked = {tuple(x["row"]) for x in active if x["observed"]==today}
    matches = set()
    for item in report["slots"]:
        slot = item["slot"]
        if (slot not in SLOTS or item["state"]!="PUBLIC_DUAL_MATCH"
                or item.get("desktop_status")!="AVAILABLE"
                or type(item.get("count")) is not int or item["count"]<=0
                or len(item["mobile_pairs"])!=1 or item["mobile_pairs"]!=item["desktop_pairs"]):
            continue
        sh, code = item["desktop_pairs"][0]
        if (sh!=report["desktop_facility"] or not any(
                validate_row(r) and tuple(r) in linked and r[:5]==[day,normalized(venue),sh,code,slot]
                for r in report["mobile_rows"])):
            continue
        matches.add((sh,day,slot,code))
        record_slot_probe(coverage,today,venue,slot,"desktop")
    # Preserve contradictions as evidence for the ordinary conflict checker.
    merged = {tuple(row) for row in archive} | matches
    print("EXACT_LINK_MERGE",len(archive),len(merged),"matches",len(matches),flush=True)
    return [list(row) for row in sorted(merged)]


def main(plan_only=False):
    if os.environ.get("BOOKING_MODE")!="OFF" or os.environ.get("BOOKING_SUBMIT")!="NO":
        raise RuntimeError("UNSAFE_BOOKING_CONFIG")
    if os.environ.get("NAGOYA_USER_ID") or os.environ.get("NAGOYA_PASSWORD"):
        raise RuntimeError("ACCOUNT_ACCESS_NOT_ALLOWED")
    now=dt.datetime.now(JST)
    day=os.environ["TARGET_DATE"]
    venue=os.environ["TARGET_VENUE"]
    automatic = day == "auto"
    coverage=read(COVERAGE,{})
    archive=read(ANCHORS,[])
    old=read(MOBILE,[])
    if not coverage or not archive or not old:
        raise RuntimeError("MISSING_PUBLIC_CACHE")
    if share_desktop_pause(coverage,now.timestamp()):
        print("DESKTOP_SERVICE_PAUSED using monitor cooldown",flush=True)
    if plan_only:
        needed=not automatic or bool(auto_plan(now,coverage,archive,old)[0])
        with open(os.environ["GITHUB_OUTPUT"],"a") as f:
            print("browser="+str(needed).lower(),file=f)
        return
    prior_path=os.environ.get("PREVIOUS_EXACT_REPORT")
    if prior_path and Path(prior_path).is_file():
        prior=read(Path(prior_path),{})
        previous_venue=prior.get("venue")
        if previous_venue in TARGETS:
            archive=import_previous(prior,previous_venue,now,coverage,archive,old)
            if archive!=read(ANCHORS,[]) or coverage!=read(COVERAGE,{}):
                DIRTY.write_text("changed")
        write(ANCHORS,archive)
        write(COVERAGE,coverage)
    if automatic:
        target,active=auto_plan(now,coverage,archive,old)
        if active!=old:
            write(MOBILE,active)
            DIRTY.write_text("changed")
        old=active
        if not target:
            gaps=publish_gaps(now,old,archive,coverage)
            held=coverage.get("_connection_circuits",{}).get("desktop",{}).get("until",0)>now.timestamp()
            state="CIRCUIT_COOLDOWN" if held else "NO_CURRENT_TARGET"
            write(REPORT,{"booking_authorized":False,"desktop_state":state,"night_links":gaps})
            print("SKIP",state)
            return
        day,venue=target
    if venue not in TARGETS or dt.date.fromisoformat(day) not in query_days(now,lead=0 if automatic else 2):
        raise RuntimeError("TARGET_NOT_ALLOWED")
    if year_end_closed(now.date()) or not 8<=now.hour<24:
        raise RuntimeError("OFFICIAL_SYSTEM_CLOSED")
    today=now.date().isoformat()
    DIRTY.write_text("changed")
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
    elif all(desktop_probe_allowed(coverage,today,venue,s,stamp) for s in ([NIGHT] if automatic else SLOTS)):
        for slot in SLOTS:
            coverage.setdefault("_slot_desktop_attempt",{})[normalized(venue)+"|"+slot]={"date":today,"epoch":stamp}
        write(COVERAGE,coverage)
        trace={}
        try:
            selected,cells=query_calendar(venue,dt.date.fromisoformat(day),time.monotonic()+25,diagnostic=trace)
            flat=[dict(v,date=d,slot=s) for (d,s),v in cells.items()]
            for slot in SLOTS:
                if public_pairs(flat,slot,selected):
                    record_slot_probe(coverage,today,venue,slot,"desktop")
            write(COVERAGE,coverage)
            _, archive=merge_public_anchors(flat,selected,archive)
            write(ANCHORS,archive)
            report.update(desktop_state="EXACT_CALENDAR" if any(d==day for d,s in cells) else "NO_EXACT_CALENDAR",desktop_facility=selected)
        except Exception as exc:
            if share_desktop_pause(coverage,time.time(),trace):
                write(COVERAGE,coverage)
            report.update(desktop_state="QUERY_FAILED",desktop_error=type(exc).__name__)
    else:
        report["desktop_state"]="DAILY_COOLDOWN"
    report["slots"]=slot_report(day,venue,rows,selected,cells)
    report["night_links"]=publish_gaps(now,read(MOBILE,old),archive,coverage)
    write(REPORT,report)
    print("EXACT_PUBLIC_TARGET",json.dumps(report,ensure_ascii=False),flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as file:
            file.write("## Public exact target (no reservation)\n```json\n"+json.dumps(report,ensure_ascii=False,indent=2)+"\n```\n")
    if not rows and report["desktop_state"]!="EXACT_CALENDAR":
        raise RuntimeError("NO_EXACT_EVIDENCE")

if __name__=="__main__":
    import sys
    main(plan_only=sys.argv[1:]==["--plan"])
