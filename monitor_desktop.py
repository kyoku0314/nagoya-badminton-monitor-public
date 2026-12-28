"""Bounded public desktop corroboration. No account, reservation, or result-link submission."""
import datetime as dt
from contextlib import nullcontext
from email.utils import parsedate_to_datetime
from math import ceil
from site_calendar import JST, all_day_monitor, is_holiday, venue_closed
import json
import os
import re
import time
import unicodedata
from pathlib import Path
from urllib.parse import parse_qsl
from playwright.sync_api import sync_playwright, TimeoutError as BrowserTimeout

BASE = "https://www.net.city.nagoya.jp/cgi-bin/sp/"
ENTRY = BASE + "sps05001"
RESULT = BASE + "sps05002"
FILTER_KEYS = set("syorikbn area kana shselect sisetu smselect syumoku month day time virtline tran_div system1 system2".split())
RESULT_KEYS = set("sisetu syumoku page month day time virtline tran_div system1 system2 sisetunm syumokunm timenm rimon riday sub0".split())
STATE = Path("monitor_desktop_probe.json")
RUN_STATE = Path("monitor_desktop_probe_run.json")
COOLDOWN_SECONDS = 1800
CACHE_TTL_SECONDS = 1800
CACHE_HISTORY_SECONDS = 172800
MEASUREMENT_SECONDS = 86400
RECHECK_AGE = 30 * 60
FOCUS_AREAS = {'昭和区','東区','中区','千種区','熱田区','天白区'}
PROBE_SECONDS = 25
ENTRY_TIMEOUT_MS = 10000
RETRY_WAIT_SECONDS = 2
MIN_REMAINING_SECONDS = 6
SERVICE_PAUSE_SECONDS = 300
TRANSIENT_HTTP = {502,503,504}
STOP_HTTP = TRANSIENT_HTTP | {403,429}
SHOWA = ("昭和SC第1競技場", "昭和SC第2競技場")
# Names and areas from the public catalog or observed vacancy rows. IDs are
# deliberately absent and must be selected from the live official menu.
TARGETS = {
    "東SC第1競技場": "東区",
    "昭和SC第1競技場": "昭和区",
    "昭和SC第2競技場": "昭和区",
    "中SC第1競技場": "中区",
    # Public mobile listing, 2026-12-22 evening, run 50981547148.
    "中SC第2競技場": "中区",
    "千種SC第1競技場": "千種区",
    "市体育館競技場": "熱田区",
    "瑞穂アリーナ第1競技場": "瑞穂区",
    "天白SC第1競技場": "天白区",
    "天白SC第2競技場": "天白区",
    # Public sps04002 result for Jan 6, 18–21, in run 50783341663.
    "稲永SC第1競技場": "港区",
    # Observed in mobile run 52284215278. Resolve numeric IDs from the live menu.
    "稲永SC第2競技場": "港区",
}
# Extend coverage using historical names only; live menu still validates IDs.
def extend_targets():
    catalog = Path(__file__).resolve().parent / "booking" / "venue_catalog.json"
    try:
        rows = json.loads(catalog.read_text(encoding="utf-8"))["venues"]
        for row in rows:
            name = row["name"]
            areas = {code[4] for code in row["codes"] if len(code) == 5}
            if isinstance(name, str) and name and len(areas) == 1:
                area = next(iter(areas))
                if isinstance(area, str) and area.endswith("区"):
                    TARGETS.setdefault(name, area)
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        print("WARNING: historical venue catalog unavailable; retaining explicit targets", flush=True)

extend_targets()
SLOTS = {"09:00-12:00", "12:00-15:00", "15:00-18:00", "18:00-21:00"}
TIME_RANGE = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]-(?:(?:[01][0-9]|2[0-3]):[0-5][0-9]|24:00)")

def valid_slot(slot):
    return isinstance(slot,str) and bool(TIME_RANGE.fullmatch(slot)) and slot[:5] < slot[-5:]

def monitored_slot(day, slot):
    # Official rows can use nonstandard hours, e.g. 庄内緑地 09:00-12:30.
    # Keep exact boundaries and apply the same policy as the mobile search.
    return valid_slot(slot) and (all_day_monitor(day) or slot[:5] <= "18:00" and slot[-5:] >= "21:00")


def recent_measurement(status, stamp, now):
    """Only a count (including zero) constitutes a measured court slot."""
    return (status in ("AVAILABLE","NO_VACANCY") and type(stamp) in (int,float)
            and 0 <= now-stamp < MEASUREMENT_SECONDS)


