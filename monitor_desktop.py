"""Bounded public desktop corroboration. No account, reservation, or result-link submission."""
import datetime as dt
import json
import re
import time
import unicodedata
from pathlib import Path
from urllib.parse import parse_qsl
from playwright.sync_api import sync_playwright

BASE = "https://www.net.city.nagoya.jp/cgi-bin/sp/"
ENTRY = BASE + "sps05001"
RESULT = BASE + "sps05002"
FILTER_KEYS = set("syorikbn area kana shselect sisetu smselect syumoku month day time virtline tran_div system1 system2".split())
RESULT_KEYS = set("sisetu syumoku page month day time virtline tran_div system1 system2 sisetunm syumokunm timenm rimon riday sub0".split())
STATE = Path("monitor_desktop_probe.json")
RUN_STATE = Path("monitor_desktop_probe_run.json")
COOLDOWN_SECONDS = 1800
PROBE_SECONDS = 25
# Names and areas from the existing verified public venue catalog. IDs are
# deliberately absent and must be selected from the live official menu.
TARGETS = {
    "東SC第1競技場": "東区",
    "昭和SC第1競技場": "昭和区",
    "昭和SC第2競技場": "昭和区",
    "中SC第1競技場": "中区",
    "千種SC第1競技場": "千種区",
    "市体育館競技場": "熱田区",
    "瑞穂アリーナ第1競技場": "瑞穂区",
    "天白SC第1競技場": "天白区",
    "天白SC第2競技場": "天白区",
}
SLOTS = {"09:00-12:00", "12:00-15:00", "15:00-18:00", "18:00-21:00"}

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

def merge_state(old, new, now):
    """Bound persistent public-only evidence; never overwrite a newer probe."""
    merged = {}
    for state in (old, new):
        for venue, info in state.items():
            if venue not in TARGETS or not isinstance(info, dict):
                continue
            stamp = info.get("at")
            if type(stamp) not in (int, float) or not 0 <= now-stamp <= 172800:
                continue
            if stamp >= merged.get(venue, {}).get("at", -1):
                merged[venue] = info
    return merged

def plan(ambiguous, previous, state, today, now):
    candidates = sorted(dt.date.fromisoformat(d) for d in ambiguous)
    candidates = [d for d in candidates if d >= today+dt.timedelta(days=2)]
    if not candidates:
        return None
    start = candidates[0]
    # Prioritize historically observed venues in this ambiguous range, then rotate
    # by age. A current probe does not trust historical identity or slot codes.
    window = {d.isoformat() for d in candidates if d < start+dt.timedelta(days=14)}
    past = {norm(v.get("venue","")) for v in previous.values() if v.get("date") in window and isinstance(v.get("venue"),str)}
    def stamp(venue):
        value = state.get(venue, {})
        v = value.get("at", 0) if isinstance(value, dict) else 0
        return v if type(v) in (int, float) and 0 <= v <= now else 0
    eligible = [v for v in TARGETS if now-stamp(v) >= COOLDOWN_SECONDS]
    if not eligible:
        return None
    venue = min(eligible, key=lambda v: (norm(v) not in past, stamp(v), list(TARGETS).index(v)))
    return venue,start,window

