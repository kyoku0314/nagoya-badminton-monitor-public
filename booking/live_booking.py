"""Manual single-slot booking. Default dry run; no automatic retries."""
import os
import json
import urllib.request
import re
import unicodedata
from playwright.sync_api import sync_playwright, TimeoutError as QueryTimeout
import time
PORTAL = 'https://www.net.city.nagoya.jp/sporec/index.html'

HOME = "https://www.net.city.nagoya.jp/cgi-bin/sp04001"
def norm(s):
    return unicodedata.normalize("NFKC", s).replace("−", "-").replace(" ", "").replace("\n", "")

def overlaps(a, b):
    def bounds(t):
        m = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", norm(t))
        if not m:
            raise ValueError("Unverified time range")
        h, m1, h2, m2 = map(int, m.groups())
        start, end = h*60+m1, h2*60+m2
        if not (0 <= h < 24 and 0 <= h2 <= 24 and 0 <= m1 < 60 and 0 <= m2 < 60 and start < end <= 1440):
            raise ValueError("Invalid time range")
        return start, end
    x,y = bounds(a)
    u,v = bounds(b)
    return x < v and u < y

def notify(message, embed=None):
    url = os.getenv("DISCORD_WEBHOOK_URL")
    if not url:
        raise SystemExit("Discord webhook not configured.")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=json.dumps({"content":message, "embeds":[embed]} if embed else {"content":message}).encode(), headers={"Content-Type":"application/json","User-Agent":"BookingCheck/1.0"}), timeout=15) as response:
            print("Discord notification sent", response.status)
    except Exception:
        raise SystemExit("Discord delivery failed; check logs without retrying booking.")

