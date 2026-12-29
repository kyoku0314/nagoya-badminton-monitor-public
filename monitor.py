"""Read-only Nagoya badminton availability monitor. No login or booking submission."""
import datetime as dt
from site_calendar import all_day_monitor, is_holiday
import http.client
import http.cookiejar
import json
from math import ceil
from site_calendar import coverage_plan, coverage_stats, monthly_run_stats, query_days, query_end, year_end_closed
import browser_fallback
from monitor_recovery import (MobilePacer, comparison_history, comparison_label, urgent_dates, streaks,
                              notice_due, acknowledge_notice)
from browser_fallback import BrowserSession
from monitor_delivery import RoundUpdates, send_discord

HTTP_SUBMIT_ATTEMPTS = 0
import urllib.error
import os
import re
import time
import urllib.parse
import urllib.request
import unicodedata
from html.parser import HTMLParser
from pathlib import Path

JST = dt.timezone(dt.timedelta(hours=9))
SCAN_BUDGET_SECONDS = 660  # 11 minutes; leave time for reporting/state before next 15-minute run
BROWSER_QUERY_SECONDS = 25
CHANNEL_COOLDOWN_SECONDS = 60
BUSY_SWITCH_SECONDS = 2

def channel_cooldown(streak):
    # Short first recovery, back off on persistent failures; no parallel requests.
    return min(120, 30 * (2 ** min(2, max(0, streak-2))))

MAX_CIRCUIT_RECOVERY_PAUSES = 32
MAX_RECOVERY_WAIT_SECONDS = 180  # shared by the first pass and both retry passes
MAX_FINAL_RETRIES = 4
MAX_AMBIGUOUS_PROBES = 12  # bounded by remaining scan budget and persistent cooldown
BASE = "https://www.net.city.nagoya.jp/cgi-bin/sp/"
STATE = Path("seen.json")
FAILED_STATE = Path("failed_dates.json")
CHECKED_STATE = Path("checked_dates_run.json")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1",
    "Referer": BASE + "sps04001",
    "Origin": "https://www.net.city.nagoya.jp",
    "Accept-Language": "ja-JP,ja;q=0.9",
}
class Parser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inside = False
        self.months = set()
        self.select = None
        self.fields = {}
        self.text = []
        self.capture = False
        self.result_dates = set()
        self.result_sports = set()
        self.joken_values = set()
        self.next_control = False
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("input", "button", "a", "img") and "disabled" not in a and a.get("type") != "hidden":
            labels = [a.get(k) or "" for k in ("value", "alt", "title", "aria-label")]
            if "next" in (a.get("rel") or "").split() or any(NEXT_PAGE.search(v) for v in labels):
                self.next_control = True
        if tag == "form":
            self.inside = a.get("name") == "user"
        if tag == "input" and a.get("type", "").lower() == "hidden":
            if a.get("name") == "ymd" and a.get("value"):
                self.result_dates.add(re.sub(r"[-/]", "", a["value"]))
            if a.get("name") == "sy_cd" and a.get("value"):
                self.result_sports.add(a["value"])
        # Browser-normalized markup may associate controls with the form externally.
        if tag == "input" and a.get("name") == "joken" and a.get("type", "").lower() == "radio" and "disabled" not in a:
            self.joken_values.add(a.get("value", ""))
        if self.inside and tag == "input" and a.get("name"):
            if a.get("type") not in ("radio", "checkbox") or "checked" in a:
                self.fields[a["name"]] = a.get("value", "")
        if tag == "select":
            self.select = a.get("name")
        if tag == "option" and self.select == "month" and "disabled" not in a:
            value = a.get("value", "")
            if value.isdigit() and 1 <= int(value) <= 12:
                self.months.add(int(value))
        if self.inside and tag == "option" and self.select and self.select not in self.fields:
            self.fields[self.select] = a.get("value", "")
        if tag in ("script", "style"):
            self.capture = True
    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False
        if tag == "select":
            self.select = None
        if tag in ("script", "style"):
            self.capture = False
    def handle_data(self, data):
        value = " ".join(data.split())
        if value and not self.capture:
            self.text.append(unicodedata.normalize("NFKC", value))

def fetch(opener, path, fields=None):
    data = urllib.parse.urlencode(fields, encoding="shift_jis").encode("ascii") if fields else None
    req = urllib.request.Request(path if path == 'https://www.net.city.nagoya.jp/sporec/index.html' else BASE + path, data=data, headers=HEADERS)
    if path == "sps04002" and data is not None:
        global HTTP_SUBMIT_ATTEMPTS
        HTTP_SUBMIT_ATTEMPTS += 1
        print("MOBILE_HTTP_QUERY_SUBMIT_ATTEMPT", flush=True)
    with opener.open(req, timeout=8) as response:
        return response.read().decode("cp932", errors="strict")

NETWORK_ERRORS = (TimeoutError, urllib.error.URLError, http.client.HTTPException, ConnectionError, OSError, UnicodeError)