def query_calendar(venue, day, deadline):
    # Use the same guarded sps05001 -> sps05002 flow already verified by the
    # identity diagnostic. Reject every navigation outside these two requests.
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent / "booking"))
    from menu_identity import matrix_cells
    phase = "entry"
    selected = None
    def limit():
        value = int((deadline-time.monotonic())*1000)
        if value <= 0:
            raise TimeoutError("Desktop public probe budget exhausted")
        return min(25000,value)
    with sync_playwright() as p:
        browser = p.chromium.launch(timeout=limit())
        try:
            context = browser.new_context(service_workers="block")
            def intercept(route):
                req = route.request
                allowed = request_allowed(phase,req.method,req.url,req.is_navigation_request(),
                                          req.headers.get("content-type",""),req.post_data_buffer or b"",selected,day)
                if allowed:
                    route.continue_()
                else:
                    route.abort()
            context.route("**/*",intercept)
            page = context.new_page()
            page.set_default_timeout(limit())
            response = page.goto(ENTRY,wait_until="domcontentloaded",timeout=limit())
            if not response or response.status != 200 or page.url != ENTRY:
                raise RuntimeError("Desktop entry not confirmed")
            phase = "filter"
            with page.expect_navigation(url=ENTRY,wait_until="domcontentloaded",timeout=limit()) as nav:
                page.locator("form[name=user] select[name=syumoku]").select_option("024",timeout=limit())
            if not nav.value or nav.value.status != 200:
                raise RuntimeError("Desktop public sport filter failed")
            user = page.locator("form[name=user]")
            if user.locator("select[name=syumoku]").input_value(timeout=limit()) != "024":
                raise RuntimeError("Desktop badminton filter not confirmed")
            opts = user.locator("select[name=sisetu] option").evaluate_all("xs=>xs.map(o=>({value:o.value,label:o.textContent,disabled:o.disabled}))")
            matches = [o for o in opts if norm(o["label"]) == norm(venue) and re.fullmatch(r"[0-9]{4}",o["value"]) and o["value"] != "0000" and not o["disabled"]]
            if len(matches)!=1:
                raise RuntimeError("Desktop venue is not uniquely offered")
            selected = matches[0]["value"]
            for name,value in (("sisetu",selected),("month",day.strftime("%m")),("day",day.strftime("%d")),("time","1")):
                user.locator("select[name="+name+"]").select_option(value,timeout=limit())
            phase = "result"
            with page.expect_navigation(url=RESULT,wait_until="domcontentloaded",timeout=limit()) as nav:
                page.evaluate("()=>Check()")
            phase = "done"  # No request (including a result-link submission) now allowed.
            if not nav.value or nav.value.status != 200 or page.url != RESULT:
                raise RuntimeError("Desktop calendar not confirmed")
            cells = matrix_cells(page,day.isoformat(),nav.value.text())
            return selected,cells
        finally:
            browser.close()

def summarize(cells, selected, window):
    """Strictly distinguish exact positive links, zero, and non-open markers."""
    by_day = {}
    for (day, slot), item in sorted(cells.items()):
        if day not in window or slot not in SLOTS:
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
        elif status == "NO_VACANCY" and count == 0:
            by_day.setdefault(day,{})[slot] = {"status":"NO_VACANCY","count":0}
        elif status in ("UNPUBLISHED","UNAVAILABLE_MARK"):
            by_day.setdefault(day,{})[slot] = {"status":status,"count":None}
    return by_day

def run(ambiguous, previous, today, deadline):
    now = int(time.time())
    target = plan(ambiguous,previous,load_state(),today,now)
    if not target:
        return None
    venue,start,window = target
    info = {"at":now,"start":start.isoformat(),"state":"QUERY_FAILED","dates":{}}
    def write():
        RUN_STATE.write_text(json.dumps({venue:info},ensure_ascii=False,indent=2)+"\n")
    # Persist the attempt before networking for safe cross-run cooldown.
    write()
    try:
        selected,cells = query_calendar(venue,start,min(deadline,time.monotonic()+PROBE_SECONDS))
        info["dates"] = summarize(cells,selected,window)
        info["state"] = "EVIDENCE" if info["dates"] else "NO_EXACT_EVIDENCE"
    except Exception as exc:
        info["error"] = type(exc).__name__
    write()
    print("DESKTOP_MONITOR_PROBE",json.dumps({"venue":venue,**info},ensure_ascii=False),flush=True)
    return {"venue":venue,**info}

def report(info):
    if not info:
        return ""
    if info["state"] != "EVIDENCE":
        return f"\n🖥️ 电脑版专项：{info['venue']}｜{info['state']}（未确认）"
    dates = info["dates"]
    opened = sum(any(v["status"] in ("AVAILABLE","NO_VACANCY") for v in slots.values()) for slots in dates.values())
    positives = []
    for day, slots in dates.items():
        for slot, item in slots.items():
            if item["status"] == "AVAILABLE" and (dt.date.fromisoformat(day).weekday()>=5 or slot=="18:00-21:00"):
                positives.append(f"{day[5:]} {slot} {item['count']}面")
    line = f"\n🖥️ 电脑版专项：{info['venue']}｜{len(dates)}天有日历标记，其中{opened}天有公开时段结果（非全市确认）"
    if positives:
        line += "\n✅ 电脑版独立空场：" + "；".join(positives[:6])
        if len(positives)>6:
            line += f" 等{len(positives)}个"
    return line
