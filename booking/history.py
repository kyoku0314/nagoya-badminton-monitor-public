import os
import re
import unicodedata
from collections import Counter
from contextlib import nullcontext, ExitStack
from datetime import datetime, date
from zoneinfo import ZoneInfo
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
import time

class HistoryReadError(RuntimeError):
    def __init__(self, message, *, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after

def history_error_kind(exc):
    if isinstance(exc, (PlaywrightTimeout, TimeoutError)): return "TIMEOUT"
    message=str(exc)
    for token,kind in (("ERR_NAME_NOT_RESOLVED","DNS"),("ERR_CONNECTION","CONNECTION"),("ERR_TIMED_OUT","TIMEOUT"),("ERR_CERT","TLS")):
        if token in message: return kind
    return type(exc).__name__

def stage(label, operation):
    print("History stage:", label, flush=True)
    started=time.monotonic()
    try:
        result=operation()
        print("History stage OK:",label,round(time.monotonic()-started,2),flush=True)
        return result
    except Exception as exc:
        raise HistoryReadError(label + ": " + history_error_kind(exc)) from None

def read_history_retry(*, include_eligibility=False, attempts=3, diagnostic=False):
    for attempt in range(1, attempts+1):
        try:
            return read_history(include_eligibility=include_eligibility)
        except Exception as exc:
            detail = str(exc) if isinstance(exc, HistoryReadError) else type(exc).__name__
            print(f"History attempt {attempt}/{attempts} failed: {detail}", flush=True)
            if attempt == attempts:
                raise HistoryReadError(detail) from None
            print("History session rebuild: fresh browser and cookies",flush=True)
            time.sleep(2 if diagnostic else 10)


def compare_history(expected, actual):
    # Counter equality is independent of pagination and row order.
    a,b=Counter(expected),Counter(actual)
    added=set(b)-set(a)
    removed=set(a)-set(b)
    changed={k for k in a.keys() & b.keys() if a[k]!=b[k]}
    print("HISTORY DIFF", "added",len(added),"removed",len(removed),"quantity_changed",len(changed),flush=True)
    return not (added or removed or changed)

def comparison_selftest():
    a={("synthetic",1):2,("synthetic",2):1}
    assert compare_history(a,dict(reversed(list(a.items()))))
    assert not compare_history(a,{("synthetic",1):1})
    assert not compare_history(a,{**a,("synthetic",3):1})
    print("OFFLINE HISTORY DIFFERENCE SAFETY PASSED",flush=True)

def norm(s):
    return unicodedata.normalize("NFKC", s).replace("−", "-").strip()

def select_date_number(page, field, number):
    locator = page.locator(f'select[name="{field}"]')
    locator.wait_for(state="visible")
    options = locator.locator("option").evaluate_all("(opts) => opts.map(o => ({label:o.label,value:o.value,disabled:o.disabled}))")
    def numeric(label):
        m = re.fullmatch(r"0*(\d+)\s*[年月日]?", norm(label))
        return int(m.group(1)) if m else None
    matches = [o for o in options if not o["disabled"] and numeric(o["label"]) == number]
    print(f"Date selector {field}: target={number}, options={len(options)}, matches={len(matches)}", flush=True)
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous date option")
    locator.select_option(label=matches[0]["label"])
    selected = locator.locator("option:checked").evaluate("(o) => o.label")
    if numeric(selected) != number:
        raise ValueError("Selected date mismatch")
    print(f"Date selector {field}: verified {number}", flush=True)

def record_reservation(cells,today,counts,blocked,*,badminton):
    """Represent other sports as blocked intervals, never as badminton courts."""
    if len(cells) != 11 or any(not isinstance(c, str) for c in cells):
        raise HistoryReadError("INVALID_RESERVATION_ROW")
    cells = [norm(c) for c in cells]
    m = re.fullmatch(r"(\d+)月(\d+)日", "".join(cells[3].split()))
    # Confirmed sp06002 formats, read-only run 51459932651. Capture the
    # numeric interval alone. Unknown suffixes and extra intervals fail closed.
    t = re.fullmatch(r"([0-9]{2}):([0-9]{2})-([0-9]{2}):([0-9]{2})"
                     r"(?:\((?:午前|午後[12AB]?|夜間)\))?", "".join(cells[4].split()))
    if not m or not t or not cells[1] or not cells[2]:
        raise HistoryReadError("INVALID_RESERVATION_ROW")
    if badminton and (not re.fullmatch(r"[0-9]+", cells[5]) or int(cells[5])<=0):
        raise HistoryReadError("INVALID_RESERVATION_ROW")
    if badminton and cells[8] not in {"予約状態","使用料支払済"}:
        raise HistoryReadError("UNKNOWN_RESERVATION_STATUS")
    h, minute, end_h, end_minute = map(int, t.groups())
    if not (0 <= h < 24 and 0 <= end_h <= 24 and 0 <= minute < 60 and 0 <= end_minute < 60 and 0 <= h*60+minute < end_h*60+end_minute <= 1440):
        raise HistoryReadError("INVALID_RESERVATION_TIME")
    month, day = map(int, m.groups())
    try:
        d = date(today.year + ((month,day)<(today.month,today.day)),month,day)
    except ValueError:
        raise HistoryReadError("INVALID_RESERVATION_DATE") from None
    key = (d.isoformat(), cells[1], f"{h:02}:{minute:02}-{end_h:02}:{end_minute:02}")
    if badminton:
        counts[key] += int(cells[5])
    if not badminton or cells[8]=="使用料支払済" or "取消" not in cells[9]:
        blocked.add(key)


def record_badminton(cells,today,counts,blocked):
    record_reservation(cells,today,counts,blocked,badminton=True)


def preflight_history(reader=None, *, deadline=None):
    """Retry only a transient read failure before acquiring any booking lock."""
    if reader is None:
        reader=read_history
    for attempt in range(2):
        try:
            return reader(include_eligibility=True)
        except HistoryReadError as exc:
            kind = str(exc).split(": ")[-1]
            if attempt or kind not in {"HTTP_502","HTTP_503","HTTP_504","TIMEOUT","CONNECTION","DNS"}:
                raise
            delay = 20 if kind.startswith("HTTP_") else 5
            if exc.retry_after is not None:
                from monitor_desktop import retry_after_seconds
                hint = retry_after_seconds(exc.retry_after)
                if hint is None or hint > 60:
                    raise
                delay = max(delay, hint)
            # Preserve time for the 45s entry navigation. An exhausted budget
            # or an unusable server hint stops the cycle before any lock.
            if deadline is not None and time.monotonic()+delay+45 >= deadline:
                raise
            time.sleep(delay)
            if deadline is not None and time.monotonic()+45 >= deadline:
                raise


def read_history(*, include_eligibility=False, playwright=None, identity_rows=None):
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    counts = Counter()
    seen = set()
    blocked = set()
    with (nullcontext(playwright) if playwright is not None else sync_playwright()) as p, ExitStack() as cleanup:
        browser = stage("browser launch", lambda: p.chromium.launch())
        cleanup.callback(browser.close)
        context = browser.new_context(timezone_id="Asia/Tokyo")
        cleanup.callback(context.close)
        page = context.new_page()
        response=stage("official history entry", lambda: page.goto("https://www.net.city.nagoya.jp/cgi-bin/sp06001", wait_until="domcontentloaded", timeout=45000))
        if response is None or response.status>=400:
            status = response.status if response is not None else "NO_RESPONSE"
            retry_after = response.headers.get("retry-after") if status in (502,503,504) else None
            raise HistoryReadError("official history entry: HTTP_"+str(status), retry_after=retry_after)
        page.set_default_timeout(30000)
        stage("login ID field", lambda: page.locator('input[name="id"][type="text"]').fill(os.environ["NAGOYA_USER_ID"]))
        stage("login password field", lambda: page.locator('input[name="pass"][type="password"]').fill(os.environ["NAGOYA_PASSWORD"]))
        for field, value in (("year", today.year), ("month", today.month), ("day", today.day)):
            stage("date selector "+field, lambda: select_date_number(page, field, value))
        stage("history query submit (read only)", lambda: page.locator('input[name="B1"][type="submit"]').click())
        stage("history results navigation", lambda: page.wait_for_url("**/sp06002", timeout=45000))
        for page_index in range(100):
            print("History stage: parse page", page_index+1, flush=True)
            rows = page.locator("tr").evaluate_all("(rows) => rows.map(r => Array.from(r.children).filter(c => c.tagName === 'TD').map(c => c.innerText + (Array.from(c.querySelectorAll('input,button')).some(b => (b.value || b.innerText || '').trim() === '取消') ? '取消' : '')))")
            if identity_rows is not None:
                identity_rows.extend(page.locator("tr").evaluate_all("""rows => rows.filter(r => r.cells.length === 11 && /^[0-9]+$/.test(r.cells[0].innerText.trim())).map(r => ({
                  number: Number(r.cells[0].innerText.trim()),
                  venue: r.cells[1].innerText.trim(),
                  sport: r.cells[2].innerText.trim(),
                  fields: [r,...r.querySelectorAll('[data-facility-id],[data-arena-id],[data-slot-id],input[name]')].flatMap(e => {
                    const out = [];
                    for (const k of ['facility','arena','slot']) {
                      const v=e.getAttribute('data-'+k+'-id');
                      if(v!==null) out.push([k,v]);
                    }
                    const names={facility_id:'facility',arena_id:'arena',slot_id:'slot'};
                    if(Object.hasOwn(names,e.name)) out.push([names[e.name],e.value]);
                    return out;
                  })
                }))"""))
            found = 0
            for raw in rows:
                cells = [norm(c) for c in raw]
                if cells and cells[0].isdigit() and len(cells)!=11:
                    raise HistoryReadError("PAGINATION_MALFORMED_ROW")
                if len(cells) != 11 or not cells[0].isdigit():
                    continue
                found += 1
                number = int(cells[0])
                if number in seen or number != len(seen)+1:
                    raise HistoryReadError("PAGINATION_SEQUENCE_INCOMPLETE")
                seen.add(number)
                if cells[2] != "バドミントン":
                    if include_eligibility:
                        record_reservation(cells,today,counts,blocked,badminton=False)
                    continue
                record_badminton(cells,today,counts,blocked)
            if not found:
                raise HistoryReadError("PAGINATION_EMPTY_OR_UNRECOGNIZED")
            next_page = page.locator('input[name="afimage"][type="image"]')
            if next_page.count() == 0:
                print("HISTORY PAGINATION COMPLETE",page_index+1,"rows",len(seen),flush=True)
                return (counts, blocked) if include_eligibility else counts
            if next_page.count() != 1:
                raise ValueError("Ambiguous pagination")
            def advance():
                with page.expect_navigation(timeout=45000):
                    next_page.click()
            stage("history pagination", advance)
        raise ValueError("Pagination limit exceeded")

def main():
    try:
        counts = read_history()
        print("History read successfully; sessions:", len(counts), "courts:", sum(counts.values()))
        import json, urllib.request
        from collections import defaultdict
        grouped = defaultdict(list)
        weekdays = "一二三四五六日"
        for (day, venue, time), count in sorted(counts.items()):
            d = date.fromisoformat(day)
            short = venue.replace("第1競技場", "").replace("競技場", "")
            compact = time.replace(":00", "")
            grouped[d].append(f"{compact}｜{short}｜**{count}面**")
        fields = []
        for d, rows in grouped.items():
            for i in range(0, len(rows), 15):
                fields.append({"name": f"{d:%m/%d}（星期{weekdays[d.weekday()]}）" + ("（续）" if i else ""), "value": "\n".join(rows[i:i+15]), "inline": False})
        url = os.environ["DISCORD_WEBHOOK_URL"]
        for i in range(0, max(1,len(fields)), 5):
            embed = {"title":"🏸 我的预约行程", "color":3447003, "fields":fields[i:i+5], "footer":{"text":f"合计：{len(grouped)}天 · {len(counts)}个时段 · {sum(counts.values())}面"}}
            req = urllib.request.Request(url, data=json.dumps({"embeds":[embed],"allowed_mentions":{"parse":[]}}).encode(), headers={"Content-Type":"application/json","User-Agent":"BookingHistory/1.0"})
            with urllib.request.urlopen(req,timeout=15):
                pass
    except Exception:
        raise SystemExit("History test failed; no booking or cancellation performed.") from None

if __name__ == "__main__":
    main()