def network_detail(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP_{exc.code}"
    if isinstance(exc, urllib.error.URLError):
        return f"URL_{type(exc.reason).__name__}_ERRNO_{getattr(exc.reason, 'errno', None)}"
    return type(exc).__name__


def mobile_hold_seconds(exc):
    """Respect a server-requested pause across both clients of the mobile site."""
    code = getattr(exc, "code", None)
    if code not in (403, 429, 502, 503, 504):
        return 0
    from monitor_desktop import retry_after_seconds
    headers = getattr(exc, "headers", None) or {}
    value = getattr(exc, "retry_after", None) or headers.get("Retry-After") or headers.get("retry-after")
    seconds = retry_after_seconds(value)
    if code in (403, 429):
        return max(SCAN_BUDGET_SECONDS, seconds or 0)
    return SCAN_BUDGET_SECONDS if seconds is None else seconds


def fetch_initial_form(opener, jar, attempts=3):
    for attempt in range(attempts):
        try:
            page = Parser()
            page.feed(fetch(opener, "sps04001"))
            if "syumoku" not in page.fields:
                raise RuntimeError("Search form missing")
            return page
        except (*NETWORK_ERRORS, RuntimeError) as exc:
            print(f"Initial form attempt {attempt + 1}/{attempts} failed: {type(exc).__name__}", flush=True)
            if attempt == attempts - 1 or mobile_hold_seconds(exc):
                raise
            jar.clear()
            time.sleep(min(2 ** attempt, 4))

NEXT_PAGE = re.compile(r"次(?:の)?(?:ページ|[0-9０-９]+件|へ|＞|≫)")
COMPOUND = "空き施設がないか、空き照会可能期間外です"


def incomplete_results(page):
    """Never use a partial list to infer citywide absence or removals."""
    compact = "".join("".join(page.text).split())
    if getattr(page, "next_control", False) or NEXT_PAGE.search(compact):
        return True
    counts = re.findall(r"(?:全|合計|該当件数:?|検索結果件数:?)(\d+)件", compact)
    return any(int(n) != page.text.count("No.") for n in counts)


def single_scope_matches(page, day, whole):
    """Check explicit query labels and every visible row, even without hidden ymd."""
    header = "".join("".join(page.text).split()).split("No.", 1)[0]
    if "その翌日" in header:
        return False
    if "希望日:" in header:
        if "バドミントン全地域" not in header:
            return False
        dates = re.findall(r"希望日:(\d{1,2})月(\d{1,2})日", header)
        if not dates or any((int(m), int(d)) != (day.month, day.day) for m, d in dates):
            return False
    if whole is not None and "供用区分1:" in header:
        slots = re.findall(r"供用区分1:([^:]*?)供用区分2:", header)
        if not slots or any(x != ("全供用" if whole else "夜間") for x in slots):
            return False
    in_row = False
    for i, token in enumerate(page.text):
        if token == "No.":
            in_row = True
        if in_row and token in ("月日", "利用日", "希望日"):
            label = page.text[i+1] if i+1 < len(page.text) else ""
            if not re.fullmatch(rf"\s*0?{day.month}月\s*0?{day.day}日\s*", label):
                return False
    return True


def slot_active(day, hours, now):
    """Ongoing slots stay visible until their scheduled end in Japan."""
    local = now.astimezone(JST)
    today = local.date().isoformat()
    return day > today or (day == today and hours[-5:] > local.strftime("%H:%M"))


def identity_rows(page, pages, pairs, extract):
    """Match each pair form's hidden date against the visible slot for that day."""
    def norm(value):
        return "".join(unicodedata.normalize("NFKC", value).split())

    rows = []
    for day, html in pages.items():
        visible = {(norm(v["venue"]), norm(v["area"]), v["time"]) for v in pairs.get(day, [])}
        for row in extract(page, html, day):
            if row[0] != day:
                continue
            if day in pairs and (norm(row[5]), norm(row[6]), row[4]) not in visible:
                continue
            rows.append(row)
    return rows


def result_rows(lines):
    """Parse each complete row separately; never borrow labels from the next row."""
    indexes = [i for i, value in enumerate(lines) if value == "No."]
    rows = []
    for start, end in zip(indexes, indexes[1:] + [len(lines)]):
        section = lines[start:end]
        def after(label):
            try:
                return section[section.index(label) + 1]
            except (ValueError, IndexError):
                return ""
        venue, area, slot = after("施設"), after("地域"), after("供用区分")
        match = re.search(r"(\d{1,2}):(\d{2})\s*[-−ー~～〜–—]\s*(\d{1,2}):(\d{2})", slot)
        if not match or not venue or not area or venue in ("地域", "供用区分") or area in ("施設", "供用区分", "全地域"):
            raise ValueError("Incomplete result row")
        h, m, j, n = map(int, match.groups())
        if not (0 <= h < 24 and 0 <= j <= 24 and 0 <= m < 60 and 0 <= n < 60 and (j < 24 or n == 0) and h*60+m < j*60+n):
            raise ValueError("Invalid result time")
        rows.append((venue, area, h, m, j, n))
    return rows


def parse_results(lines, day):
    results = []
    for venue, area, h, m, j, n in result_rows(lines):
        if all_day_monitor(day) or (h*60+m <= 18*60 and j*60+n >= 21*60):
            results.append({"date": day.isoformat(), "area": area, "venue": venue,
                            "time": f"{h:02}:{m:02}-{j:02}:{n:02}"})
    return results


def single_first_dates(health, offered, now):
    """Reuse only the successful search scope, never the previous vacancies."""
    def recent(t):
        return type(t) is int and 0 <= now.timestamp()-t < 7200
    prior = health.get("single_first_since", {})
    selected = {d:t for d,t in prior.items() if d in offered and recent(t)} if isinstance(prior,dict) else {}
    t = health.get("timestamp")
    audit = health.get("slot_audit")
    if recent(t) and isinstance(audit,dict):
        for field in ("recovered","pair_recovered","desktop_recovered","queued_recovered"):
            for row in audit.get(field,[]) or []:
                if (isinstance(row,list) and len(row)==4 and isinstance(row[0],str)
                        and row[0] in offered and row in audit.get("listed",[])):
                    selected[row[0]] = t
    # Bound the extra single-date work, even on a very volatile day.
    return dict(sorted(selected.items(),key=lambda kv:(-kv[1],kv[0]))[:MAX_FINAL_RETRIES])


def pair_query_dates(days):
    """Pair only consecutive eligible dates within the same month."""
    remaining = set(days)
    pairs = []
    priority = {day: i for i, day in enumerate(days)}
    for day in sorted(remaining):
        if day not in remaining:
            continue
        remaining.remove(day)
        following = day + dt.timedelta(days=1)
        if following in remaining and following.month == day.month:
            remaining.remove(following)
            pairs.append((day, following))
        else:
            pairs.append((day,))
    return sorted(pairs, key=lambda group: min(priority[d] for d in group))


def parse_pair_results(page, first, second, *, whole):
    """Return dated rows only for an explicitly echoed two-day query.
    Missing dates require independent verification; compound empty is not proof.
    """
    if incomplete_results(page):
        raise ValueError("Partial pair listing requires independent dates")
    if second != first + dt.timedelta(days=1) or first.month != second.month:
        raise ValueError("Invalid date pair")
    compact = unicodedata.normalize("NFKC", "".join("".join(page.text).split()))
    slot = "全供用" if whole else "夜間"
    if "空き検索結果" not in compact or "サービス時間外エラー画面" in compact:
        raise ValueError("Pair result page missing or service closed")
    if page.result_sports - {"024"}:
        raise ValueError("Pair sport mismatch")
    if page.result_dates - {first.strftime("%Y%m%d"), second.strftime("%Y%m%d")}:
        raise ValueError("Pair hidden date mismatch")
    expected = rf"バドミントン全地域希望日:0?{first.month}月0?{first.day}日(?:とその翌日|及びその翌日)供用区分1:{slot}供用区分2:[−ー–—-]{{2}}"
    if not re.search(expected, compact):
        raise ValueError("Pair header does not echo both dates and requested slots")
    if not whole and (all_day_monitor(first) or all_day_monitor(second)):
        raise ValueError("Pair requires all-day query")
    indexes = [i for i, value in enumerate(page.text) if value == "No."]
    result = {}
    for start, end in zip(indexes, indexes[1:] + [len(page.text)]):
        section = page.text[start:end]
        try:
            label = unicodedata.normalize("NFKC", section[next(i for i,v in enumerate(section) if v in ("月日","利用日","希望日"))+1])
        except (ValueError, IndexError, StopIteration):
            raise ValueError("Missing row date")
        match = re.fullmatch(r"\s*(\d{1,2})月\s*(\d{1,2})日\s*", label)
        if not match:
            raise ValueError("Invalid row date")
        day = next((d for d in (first, second) if (d.month,d.day)==tuple(map(int,match.groups()))),None)
        if day is None:
            raise ValueError("Unexpected row date")
        result.setdefault(day.isoformat(), []).extend(parse_results(section, day))
    return result


def valid_results(page):
    """Never treat an unknown response as an empty search result."""
    text = " ".join(page.text)
    if "空き検索結果" not in text or "サービス時間外エラー画面" in text:
        return False
    return "No." in page.text or "空き施設がないか、空き照会可能期間外です" in text or bool(re.search(r"(?:該当|検索結果|空き施設)[^。\n]{0,35}0\s*件|0\s*件[^。\n]{0,35}(?:該当|検索結果|空き施設)", text)) or any(t in text for t in (
        "該当する施設はありません", "該当データはありません", "検索結果はありません",
        "該当するデータはありません", "該当する空きはありません",
        "該当する施設がありません", "該当するデータがありません",
    ))

def monitor_result_status(page, day=None, *, now=None, offered_months=(), whole=None):
    # Validate any explicit result identity before accepting even an ambiguous
    # response. The compound official message can span several HTML elements.
    if day is not None and page.result_dates and page.result_dates != {day.strftime("%Y%m%d")}:
        return "invalid"
    if page.result_sports and page.result_sports != {"024"}:
        return "invalid"
    compact="".join("".join(page.text).split())
    if "空き検索結果" not in compact or "サービス時間外エラー画面" in compact:
        return "invalid"
    if day is not None and not single_scope_matches(page, day, whole):
        return "invalid"
    if incomplete_results(page):
        return "incomplete"
    compound=COMPOUND
    if compound in compact:
        if "No." in page.text:
            return "invalid"
        # User policy: for a valid single-date result within the offered
        # inquiry window, report the compound message as no vacancy.
        if "希望日:" in compact and "バドミントン全地域" not in compact:
            return "invalid"
        if now is not None and day is not None and day in query_days(now) and day.month in offered_months:
            return "confirmed"
        return "ambiguous"
    # Only an explicit standalone range message is a range result. Never infer
    # closed/unpublished from the generic message or a desktop dash.
    if any("".join(t.split()).rstrip("。")=="空き照会可能期間外です" for t in page.text):
        return "invalid" if "No." in page.text else "outside_range"
    if not valid_results(page):
        return "invalid"
    try:
        result_rows(page.text)
    except ValueError:
        return "invalid"
    return "confirmed"


def read_progress(path):
    try:
        data = Path(path).read_text()
        result = json.loads(data)
        if not isinstance(result, dict):
            raise ValueError("not an object")
        return {k: v for k, v in result.items() if isinstance(k, str)
                and type(v) in (int, float) and 0 <= v <= time.time()}
    except (OSError, ValueError):
        return {}


def persist_scan(attempted, verified, failed, responded):
    Path("monitor_attempts_run.json").write_text(json.dumps(attempted))
    Path("monitor_responses_run.json").write_text(json.dumps(responded))
    FAILED_STATE.write_text(json.dumps(failed, ensure_ascii=False, indent=2) + "\n")
    CHECKED_STATE.write_text(json.dumps(sorted(verified), ensure_ascii=False, indent=2) + "\n")


def log_unverified(page, day, source):
    # Record only short visible text to diagnose changing empty-result formats.
    excerpt = " ".join(page.text)[:350]
    normalized = unicodedata.normalize("NFKC", "".join("".join(page.text).split()))
    print(f"Unverified {source} response for {day}: "
          f"result_marker={'空き検索結果' in normalized} "
          f"closed_marker={'サービス時間外エラー画面' in normalized} "
          f"compound_empty={'空き施設がないか、空き照会可能期間外です' in normalized} "
          f"row_marker={'No.' in page.text} "
          f"date_match={page.result_dates == {day.strftime('%Y%m%d')}} "
          f"sport_match={page.result_sports == {'024'}}", flush=True)

def coverage_gaps(dates, attempted, responded, verified, outside, partial):
    missing = {d.isoformat() for d in dates} - verified
    gaps = {}
    for k in sorted(missing):
        if k in outside:
            gaps[k] = "官网范围外"
        elif k in partial:
            gaps[k] = "结果不完整"
        elif k not in attempted:
            gaps[k] = "未执行"
        elif k not in responded:
            gaps[k] = "连接或页面异常"
        else:
            gaps[k] = "待复核"
    return gaps


STATUS_LABELS = {"HEALTHY": "🟢 正常", "PARTIAL": "🟡 部分异常", "CRITICAL": "🔴 严重异常"}


def scan_status(confirmed, planned, unavailable=0, delivered=True):
    """Classify the city date sweep independently of optional venue probes."""
    if not delivered or planned <= 0 or confirmed * 2 < planned:
        return "CRITICAL"
    if confirmed < planned or unavailable:
        return "PARTIAL"
    return "HEALTHY"


def scan_interval(health, now):
    prior = health.get("started_at")
    end = health.get("timestamp")
    if (type(prior) is int and type(end) is int and 0 < prior <= end <= now.timestamp()
            and dt.datetime.fromtimestamp(prior, JST).date() == now.date()):
        return int(now.timestamp()) - prior
    return None


def build_monthly_reports(monthly, found, new, removed, diagnostics, desktop_info,
                          now, available_end, elapsed, excluded_count,
                          unavailable_month_count, discord_user_id="", *,
                          gaps=None, interval=None, compound_dates=(), pending_removals=None,
                          desktop_zero_removals=(), start_interval=None, followups=(),
                          comparisons=(), gap_streaks=None, overdue_gaps=()):
    """Compact, month-exclusive Discord messages. No historical vacancy is
    promoted to a current result, and desktop evidence stays supplemental."""
    from monitor_desktop import TARGETS, RECHECK_AGE, monitored_slot, norm, _valid_cell
    priority = {'昭和区', '東区', '中区', '千種区', '熱田区'}
    def venue(v):
        area = v["area"].strip()
        return ("⭐️ " if area in priority else "") + f"{area} · {v['venue']}"
    def day_label(value):
        day = dt.date.fromisoformat(value)
        return f"{day:%m/%d}（星期{'一二三四五六日'[day.weekday()]}）" + (" ㊗️祝日" if is_holiday(day) else "")
    def hours_label(hours):
        return hours.replace("～","–").replace("〜","–").replace("-","–")

    # Always expose every month in the official query horizon, even if no
    # dates were confirmed or no vacancies were found in that month.
    monthly = dict(monthly)
    cursor = now.date().replace(day=1)
    while cursor <= available_end:
        monthly.setdefault(cursor.strftime("%Y-%m"), dict(planned=0, attempted=0, responded=0, confirmed=0))
        cursor = (cursor.replace(day=28)+dt.timedelta(days=4)).replace(day=1)
    total = {key:sum(row[key] for row in monthly.values())
             for key in ("planned","attempted","responded","confirmed")}
    listed = {(v["date"],norm(v["area"]),norm(v["venue"]),v["time"]) for v in found.values()}
    supplements = {}
    for probe in (desktop_info or {}).get("probes", [desktop_info] if desktop_info else []):
        name = probe.get("venue")
        if probe.get("state") != "EVIDENCE" or name not in TARGETS:
            continue
        for day,times in probe["dates"].items():
            if day[:7] not in monthly or day>available_end.isoformat():
                continue
            for hours,cell in times.items():
                key = (day,norm(TARGETS[name]),norm(name),hours)
                if (_valid_cell(cell) and cell["status"]=="AVAILABLE" and key not in listed
                        and monitored_slot(dt.date.fromisoformat(day),hours) and slot_active(day,hours,now)):
                    supplements[day,hours,name] = cell["count"]
    mobile_label = "手机空场" if supplements else "空场"
    overall = f"🏸 {mobile_label} {len(found)} 条｜新增 {len(new)} 条｜已消失 {len(removed)} 条"
    if supplements:
        overall += f"｜电脑另见 {len(supplements)} 条"
    status = scan_status(total["confirmed"], total["planned"], unavailable_month_count)
    pending_removals = pending_removals or {}
    if pending_removals:
        overall += f"｜消失待复核 {len(pending_removals)} 条"
    overall += "｜" + STATUS_LABELS[status]
    overdue = sum(now.timestamp()-v["at"] >= RECHECK_AGE for v in followups)
    if followups:
        overall += f"\n⚠️ 双端差异待复核 {len(followups)} 条"
        if overdue:
            overall += f"｜已满 30 分钟 {overdue} 条"
    repeat = sum(n>=2 for n in (gap_streaks or {}).values())
    if repeat or overdue_gaps:
        overall += f"\n⏱ 连续未确认 {repeat} 天｜距上次确认满 30 分钟 {len(overdue_gaps)} 天"
    if start_interval is not None and start_interval >= 1200:
        overall += f"\n⚠️ 两轮扫描启动相隔 {start_interval//60}分{start_interval%60:02d}秒"
    if unavailable_month_count:
        overall += f"\n⚠️ 官网月份选项未提供 {unavailable_month_count} 天，未计入查询范围"
    if total["confirmed"] < total["planned"]:
        overall += f"\n⚠️ 确认 {total['confirmed']}/{total['planned']} 天，未确认日期不能判定无场"
    mention = f"<@{discord_user_id}> " if discord_user_id.isdigit() else ""
    reports = []
    for month, coverage in sorted(monthly.items()):
        slots = {k:v for k,v in found.items() if v["date"][:7] == month}
        new_count = len(set(slots) & set(new))
        removed_count = sum(v["date"][:7] == month for v in removed.values())
        reasons = [v for day,v in diagnostics.items() if day[:7] == month]
        outside = sum(v["reason"]=="outside_range" for v in reasons)
        ambiguous = coverage["responded"]-coverage["confirmed"]-outside
        transport = coverage["attempted"]-coverage["responded"]
        deferred = coverage["planned"]-coverage["attempted"]
        cache = sum(v["source"]=="desktop_cache" for v in reasons)
        current = sum(v["source"]=="desktop_current" for v in reasons)
        summary = (f"执行 **{coverage['attempted']}/{coverage['planned']}**｜响应 {coverage['responded']}"
                   f"｜确认 {coverage['confirmed']}\n空场记录 **{len(slots)}**｜🆕 {new_count}｜已不显示 {removed_count}")
        from monitor_evidence import NAMES
        from collections import Counter
        reason_counts = Counter(v["reason"] for v in reasons)
        unresolved = {k: n for k, n in reason_counts.items()
                      if k not in ("confirmed_matching", "confirmed_empty", "compound_empty", "outside_range", "transport")}
        warnings = ["全区待确认 "+str(ambiguous) if ambiguous else "",
                    "范围外 "+str(outside) if outside else "",
                    "连接异常 "+str(transport) if transport else "",
                    "未执行 "+str(deferred) if deferred else ""]
        if any(warnings):
            summary += "\n⚠️ "+"｜".join(w for w in warnings if w)
        if unresolved:
            summary += "\n🔎 " + "｜".join(f"{NAMES.get(k,k)} {n}天" for k,n in sorted(unresolved.items()))
        discrepancies = [v for v in followups if v["date"][:7] == month]
        extra = [(d,s,n,c) for (d,s,n),c in sorted(supplements.items()) if d[:7]==month]
        if discrepancies:
            summary += f"\n⚠️ 双端差异待复核 {len(discrepancies)} 条"
        if current or cache:
            summary += f"\n🖥️ 单场馆佐证 {current}天｜近期缓存 {cache}天（非全区确认）"

        # One date/time header with grouped full venue names; no cross-month
        # continuation. Split within a month only when a Discord page is full.
        groups = {}
        for k,v in sorted(slots.items(), key=lambda item: (
                item[1]["date"],item[1]["time"],item[1]["area"],item[1]["venue"])):
            label = ("🆕 " if k in new else "• ") + venue(v)
            groups.setdefault((v["date"],v["time"]),[]).append(label)
        blocks = []
        for (day,hours), venues in groups.items():
            heading = f"**{day_label(day)}｜{hours_label(hours)}**"
            line = ""
            for name in venues:
                combined = line+"\n"+name if line else name
                if line and len(combined)>650:
                    blocks.append(heading+"\n"+line)
                    line = name
                else:
                    line = combined
            if line:
                blocks.append(heading+"\n"+line)
        if not slots:
            if not coverage["confirmed"]:
                blocks.append("手机全区本月没有已确认结果，以下为单馆实测。" if extra
                              else "本月没有已确认结果，不能判断是否有空场。")
            elif any(v["date"][:7] == month for v in pending_removals.values()) or discrepancies or extra:
                blocks.append("手机版本轮未列出匹配空场，以下记录待复核。")
            else:
                blocks.append("已确认日期暂无匹配空场。"+("其余日期待确认。" if coverage["confirmed"]<coverage["planned"] else ""))

        # Preserve independently verified positive desktop observations, but
        # never mix them with confirmed mobile results or count them twice.
        for day,hours,name,count in extra:
            label = venue({"area":TARGETS[name],"venue":name})
            blocks.append(f"🖥️ **电脑版独立空场（非全区确认）**\n"
                          f"**{day_label(day)} · {hours_label(hours)}**\n"
                          f"{label} · {count}面")

        print("DISCORD_MONTH_DIAGNOSTICS", month, summary, flush=True)
        year, m = month.split("-")
        description = (f"空场 {len(slots)} 条 · 新增 {new_count} 条"
                       f" · 确认 {coverage['confirmed']}/{coverage['planned']} 天")
        if extra:
            description = "手机"+description+f" · 电脑另见 {len(extra)} 条"
        combined_count = sum(day[:7] == month for day in compound_dates)
        if combined_count:
            description += f"\n含官网「无场或范围外」合并提示 {combined_count} 天"
        by_reason = {}
        for day, reason in sorted((gaps or {}).items()):
            if day[:7] == month:
                by_reason.setdefault(reason, []).append(day[-2:])
        for reason, days in by_reason.items():
            description += f"\n⚠️ {reason} · {'、'.join(days)} 日"
        if coverage["confirmed"] < coverage["planned"] and not by_reason:
            description += "\n⚠️ 部分日期待确认"
        for v in sorted(discrepancies,key=lambda r:r["at"]):
            minutes = int((now.timestamp()-v["at"])//60)
            label = "🔶 优先复核" if now.timestamp()-v["at"]>=RECHECK_AGE else "🔎 待复核"
            present = (v["date"],norm(TARGETS[v["venue"]]),norm(v["venue"]),v["time"]) in listed
            description += (f"\n{label} · {v['date'][5:]} {hours_label(v['time'])} {v['venue']}"
                            f" · 双端差异已等待 {minutes} 分钟"+comparison_label(v, comparisons, now, listed=present))
        for v in sorted(pending_removals.values(), key=lambda r: (r["date"],r["time"],r["venue"])):
            if v["date"][:7] == month:
                blocks.append(f"🔎 消失待复核 · {v['date'][5:]} {hours_label(v['time'])} · {venue(v)}")
        for key,v in sorted(removed.items(), key=lambda item: (item[1]["date"],item[1]["time"],item[1]["venue"])):
            if v["date"][:7] == month:
                source = "（电脑版确认 0 面）" if key in desktop_zero_removals else ""
                blocks.append(f"已消失 · {v['date'][5:]} {hours_label(v['time'])} · {venue(v)}{source}")
        if coverage["planned"] == 0 and unavailable_month_count:
            blocks = ["官网未提供该月查询选项。"]
        description += "\n\n" + "\n\n".join(blocks)
        reports.append({
            "content": mention+overall if not reports else "",
            "embeds":[{"title":f"{year}年{int(m)}月","description":description}],
            "allowed_mentions":{"users":[discord_user_id]} if not reports and discord_user_id.isdigit() else {"parse":[]},
        })
    if not reports:
        return []
    # One embed with all month headings avoids client rendering differences
    # and Discord grouping embeds that share the same URL.
    embeds = [e for report in reports for e in report["embeds"]]
    full_report = "\n\n━━━━━━━━━━━━\n\n".join("## "+e["title"]+"\n"+e["description"] for e in embeds)
    combined = {**reports[0]}
    description = full_report
    if len(description.encode("utf-16-le"))//2 > 4096:
        combined["_full_report"] = full_report
        description = "\n\n".join(
            f"**🏸 {month[:4]}年{int(month[5:])}月**\n执行 {coverage['attempted']}/{coverage['planned']}天｜确认 {coverage['confirmed']}天"
            f"｜{mobile_label}记录 {sum(v['date'][:7]==month for v in found.values())}条"
            + (f"｜电脑另见 {sum(d[:7]==month for d,_,_ in supplements)} 条" if supplements else "")
            for month,coverage in sorted(monthly.items()))
        combined["content"] += "\n完整分月空场见本消息附件。"
    combined["embeds"] = [{"title":"名古屋羽毛球空场｜全部月份","description":description,
                           "color":0xE74C3C if status == "CRITICAL" else 0xE6A23C if status == "PARTIAL" or pending_removals or followups else 0x2ECC71,
                           "footer":{"text":f"更新 {now:%m/%d %H:%M} JST · ⭐️重点区域 · 空场报告"}}]
    combined["embeds"][0]["footer"]["text"] += f" · 查询 {total['attempted']}/{total['planned']}天 · 确认 {total['confirmed']}天 · 待确认 {max(0,total['planned']-total['confirmed'])}天 · {elapsed//60}分{elapsed%60:02d}秒"
    footer = combined["embeds"][0]["footer"]
    if start_interval is not None:
        footer["text"] += f" · 启动间隔 {start_interval//60}分{start_interval%60:02d}秒"
    elif interval is not None:
        footer["text"] += f" · 距上轮 {interval//60}分{interval%60:02d}秒"
    if compound_dates:
        footer["text"] += f" · 含官网「无场或范围外」合并提示 {len(compound_dates)} 天"
    if excluded_count:
        footer["text"] += f" · 休止期排除 {excluded_count} 天"
    print("DISCORD_MONTH_SECTIONS", ",".join(sorted(monthly)), "embeds=1", flush=True)
    return [combined]


def main(*, snapshot_only=False):
    global HTTP_SUBMIT_ATTEMPTS
    HTTP_SUBMIT_ATTEMPTS = 0
    browser_fallback.SUBMIT_ATTEMPTS = 0
    started = time.monotonic()
    now = dt.datetime.now(JST)
    deadline = started + SCAN_BUDGET_SECONDS
    def budget_left(seconds=0):
        return time.monotonic() + seconds < deadline
    if year_end_closed(now.date()):
        print("Scheduled year-end closure (JST); skipping official site.")
        if not snapshot_only and 8 <= now.hour < 24 and os.environ.get("DISCORD_WEBHOOK_URL") and notice_due(now):
            if not send_discord("🏸 官网年末年初休止（12/29–1/3），本轮跳过查询。", "scheduled closure"):
                raise RuntimeError("Discord closure report delivery failed")
            acknowledge_notice(now)
        return
    if not (8 <= now.hour < 24):
        print("Outside monitoring hours (JST).")
        return
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    browser_session = None
    first = None
    # Recent health is a scheduling hint only, never vacancy evidence.
    try:
        health = json.loads(Path("monitor_channel_health.json").read_text())
        age = time.time() - health.get("timestamp", 0)
        prefer_initial_browser = (0 <= age <= 1800
            and (health.get("http_errors", 0) >= 2
                 or (health.get("submit_attempts", {}).get("http", 0) == 0
                     and health.get("submit_attempts", {}).get("browser", 0) >= 20))
            and health.get("browser_recovered", 0) >= 5
            and health.get("browser_errors", 0) * 5 <= health.get("browser_recovered", 0)
            and (health.get("browser_errors", 0) < health.get("http_errors", 0)
                 or health.get("submit_attempts", {}).get("http", 0) == 0)
            and health.get("confirmed") == health.get("planned"))
    except (OSError, ValueError, TypeError, AttributeError):
        health = {}
        prefer_initial_browser = False
    prior_hold = health.get("mobile_pause_until")
    if type(prior_hold) is int and time.time() < prior_hold:
        print("::warning::MONITOR_STATUS CRITICAL mobile service hold until", prior_hold, flush=True)
        if not snapshot_only:
            send_discord("🔴 官网要求暂缓查询，保留历史记录。等待期结束后优先补查。", "service hold")
        raise RuntimeError("Mobile service pause still in effect")
    initial_hold = 0
    if prefer_initial_browser:
        try:
            browser_session = BrowserSession()
            candidate = Parser()
            candidate.feed(browser_session.initial_form(min(deadline, time.monotonic()+BROWSER_QUERY_SECONDS)))
            if "syumoku" not in candidate.fields or not candidate.months:
                raise RuntimeError("Browser search form missing")
            first = candidate
            print("CHANNEL_HEALTH_BROWSER_FIRST", flush=True)
        except Exception as exc:
            initial_hold = mobile_hold_seconds(exc)
            print("CHANNEL_HEALTH_BROWSER_FALLBACK", type(exc).__name__, flush=True)
            if browser_session is not None:
                browser_session.close()
            browser_session = None
    try:
        if initial_hold:
            raise RuntimeError("Mobile entry paused by service")
        if first is None:
            first = fetch_initial_form(opener, jar, attempts=2)
    except (*NETWORK_ERRORS, RuntimeError) as exc:
        print("HTTP entry unavailable:", network_detail(exc), flush=True)
        try:
            if initial_hold or mobile_hold_seconds(exc):
                raise RuntimeError("Mobile entry paused by service")
            browser_session = BrowserSession()
            first = Parser()
            first.feed(browser_session.initial_form(min(deadline, time.monotonic()+BROWSER_QUERY_SECONDS)))
            if "syumoku" not in first.fields:
                raise RuntimeError("Browser search form missing")
        except Exception as browser_error:
            if browser_session is not None:
                browser_session.close()
            if not snapshot_only:
                send_discord("🔴 严重异常｜官网查询入口连接失败，本轮未查询。历史记录保留，下轮自动恢复。", "entry failure")
                print("::error::MONITOR_STATUS CRITICAL entry unavailable", flush=True)
            raise RuntimeError("Both public search entry channels unavailable") from browser_error

    previous = json.loads(STATE.read_text()) if STATE.exists() else {}
    found = {}
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    discord_user_id = os.environ.get("DISCORD_USER_ID", "").strip()
    updates = RoundUpdates(send_discord, discord_user_id) if webhook and not snapshot_only else None

    def accept_rows(rows):
        observed = dt.datetime.now(JST)
        additions = {}
        for row in rows:
            key = "|".join(row[k] for k in ("date","area","venue","time"))
            if key not in previous and key not in found and slot_active(row["date"],row["time"],observed):
                additions[key] = row
            found[key] = row
        if additions and updates:
            updates.add(additions)
    http_errors = browser_recovered = refresh_errors = browser_errors = 0
    direct_refreshes = 0
    http_streak = browser_streak = 0
    # A deliberately selected browser is not evidence of an HTTP failure.
    browser_first_healthy = prefer_initial_browser and browser_session is not None and first is not None
    http_until = time.monotonic()+CHANNEL_COOLDOWN_SECONDS if browser_session and not browser_first_healthy else 0
    browser_until = 0
    http_ready = browser_session is None
    verified_dates, responded, ambiguous = set(), {}, set()
    outside_range, mobile_open, wide_attempted = set(), {}, {}
    from monitor_evidence import read_state as read_evidence, wide_due
    old_evidence = read_evidence()
    identity_html = {}
    pair_slots = {}
    supplemental_html = {}
    supplemental_slots = {}
    partial = set()
    compound_dates = set()
    fields = dict(first.fields)
    try:
        old_failed = json.loads(FAILED_STATE.read_text()) if FAILED_STATE.exists() else []
    except (ValueError, OSError):
        old_failed = []
    priority = set(old_failed) if isinstance(old_failed, list) else set()
    # Dates skipped by the time budget have no attempted timestamp. Persist
    # them separately so they cannot be lost or inflate attempted coverage.
    deferred_first = health.get("deferred_dates")
    deferred_first = {k for k in deferred_first if isinstance(k,str)} if isinstance(deferred_first,list) else set()
    for field in ("deferred_dates", "retry_dates", "pending_removal_dates"):
        if isinstance(health.get(field), list):
            priority.update(k for k in health[field] if isinstance(k, str))
    from monitor_desktop import (TARGETS, FOCUS_AREAS, RECHECK_AGE, live_calendars, comparison_queue,
                                 run as desktop_probe, norm,
                                 probe_summary, service_pause_until, load_state as load_desktop_state)
    offered_days = {d.isoformat() for d in query_days(now) if d.month in first.months}
    single_first = single_first_dates(health, offered_days, now)
    priority.update(single_first)
    print("SINGLE_FIRST_AFTER_RECOVERY",sorted(single_first),flush=True)
    followups = comparison_queue(health.get("comparison_queue", []), offered_days, now)
    comparison_days = {row["date"] for row in followups}
    priority.update(comparison_days)
    # Widen the existing single-date request for unresolved comparisons.
    # parse_results still enforces the requested hours for the actual date.
    wide_singles = set(single_first) | comparison_days
    attempts = read_progress("monitor_date_progress.json")
    successes = read_progress("monitor_date_success.json")
    responses = read_progress("monitor_date_response.json")
    for day, stamp in successes.items():
        responses[day] = max(responses.get(day, 0), stamp)
    dates = coverage_plan(now, first.months, attempts, successes, priority)
    horizon = len(dates)
    if not dates:
        if browser_session is not None:
            browser_session.close()
        if not snapshot_only:
            send_discord("🔴 严重异常｜官网日期选项无法确认，本轮没有执行查询。历史记录保留。", "no dates")
            print("::error::MONITOR_STATUS CRITICAL no supported dates", flush=True)
        raise RuntimeError("No supported dates in official month selector")
    available_end = max(d for d in query_days(now) if d.month in first.months)
    print(f"Full-range date plan: {now.date()} through {available_end}; {horizon} dates, every run", flush=True)
    print(f"Monthly release policy end: {query_end(now)}; official months: {sorted(first.months)}; queryable through: {available_end}", flush=True)

    attempted = {}
    pending = []
    probes = 0
    alternate_confirmed = 0
    circuits_stopped = False
    circuit_pauses = 0
    circuit_wait_seconds = 0
    desktop_enabled = not snapshot_only and os.environ.get('PUBLIC_DESKTOP_MONITOR') == 'YES'
    desktop_info = None
    desktop_date_enabled = desktop_enabled and os.environ.get('PUBLIC_DESKTOP_DATE') == 'YES'
    desktop_date_session = None
    desktop_date_until = 0 if desktop_date_enabled else float('inf')
    desktop_date_streak = 0

    def requested(day, all_day=False):
        whole = all_day or all_day_monitor(day)
        return dict(fields, month=day.strftime("%m"), day=day.strftime("%d"),
                    syumoku="024", joken="1", kyoyo1="07" if whole else "05",
                    kyoyo2="00", chiiki="20", button="照会", syumokunm="バドミントン",
                    chiikinm="全地域", kyoyo1nm="全供用" if whole else "夜間", kyoyo2nm="−−")

    def parse(html, day, all_day=False):
        candidate = Parser()
        candidate.feed(html)
        status = monitor_result_status(candidate, day, now=now, offered_months=first.months, whole=all_day or all_day_monitor(day))
        if status == "invalid":
            log_unverified(candidate, day, "public")
            raise RuntimeError("Unverified results page")
        return status, candidate, html

    def refresh_http(day):
        nonlocal fields, http_ready, refresh_errors, direct_refreshes
        if http_ready:
            return
        jar.clear()
        try:
            # The static home page sometimes fails independently. After
            # one failed refresh, load the same public form as at startup
            # without making the home page mandatory on each half-open probe.
            if not refresh_errors and not mobile_503:
                print("HTTP_HOME_REENTRY",day,flush=True)
                fetch(opener, "https://www.net.city.nagoya.jp/sporec/index.html")
            else:
                direct_refreshes += 1
                print("HTTP_DIRECT_FORM_RECOVERY",day,flush=True)
            fresh = fetch_initial_form(opener, jar, attempts=1)
        except (*NETWORK_ERRORS, RuntimeError):
            refresh_errors += 1
            raise
        if day.month not in fresh.months:
            raise RuntimeError("Month no longer offered")
        fields = dict(fresh.fields)
        http_ready = True

    def recovery_browser():
        # A new session must not restart a failing home-first loop. The
        # existing search_page guard can still use the official menu if needed.
        home_first = bool(http_errors and not browser_errors and not refresh_errors and not mobile_503)
        print("BROWSER_RECOVERY_ENTRY","home" if home_first else "form",flush=True)
        return BrowserSession(home_first=home_first)

    pacer = MobilePacer()
    mobile_503 = 0
    mobile_timeouts = 0
    server_pauses = 0
    mobile_pause_until = 0
    def backoff(client, streak, exc):
        nonlocal http_until, browser_until, mobile_503, mobile_timeouts, server_pauses, mobile_pause_until
        code = getattr(exc, "code", None)
        mobile_503 += int(code == 503)
        mobile_timeouts += int(isinstance(getattr(exc,"reason",exc),(TimeoutError,browser_fallback.BrowserTimeout)))
        hold = mobile_hold_seconds(exc)
        if hold:
            server_pauses += 1
            mobile_pause_until = max(mobile_pause_until, ceil(time.time()+hold))
            until = time.monotonic() + hold
            http_until = max(http_until, until)
            browser_until = max(browser_until, until)
            print("MOBILE_SERVICE_PAUSE", code, hold, flush=True)
        elif code in (502,503,504):
            # Both clients use the same origin. Apply a short shared pause
            # before switching clients, within the original wait allowance.
            until = time.monotonic()+BUSY_SWITCH_SECONDS
            http_until = max(http_until,until)
            browser_until = max(browser_until,until)
        if streak >= 2 or code in (502, 503, 504):
            until = time.monotonic() + channel_cooldown(streak)
            if client == "http":
                http_until = max(http_until, until)
            else:
                browser_until = max(browser_until, until)
            print("MOBILE_CHANNEL_COOLDOWN", client, channel_cooldown(streak), flush=True)
        return not hold and code in (502,503,504)

    def query(day, *, all_day=False, night_recheck=False):
        nonlocal fields, http_ready, http_errors, refresh_errors, http_streak, http_until
        nonlocal browser_session, browser_recovered, browser_streak, browser_until, browser_errors
        nonlocal desktop_date_session, desktop_date_until, desktop_date_streak
        # The fallback that recovered a missing row searched all slots.
        # parse_results still applies normal workday and holiday hours.
        all_day = not night_recheck and (all_day or day.isoformat() in wide_singles)
        prefer_browser = browser_session is not None and browser_streak == 0 and time.monotonic() >= browser_until and budget_left(BROWSER_QUERY_SECONDS)
        if not prefer_browser and time.monotonic() >= http_until and budget_left(20):
            try:
                refresh_http(day)
                if not pacer.ready(deadline, 10):
                    return None
                attempted[day.isoformat()] = int(time.time())
                result = parse(fetch(opener, "sps04002", requested(day, all_day)), day, all_day)
                http_streak = 0
                http_until = 0
                return result
            except (*NETWORK_ERRORS, RuntimeError) as exc:
                http_errors += 1
                http_streak += 1
                http_ready = False
                busy = backoff("http", http_streak, exc)
                print(f"HTTP query failed for {day}: {network_detail(exc)}", flush=True)
                if busy and 0 < browser_until-time.monotonic() <= BUSY_SWITCH_SECONDS:
                    # Keep this date on the fallback path, charging the same
                    # budget as the outer loop. Never wait out a long hold here.
                    if not wait_for_retry(day,20):
                        return None
        if time.monotonic() >= browser_until and budget_left(BROWSER_QUERY_SECONDS):
            try:
                if desktop_date_session is not None:
                    desktop_date_session.close()
                    desktop_date_session = None
                if browser_session is None:
                    browser_session = recovery_browser()
                if not pacer.ready(deadline, BROWSER_QUERY_SECONDS):
                    return None
                attempted[day.isoformat()] = int(time.time())
                html = browser_session.query(day, requested(day, all_day),
                            deadline=min(deadline, time.monotonic()+BROWSER_QUERY_SECONDS))
                result = parse(html, day, all_day)
                browser_streak = 0
                browser_until = 0
                browser_recovered += 1
                return result
            except Exception as exc:
                browser_errors += 1
                browser_streak += 1
                backoff("browser", browser_streak, exc)
                print(f"Browser recovery failed for {day}: {type(exc).__name__}: {str(exc).splitlines()[0][:180] if str(exc) else ''}", flush=True)
                if browser_session is not None:
                    browser_session.close()
                    browser_session = None
        if desktop_date_enabled and time.monotonic() >= desktop_date_until and budget_left(30):
            try:
                if browser_session is not None:
                    browser_session.close()
                    browser_session = None
                if desktop_date_session is None:
                    from desktop_date import DesktopDateSession
                    desktop_date_session = DesktopDateSession()
                attempted[day.isoformat()] = int(time.time())
                rows = desktop_date_session.query(day, all_day or all_day_monitor(day), min(deadline,time.monotonic()+25))
                candidate = Parser()
                candidate.text = rows
                desktop_date_streak = 0
                desktop_date_until = 0
                print('DESKTOP_DATE_CONFIRMED',day,len(rows)//7,flush=True)
                return 'confirmed',candidate,''
            except Exception as exc:
                desktop_date_streak += 1
                desktop_date_until = time.monotonic()+channel_cooldown(desktop_date_streak+1)
                print('DESKTOP_DATE_FAILED',day,type(exc).__name__,str(exc).splitlines()[0][:160] if str(exc) else '',flush=True)
                if desktop_date_session is not None:
                    desktop_date_session.close()
                    desktop_date_session = None
        return None

    broad_confirmed = set()
    pair_missing = {}
    pair_missing_checks = []
    def record(day, result, *, wide=False):
        key = day.isoformat()
        if result is None:
            return False
        status, page, html = result
        responded[key] = attempted[key]
        if status == "incomplete":
            partial.add(key)
            outside_range.discard(key)
            ambiguous.discard(key)
            print("PARTIAL_RESULT_RETAIN_PRIOR", key, flush=True)
            return False
        partial.discard(key)
        if status == "ambiguous":
            ambiguous.add(key)
            outside_range.discard(key)
            print(f"Unconfirmed result for {day}: ambiguous; retaining prior evidence; result_date_match={page.result_dates == {day.strftime('%Y%m%d')}} sport_match={page.result_sports == {'024'}}", flush=True)
            return False
        if status == "outside_range":
            outside_range.add(key)
            ambiguous.discard(key)
            print(f"Unconfirmed result for {day}: explicit outside query range; retaining prior evidence", flush=True)
            return False
        ambiguous.discard(key)
        outside_range.discard(key)
        rows = parse_results(page.text, day)
        if COMPOUND in "".join("".join(page.text).split()):
            compound_dates.add(key)
        accept_rows(rows)
        verified_dates.add(key)
        if wide or key in wide_singles:
            broad_confirmed.add(key)
        if html and os.environ.get("PUBLIC_VACANCY_EXPORT") == "YES":
            if key in identity_html:
                # A recheck must not replace the primary page. Keep each
                # supplemental form tied to the visible rows of its own page.
                supplemental_html[key] = html
                supplemental_slots[key] = rows
            else:
                identity_html[key] = html
        if key in pair_missing:
            context = pair_missing.pop(key)
            check = {"date": key, **context,
                     "matching_slots": len(rows), "raw_rows": page.text.count("No."),
                     "compound_empty": "空き施設がないか、空き照会可能期間外です" in "".join("".join(page.text).split())}
            pair_missing_checks.append(check)
            print("PAIR_MISSING_SINGLE_CHECK", json.dumps(check, ensure_ascii=False), flush=True)
        print(day, "matching slots:", len(rows), flush=True)
        return True

    # Enable only when the live form advertises exactly one alternative to
    # the established single-day value. Require the echoed pair header before
    # accepting any rows; never confirm a missing date from a pair response.
    alternatives = first.joken_values - {"1", ""}
    pair_value = next(iter(alternatives)) if "1" in first.joken_values and len(alternatives)==1 else None
    pair_enabled = os.environ.get("MONITOR_PAIR_QUERY", "YES") == "YES" and pair_value is not None
    groups = pair_query_dates(dates)
    history = {}
    # Historical efficiency changes scheduling only, not confirmation.
    try:
        history = json.loads(Path("monitor_channel_health.json").read_text()).get("pair_efficiency", {})
        if not isinstance(history, dict):
            history = {}
        def pair_gain(item):
            if not 0 <= time.time() - item.get("timestamp", 0) <= 86400:
                return 1
            samples = item.get("samples", [item.get("confirmed_days", 1)])
            if not isinstance(samples, list) or not samples or any(v not in (0, 1, 2) for v in samples):
                return 1
            return sum({2: 4, 1: 0, 0: -2}[v] for v in samples) / len(samples)
        def pair_rank(group):
            if len(group) != 2:
                return 1
            item = history.get(group[0].isoformat() + "/" + group[1].isoformat(), {})
            gain = pair_gain(item)
            return 0 if gain > 1 else (2 if gain < 0 else 1)
        # Maximum expected savings over non-overlapping adjacent pairs.
        # Unknown pairs are exploratory; known one-day pairs save no request.
        ordered = sorted(set(dates))
        best = [(0, []) for _ in range(len(ordered)+2)]
        for i in range(len(ordered)-1, -1, -1):
            day = ordered[i]
            score, tail = best[i+1]
            best[i] = (score, [(day,)] + tail)
            if i+1 < len(ordered):
                other = ordered[i+1]
                if other == day + dt.timedelta(days=1) and other.month == day.month:
                    item = history.get(day.isoformat()+"/"+other.isoformat(), {})
                    gain = pair_gain(item)
                    score, tail = best[i+2]
                    # On equal expected savings prefer independent singles;
                    # a historically one-day pair adds no coverage advantage.
                    if score+gain > best[i][0]:
                        best[i] = (score+gain, [(day, other)] + tail)
        priority_order = {day: i for i, day in enumerate(dates)}
        groups = sorted(best[0][1], key=lambda g: (pair_rank(g), min(priority_order[d] for d in g)))
        print("PAIR_DYNAMIC_GROUPS", sum(len(g)==2 for g in groups), flush=True)
        print("PAIR_HISTORY_PRIORITY", sum(pair_rank(g)==0 for g in groups), flush=True)
    except (OSError, ValueError, TypeError, AttributeError):
        groups = pair_query_dates(dates)
    pair_map = {group[0]:group[1] for group in groups if len(group)==2} if pair_enabled else {}
    # Record pair efficiency only; never reuse historical vacancy results.
    eligible_keys = {d.isoformat()+"/"+(d+dt.timedelta(days=1)).isoformat() for d in dates if d+dt.timedelta(days=1) in dates and d.month == (d+dt.timedelta(days=1)).month}
    pair_efficiency = {k:v for k,v in history.items() if k in eligible_keys and isinstance(v, dict) and isinstance(v.get("timestamp"), (int, float)) and 0 <= time.time()-v["timestamp"] <= 86400} if isinstance(history, dict) else {}
    pair_attempts = pair_confirmed = pair_failures = 0
    pair_browser_attempts = 0
    pair_unproductive = 0
    pair_resume_at = 0
    print("PAIR_QUERY_ENABLED", pair_enabled, "eligible_pairs",len(pair_map),
          "live_joken_options", sorted(first.joken_values), flush=True)

    # Today's availability must not be displaced by historical gap priority.
    scan_order = ([group[0] for group in groups] + [group[1] for group in groups if len(group)==2]) if pair_enabled else list(dates)
    # A missing follower must not return to the back of the queue if its
    # paired result is partial again. Query both independently this round.
    planned_keys = {d.isoformat() for d in dates}
    repeated, aging = urgent_dates(health, successes, planned_keys, now)
    priority.update(repeated)
    urgent = {d for d in dates if d.isoformat() in priority}
    pair_map = {a:b for a,b in pair_map.items() if a not in urgent and b not in urgent}
    overdue_days = {v["date"] for v in followups if now.timestamp()-v["at"] >= RECHECK_AGE}
    # Move an aging pair together, without losing its second day to a redundant single.
    leads = {b:a for a,b in pair_map.items()}
    def order(day):
        d=leads.get(day,day)
        keys=[d.isoformat()]
        if d in pair_map:
            keys.append(pair_map[d].isoformat())
        key=d.isoformat()
        age_priority=any(k in aging for k in keys)
        stamp=min(successes.get(k,0) for k in keys)
        return (day != now.date(),key not in overdue_days,key not in repeated,
                key not in deferred_first,d not in urgent,not age_priority,
                stamp if d in urgent or age_priority else 0,day in leads)
    scan_order.sort(key=order)
    print("PRIORITY_RECOVERY",len(repeated),"repeated",len(aging),"aging",flush=True)
    print("FAILED_DATE_PRIORITY", sorted(d.isoformat() for d in urgent), flush=True)
    deferred_pair_singles = []
    deferred_pair_pause = set()
    # Move one existing check forward after an entry outage or while an
    # unresolved slot is still missing. Never add a second end-of-scan probe.
    service = health.get("desktop_service") or {}
    last_scan = health.get("timestamp")
    recent = desktop_enabled and type(last_scan) is int and 0 <= now.timestamp()-last_scan <= 1800
    recovering = (recent and isinstance(service,dict) and not service.get("calendars")
                  and (service.get("entry_503") or service.get("entry_timeouts") or service.get("paused")))
    followup_days = set(comparison_days)
    if isinstance(health.get("pending_removal_dates"), list):
        followup_days.update(d for d in health["pending_removal_dates"] if isinstance(d,str))
    try_early = recovering or (recent and bool(followup_days & offered_days))
    rotate_early = recent and health.get("scan_status") == "HEALTHY"
    early_attempt = False
    early_reason = None
    planned_days = planned_keys
    def desktop_priorities(missing_rows):
        def mapped(row):
            return TARGETS.get(norm(row["venue"])) == norm(row["area"])
        ranks = {(norm(v["venue"]),v["date"]):1 for k,v in found.items() if k not in previous and mapped(v)}
        ranks.update({(norm(v["venue"]),v["date"]):0 for k,v in missing_rows.items() if k not in found and mapped(v)})
        for v in followups:
            key = norm(v["venue"]),v["date"]
            age = now.timestamp()-v["at"]
            rank = -int(age//60) if age >= RECHECK_AGE else 0
            ranks[key] = min(ranks.get(key,0),rank)
        return ranks

    wait_stop = None
    def wait_for_retry(day, reserve, *, allow_pause=True):
        """Use one wait allowance across every pass, never shorten a cooldown."""
        nonlocal circuit_pauses, circuit_wait_seconds, wait_stop
        earliest = min(http_until, browser_until, desktop_date_until)
        pause = earliest - time.monotonic()
        if pause <= 0:
            return True
        if not allow_pause:
            return False
        charge = ceil(pause + 0.05)
        if circuit_pauses >= MAX_CIRCUIT_RECOVERY_PAUSES or circuit_wait_seconds + charge > MAX_RECOVERY_WAIT_SECONDS:
            wait_stop = "cooldown_limit"
        elif not budget_left(charge + BROWSER_QUERY_SECONDS + reserve):
            wait_stop = "scan_deadline"
        else:
            circuit_pauses += 1
            circuit_wait_seconds += charge
            print("RECOVERY_WAIT", day, round(pause,1), "total", circuit_wait_seconds, flush=True)
            time.sleep(pause+0.05)
            return time.monotonic() >= earliest
        print("RECOVERY_WAIT_BUDGET_STOP", wait_stop, circuit_wait_seconds, flush=True)
        return False

    postponed = set()
    for day in scan_order:
        if day.isoformat() in verified_dates:
            continue
        if not budget_left(25):
            print("Scan budget reached; deferring untouched dates", flush=True)
            break
        # When little time remains, finish untouched dates before retrying
        # members of an already attempted date pair.
        untouched = planned_days - attempted.keys()
        if (day.isoformat() in attempted and untouched and day not in postponed
                and not budget_left(60 + 2*len(untouched))):
            postponed.add(day)
            scan_order.append(day)
            continue
        # After a healthy run move the existing rotating calendar forward
        # once two weeks of mobile dates have succeeded. Keep gaps, newly
        # missing rows and outstanding comparisons ahead of rotation.
        rotate_now = (rotate_early and not try_early and len(verified_dates)>=14 and not ambiguous and not partial
                      and not (attempted.keys()-verified_dates))
        due_now = bool(overdue_days) and overdue_days <= verified_dates
        if ((try_early or rotate_now) and not early_attempt and day != now.date()
                and (day not in urgent or due_now)
                and verified_dates and desktop_date_session is None and not http_streak and not browser_streak
                and budget_left(SCAN_BUDGET_SECONDS-120)):
            ranks = desktop_priorities({k:v for k,v in previous.items() if v["date"] in verified_dates})
            early_days = verified_dates & (compound_dates | priority | {d for _,d in ranks})
            if rotate_now or recovering:
                early_days.update(v["date"] for v in found.values() if v["date"] in verified_dates)
            if not recovering and not rotate_now:
                # Only move a confirmed mobile date with an outstanding
                # comparison or missing slot. A relisted slot needs no probe.
                try_early = False
                early_days &= followup_days & {d for (_,d),rank in ranks.items() if rank <= 0}
            if early_days and not service_pause_until(load_desktop_state(),time.time()):
                try_early = False
                early_attempt = True
                reason = "rotation" if rotate_now else "recovery" if recovering else "recheck"
                try:
                    desktop_info = desktop_probe(early_days,previous,now.date(),deadline-10,
                        allowed_days=planned_days,priority=ranks,max_probes=1,
                        priority_only=not (recovering or rotate_now),
                        shared_browser=getattr(browser_session,"browser",None))
                    early_attempt = bool((desktop_info or {}).get("probes"))
                    # If a targeted recheck was in cooldown and sent nothing,
                    # the normal rotation can still use the early window.
                    rotate_early = rotate_early and not early_attempt and reason == "recheck"
                    early_reason = reason if early_attempt else None
                    print("DESKTOP_EARLY_"+reason.upper(),sorted(early_days),
                          (desktop_info or {}).get("state","NO_TARGET"),flush=True)
                except Exception as exc:
                    print("DESKTOP_EARLY_RECOVERY_FAILED",type(exc).__name__,flush=True)
        if not wait_for_retry(day, 20):
            circuits_stopped = True
            break
        other = pair_map.get(day) if day not in deferred_pair_singles else None
        # Give paused pairs one additional scheduling opportunity before
        # degrading to singles; bounded to one deferral per date.
        if (other is not None and other.isoformat() not in verified_dates
                and time.monotonic() < pair_resume_at
                and day != now.date() and day not in deferred_pair_pause
                and budget_left(60)):
            deferred_pair_pause.add(day)
            scan_order.append(day)
            print("PAIR_PAUSE_DEFERRED", day, other, flush=True)
            continue
        # Reuse a proven browser session rather than reopening HTTP during
        # its recovery window. HTTP remains available when browser cools down.
        prefer_browser = browser_session is not None and browser_streak == 0 and (browser_first_healthy or pair_browser_attempts > 0 or browser_recovered > 0)
        pair_http = time.monotonic() >= http_until and not (prefer_browser and time.monotonic() >= browser_until)
        pair_browser = not pair_http and time.monotonic() >= browser_until
        if (time.monotonic() >= pair_resume_at and other is not None and other.isoformat() not in verified_dates
                and (pair_http or pair_browser) and budget_left(35 if not http_ready or pair_browser else 25)
                and pacer.ready(deadline,35 if not http_ready or pair_browser else 25)):
            pair_attempts += 1
            whole = True  # Filter each returned date independently after all-day search.
            page = Parser()
            try:
                if pair_http:
                    refresh_http(day)
                payload = requested(day, whole)
                payload["joken"] = pair_value
                if pair_http:
                    for target in (day, other):
                        attempted[target.isoformat()] = int(time.time())
                    html = fetch(opener, "sps04002", payload)
                else:
                    pair_browser_attempts += 1
                    if desktop_date_session is not None:
                        desktop_date_session.close()
                        desktop_date_session = None
                    if browser_session is None:
                        browser_session = recovery_browser()
                    print("PAIR_QUERY_BROWSER",day,other,flush=True)
                    for target in (day, other):
                        attempted[target.isoformat()] = int(time.time())
                    html = browser_session.query(day, payload,
                        deadline=min(deadline,time.monotonic()+BROWSER_QUERY_SECONDS))
                page = Parser()
                page.feed(html)
                compact_pair = unicodedata.normalize("NFKC", "".join("".join(page.text).split()))
                if incomplete_results(page):
                    raise ValueError("Incomplete pair page, splitting into single dates")
                if ("空き検索結果" in compact_pair
                        and "空き施設がないか、空き照会可能期間外です" in compact_pair
                        and "サービス時間外エラー画面" not in compact_pair
                        and "No." not in page.text
                        and not page.result_sports - {"024"}
                        and not page.result_dates - {day.strftime("%Y%m%d"), other.strftime("%Y%m%d")}):
                    # The official empty response may echo only the first date.
                    # Neither date is confirmed; both retain single-day fallback.
                    rows = {}
                    # Only an explicit two-day scope, with both dates offered,
                    # qualifies for the user's compound-empty policy.
                    expected = rf"バドミントン全地域希望日:0?{day.month}月0?{day.day}日(?:とその翌日|及びその翌日)供用区分1:全供用供用区分2:[−ー–—-]{{2}}"
                    if (re.search(expected, compact_pair) and day.month in first.months
                            and day in dates and other in dates):
                        rows = {day.isoformat(): [], other.isoformat(): []}
                    # A first-date-only scope proves only that date under the
                    # existing single-date compound-empty policy, never the next.
                    single_scope = rf"バドミントン全地域希望日:0?{day.month}月0?{day.day}日供用区分1:全供用供用区分2:[−ー–—-]{{2}}"
                    if (not rows and re.search(single_scope, compact_pair)
                            and monitor_result_status(page, day, now=now,
                                offered_months=first.months, whole=True) == "confirmed"):
                        rows = {day.isoformat(): []}
                        print("PAIR_EMPTY_FIRST_ONLY", day, other, flush=True)
                    print("PAIR_QUERY_COMPOUND_EMPTY",day,other,"confirmed",sorted(rows),flush=True)
                    # Capture only public scope text, not raw HTML or tokens.
                    scope = re.search(r"バドミントン全地域希望日:.*?供用区分2:[−ー–—-]{2}", compact_pair)
                    print("PAIR_EMPTY_SCOPE", day, other,
                          scope.group(0)[:160] if scope else "scope_not_echoed",
                          "hidden_dates", sorted(page.result_dates), flush=True)
                else:
                    rows = parse_pair_results(page, day, other, whole=whole)
                    if len(rows) < 2:
                        print("PAIR_PARTIAL_SCOPE", day, other,
                              "confirmed", sorted(rows),
                              "row_count", page.text.count("No."),
                              "pagination_marker", any(v in compact_pair for v in ("次ページ", "次のページ", "次へ")),
                              "hidden_dates", sorted(page.result_dates), flush=True)
                if len(rows) < 2:
                    # Log only public structural evidence, never raw forms or cookies.
                    date_labels = []
                    for idx, value in enumerate(page.text[:-1]):
                        if value in ("月日", "利用日", "希望日"):
                            label = unicodedata.normalize("NFKC", page.text[idx+1])
                            if re.fullmatch(r"\s*\d{1,2}月\s*\d{1,2}日\s*", label):
                                date_labels.append(label)
                    print("PAIR_RESPONSE_AUDIT", json.dumps({
                        "first": day.isoformat(), "second": other.isoformat(),
                        "confirmed": sorted(rows), "row_dates": sorted(set(date_labels)),
                        "row_count": page.text.count("No."),
                        "hidden_dates": sorted(page.result_dates),
                        "pair_header": bool(re.search(r"希望日:.*?日(?:とその翌日|及びその翌日)", compact_pair)),
                        "pagination": any(v in compact_pair for v in ("次ページ", "次のページ", "次へ")),
                        "compound_empty": "空き施設がないか、空き照会可能期間外です" in compact_pair
                    }, ensure_ascii=False), flush=True)
                pair_key = day.isoformat() + "/" + other.isoformat()
                for missing in (day.isoformat(), other.isoformat()):
                    if missing not in rows and missing not in verified_dates:
                        pair_missing[missing] = {"pair": pair_key,
                            "pair_header": bool(re.search(r"希望日:.*?日(?:とその翌日|及びその翌日)", compact_pair)),
                            "pair_pagination": any(v in compact_pair for v in ("次ページ", "次のページ", "次へ")),
                            "pair_raw_rows": page.text.count("No."),
                            "pair_whole": whole,
                            "single_target_whole": all_day_monitor(day if missing == day.isoformat() else other)}
                prior = pair_efficiency.get(pair_key, {})
                samples = prior.get("samples", [prior["confirmed_days"]] if "confirmed_days" in prior else [])
                if not isinstance(samples, list):
                    samples = []
                samples = [v for v in samples if v in (0, 1, 2)]
                pair_efficiency[pair_key] = {
                    "confirmed_days": len(rows), "timestamp": int(time.time()),
                    "samples": (samples + [len(rows)])[-8:]}
                for key, slots in rows.items():
                    attempted[key] = responded[key] = int(time.time())
                    verified_dates.add(key)
                    broad_confirmed.add(key)
                    if COMPOUND in compact_pair:
                        compound_dates.add(key)
                    if slots and os.environ.get("PUBLIC_VACANCY_EXPORT") == "YES":
                        # extract() checks each form's own hidden date. Retain
                        # only dates explicitly identified by the visible rows.
                        identity_html[key] = html
                        pair_slots[key] = slots
                    accept_rows(slots)
                    pair_confirmed += 1
                print("PAIR_QUERY_RESULT",day,other,"confirmed",sorted(rows),flush=True)
                if not rows:
                    print("PAIR_QUERY_EMPTY_FALLBACK",day,other,flush=True)
                if pair_http:
                    http_streak = 0
                    http_until = 0
                else:
                    browser_streak = 0
                    browser_until = 0
                pair_failures = 0
                # Valid empty or partial responses are not failures; use single-day fallback.
                pair_unproductive = 0
            except Exception as exc:
                pair_unproductive += 1
                if isinstance(exc, ValueError):
                    pair_failures += 1
                    # A response parsing error is not a transport failure.
                    # Preserve the established session for single-date fallback.
                    print("PAIR_PARSE_SESSION_RETAINED", day, flush=True)
                elif pair_http:
                    if not isinstance(exc, (*NETWORK_ERRORS, RuntimeError)):
                        raise
                    http_ready = False
                    http_errors += 1
                    http_streak += 1
                    backoff("http", http_streak, exc)
                else:
                    browser_errors += 1
                    browser_streak += 1
                    backoff("browser", browser_streak, exc)
                    if browser_session is not None:
                        browser_session.close()
                        browser_session = None
                print("PAIR_QUERY_FALLBACK",day,other,type(exc).__name__,str(exc) if isinstance(exc, ValueError) else "transport",flush=True)
                if isinstance(exc, ValueError):
                    # Public response metadata only; never log hidden tokens or cookies.
                    header = next((v for v in page.text if "希望日" in v), "")
                    print("PAIR_QUERY_HEADER", repr(header[:240]), "row_labels", [v for v in ("No.","月日","利用日","希望日") if v in page.text],flush=True)
            if pair_failures >= 3 or pair_unproductive >= 3:
                print("PAIR_QUERY_PAUSED_UNPRODUCTIVE", pair_unproductive, flush=True)
                pair_resume_at = time.monotonic() + 15
                pair_failures = pair_unproductive = 0
            if day.isoformat() in verified_dates:
                time.sleep(0.2)
                continue
        if other is not None and other.isoformat() not in verified_dates and day != now.date() and day not in deferred_pair_singles:
            deferred_pair_singles.append(day)
            scan_order.append(day)
            continue
        result = query(day)
        if not record(day, result) and day.isoformat() in attempted:
            pending.append(day)
        time.sleep(0.2)

    print('PAIR_QUERY_STATS',pair_attempts,pair_confirmed,'browser',pair_browser_attempts,flush=True)
    # Retry transport failures only. Ambiguous results are not network errors;
    # repeating the identical request immediately cannot prove an empty date.
    def retry_order(d):
        k = d.isoformat()
        return (k in attempted,k not in repeated,k not in aging,d not in urgent,successes.get(k,0),d)

    unresolved = sorted((d for d in dates if d.isoformat() not in responded), key=retry_order)
    retried = 0
    retry_success = 0
    untouched_count = sum(d.isoformat() not in attempted for d in unresolved)
    for day in unresolved[:untouched_count + MAX_FINAL_RETRIES]:
        if not budget_left(35) or not wait_for_retry(day, 10):
            break
        retried += 1
        result = query(day)
        record(day, result)
        if result is not None:
            retry_success += 1
            if day not in pending and day.isoformat() in ambiguous:
                pending.append(day)


    # Bounded wide queries distinguish the compound message. A positive
    # daytime row with exact public date/sport proves the date is queryable,
    # but alone does not prove the requested night slot is empty citywide.
    prior_dates={v.get("date") for v in previous.values()}
    wide_now=time.time()
    candidates=sorted((d for d in pending if d.isoformat() in ambiguous and not all_day_monitor(d)
                       and d.isoformat() not in wide_singles
                       and wide_due(d.isoformat(),old_evidence,wide_now)),
                      key=lambda d:(d.isoformat() not in prior_dates, d != now.date(), old_evidence.get(d.isoformat(),{}).get('wide_probe_at',0) or 0,d))
    # Optional wide probes must not displace untouched dates.
    if any(d.isoformat() not in attempted for d in dates):
        print("WIDE_PROBES_DEFERRED_FOR_FULL_RANGE",flush=True)
        candidates=[]
    # Reserve a genuine desktop comparison window instead of spending it on wide mobile probes.
    desktop_reserve = 90 if desktop_enabled and ambiguous else 35
    for day in candidates[:MAX_AMBIGUOUS_PROBES]:
        if circuits_stopped or not budget_left(desktop_reserve + BROWSER_QUERY_SECONDS) or time.monotonic()<min(http_until,browser_until):
            break
        probes+=1
        key=day.isoformat()
        wide_attempted[key]=int(time.time())
        result=query(day,all_day=True)
        if result is None:
            continue
        status,page,_=result
        if status=="confirmed":
            if parse_results(page.text,day) or not result_rows(page.text):
                # A validated explicit all-day empty response also covers the
                # narrower night filter; nonmatching daytime rows alone do not.
                if record(day,result,wide=True):
                    alternate_confirmed+=1
            elif page.result_dates=={day.strftime("%Y%m%d")} and page.result_sports=={"024"}:
                responded[key]=attempted[key]
                mobile_open[key]=attempted[key]
                print(f"Wide public query confirmed date {day}, nonmatching hours only; night remains unconfirmed",flush=True)
        elif status == 'ambiguous':
            # A wider ambiguous result adds no certainty; retain narrow evidence.
            print(f'Wide public query remains ambiguous for {day}',flush=True)
        else:
            record(day,result)

    # One final wait if both mobile channels are cooling down. Do not
    # restart the wait on another outage or retry a date that responded.
    final_retries = final_retry_confirmed = 0
    if not snapshot_only and any(d.isoformat() not in responded for d in dates):
        first_retries = set(unresolved[:retried])
        before_final = circuit_pauses
        reserve = 40 if desktop_enabled and not early_attempt else 10
        for day in sorted((d for d in dates if d.isoformat() not in responded),
                          key=lambda d:(d in first_retries, retry_order(d)))[:MAX_FINAL_RETRIES]:
            if (not budget_left(30) or not wait_for_retry(day, reserve,
                    allow_pause=circuit_pauses == before_final)):
                break
            print("MOBILE_FINAL_RESPONSE_RETRY",day,flush=True)
            final_retries += 1
            if record(day,query(day)):
                final_retry_confirmed += 1

    # One fresh single-date check per affected date, never per court. A failed
    # or compound check must not overwrite the primary observation or remove a slot.
    check_time = dt.datetime.now(JST)
    missing = {k:v for k,v in previous.items() if k not in found and v["date"] in verified_dates
               and slot_active(v["date"], v["time"], check_time)}
    rechecks = {}
    covered = all(d.isoformat() in attempted for d in dates)
    # A fresh desktop-only opening is a reason to check the mobile source
    # independently, never a mobile listing in its own right. Share the four
    # existing single-date checks, with disappearances first and no repeats.
    def coordinate(row):
        return row["date"],norm(row["area"]),norm(row["venue"]),row["time"]
    desktop_candidates = set()
    primary = {coordinate(v) for v in found.values()}
    if early_attempt and planned_days <= verified_dates:
        for probe in live_calendars(desktop_info,planned_days,int(now.timestamp()),check_time.timestamp()):
            name = probe["venue"]
            for day,slots in probe["dates"].items():
                for slot,cell in slots.items():
                    key = day,norm(TARGETS[name]),norm(name),slot
                    if (cell["status"]=="AVAILABLE" and key not in primary
                            and slot_active(day,slot,check_time)):
                        desktop_candidates.add(key)
    focus_dates = {d for d,area,_,_ in desktop_candidates if area in FOCUS_AREAS}
    cross_days = {d for d,_,_,_ in desktop_candidates}
    # While a venue is cooling down, the unresolved queue can still schedule
    # a different *mobile* scope. It cannot supply a listing, count, or ID.
    queued_candidates = set()
    if desktop_enabled and planned_days <= verified_dates:
        for row in followups:
            d,name,slot = row["date"],row["venue"],row["time"]
            if (d not in overdue_days or d not in verified_dates or slot!="18:00-21:00"
                    or all_day_monitor(dt.date.fromisoformat(d))
                    or (d,norm(TARGETS[name]),norm(name),slot) in primary):
                continue
            queued_candidates.add((d,norm(TARGETS[name]),norm(name),slot))
    queued_days = {d for d,_,_,_ in queued_candidates}
    # Limit supplemental traffic. Prioritize dates deferred on the previous scan.
    last_rechecks = health.get("removal_rechecks", {})
    if not isinstance(last_rechecks, dict):
        last_rechecks = {}
    removal_days = {v["date"] for v in missing.values()}
    check_days = sorted(removal_days,
                        key=lambda k:(last_rechecks.get(k) not in (None,"deferred"), k))
    # Missing announcements always come first. Give an unresolved discrepancy
    # the next place in the existing four-date budget, never a second request.
    check_days.extend(sorted((cross_days | queued_days)-removal_days,key=lambda k:(
        k not in overdue_days,k not in comparison_days,k not in focus_dates,k)))
    recheck_scopes = {}
    for position, key in enumerate(check_days):
        rechecks[key] = "deferred"
        if (snapshot_only or position >= MAX_FINAL_RETRIES or not covered or not budget_left(55)
                or time.monotonic() < min(http_until, browser_until)):
            continue
        day = dt.date.fromisoformat(key)
        primary_time = attempted[key]
        # A queued workday was already queried as 全供用. Ask for 夜間
        # independently when this calendar sees a missing evening listing.
        # Re-use this scope on later rounds too. Once a 05-only slot has
        # been announced it enters removal_days on every 07 omission.
        # Whole-day and nonstandard time ranges still need the broad check.
        narrow = (key in broad_confirmed and not all_day_monitor(day)
                  and all(row["time"]=="18:00-21:00" for row in missing.values() if row["date"]==key))
        recheck_scopes[key] = "night" if narrow else "all_day"
        result = query(day, all_day=not narrow, night_recheck=narrow)
        if not result or result[0] != "confirmed":
            attempted[key] = primary_time
            rechecks[key] = result[0] if result else "transport"
        elif COMPOUND in "".join("".join(result[1].text).split()):
            attempted[key] = primary_time
            rechecks[key] = "compound"
        else:
            # Keep positives from either page. Previously announced slots
            # remain deduplicated and newly verified listings can alert.
            record(day, result)
            rechecks[key] = "checked"
        print("REMOVAL_RECHECK" if key in removal_days else "DESKTOP_MOBILE_RECHECK",
              key, rechecks[key], recheck_scopes[key], flush=True)

    # Playwright's sync API cannot start a second driver on a thread with an
    # active browser session. Close mobile drivers before the independent probe.
    if desktop_date_session is not None:
        desktop_date_session.close()
    if browser_session is not None:
        browser_session.close()
    gaps_to_probe = set(ambiguous) | partial | {d.isoformat() for d in dates if d.isoformat() not in responded}
    priorities = desktop_priorities(missing)
    desktop_targets = gaps_to_probe | {key for _,key in priorities}
    if not gaps_to_probe:
        desktop_targets.update(compound_dates)
        desktop_targets.update(row["date"] for row in found.values())
    if desktop_enabled and not early_attempt and desktop_targets and (covered or circuits_stopped) and budget_left(40):
        try:
            # One rotating window on healthy scans. Retain the three-window
            # limit for actual gaps and the existing per-venue cooldown.
            desktop_info = desktop_probe(desktop_targets, previous, now.date(), deadline-10,
                allowed_days=planned_days, priority=priorities,
                max_probes=3 if gaps_to_probe else 1)
        except Exception as exc:
            print("DESKTOP_MONITOR_PROBE_FAILED", type(exc).__name__, flush=True)
    # Only once mobile is finished. Do not compete with deferred dates,
    # rechecks, server cool-downs, a failed probe, or final delivery.
    from monitor_desktop import can_extend
    extended = False
    if (desktop_enabled and recent and health.get("scan_status")=="HEALTHY"
            and planned_days and planned_days <= verified_dates
            and not gaps_to_probe and not server_pauses and not circuits_stopped
            and not any(result in ("transport","deferred","incomplete") for result in rechecks.values())
            and time.monotonic()>=min(http_until,browser_until) and budget_left(65)
            and can_extend(desktop_info,int(now.timestamp()),time.time())):
        try:
            # Reuse the complete first window and per-venue cooldown. Plan
            # against currently listed slots, including other priority areas.
            extra = desktop_probe(planned_days,found,now.date(),deadline-30,
                allowed_days=planned_days,priority=priorities,max_probes=1,resume=desktop_info)
            if len((extra or {}).get("probes",[]))==2:
                desktop_info=extra
                extended=True
                print("DESKTOP_EXTRA_WINDOW",extra["probes"][-1]["venue"],extra["probes"][-1]["state"],flush=True)
        except Exception as exc:
            print("DESKTOP_EXTRA_UNAVAILABLE",type(exc).__name__,flush=True)
    finished = dt.datetime.now(JST)
    found = {k:v for k,v in found.items() if slot_active(v["date"], v["time"], finished)}
    previous = {k:v for k,v in previous.items() if slot_active(v["date"], v["time"], finished)}
    from monitor_evidence import classify, counts as evidence_counts, report as evidence_report, RUN_STATE as evidence_path
    calendars = live_calendars(desktop_info,planned_days,int(now.timestamp()),finished.timestamp())
    live_info = {"probes":calendars}
    diagnostics=classify(attempted,responded,verified_dates,found,ambiguous,outside_range,mobile_open,
                         wide_attempted,load_desktop_state() if desktop_enabled else {},live_info,now.date(),time.time())
    for key in partial:
        diagnostics[key]["reason"] = "incomplete"
    all_conflicts=[]
    agreed = set()
    desktop_positive = set()
    desktop_zeros = {}
    mobile_keys = {coordinate(v) for v in found.values()}
    desktop_recovered = desktop_candidates & mobile_keys
    queue_only_days = queued_days - cross_days - removal_days
    queued_recovered = {k for k in queued_candidates & mobile_keys if k[0] in queue_only_days}
    print("QUEUED_MOBILE_CHECKS",len(queue_only_days),"dates",len(queued_recovered),"recovered",flush=True)
    print("DESKTOP_MOBILE_CHECKS",len(cross_days),"dates",len(desktop_candidates),
          "candidates","recovered",len(desktop_recovered),flush=True)
    for probe in calendars:
        desktop_venue = norm(probe["venue"])
        area = norm(TARGETS[probe["venue"]])
        conflicts = []
        for day, slots in probe["dates"].items():
            if day not in verified_dates:
                continue
            for slot, cell in slots.items():
                if not slot_active(day, slot, finished):
                    continue
                present = (day,area,desktop_venue,slot) in mobile_keys
                if present and cell["status"] == "NO_VACANCY":
                    conflicts.append((day,slot,probe["venue"],"mobile_positive_desktop_zero"))
                elif not present and cell["status"] == "AVAILABLE":
                    conflicts.append((day,slot,probe["venue"],"desktop_positive_mobile_not_listed"))
                    desktop_positive.add((day,area,desktop_venue,slot))
                elif present and cell["status"] == "AVAILABLE":
                    agreed.add((day,probe["venue"],slot))
                elif cell["status"] == "NO_VACANCY":
                    desktop_zeros[day,area,desktop_venue,slot] = probe["venue"]
                    if day not in compound_dates:
                        agreed.add((day,probe["venue"],slot))
        if conflicts:
            print("PUBLIC_SOURCE_DISCREPANCIES",json.dumps({"venue":probe["venue"],"items":conflicts},ensure_ascii=False),flush=True)
            all_conflicts.extend(conflicts)
    # A compound mobile recheck cannot settle a disappearance by itself.
    # Only the matching current calendar cell can resolve that one slot.
    # Failed, deferred or partial rechecks always keep the prior notification.
    pending_removals, desktop_zero_removals = {}, {}
    for key, row in missing.items():
        if key not in previous or key in found:
            continue
        day, venue, slot = row["date"], norm(row["venue"]), row["time"]
        check = rechecks.get(day)
        confirmed_venue = desktop_zeros.get((day,norm(row["area"]),venue,slot))
        if (day,norm(row["area"]),venue,slot) in desktop_positive:
            pending_removals[key] = row
        elif check == "compound" and confirmed_venue:
            desktop_zero_removals[key] = row
            agreed.add((day,confirmed_venue,slot))
        elif check != "checked":
            pending_removals[key] = row
    followups = comparison_queue(followups, offered_days, finished, all_conflicts, agreed)
    comparisons = comparison_history(health.get("comparison_history",[]),followups,
                                     all_conflicts,calendars,finished)
    overdue = sum(finished.timestamp()-v["at"]>=RECHECK_AGE for v in followups)
    print("DESKTOP_RECHECK_QUEUE",len(followups),"overdue",overdue,flush=True)
    pending_days = sorted({v["date"] for v in pending_removals.values()})
    for key in compound_dates:
        if diagnostics[key]["reason"] == "confirmed_empty" and rechecks.get(key) != "checked":
            diagnostics[key]["reason"] = "compound_empty"
    for key in pending_days:
        if diagnostics[key]["reason"] in ("confirmed_empty","compound_empty"):
            diagnostics[key]["reason"] = "pending_removal"
    diagnostic_counts=evidence_counts(diagnostics)
    print("DATE_EVIDENCE",json.dumps(diagnostic_counts,ensure_ascii=False,sort_keys=True),
          "desktop_current",sum(v["source"]=="desktop_current" for v in diagnostics.values()),
          "desktop_cache",sum(v["source"]=="desktop_cache" for v in diagnostics.values()),flush=True)
    failed_dates = sorted(set(attempted)-verified_dates)
    checked = len(verified_dates)
    failed = len(failed_dates)
    transport_failed = len(set(attempted)-set(responded))
    deferred_dates = sorted(d.isoformat() for d in dates if d.isoformat() not in attempted)
    deferred = len(deferred_dates)
    monthly = monthly_run_stats(dates, attempted, responded, verified_dates)
    print("FULL_RANGE_COVERAGE", json.dumps(monthly,sort_keys=True), "deferred_dates", json.dumps(deferred_dates), flush=True)
    if deferred:
        print(f"::warning::Full-range scan incomplete: {deferred} dates not attempted; oldest attempts prioritized next run", flush=True)
    if not snapshot_only:
        persist_scan(attempted, verified_dates, failed_dates, responded)
        evidence_path.write_text(json.dumps(diagnostics,ensure_ascii=False,sort_keys=True,indent=2)+'\n')
    if identity_html:
        try:
            import sys
            sys.path.insert(0, str(Path(__file__).resolve().parent / "booking"))
            from public_identity import extract, sync_playwright
            from monitor_identity_export import build as build_identity, PATH as identity_path
            rows = []
            with sync_playwright() as p:
                browser = p.chromium.launch()
                try:
                    context = browser.new_context(java_script_enabled=False)
                    context.route("**/*", lambda route: route.abort())
                    page = context.new_page()
                    rows = identity_rows(page, identity_html, pair_slots, extract)
                    from_pairs = {tuple(r) for r in rows if r[0] in pair_slots}
                    # Keep competing IDs visible for public_pair to reject.
                    rows.extend(identity_rows(page, supplemental_html, supplemental_slots, extract))
                finally:
                    browser.close()
            exported = build_identity(rows, verified_dates, now)
            identity_path.write_text(json.dumps(exported, ensure_ascii=False), encoding="utf-8")
            print("PUBLIC MONITOR IDENTITY EXPORTED", len(exported["rows"]),
                  "from_pairs", sum(r in from_pairs for r in exported["rows"]), flush=True)
        except Exception as exc:
            print("PUBLIC MONITOR IDENTITY EXPORT FAILED", type(exc).__name__, flush=True)
    if os.environ.get("PUBLIC_VACANCY_EXPORT") == "YES" and verified_dates:
        try:
            from public_snapshot import build, PATH
            # Use scan start as conservative observation time.
            PATH.write_text(json.dumps(build(found.values(),verified_dates,now),ensure_ascii=False),encoding="utf-8")
        except Exception as exc:
            print("Public snapshot export failed",type(exc).__name__,flush=True)
    shared = None
    if os.environ.get("BOOKING_SHARED_TEST") == "YES":
        shared = dict(slots=list(found.values()),verified_dates=sorted(verified_dates),failed_dates=failed_dates,
                      date=now.date().isoformat(),run_id=os.environ.get("GITHUB_RUN_ID"),
                      attempt=os.environ.get("GITHUB_RUN_ATTEMPT"))
        Path("booking_shared_run.json").write_text(json.dumps(shared,ensure_ascii=False))
    if snapshot_only:
        return {"slots": list(found.values()), "verified_dates": sorted(verified_dates), "failed_dates": failed_dates, "date": now.date().isoformat()}
    print(f"Priority backlog for next run: {len(failed_dates)} dates", flush=True)
    new = {k:v for k,v in found.items() if k not in previous}
    removed = {k:v for k,v in previous.items() if v.get("date") in verified_dates
               and k not in found and k not in pending_removals}
    # Keep detailed engineering diagnostics in Actions; Discord is split into
    # short monthly cards, with all vacancy entries and safety qualifications.
    policy_days=query_days(now)
    excluded_count=(query_end(now)-now.date()).days+1-len(policy_days)
    unavailable_month_count=sum(day.month not in first.months for day in policy_days)
    elapsed = int(time.monotonic() - started)
    observed = dict(successes)
    observed.update({d: attempted[d] for d in verified_dates})
    stats = coverage_stats(dt.datetime.now(JST), first.months, observed)
    responses.update(responded)
    response_stats = coverage_stats(dt.datetime.now(JST), first.months, responses)
    print("CURRENT_RUN_RESPONSE_COVERAGE",sum(v["responded"] for v in monthly.values()),"/",len(dates),flush=True)
    print("COVERAGE", json.dumps(stats), "HISTORICAL_RESPONSE_COVERAGE", json.dumps(response_stats), "deferred", deferred, "ambiguous", len(ambiguous), "transport", transport_failed, "recovery_pauses", circuit_pauses, "recovery_wait_seconds", circuit_wait_seconds, flush=True)
    submit_stats = {"http": HTTP_SUBMIT_ATTEMPTS, "browser": browser_fallback.SUBMIT_ATTEMPTS, "total": HTTP_SUBMIT_ATTEMPTS + browser_fallback.SUBMIT_ATTEMPTS}
    print("MOBILE_PACING",pacer.starts,"starts",round(pacer.waited,1),"seconds",flush=True)
    print("MOBILE_SUBMIT_STATS", json.dumps(submit_stats), flush=True)
    missing_stats = {"checked": len(pair_missing_checks),
                     "matching_positive": sum(v["matching_slots"] > 0 for v in pair_missing_checks),
                     "raw_positive": sum(v["raw_rows"] > 0 for v in pair_missing_checks),
                     "compound_empty": sum(v["compound_empty"] for v in pair_missing_checks),
                     "explicit_pair_checked": sum(v["pair_header"] and not v["pair_pagination"] for v in pair_missing_checks),
                     "explicit_pair_matching_positive": sum(v["pair_header"] and not v["pair_pagination"] and v["matching_slots"] > 0 for v in pair_missing_checks),
                     "unresolved": sorted(pair_missing)}
    print("PAIR_MISSING_CHECK_SUMMARY", json.dumps(missing_stats), flush=True)
    gaps = coverage_gaps(dates, attempted, responded, verified_dates, outside_range, partial)
    timestamp = int(time.time())
    last = health.get("timestamp", 0)
    interval = int(timestamp-last) if (type(last) in (int,float) and 0 < last <= timestamp
        and dt.datetime.fromtimestamp(last,JST).date() == now.date()) else None
    start_interval = scan_interval(health, now)
    status = scan_status(checked, horizon, unavailable_month_count)
    retry_dates = sorted(set(gaps) - outside_range)
    gap_streaks = streaks(health,retry_dates)
    overdue_gaps = [d for d in retry_dates if d in successes and timestamp-successes[d]>=1800]
    print("GAP_RECOVERY",json.dumps(gap_streaks),"overdue",overdue_gaps,flush=True)
    if gaps or unavailable_month_count:
        print(f"::warning::Confirmed {checked}/{horizon} offered days; "
              f"missing month options for {unavailable_month_count} days; gaps {json.dumps(gaps,ensure_ascii=False)}",
              flush=True)
    if not snapshot_only:
        # Keep only public slot facts for offline review. Historical entries
        # never enter found, seen, the vacancy artifact or a booking workflow.
        def coordinates(rows):
            return sorted([v["date"],v["area"],v["venue"],v["time"]] for v in rows)
        pair_recovered_days = {c["date"] for c in pair_missing_checks if c["matching_slots"]}
        audit = {
            "listed": coordinates(found.values()),
            "pending": coordinates(pending_removals.values()),
            "desktop_zero_removals": coordinates(desktop_zero_removals.values()),
            "recovered": coordinates(v for k,v in found.items() if k in missing),
            "pair_recovered": coordinates(v for v in found.values() if v["date"] in pair_recovered_days),
            "desktop_recovered": coordinates(v for v in found.values() if coordinate(v) in desktop_recovered),
            "queued_recovered": coordinates(v for v in found.values() if coordinate(v) in queued_recovered),
            "new": coordinates(new.values()), "removed": coordinates(removed.values()),
            "report_sent": False,
        }
        health_report = {
            "slot_audit": audit, "comparison_queue": followups, "comparison_history": comparisons,
            "gap_streaks": gap_streaks, "overdue_gaps": overdue_gaps,
            "desktop_service": probe_summary(desktop_info),
            "desktop_early_attempt": early_attempt, "desktop_extra_window": extended,
            "mobile_recheck_scopes": recheck_scopes,
            "queued_mobile_rechecks": {d:rechecks[d] for d in queue_only_days},
            "desktop_early_reason": early_reason, "comparison_overdue": overdue,
            "single_first_since": single_first,
            "timestamp": timestamp, "started_at": int(now.timestamp()), "http_errors": http_errors,
            "run_id": os.environ.get("GITHUB_RUN_ID"),
            "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
            "interval_seconds": interval, "deferred_dates": deferred_dates,
            "scan_interval_seconds": start_interval, "scan_status": status,
            "transport_failed": transport_failed, "attempted": len(attempted),
            "retry_dates": retry_dates, "outside_range": sorted(outside_range),
            "unavailable_month_count": unavailable_month_count,
            "compound_dates": sorted(compound_dates), "partial_dates": sorted(partial),
            "removal_rechecks": {d:rechecks[d] for d in removal_days}, "pending_removal_dates": pending_days,
            "desktop_mobile_rechecks": {d:rechecks[d] for d in cross_days},
            "desktop_conflicts": all_conflicts,
            "browser_errors": browser_errors, "browser_recovered": browser_recovered,
            "refresh_errors": refresh_errors, "direct_refreshes": direct_refreshes,
            "mobile_pacing_seconds": round(pacer.waited,1),
            "mobile_503": mobile_503, "mobile_timeouts": mobile_timeouts, "server_pauses": server_pauses,
            "mobile_pause_until": mobile_pause_until if mobile_pause_until > timestamp else 0,
            "recovery_wait_seconds": circuit_wait_seconds, "recovery_wait_limit": MAX_RECOVERY_WAIT_SECONDS,
            "recovery_stop": wait_stop, "recovery_pauses": circuit_pauses,
            "final_retries": final_retries, "final_retry_confirmed": final_retry_confirmed,
            "pair_browser_attempts": pair_browser_attempts,
            "pair_efficiency": pair_efficiency,
            "submit_attempts": submit_stats,
            "pair_missing_check_summary": missing_stats,
            "confirmed": len(verified_dates), "planned": len(dates),
            "elapsed_seconds": elapsed}
        health_path = Path("monitor_channel_health_run.json")
        print("DESKTOP_SERVICE_SUMMARY",json.dumps(health_report["desktop_service"]),flush=True)
        health_path.write_text(json.dumps(health_report, sort_keys=True) + "\n")
    print("MONITOR_DIAGNOSTICS", json.dumps({
        "http_errors":http_errors,"browser_recovered":browser_recovered,
        "browser_errors":browser_errors,"refresh_errors":refresh_errors,
        "retry_success":retry_success,"retried":retried,
        "final_retries":final_retries,"final_retry_confirmed":final_retry_confirmed,
        "alternate_confirmed":alternate_confirmed,"wide_probes":probes,
        "failed_dates":failed_dates,"removed":list(removed.values()),
        "excluded_count":excluded_count,"unavailable_month_count":unavailable_month_count,
        "elapsed_seconds":elapsed},ensure_ascii=False),flush=True)
    print("DATE_EVIDENCE_REPORT", evidence_report(diagnostics), flush=True)
    if desktop_info:
        from monitor_desktop import report as desktop_report
        print("DESKTOP_EVIDENCE_REPORT", desktop_report(desktop_info), flush=True)
    reports=build_monthly_reports(monthly,found,new,removed,diagnostics,live_info,
        dt.datetime.now(JST),query_end(now),elapsed,excluded_count,
        unavailable_month_count,discord_user_id, gaps=gaps, interval=interval,
        compound_dates=compound_dates, pending_removals=pending_removals,
        desktop_zero_removals=desktop_zero_removals, start_interval=start_interval, followups=followups,
        comparisons=comparisons, gap_streaks=gap_streaks, overdue_gaps=overdue_gaps)
    reopening = bool(reports and webhook and checked>0 and notice_due(now))
    if reopening:
        reports[0]["content"]="🏸 年末年初休站结束，已恢复全范围监控。\n"+reports[0]["content"]
    report_sent = bool(reports)
    for report in reports:
        receipt = updates.finish(report) if updates else send_discord(report, "monthly monitoring report")
        if not receipt:
            report_sent = False
        elif shared is not None and len(reports)==1 and isinstance(receipt,str):
            # Local to this Actions run, removed by the existing cleanup step.
            # Never serialize the Discord receipt into public health or artifacts.
            shared["discord_report"] = {"id":receipt,"content":report["content"]}
            Path("booking_shared_run.json").write_text(json.dumps(shared,ensure_ascii=False))
    if reopening and report_sent:
        acknowledge_notice(now)
    audit["report_sent"] = bool(webhook and report_sent)
    audit["first_alert_ack_ms"] = updates.first_ack_ms if updates else None
    health_report["scan_status"] = scan_status(checked, horizon, unavailable_month_count, audit["report_sent"])
    print("MONITOR_STATUS", health_report["scan_status"], "start_interval", start_interval,
          "retryable", len(retry_dates), "delivered", audit["report_sent"], flush=True)
    health_path.write_text(json.dumps(health_report, sort_keys=True) + "\n")
    if not report_sent:
        print("WARNING: Discord monitoring report was not delivered", flush=True)
    # Only mark notified slots as seen; retain history for 65 days.
    if webhook and report_sent:
        previous = {k:v for k,v in previous.items() if v.get("date") not in verified_dates}
        previous.update(pending_removals)
        previous.update({k: {**v, "observed_at": now.isoformat()} for k, v in found.items()})
        cutoff = (now.date() - dt.timedelta(days=1)).isoformat()
        previous = {k:v for k,v in previous.items() if v.get("date", "") >= cutoff}
        STATE.write_text(json.dumps(previous, ensure_ascii=False, indent=2) + "\n")
        Path("snapshot_ready_run.json").write_text("true\n")
    print(f"Date coverage: {checked}/{horizon} checked, {failed} failed; new matching slots: {len(new)}; read-only scan", flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write(f"## Read-only monitoring coverage\n"
                      f"- Full-range dates: {now.date()} through {available_end}\n- Planned dates: {horizon}\n- Attempted: {len(attempted)}\n- Official responses: {len(responded)}\n"
                      f"- Confirmed results: {checked}\n- Ambiguous dates: {len(ambiguous)}\n"
                      f"- Connection/page failures: {transport_failed}\n- Deferred: {deferred}\n"
                      f"- New matching slots: {len(new)}\n- 自动预约状态见独立预约步骤\n")
            out.write("- Monthly coverage: "+json.dumps(monthly,sort_keys=True)+"\n")
            out.write("- Deferred dates: "+", ".join(deferred_dates)+"\n")
            out.write("- Dates to retry: "+", ".join(retry_dates)+"\n")
            out.write(f"- Combined no-vacancy/range messages: {len(compound_dates)}\n")
            out.write(f"- Pending removals: {len(pending_removals)}. Rechecks: {json.dumps(rechecks)}\n")
            out.write(f"- Desktop discrepancies: {len(all_conflicts)}\n")
            if updates and updates.first_ack_ms is not None:
                out.write(f"- First new slot to Discord acknowledgement: {updates.first_ack_ms} ms\n")
            out.write("- Date evidence classification: "+json.dumps(diagnostic_counts,ensure_ascii=False,sort_keys=True)+"\n")
            if desktop_info:
                out.write(f"- Desktop supplemental probe: {desktop_info['venue']}, {desktop_info['state']}, {len(desktop_info['dates'])} dates (not full-city coverage)\n")
    if webhook and not report_sent:
        raise RuntimeError("Discord monitoring report delivery failed")
    if checked < horizon/2:
        print(f"::warning::Low confirmed monitor coverage: {checked}/{horizon}; "
              f"responses {len(responded)}, ambiguous {len(ambiguous)}, explicit outside range {len(outside_range)}, transport failed {transport_failed}, deferred {deferred}", flush=True)
    if checked == 0:
        raise RuntimeError("No confirmed monitor result; marking workflow unsuccessful")
    if deferred:
        raise RuntimeError(f"Incomplete full-range scan: {deferred} untouched dates; marking workflow unsuccessful")

if __name__ == "__main__":
    from save_monitor_state import prepare_queued_scan
    if prepare_queued_scan():
        main()