def single_booking(*, real=False, probe=False, expected_count=None, read_count=None, force_timeout=False, target=None, fresh_check=False):
    from datetime import date
    default = ("2026-12-07", "枇杷島SC第1競技場", "18:00-21:00", "20", "07")
    target = default if target is None else tuple(target)
    dynamic=real and target!=default
    if dynamic and (target[3:]!=("20","07") or probe or not os.getenv("AUTHORIZED_SINGLE_TARGET")
                    or not os.getenv("SINGLE_GUARD_TOKEN")):
        raise SystemExit("Generic targets are read-only")
    day, venue, slot, area_code, facility_code = target
    parsed = date.fromisoformat(day)
    if not venue or not overlaps(slot, slot) or not all(re.fullmatch(r"\d{1,4}", x) for x in (area_code, facility_code)):
        raise ValueError("Invalid target")
    day_label = f"{parsed.month}月{parsed.day}日"
    date_value = parsed.strftime("%Y%m%d")
    venue, slot = norm(venue), norm(slot)
    from pathlib import Path
    cfg = json.loads(Path(__file__).with_name("config.json").read_text())
    from one_court import scheduled
    import booking_trace as trace
    auto=dynamic and fresh_check and scheduled(cfg)
    if not auto and (cfg.get("mode") != "OFF" or os.getenv("BOOKING_MODE") != "OFF"):
        raise SystemExit("Safety gate: automatic booking must remain OFF")
    if force_timeout and (real or os.getenv('BOOKING_SUBMIT') != 'NO' or cfg.get('single_live_test_enabled') is not False):
        raise SystemExit('Forced timeout requires read-only mode')
    submit = real
    if real:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        lead=cfg.get("min_days_ahead")
        today=datetime.now(ZoneInfo("Asia/Tokyo")).date()
        if (type(lead) is not int or lead<3 or (parsed-today).days<lead
                or cfg.get("courts_per_submission")!=1):
            raise SystemExit("Invalid lead time or single-court policy")
        if not auto and not (cfg.get("single_live_test_enabled") is True and os.getenv("BOOKING_SINGLE_TEST") == "YES" and os.getenv("BOOKING_SUBMIT") == "YES" and os.getenv("BOOKING_HISTORY_DRY_RUN") != "YES"):
            raise SystemExit("Single live test disabled")
    elif os.getenv("BOOKING_SUBMIT") != "NO" and not (probe and cfg.get("single_live_test_enabled") is True and os.getenv("BOOKING_SINGLE_TEST") == "YES"):
        raise SystemExit("Read-only operation requires explicit NO")
    if submit and os.getenv("BOOKING_RULES_CONFIRMED") != "YES":
        raise SystemExit("Official automation permission must be confirmed first.")
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for attempt in range(1, 3):
            page = browser.new_page(service_workers="block") if dynamic else browser.new_page()
            page.set_default_timeout(60000)
            page.set_default_navigation_timeout(60000)
            stage = "official search entry"
            try:
                print(f"STAGE: query attempt={attempt}", flush=True)
                if attempt == 1 and force_timeout:
                    print("TEST: injecting first query timeout", flush=True)
                    raise QueryTimeout("Synthetic timeout")
                if attempt == 2:
                    stage = "official homepage"
                    page.goto(PORTAL, wait_until="domcontentloaded")
                    print("STAGE: official homepage loaded", flush=True)
                    stage = "re-enter search from homepage"
                    # Follow the official search entry, never reload a stale results page.
                    entry = page.locator('a[href*="sp04001"]')
                    if entry.count() != 1:
                        raise SystemExit("Official homepage search link missing or ambiguous")
                    entry.click()
                    page.wait_for_url("**/sp04001")
                else:
                    page.goto(HOME, wait_until="domcontentloaded")
                print("STAGE: search page loaded", flush=True)
                for name, value in {"syumoku":"024","month":parsed.strftime("%m"),"day":parsed.strftime("%d"),"kyoyo1":facility_code,"chiiki":area_code}.items():
                    stage = "select " + name
                    print(f"STAGE: {stage}", flush=True)
                    field = page.locator(f'select[name="{name}"]')
                    field.wait_for(state="visible")
                    if field.count() != 1:
                        raise SystemExit("Search form differs; stopped without booking.")
                    field.select_option(value)
                stage = "availability checkbox"
                page.locator('input[name="joken"][value="1"]').check()
                stage = "click inquiry"
                print(f"STAGE: {stage}", flush=True)
                page.get_by_role("button", name="照会", exact=True).click()
                stage = "wait search results"
                page.wait_for_url("**/sp04002")
                print("STAGE: search results loaded", flush=True)
                break
            except QueryTimeout:
                print(f"TIMEOUT: {stage}; attempt={attempt}; limit=60s", flush=True)
                if attempt == 2:
                    raise
                page.close()
                print("RECOVERY: wait 10s then official homepage; pre-submit query only", flush=True)
                time.sleep(10)
            except (Exception, SystemExit) as exc:
                print(f"STOP: {stage}; {type(exc).__name__}", flush=True)
                raise
        rows = page.locator("tr").filter(has=page.locator('input[value="予約画面へ"]'))
        matches = []
        for row in rows.all():
            s = norm(row.inner_text())
            if all(x in s for x in (venue,day_label,slot)):
                matches.append(row)
        if len(matches) != 1:
            raise SystemExit("Target unavailable or ambiguous; no booking.")
        print("STAGE: unique target row found", flush=True)
        trace.mark("FORM")
        matches[0].locator('input[value="予約画面へ"]').click()
        page.wait_for_url("**/sp04003")
        s = norm(page.locator("body").inner_text())
        if not all(x in s for x in (venue,day_label,slot,"バドミントン")):
            raise SystemExit("Confirmation mismatch; no booking.")
        form = page.locator('form[name="user"][action="sp04004"]')
        date_fields = page.locator('input[name="ymd"]')
        dates = date_fields.evaluate_all("(els) => els.map(e => e.value)")
        print("Confirmation date fields found:", len(dates))
        if form.count() != 1 or not dates or set(dates) != {date_value}:
            raise SystemExit("Date or form mismatch; no booking.")
        print("STAGE: confirmation verified", flush=True)
        for label, selector in (("login ID", 'input[name="id"][type="text"]'), ("password", 'input[name="pass"][type="password"]'), ("submit button", 'a[href*="Check()"] img.sp031a')):
            loc = page.locator(selector)
            print(f"STAGE: {label} matches={loc.count()}", flush=True)
            if loc.count() != 1 or not loc.is_visible():
                raise SystemExit(f"Invalid {label} selector")
        print("Target confirmation matched; price is not a booking condition.")
        if fresh_check:
            from one_court import fresh_single
            return fresh_single(page,p,target[:3],rehearse=not submit)
        if not submit:
            if force_timeout:
                from history import read_history
                print("TEST: pre-submit history using existing Playwright runtime", flush=True)
                history, blocked = read_history(include_eligibility=True, playwright=p)
                n = sum(n for (d,v,t),n in history.items() if d == day and norm(v) == venue and norm(t) == slot)
                if n != expected_count:
                    raise ValueError("Shared runtime history mismatch")
                print(f"TEST: shared runtime history verified count={n}", flush=True)
            if not probe and os.getenv("BOOKING_HISTORY_DRY_RUN") != "YES":
                notify(f"【联机测试｜未预约】{venue} {day} {slot}")
            return 1
        if dynamic:
            from one_court import from_page
            return from_page(page,p,target[:3])
        uid, password = os.environ["NAGOYA_USER_ID"], os.environ["NAGOYA_PASSWORD"]
        user_field = page.locator('input[name="id"][type="text"]')
        pass_field = page.locator('input[name="pass"][type="password"]')
        submit_button = page.locator('a[href*="Check()"] img.sp031a')
        if any(x.count() != 1 for x in (user_field, pass_field, submit_button)):
            raise SystemExit("Credential fields or submit button ambiguous; no booking.")
        if not uid or not password:
            raise SystemExit("Missing credentials; no booking.")
        user_field.fill(uid, timeout=5000)
        pass_field.fill(password, timeout=5000)
        page.on("dialog", lambda d: d.accept() if d.type == "confirm" and d.message == "予約しますか？" else d.dismiss())
        if read_count is None or type(expected_count) is not int or expected_count >= 4 or read_count(playwright=p) != expected_count:
            raise SystemExit("Pre-submit history mismatch")
        try:
            print("STAGE: submission click starting; do not retry", flush=True)
            submit_button.click(timeout=10000)
            page.wait_for_url("**/sp04004", timeout=15000)
            if "上記の内容で予約を受付けました。" not in page.locator("body").inner_text():
                raise RuntimeError("Unconfirmed")
        except Exception:
            raise SystemExit("RESULT_UNKNOWN: check official reservation history manually; do not retry.")
        print("STAGE: receipt recognized; history verification required", flush=True)
        return "SUCCESS"