def rotation_context(venue, previous, calendar, allowed, now):
    """Return only scheduling hints. Historical counts cannot become alerts."""
    local = dt.datetime.fromtimestamp(now,JST)
    def active(day,slot):
        return (day in allowed and monitored_slot(allowed[day],slot)
                and (allowed[day]>local.date() or
                     (allowed[day]==local.date() and slot[-5:]>local.strftime("%H:%M"))))
    measured = {(day,slot) for day,slots in calendar.items() for slot,cell in slots.items()
                if active(day,slot) and recent_measurement(cell["status"],cell["at"],now)}
    outstanding = set()
    for row in previous.values():
        if not isinstance(row,dict):
            continue
        day,slot,area,name = (row.get(k) for k in ("date","time","area","venue"))
        if (isinstance(day,str) and isinstance(name,str) and isinstance(area,str)
                and norm(name)==norm(venue) and norm(area)==norm(TARGETS[venue])
                and active(day,slot) and (day,slot) not in measured):
            outstanding.add(day)
    return len(measured),outstanding

def norm(text):
    return "".join(unicodedata.normalize("NFKC", text).split())

def request_allowed(phase, method, url, navigation, content_type, body, selected, day):
    if not navigation:
        return False
    if phase == "entry":
        return method == "GET" and url == ENTRY
    if method != "POST" or content_type.split(";")[0] != "application/x-www-form-urlencoded":
        return False
    try:
        pairs = parse_qsl(body.decode("ascii"), keep_blank_values=True, encoding="cp932", errors="strict", strict_parsing=True)
        fields = dict(pairs)
        if len(fields) != len(pairs):
            return False
        if phase == "filter":
            return (url == ENTRY and fields.keys() == FILTER_KEYS and fields["syorikbn"] == "05"
                    and fields["syumoku"] == "024" and fields["shselect"] == "2" and fields["smselect"] == "3")
        if phase == "result":
            return (url == RESULT and fields.keys() == RESULT_KEYS and selected is not None
                    and fields["sisetu"] == selected and fields["syumoku"] == "024"
                    and fields["month"] == day.strftime("%m") and fields["day"] == day.strftime("%d")
                    and fields["rimon"] == fields["month"] and fields["riday"] == fields["day"]
                    and fields["time"] == "1" and fields["sub0"] == "0" and not fields["page"].strip())
    except (ValueError, KeyError, UnicodeError, AttributeError):
        return False
    return False

def load_state():
    try:
        value = json.loads(STATE.read_text())
        return value if isinstance(value, dict) else {}
    except (ValueError, OSError):
        return {}


def service_pause_until(state, now):
    """Shared desktop hold, including a server-specified Retry-After."""
    until = 0
    for venue, info in state.items():
        if (venue not in TARGETS or not isinstance(info, dict)
                or not _valid_stamp(info.get("at"), now, CACHE_HISTORY_SECONDS)):
            continue
        trace = info.get("diagnostic")
        end = trace.get("pause_until") if isinstance(trace, dict) else None
        if type(end) is int and end > now:
            until = max(until, end)
    return until


def share_desktop_pause(coverage, now, trace=None):
    """Carry a monitor or diagnostic hold into the existing identity circuit."""
    until = (service_pause_until(load_state(),now) if trace is None
             else trace.get("pause_until",0))
    if until > now:
        circuit = coverage.setdefault("_connection_circuits",{}).setdefault("desktop",{})
        circuit["until"] = max(until,circuit.get("until",0))
    return until


def venue_failures(info):
    """Legacy counters included failures before a venue had even been selected."""
    if not isinstance(info, dict):
        return 0
    trace = info.get("diagnostic", {})
    if (isinstance(trace, dict) and trace.get("stage") == "entry"
            and "pause_until" not in trace):
        return 0
    failures = info.get("failures",0)
    return failures if type(failures) is int and failures >= 0 else 0


def _valid_cell(cell):
    if not isinstance(cell,dict):
        return False
    status,count=cell.get("status"),cell.get("count")
    return ((status=="AVAILABLE" and type(count) is int and count>0) or
            (status=="NO_VACANCY" and type(count) is int and count==0) or
            (status in ("UNPUBLISHED","UNAVAILABLE_MARK") and count is None))

def _date_key(value):
    try:
        return dt.date.fromisoformat(value).isoformat()==value
    except (ValueError,TypeError):
        return False

def _valid_stamp(value, now, ttl):
    return type(value) in (int,float) and 0 <= now-value <= ttl

def current_probe(probe, started_at, finished_at):
    """Only a probe from this scan can corroborate a current slot."""
    return (_valid_stamp(probe.get("at"), finished_at, CACHE_TTL_SECONDS)
            and probe["at"] >= started_at)

