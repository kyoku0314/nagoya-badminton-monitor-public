"""Manual single-slot booking. Default dry run; no automatic retries."""
import os
import json
import urllib.request
import re
import unicodedata
from playwright.sync_api import sync_playwright

HOME = "https://www.net.city.nagoya.jp/cgi-bin/sp04001"
def norm(s):
    return unicodedata.normalize("NFKC", s).replace("−", "-").replace(" ", "").replace("\n", "")

def notify(message):
    url = os.getenv("DISCORD_WEBHOOK_URL")
    if not url:
        raise SystemExit("Discord webhook not configured.")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=json.dumps({"content":message}).encode(), headers={"Content-Type":"application/json","User-Agent":"BookingCheck/1.0"}), timeout=15) as response:
            print("Discord notification sent", response.status)
    except Exception:
        raise SystemExit("Discord delivery failed; check logs without retrying booking.")

def main():
    submit = os.getenv("BOOKING_SUBMIT") == "YES"
    if submit and os.getenv("BOOKING_RULES_CONFIRMED") != "YES":
        raise SystemExit("Official automation permission must be confirmed first.")
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(HOME, wait_until="domcontentloaded")
        for name, value in {"syumoku":"024","month":"12","day":"07","kyoyo1":"07","chiiki":"20"}.items():
            field = page.locator(f'select[name="{name}"]')
            if field.count() != 1:
                raise SystemExit("Search form differs; stopped without booking.")
            field.select_option(value)
        page.locator('input[name="joken"][value="1"]').check()
        page.get_by_role("button", name="照会", exact=True).click()
        page.wait_for_url("**/sp04002")
        rows = page.locator("tr").filter(has=page.locator('input[value="予約画面へ"]'))
        matches = []
        for row in rows.all():
            s = norm(row.inner_text())
            if all(x in s for x in ("枇杷島SC第1競技場","12月7日","18:00-21:00")):
                matches.append(row)
        if len(matches) != 1:
            raise SystemExit("Target unavailable or ambiguous; no booking.")
        matches[0].locator('input[value="予約画面へ"]').click()
        page.wait_for_url("**/sp04003")
        s = norm(page.locator("body").inner_text())
        if not all(x in s for x in ("枇杷島SC第1競技場","12月7日","18:00-21:00","バドミントン")):
            raise SystemExit("Confirmation mismatch; no booking.")
        form = page.locator('form[name="user"][action="sp04004"]')
        date_fields = page.locator('input[name="ymd"]')
        dates = date_fields.evaluate_all("(els) => els.map(e => e.value)")
        print("Confirmation date fields found:", len(dates))
        if form.count() != 1 or not dates or set(dates) != {"20261207"}:
            raise SystemExit("Date or form mismatch; no booking.")
        fees = []
        for row in page.locator("tr").all():
            cells = row.locator(":scope > td, :scope > th").all_inner_texts()
            if len(cells) == 2 and re.search(r"(使用料|利用料|料金|付属|附属)", norm(cells[0])):
                m = re.search(r"([0-9,]+)円", norm(cells[1]))
                if m:
                    fees.append(int(m.group(1).replace(",", "")))
        if len(fees) != 2:
            print("Fee table diagnostics (labels only):")
            for cell in page.locator(".RESLABEL2").all_inner_texts():
                if re.search(r"料|金|付属|附属", cell):
                    print(norm(cell))
            raise SystemExit("Fee labels not recognized; no booking.")
        total = sum(fees)
        print(f"Target confirmation matched. Total: JPY {total}")
        if not submit:
            notify(f"【联机测试｜未预约】枇杷島SC第1競技場 12/07 18:00–21:00，页面费用 ¥{total:,}")
            print("DRY_RUN: no credentials entered, no booking submitted.")
            return
        uid, password = os.environ["NAGOYA_USER_ID"], os.environ["NAGOYA_PASSWORD"]
        form.locator('input[name="id"]').fill(uid)
        form.locator('input[name="pass"]').fill(password)
        page.on("dialog", lambda d: d.accept() if d.type == "confirm" and d.message == "予約しますか？" else d.dismiss())
        try:
            form.locator('img.sp031a').click(timeout=10000)
            page.wait_for_url("**/sp04004", timeout=15000)
            if "上記の内容で予約を受付けました。" not in page.locator("body").inner_text():
                raise RuntimeError("Unconfirmed")
        except Exception:
            raise SystemExit("RESULT_UNKNOWN: check official reservation history manually; do not retry.")
        notify(f"【预约成功】枇杷島SC第1競技場 12/07 18:00–21:00，确认页费用 ¥{total:,}")
        print("BOOKING_SUCCESS")
        browser.close()

if __name__ == "__main__":
    main()