def history_dry_run():
    from pathlib import Path
    from history import read_history
    cfg = json.loads(Path(__file__).with_name("config.json").read_text())
    if cfg.get("mode") != "OFF" or os.getenv("BOOKING_SUBMIT") != "NO":
        raise SystemExit("Read-only test requires OFF and explicit NO")
    target = ("2026-12-07", "枇杷島SC第1競技場", "18:00-21:00")
    def read_target():
        history, blocked = read_history(include_eligibility=True)
        same = [(v,n) for (d,v,t),n in history.items() if d == target[0] and t == target[2]]
        count = sum(n for v,n in same if norm(v) == norm(target[1]))
        conflict = any(d == target[0] and n > 0 and norm(v) != norm(target[1]) and overlaps(t, target[2]) for (d,v,t),n in history.items())
        return count, conflict, any(d == target[0] for d,v,t in blocked)
    import time
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    stage = "初始化"
    def query(label, action):
        nonlocal stage
        stage = label
        for attempt in range(1, 4):
            print(f"{label}: attempt {attempt}/3", flush=True)
            try:
                value = action()
                print(f"{label}: OK", flush=True)
                return value
            except (Exception, SystemExit) as exc:
                reason = "官网等待超时" if isinstance(exc, PlaywrightTimeout) else type(exc).__name__
                if isinstance(exc, SystemExit):
                    allowed = ("Search form differs", "Target unavailable or ambiguous", "Confirmation mismatch", "Date or form mismatch")
                    reason = next((x for x in allowed if str(exc).startswith(x)), reason)
                print(f"{label}: {reason}", flush=True)
                if attempt == 3:
                    raise RuntimeError(reason) from None
                notify(f"⚠️ 只读诊断｜{label}｜{reason}｜第{attempt}次失败，10秒后从官网入口重新查询｜未预约")
                time.sleep(10)
    try:
        before = query("首次读取个人预约表格", read_target)
        cap = min(4, cfg["max_courts_per_session"])
        if before[0] >= cap or before[1] or before[2]:
            notify(f"🧪 只读测试｜12/07 枇杷島 18–21｜已有{before[0]}面｜达到上限或存在预约限制，停止。未预约")
            return
        query("首次查询当天场地及确认页", single_booking)
        after = query("第二次读取个人预约表格", read_target)
        stage = "首次预约记录一致性核对"
        if before != after:
            raise ValueError("History changed during read-only test")
        query("重新从官网查询当天场地", single_booking)
        final = query("第三次读取个人预约表格", read_target)
        stage = "最终预约记录一致性核对"
        if final != after:
            raise ValueError("History changed during second check")
        from smart_simulation import topup_controller
        from threading import Lock
        shadow = [final[0]]
        messages = []
        def mock_submit():
            shadow[0] += 1
            return "SUCCESS"
        status = topup_controller(lambda: shadow[0], lambda: 1, mock_submit, messages.append, Lock(), cap)
        if status != "DONE" or shadow[0] != cap:
            raise ValueError("Controller simulation mismatch")
        notify(f"🧪 联合控制器模拟｜官网已有{final[0]}面｜假设持续有空场，模拟最终{shadow[0]}面｜未真实预约")
        notify(f"🧪 智能预约只读验证｜12/07 枇杷島 18–21｜预约表已有{final[0]}面｜本地上限{cap}面｜最多可补{cap-final[0]}面（实际空余数量未核实）｜两次确认页及三次预约表核对一致｜未真实预约")
    except (Exception, SystemExit) as exc:
        reason = "预约记录不一致" if isinstance(exc, ValueError) else str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        print(f"STOP: {stage} | {reason}", flush=True)
        notify(f"⚠️ 智能预约只读验证停止｜失败阶段：{stage}｜原因：{reason}｜禁止继续｜自动预约OFF｜未真实预约")
        raise SystemExit("Read-only verification stopped") from None