def live_calendars(info, allowed, started_at, finished_at):
    """Validate the whole current window, including dates the mobile sweep
    had not reached when an early calendar was collected. No cached alerts."""
    calendars = []
    if not info:
        return calendars
    for probe in info.get("probes",[info]):
        if (probe.get("state") != "EVIDENCE" or probe.get("venue") not in TARGETS
                or not current_probe(probe,started_at,finished_at)):
            continue
        dates = {}
        for day,slots in probe.get("comparison_dates",probe.get("dates",{})).items():
            if day not in allowed or not _date_key(day) or not isinstance(slots,dict):
                continue
            exact = {slot:cell for slot,cell in slots.items()
                     if monitored_slot(dt.date.fromisoformat(day),slot) and _valid_cell(cell)}
            if exact:
                dates[day] = exact
        if dates:
            calendars.append(dict(venue=probe["venue"],state="EVIDENCE",at=probe["at"],dates=dates))
    return calendars

def linked_pair(cell):
    """Only public numeric result-link fields may survive a calendar merge."""
    if not isinstance(cell,dict) or not _valid_cell(cell) or cell["status"]!="AVAILABLE":
        return None
    value=cell.get("public_pair")
    if (isinstance(value,list) and len(value)==2 and all(isinstance(v,str) for v in value)
            and re.fullmatch(r"[0-9]{4}",value[0]) and value[0]!="0000"
            and re.fullmatch(r"[0-9]{2}",value[1])):
        return tuple(value)
    return None


def _observations(info, now):
    """Read version-1 latest window and version-2 per-slot history safely."""
    result={}
    if not isinstance(info,dict):
        return result
    def add(day,slot,cell,stamp):
        if not _date_key(day) or not valid_slot(slot) or not _valid_cell(cell) or not _valid_stamp(stamp,now,CACHE_HISTORY_SECONDS):
            return
        prior=result.setdefault(day,{}).get(slot,{})
        if stamp>=prior.get("at",-1):
            result[day][slot]={"at":stamp,"status":cell["status"],"count":cell["count"]}
            if linked_pair(cell):
                result[day][slot]["public_pair"]=list(linked_pair(cell))
    old=info.get("dates",{})
    if isinstance(old,dict):
        for day,slots in old.items():
            if isinstance(slots,dict):
                for slot,cell in slots.items():
                    add(day,slot,cell,info.get("at"))
    history=info.get("calendar",{})
    if isinstance(history,dict):
        for day,slots in history.items():
            if isinstance(slots,dict):
                for slot,cell in slots.items():
                    if isinstance(cell,dict):
                        add(day,slot,cell,cell.get("at"))
    return result

def merge_state(old, new, now):
    """Merge each date/slot independently; a failed or overlapping probe never
    erases earlier evidence. Only recent anonymous public observations persist."""
    merged = {}
    for state in (old,new):
        if not isinstance(state,dict):
            continue
        for venue,info in state.items():
            if venue not in TARGETS or not isinstance(info,dict):
                continue
            stamp = info.get("at")
            calendar = _observations(merged.get(venue,{}),now)
            for day,slots in _observations(info,now).items():
                for slot,cell in slots.items():
                    previous=calendar.setdefault(day,{}).get(slot,{})
                    if cell["at"]>=previous.get("at",-1):
                        calendar[day][slot]=cell
            latest=merged.get(venue,{})
            if _valid_stamp(stamp,now,CACHE_HISTORY_SECONDS) and stamp>=latest.get("at",-1):
                # Avoid duplicating the full latest window in the persistent file.
                latest={k:info[k] for k in ("at","start","state","error","failures","diagnostic") if k in info}
            if latest or calendar:
                if calendar:
                    latest["calendar"]=calendar
                else:
                    latest.pop("calendar",None)
                merged[venue]=latest
    return merged

def relevant_slots(day):
    return SLOTS if all_day_monitor(day) else {"18:00-21:00"}


def comparison_queue(previous, allowed, now, conflicts=(), agreed=()):
    """Carry only public coordinates to recheck, never old availability or counts."""
    queue = {}
    stamp = int(now.timestamp())
    resolved = set(agreed)
    def add(item, prior):
        if not isinstance(item,dict):
            return
        day, venue, slot = (item.get(k) for k in ("date","venue","time"))
        if (not _date_key(day) or day not in allowed or not isinstance(venue,str)
                or venue not in TARGETS or not monitored_slot(dt.date.fromisoformat(day),slot)
                or not _valid_stamp(item.get("at"),now.timestamp(),86400)
                or (day==now.date().isoformat() and slot[-5:]<=now.strftime("%H:%M"))):
            return
        key = day, venue, slot
        if not prior or key not in resolved:
            # A repeated discrepancy must not restart its escalation clock.
            queue[key] = min(queue.get(key,item["at"]),item["at"])
    for item in previous if isinstance(previous,list) else ():
        add(item, True)
    for day, slot, venue, _ in conflicts:
        add(dict(date=day,venue=venue,time=slot,at=stamp), False)
    return [dict(date=d,venue=v,time=s,at=stamp) for (d,v,s),stamp in sorted(queue.items())]


