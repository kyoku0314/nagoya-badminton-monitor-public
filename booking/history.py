import os
import re
import unicodedata
from collections import Counter
from contextlib import nullcontext, ExitStack
from datetime import datetime, date
from zoneinfo import ZoneInfo
from playwright.sync_api import sync_playwright

def norm(s):
    return unicodedata.normalize("NFKC", s).replace("−", "-").strip()

def read_history(*, include_eligibility=False, playwright=None):
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    counts = Counter()
    seen = set()
    blocked = set()
    with (nullcontext(playwright) if playwright is not None else sync_playwright()) as p, ExitStack() as cleanup:
        browser = p.chromium.launch()
        cleanup.callback(browser.close)
        page = browser.new_page(timezone_id="Asia/Tokyo")
        page.goto("https://www.net.city.nagoya.jp/cgi-bin/sp06001")
        page.locator('input[name="id"][type="text"]').fill(os.environ["NAGOYA_USER_ID"])
        page.locator('input[name="pass"][type="password"]').fill(os.environ["NAGOYA_PASSWORD"])
        for field, value in (("year", today.year), ("month", today.month), ("day", today.day)):
            page.locator(f'select[name="{field}"]').select_option(label=str(value))
        page.locator('input[name="B1"][type="submit"]').click()
        page.wait_for_url("**/sp06002")
        for _ in range(100):
            rows = page.locator("tr").evaluate_all("(rows) => rows.map(r => Array.from(r.children).filter(c => c.tagName === 'TD').map(c => c.innerText + (Array.from(c.querySelectorAll('input,button')).some(b => (b.value || b.innerText || '').trim() === '取消') ? '取消' : '')))")
            found = 0
            for raw in rows:
                cells = [norm(c) for c in raw]
                if len(cells) != 11 or not cells[0].isdigit():
                    continue
                found += 1
                number = int(cells[0])
                if number in seen or number != len(seen)+1:
                    raise ValueError("History pagination inconsistent")
                seen.add(number)
                if cells[2] != "バドミントン":
                    continue
                m = re.fullmatch(r"(\d+)月(\d+)日", cells[3].replace(" ", ""))
                t = re.search(r"\d{2}:\d{2}-\d{2}:\d{2}", cells[4].replace(" ", ""))
                if not m or not t or not cells[5].isdigit() or cells[8] != "予約状態":
                    raise ValueError("Unrecognized reservation row")
                month, day = map(int, m.groups())
                d = date(today.year + ((month,day)<(today.month,today.day)),month,day)
                key = (d.isoformat(), cells[1], t.group())
                counts[key] += int(cells[5])
                if "取消" not in cells[9]:
                    blocked.add(key)
            if not found:
                raise ValueError("No verified reservation rows")
            next_page = page.locator('input[name="afimage"][type="image"]')
            if next_page.count() == 0:
                return (counts, blocked) if include_eligibility else counts
            if next_page.count() != 1:
                raise ValueError("Ambiguous pagination")
            with page.expect_navigation():
                next_page.click()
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