def single_live_test():
    from pathlib import Path
    from history import read_history
    from smart_simulation import topup_controller
    from threading import Lock
    cfg = json.loads(Path(__file__).with_name("config.json").read_text())
    if not (cfg.get("single_live_test_enabled") is True and cfg.get("mode") == "OFF" and os.getenv("BOOKING_MODE") == "OFF" and os.getenv("BOOKING_SINGLE_TEST") == "YES" and os.getenv("BOOKING_SUBMIT") == "YES" and os.getenv("BOOKING_RULES_CONFIRMED") == "YES" and os.getenv("BOOKING_HISTORY_DRY_RUN") != "YES"):
        raise SystemExit("Single live test disabled or permission unverified")
    target = ("2026-12-07", "枇杷島SC第1競技場", "18:00-21:00")
    from smart_simulation import target_counter
    checked_count=None
    def count(*, playwright=None):
        nonlocal checked_count
        history, blocked = read_history(include_eligibility=True, playwright=playwright)
        if checked_count is None:
            checked_count=target_counter(target,history,blocked)
        return checked_count(history,blocked)
    try:
        initial = count()
        print(f"STAGE: initial count={initial}", flush=True)
        if initial != 0:
            raise SystemExit('Single test requires initial target count zero; do not repeat')
        if initial >= 4:
            notify(f"已达预约上限（已有{initial}面，上限4面）")
            return
        attempted = False
        def query_free():
            # Fresh confirmation page, not a cached vacancy count.
            if attempted:
                return 0  # Independent live test is strictly one submission.
            print("STAGE: fresh availability probe", flush=True)
            single_booking(real=False, probe=True)
            return 1
        def submit_one():
            nonlocal attempted
            if attempted:
                raise ValueError("Duplicate live test submission")
            attempted = True
            print("STAGE: entering submission adapter; result not yet known", flush=True)
            return single_booking(real=True, expected_count=initial, read_count=count)
        status = topup_controller(count, query_free, submit_one, lambda m: print(m), Lock(), 4)
        if status != "DONE":
            raise ValueError("Unverified result")
        final = count()
        print(f"STAGE: final count={final}", flush=True)
        if final != initial + int(attempted):
            raise ValueError("History mismatch")
        notify(f"单次实战核对完成｜12/07 枇杷島 18–21｜原有{initial}面｜实际已有{final}面")
    except (Exception, SystemExit) as exc:
        print(f"STOP: {type(exc).__name__}; submission adapter entered={locals().get('attempted', False)}", flush=True)
        notify("⚠️ 单次实战停止｜预约结果或记录异常｜禁止自动重试，请人工核对")
        raise SystemExit("Live test stopped") from None