def _candidates(ambiguous,today):
    return sorted(d for d in (dt.date.fromisoformat(v) for v in ambiguous if _date_key(v))
                  if d>=today)

def cache_stats(ambiguous,state,today,now):
    candidates=_candidates(ambiguous,today)
    slots=days=0
    for venue in TARGETS:
        calendar=_observations(state.get(venue,{}),now)
        for d in candidates:
            found=sum(monitored_slot(d,slot) and _valid_stamp(cell["at"],now,CACHE_TTL_SECONDS)
                      for slot,cell in calendar.get(d.isoformat(),{}).items())
            slots+=found
            days+=bool(found)
    return {"slots":slots,"venue_days":days}

def plan(ambiguous, previous, state, today, now, *, priority=None, rotate=False, allowed_days=None):
    candidates=_candidates(ambiguous,today)
    if not candidates:
        return None
    allowed = _candidates(allowed_days,today) if allowed_days is not None else candidates
    scope = {day.isoformat():day for day in allowed}
    local = dt.datetime.fromtimestamp(now,JST)
    clock = local.strftime("%H:%M")
    # A target near month end can be reached from earlier permitted dates.
    # Score the whole usable two-week calendar, always covering a real target.
    windows = []
    for start in allowed:
        end = start + dt.timedelta(days=14)
        window = [d for d in candidates if start<=d<end]
        if window:
            usable = [d for d in allowed if start<=d<end]
            windows.append((start,window,usable,{d.isoformat() for d in usable}))
    def stamp(venue):
        info=state.get(venue,{})
        v=info.get("at",0) if isinstance(info,dict) else 0
        return v if type(v) in (int,float) and 0<=v<=now else 0
    choices=[]
    for order,(venue,area) in enumerate(TARGETS.items()):
        failures = venue_failures(state.get(venue))
        cooldown = COOLDOWN_SECONDS * min(4, max(1, failures))
        if now-stamp(venue)<cooldown:
            continue
        calendar=_observations(state.get(venue,{}),now)
        measured,unverified = rotation_context(venue,previous,calendar,scope,now)
        # Refresh a known listing whose older positive lacked a linked code.
        # Respect the same cooldown, window and network budget as normal probes.
        missing_link=set()
        for row in previous.values():
            if not isinstance(row,dict) or row.get("venue")!=venue or row.get("area")!=area:
                continue
            day,slot=row.get("date"),row.get("time")
            if not isinstance(day,str) or day not in scope or not monitored_slot(scope[day],slot):
                continue
            cell=calendar.get(day,{}).get(slot,{})
            if cell.get("status")=="AVAILABLE" and not linked_pair(cell):
                missing_link.add(scope[day])
        for start,window,usable,window_days in windows:
            # The mobile date sweep is unchanged. A mixed window can still
            # validate its open days. A closed target never earns priority.
            if venue_closed(venue,start):
                continue
            window=[d for d in window if not venue_closed(venue,d)]
            if not window:
                continue
            usable=[d for d in usable if not venue_closed(venue,d)]
            window_days={d.isoformat() for d in usable}
            score=0
            gap_count=0
            new_slots=0
            gaps=set()
            for d in usable:
                date_text=d.isoformat()
                for slot in relevant_slots(d):
                    if d==local.date() and slot[-5:]<=clock:
                        continue
                    record=calendar.get(date_text,{}).get(slot,{})
                    if _valid_stamp(record.get("at"),now,CACHE_TTL_SECONDS):
                        continue
                    # Prefer windows with more active cells lacking a count in
                    # the last day. Re-reading an existing zero adds no coverage.
                    if not recent_measurement(record.get("status"),record.get("at"),now):
                        new_slots+=1
                    gap_count+=1
                    gaps.add(d)
                    # Favor unseen evidence, near dates and historic vacancies.
                    # A distant never-scanned gap can outrank a repeatedly observed near one.
                    # Unseen slots outrank expired observations; age is bounded
                    # so repeated failures cannot monopolize the probe budget.
                    age_bonus = min(4, int(max(0, now-record.get("at",now))/21600)) if record else 0
                    score += (8 if not record else 1+age_bonus)
                    score += 2 if (d-today).days<30 else 0
                    score += 2 if date_text in unverified else 0
                    score += 1 if area in FOCUS_AREAS else 0
            if gaps.intersection(window):
                # First settle disagreements/disappearances (<=0) and new
                # listings (1). Match an existing mobile listing only if the
                # proposed calendar actually covers that date. Rotate venues
                # with no measured slot before revisiting well-covered ones.
                listed = not unverified.isdisjoint(window_days)
                if listed:
                    # A count for an unrelated day must not demote an actual
                    # mobile listing whose own date and time are unmeasured.
                    ordinary = 2
                elif rotate and venue in SHOWA and now-stamp(venue)>=4*3600:
                    ordinary = 3
                elif not measured:
                    ordinary = 4
                else:
                    ordinary = 6
                rank = min((priority.get((norm(venue), d.isoformat()), ordinary)
                            for d in window if d in gaps), default=ordinary) if priority else ordinary
                if missing_link.intersection(window,gaps):
                    rank=min(rank,2)
                # Do not let one repeatedly failing venue occupy every window.
                # Within the same tier, never-attempted venues go first.
                rotation_age = stamp(venue) if rank in (2,4) else 0
                focus = area not in FOCUS_AREAS if rank in (1,2) else False
                weight = (rank,focus,rotation_age,-new_slots,-score,-len(gaps.intersection(window)),-gap_count,
                          area not in FOCUS_AREAS,stamp(venue),order,start)
                choices.append((weight,venue,start,{d.isoformat() for d in window}))
    if not choices:
        return None
    return min(choices,key=lambda c:c[0])[1:]

def _retry_after(response):
    return retry_after_seconds(response.headers.get("retry-after"))


def retry_after_seconds(value):
    """Return seconds, or None if a supplied server hint cannot be interpreted."""
    if value is None:
        return 0
    if not isinstance(value, str):
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,10}",value):
        return int(value)
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is not None:
            return max(0,ceil(when.timestamp()-time.time()))
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


def _pause(trace, seconds=0):
    trace["pause_until"] = ceil(time.time()) + max(SERVICE_PAUSE_SECONDS, seconds or 0)


def open_entry(context, deadline, trace):
    """Retry only the anonymous entry GET. Never replay a form or a result link."""
    trace["stage"] = "entry"
    trace["entry_attempts"] = []
    for attempt in range(2):
        page = context.new_page()
        remaining = int((deadline-time.monotonic()) * 1000)
        if remaining <= 0 or (attempt and remaining < MIN_REMAINING_SECONDS*1000):
            trace["reason"] = "entry_budget"
            _pause(trace)
            raise TimeoutError("Desktop entry budget exhausted")
        # Bound a stalled first GET to leave time for one recovery and the
        # original select and calendar requests. All stages share one deadline.
        timeout = min(ENTRY_TIMEOUT_MS,remaining) if not attempt else remaining-3000
        started = time.monotonic()
        result = {}
        trace["entry_attempts"].append(result)
        retry_after = 0
        trace.pop("http",None)
        try:
            response = page.goto(ENTRY,wait_until="domcontentloaded",timeout=timeout,
                                 referer="https://www.net.city.nagoya.jp/sporec/index.html")
            status = response.status if response else 0
            result["http"] = trace["http"] = status
            if (not response or page.url != ENTRY or response.url != ENTRY
                    or trace.get("reason") == "navigation_rejected"):
                trace["reason"] = "navigation_rejected"
                raise RuntimeError("Desktop entry not confirmed")
            if status == 200:
                return page
            if status in STOP_HTTP:
                retry_after = _retry_after(response)
            if status not in TRANSIENT_HTTP:
                if status in STOP_HTTP:
                    _pause(trace,retry_after)
                trace["reason"] = "unexpected_response"
                raise RuntimeError("Desktop entry rejected")
            reason = "unexpected_response"
        except (BrowserTimeout,TimeoutError):
            if trace.get("reason") == "navigation_rejected":
                raise
            result["timeout"] = True
            reason = "timeout"
        finally:
            result["elapsed_ms"] = round((time.monotonic()-started)*1000)
        # Two closely spaced GETs frequently hit the same busy interval.
        # Leave enough time for one more GET and the original forms. A
        # server-specified minimum is never shortened to fit this window.
        wait = max(RETRY_WAIT_SECONDS, retry_after or 0)
        if not retry_after and not attempt:
            slack = int(deadline-time.monotonic())-MIN_REMAINING_SECONDS
            wait = max(wait,min(4 if result.get("timeout") else 6,slack))
        if not attempt and retry_after is not None:
            # Cancel a stalled navigation before deciding whether we still
            # have time to wait. Keep the server cookies and request guard.
            page.close()
        if (attempt or retry_after is None or
                deadline-time.monotonic() < wait + MIN_REMAINING_SECONDS):
            trace["reason"] = reason
            _pause(trace,retry_after)
            if reason == "timeout":
                raise TimeoutError("Desktop entry timed out")
            raise RuntimeError("Desktop service unavailable")
        result["wait_seconds"] = wait
        time.sleep(wait)


def check_form_response(response, trace):
    """A rejected POST is terminal, even when the HTTP status is transient."""
    trace["http"] = response.status if response else 0
    if trace["http"] != 200:
        if trace["http"] in STOP_HTTP:
            _pause(trace,_retry_after(response))
        trace["reason"] = "unexpected_response"
        raise RuntimeError("Desktop form response not confirmed")