def history_only_reconcile():
    from pathlib import Path
    from history import read_history
    cfg = json.loads(Path(__file__).with_name("config.json").read_text())
    if cfg.get("mode") != "OFF" or cfg.get("single_live_test_enabled") is not False or os.getenv("BOOKING_SUBMIT") != "NO" or os.getenv("BOOKING_MODE") != "OFF":
        raise SystemExit("Reconciliation requires all submission switches OFF")
    try:
        print("STAGE: read official reservation history once", flush=True)
        history, blocked = read_history(include_eligibility=True)
        target = ("2026-12-07", "枇杷島SC第1競技場", "18:00-21:00")
        n = sum(n for (d,v,t),n in history.items() if d == target[0] and norm(v) == norm(target[1]) and t == target[2])
        print(f"STAGE: official target count={n}", flush=True)
        notify(f"🔎 只读预约核对｜12/07 枇杷島SC第1競技場 18–21｜官网当前已有{n}面｜本次未提交预约｜实战OFF")
    except (Exception, SystemExit) as exc:
        print(f"STOP: history reconciliation failed: {type(exc).__name__}", flush=True)
        notify("⚠️ 只读预约核对失败｜禁止重试｜请人工核对官网｜本次未提交")
        raise SystemExit("History reconciliation stopped") from None

def full_readonly_diagnostic():
    from pathlib import Path
    from history import read_history
    cfg = json.loads(Path(__file__).with_name("config.json").read_text())
    if cfg.get("mode") != "OFF" or cfg.get("single_live_test_enabled") is not False or os.getenv("BOOKING_SUBMIT") != "NO" or os.getenv("BOOKING_MODE") != "OFF":
        raise SystemExit("Diagnostic requires OFF switches")
    def count():
        history, _ = read_history(include_eligibility=True)
        return sum(n for (d,v,t),n in history.items() if d == "2026-12-07" and norm(v) == "枇杷島SC第1競技場" and t == "18:00-21:00")
    stage = "initial history"
    try:
        before = count()
        print(f"STAGE: initial count={before}", flush=True)
        stage = "availability and confirmation selectors"
        single_booking(real=False, probe=True, expected_count=before, force_timeout=os.getenv("BOOKING_FORCE_TIMEOUT") == "YES")
        stage = "final history"
        after = count()
        print(f"STAGE: final count={after}", flush=True)
        if before != after:
            raise ValueError("History changed")
        notify(f"🧪 完整只读诊断通过｜12/07 枇杷島 18–21｜前后均{after}面｜登录框及提交按钮检查通过｜未提交")
    except (Exception, SystemExit) as exc:
        reason = type(exc).__name__
        if isinstance(exc, SystemExit):
            allowed = ("Invalid login ID selector", "Invalid password selector", "Invalid submit button selector", "Search form differs", "Target unavailable or ambiguous", "Confirmation mismatch", "Date or form mismatch")
            reason = next((x for x in allowed if str(exc).startswith(x)), reason)
        print(f"STOP: {stage}: {reason}", flush=True)
        notify(f"⚠️ 完整只读诊断停止｜{stage}｜{reason}｜未提交，停止诊断")
        raise SystemExit("Diagnostic stopped") from None

def main():
    if os.getenv("BOOKING_FULL_DIAGNOSTIC") == "YES":
        full_readonly_diagnostic()
        return
    if os.getenv("BOOKING_HISTORY_ONLY") == "YES":
        history_only_reconcile()
        return
    if os.getenv("BOOKING_SINGLE_TEST") == "YES":
        single_live_test()
    elif os.getenv("BOOKING_HISTORY_DRY_RUN") == "YES":
        history_dry_run()
    else:
        single_booking()

if __name__ == "__main__":
    main()