def query_calendar(venue, day, deadline, *, diagnostic=None, shared_browser=None):
    # Use the same guarded sps05001 -> sps05002 flow already verified by the
    # identity diagnostic. Reject every navigation outside these two requests.
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent / "booking"))
    from menu_identity import matrix_cells
    phase = "entry"
    selected = None
    trace = diagnostic if diagnostic is not None else {}
    trace["stage"] = "launch"
    def check_response(response, url):
        check_form_response(response,trace)
        if page.url != url or response.url != url:
            trace["reason"] = "unexpected_response"
            raise RuntimeError("Desktop response not confirmed")
    def limit():
        value = int((deadline-time.monotonic())*1000)
        if value <= 0:
            raise TimeoutError("Desktop public probe budget exhausted")
        return min(25000,value)
    # A live mobile session already owns a synchronous Playwright driver.
    # Reuse only its process, with a new, isolated desktop context.
    with (nullcontext() if shared_browser is not None else sync_playwright()) as p:
        browser = shared_browser if shared_browser is not None else p.chromium.launch(timeout=limit())
        context = None
        try:
            context = browser.new_context(service_workers="block",locale="ja-JP",timezone_id="Asia/Tokyo")
            def intercept(route):
                req = route.request
                allowed = request_allowed(phase,req.method,req.url,req.is_navigation_request(),
                                          req.headers.get("content-type",""),req.post_data_buffer or b"",selected,day)
                if allowed:
                    route.continue_()
                else:
                    if req.is_navigation_request():
                        trace["reason"] = "navigation_rejected"
                    route.abort()
            context.route("**/*",intercept)
            page = open_entry(context, deadline, trace)
            page.set_default_timeout(limit())
            trace["stage"] = "sport_filter"
            phase = "filter"
            with page.expect_navigation(url=ENTRY,wait_until="domcontentloaded",timeout=limit()) as nav:
                page.locator("form[name=user] select[name=syumoku]").select_option("024",timeout=limit())
            check_response(nav.value, ENTRY)
            user = page.locator("form[name=user]")
            if user.locator("select[name=syumoku]").input_value(timeout=limit()) != "024":
                trace["reason"] = "sport_mismatch"
                raise RuntimeError("Desktop badminton filter not confirmed")
            trace["stage"] = "venue"
            opts = user.locator("select[name=sisetu] option").evaluate_all("xs=>xs.map(o=>({value:o.value,label:o.textContent,disabled:o.disabled}))")
            matches = [o for o in opts if norm(o["label"]) == norm(venue) and re.fullmatch(r"[0-9]{4}",o["value"]) and o["value"] != "0000" and not o["disabled"]]
            if len(matches)!=1:
                trace.update(reason="venue_not_unique", options=len(opts), matches=len(matches))
                raise RuntimeError("Desktop venue is not uniquely offered")
            selected = matches[0]["value"]
            for name,value in (("sisetu",selected),("month",day.strftime("%m")),("day",day.strftime("%d")),("time","1")):
                trace["stage"] = "select_" + name
                control = user.locator("select[name="+name+"]")
                options = control.locator("option:enabled").evaluate_all("xs=>xs.map(o=>o.value)")
                if options.count(value) != 1:
                    trace["reason"] = "missing_or_duplicate_option"
                    raise RuntimeError("Desktop option not uniquely available")
                if control.select_option(value,timeout=limit()) != [value]:
                    trace["reason"] = "selection_mismatch"
                    raise RuntimeError("Desktop selection not confirmed")
            phase = "result"
            trace["stage"] = "calendar_request"
            with page.expect_navigation(url=RESULT,wait_until="domcontentloaded",timeout=limit()) as nav:
                page.evaluate("()=>Check()")
            phase = "done"  # No request (including a result-link submission) now allowed.
            check_response(nav.value, RESULT)
            trace["stage"] = "calendar_parse"
            page.set_default_timeout(limit())
            cells = matrix_cells(page,day.isoformat(),nav.value.text())
            trace["cells"] = len(cells)
            limit()
            return selected,cells
        finally:
            if shared_browser is None:
                browser.close()
            elif context is not None:
                context.close()

def summarize(cells, selected, window, *, include_pairs=False):
    """Strictly distinguish exact positive links, zero, and non-open markers."""
    by_day = {}
    for (day, slot), item in sorted(cells.items()):
        if day not in window or not valid_slot(slot):
            continue
        status = item.get("status")
        count = item.get("count")
        if status == "AVAILABLE":
            # Require actual result-link form with exact date, sport and venue;
            # a naked number or inferred facility code is insufficient.
            forms = item.get("public_identities",[])
            exact = [f for f in forms if f.get("sisetu") == selected and f.get("rimd") == day.replace("-","") and f.get("syumoku") == "024" and re.fullmatch(r"[0-9]{2}",f.get("kyocd",""))]
            if not exact or len({f["kyocd"] for f in exact}) != 1 or type(count) is not int or count <= 0:
                continue
            by_day.setdefault(day,{})[slot] = {"status":"AVAILABLE","count":count}
            if include_pairs and len(exact)==len(forms):
                by_day[day][slot]["public_pair"]=[selected,exact[0]["kyocd"]]
        elif status == "NO_VACANCY" and _valid_cell(item):
            by_day.setdefault(day,{})[slot] = {"status":"NO_VACANCY","count":0}
        elif status in ("UNPUBLISHED","UNAVAILABLE_MARK"):
            by_day.setdefault(day,{})[slot] = {"status":status,"count":None}
    return by_day

def can_extend(info, started, now):
    """At most one extra calendar after a fast, clean live lookup."""
    probes=(info or {}).get("probes",[])
    if len(probes)!=1 or info.get("slow_switch"):
        return False
    first=probes[0]
    trace=first.get("diagnostic",{})
    entries=trace.get("entry_attempts",[])
    return (first.get("state")=="EVIDENCE" and current_probe(first,started,now)
            and trace.get("stage")=="complete" and 0<=trace.get("elapsed_ms",10000)<10000
            and len(entries)==1 and entries[0].get("http")==200 and trace.get("http")==200
            and not trace.get("pause_until") and not trace.get("reason"))


def run(ambiguous, previous, today, deadline, *, allowed_days=None, priority=None, max_probes=3,
        shared_browser=None, priority_only=False, resume=None):
    now = int(time.time())
    # Mobile policy controls the allowable dates (including annual closures and
    # actual month selector). Never expand outside that policy.
    allowed = set(allowed_days) if allowed_days is not None else set(ambiguous)
    targets=set(ambiguous)&allowed
    state=load_state()
    attempts = {}
    results = []
    if resume is not None:
        # Resume the same run in memory, never a prior runner's cache.
        # Carry the complete first window into both the file and cooldown.
        if not can_extend(resume,now-CACHE_TTL_SECONDS,now):
            return resume
        first=resume["probes"][0]
        if (first.get("run_id"),first.get("attempt"))!=(os.getenv("GITHUB_RUN_ID"),os.getenv("GITHUB_RUN_ATTEMPT")):
            return resume
        attempts[first["venue"]]={k:first[k] for k in
            ("at","start","state","failures","diagnostic","run_id","attempt")}
        attempts[first["venue"]]["dates"]=first["comparison_dates"]
        results.append(first)
        state=merge_state(state,attempts,now)
        max_probes=1
    reused=cache_stats(targets,state,today,now)
    until=service_pause_until(state,now)
    if until:
        print("DESKTOP_SERVICE_PAUSED",until,"remaining",until-now,flush=True)
        return resume or {"state":"SERVICE_PAUSED","venue":"公共入口","pause_until":until,"probes":[],
                          "dates":{},"reused":reused}
    for index in range(min(max_probes, 3)):
        if deadline-time.monotonic() < PROBE_SECONDS:
            break
        now=int(time.time())
        target=plan(targets,previous,state,today,now,priority=priority,rotate=max_probes==1,allowed_days=allowed)
        if not target:
            break
        venue,start,window = target
        # During an early recheck, keep the ordinary rotation for after the
        # mobile sweep if all unresolved venues are still cooling down.
        if priority_only and not any((priority or {}).get((norm(venue),d),1) <= 0 for d in window):
            break
        # Cache all verified cells returned within the actual policy-approved 14-day
        # window, not just the subset that happened to be ambiguous this run.
        full_window={d for d in allowed if _date_key(d) and start<=dt.date.fromisoformat(d)<start+dt.timedelta(days=14)
                     and not venue_closed(venue,dt.date.fromisoformat(d))}
        prior = state.get(venue,{})
        failures = venue_failures(prior)
        info = {"at":now,"start":start.isoformat(),"state":"QUERY_FAILED","dates":{},
                "failures":failures}
        attempts[venue] = info
        def write():
            RUN_STATE.write_text(json.dumps(attempts,ensure_ascii=False,indent=2)+"\n")
        # Persist the attempt before networking for safe cross-run cooldown.
        write()
        probe_started=time.monotonic()
        trace = info["diagnostic"] = {"stage": "prepare"}
        try:
            options = {"shared_browser":shared_browser} if shared_browser is not None else {}
            selected,cells = query_calendar(venue,start,min(deadline,probe_started+PROBE_SECONDS),
                                            diagnostic=trace,**options)
            trace["stage"] = "validate_cells"
            info["dates"] = summarize(cells,selected,full_window,include_pairs=True)
            info["run_id"]=os.getenv("GITHUB_RUN_ID")
            info["attempt"]=os.getenv("GITHUB_RUN_ATTEMPT")
            info["state"] = "EVIDENCE" if info["dates"] else "NO_EXACT_EVIDENCE"
            if info["dates"]:
                info["failures"] = 0
                trace["stage"] = "complete"
            else:
                trace["reason"] = "no_exact_cells"
                info["failures"] = min(1000,failures+1)
        except Exception as exc:
            info["error"] = type(exc).__name__
            # Record only fixed step names, timings and numeric metadata.
            # Exception strings may contain form values, cookies or URLs.
            trace.setdefault("reason", "timeout" if "Timeout" in info["error"] else "step_failed")
            if trace.get("stage") in ("launch","entry") or trace.get("http") in STOP_HTTP:
                if "pause_until" not in trace:
                    _pause(trace)
            else:
                info["failures"] = min(1000,failures+1)
        trace["elapsed_ms"] = round((time.monotonic()-probe_started)*1000)
        write()
        target_dates={d:slots for d,slots in info["dates"].items() if d in targets}
        print("DESKTOP_MONITOR_PROBE",json.dumps({"venue":venue,**info,"reused":reused,
                "target_dates":len(target_dates),"extra_cached_dates":len(info["dates"])-len(target_dates)},ensure_ascii=False),flush=True)
        # Keep target dates separate. The monitor compares the entire fresh
        # calendar against the completed mobile sweep before deduplicating.
        results.append({"venue":venue,**info,"dates":target_dates,"comparison_dates":info["dates"],
                "cached_dates":len(info["dates"]),"reused":reused})
        state=merge_state(state,{venue:info},now)
        if (time.monotonic()-probe_started >= 15 or info.get("error") in ("TimeoutError","TimeoutException")
                or trace.get("pause_until") or len(trace.get("entry_attempts",())) > 1
                or trace.get("reason")=="navigation_rejected"):
            print("DESKTOP_STOP_FURTHER_PROBES",venue,flush=True)
            break
    if resume is not None and len(results)==1:
        return resume
    if not results:
        if reused["slots"]:
            return {"venue":"多个场馆","state":"CACHE_ONLY","dates":{},"reused":reused}
        return None
    primary=next((v for v in results if v["state"]=="EVIDENCE"),results[0])
    return {**primary,"probes":results,"slow_switch":time.monotonic()-probe_started >= 15 or info.get("error") in ("TimeoutError","TimeoutException")}

def probe_summary(info):
    """Count a recovery only after validating a calendar, never for a bare HTTP 200."""
    stats = dict(probes=0,calendars=0,retries=0,recovered=0,entry_503=0,
                 entry_timeouts=0,paused=int((info or {}).get("state")=="SERVICE_PAUSED"))
    for probe in (info or {}).get("probes",[]):
        attempts = probe.get("diagnostic",{}).get("entry_attempts",[])
        verified = probe.get("state")=="EVIDENCE" and bool(probe.get("comparison_dates") or probe.get("dates"))
        stats["probes"] += 1
        stats["calendars"] += verified
        stats["retries"] += len(attempts)>1
        stats["recovered"] += len(attempts)>1 and verified
        stats["entry_503"] += sum(a.get("http")==503 for a in attempts)
        stats["entry_timeouts"] += sum(bool(a.get("timeout")) for a in attempts)
    return stats


def report(info):
    if not info:
        return ""
    reused=info.get("reused",{})
    reuse_line=(f"\n♻️ 电脑版近期缓存：{reused.get('venue_days',0)}个场馆日期、"
                f"{reused.get('slots',0)}个时段（30分钟内历史观察，非本轮确认）")
    if info["state"]=="SERVICE_PAUSED":
        return "\n🖥️ 电脑版入口冷却中，手机全区查询照常执行"+reuse_line
    if info["state"]=="CACHE_ONLY":
        return reuse_line+"｜本轮无符合冷却与缺口条件的补查目标"
    if info["state"] != "EVIDENCE":
        return f"\n🖥️ 电脑版专项：{info['venue']}｜{info['state']}（未确认）"+reuse_line
    dates = info["dates"]
    opened = sum(any(v["status"] in ("AVAILABLE","NO_VACANCY") for v in slots.values()) for slots in dates.values())
    positives = []
    for day, slots in dates.items():
        for slot, item in slots.items():
            if item["status"] == "AVAILABLE" and monitored_slot(dt.date.fromisoformat(day),slot):
                positives.append(f"{day[5:]} {slot} {item['count']}面")
    line = (f"\n🖥️ 电脑版专项：{info['venue']}｜{len(dates)}个目标日有日历标记，其中{opened}天有公开时段结果（非全市确认）"
            f"｜本轮缓存{info.get('cached_dates',len(dates))}天")
    if positives:
        line += "\n✅ 电脑版独立空场：" + "；".join(positives[:6])
        if len(positives)>6:
            line += f" 等{len(positives)}个"
    return line+reuse_line
