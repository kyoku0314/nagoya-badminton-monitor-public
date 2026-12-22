"""Anonymous availability preview. Never follow the reservation submit action."""
import json
import os
import re
import time
import unicodedata
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from playwright.sync_api import sync_playwright

ROOT = "https://www.net.city.nagoya.jp/cgi-bin/"
JST = ZoneInfo("Asia/Tokyo")


def clean(text):
    return "".join(unicodedata.normalize("NFKC", text).split()).replace("−","-")


def fields(lines):
    # The public page can put two charge labels in adjacent cells of one row.
    lines=[part for line in lines for part in re.split(r"(?<=円)(?=附属料金|付属料金|使用料|合計)",clean(line))]
    result = {}
    rules = {
        "total_yen": r"(?:合計金額|料金合計|使用料合計|合計料金|支払金額|お支払金額|合計):?[¥￥]?([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)円",
        "fee_yen": r"(?:使用料|利用料|利用料金|施設使用料|料金|施設利用料):?[¥￥]?([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)円",
        "additional_yen": r"(?:附属料金|付属料金):?[¥￥]?([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)円",
        "available": r"(?:空き面数|空面数|空き数|残面数):?([0-9]+)面?",
        "requested": r"(?:予約面数|申込面数|申請面数|利用面数|使用面数):?([0-9]+)面?",
    }
    for key, pattern in rules.items():
        matches = {int(m[1].replace(",","")) for line in lines
                   if (m:=re.fullmatch(pattern,clean(line)))}
        result[key] = next(iter(matches)) if len(matches)==1 else None
    return result


def preview(day, venue, slot):
    from safety_controller import safety_config
    if not safety_config() or os.getenv("BOOKING_SINGLE_TEST")!="NO":
        raise ValueError("OFF/NO required")
    now=datetime.now(JST)
    d=date.fromisoformat(day)
    if now.hour<8 or not 0<=(d-now.date()).days<=92 or not clean(venue) or not re.fullmatch(r"[0-9]{2}:[0-9]{2}-[0-9]{2}:[0-9]{2}",slot):
        raise ValueError("Invalid preview target or closed")
    deadline=time.monotonic()+25
    def remaining():
        ms=int((deadline-time.monotonic())*1000)
        if ms<=0:
            raise TimeoutError("Preview deadline")
        return ms
    with sync_playwright() as pw:
        browser=pw.chromium.launch(timeout=remaining())
        try:
            page=browser.new_page(service_workers="block")
            steps=[("GET","sp04001"),("POST","sp04002"),("POST","sp04003")]
            def restrict(route):
                r=route.request
                if (steps and r.is_navigation_request() and r.frame==page.main_frame
                        and (r.method,r.url)==(steps[0][0],ROOT+steps[0][1])):
                    steps.pop(0)
                    return route.continue_()
                return route.abort()
            page.route("**/*",restrict)
            page.goto(ROOT+"sp04001",wait_until="domcontentloaded",timeout=remaining())
            for name,value in dict(syumoku="024",month=d.strftime("%m"),day=d.strftime("%d"),kyoyo1="07",chiiki="20").items():
                if page.locator(f'select[name="{name}"]').select_option(value,timeout=remaining())!=[value]:
                    raise ValueError("Selection mismatch")
            page.locator('input[name="joken"][value="1"]').check(timeout=remaining())
            page.get_by_role("button",name="照会",exact=True).click(timeout=remaining())
            page.wait_for_url(ROOT+"sp04002",timeout=remaining())
            print("PUBLIC_RESULTS",flush=True)
            selector='input[value="予約画面へ"]'
            result=page.locator("tr").filter(has=page.locator(selector))
            def matches(text):
                return (clean(venue) in text and slot in text and
                        re.search(rf"(?<![0-9])0?{d.month}月0?{d.day}日",text))
            rows=[row for row in result.all() if matches(clean(row.inner_text(timeout=remaining())))]
            if len(rows)!=1:
                raise ValueError("No unique vacancy")
            result_text=clean(rows[0].inner_text(timeout=remaining()))
            rows[0].locator(selector).click(timeout=remaining())
            page.wait_for_url(ROOT+"sp04003",timeout=remaining())
            body=page.locator("body").inner_text(timeout=remaining())
            dates=page.locator('input[name="ymd"]').evaluate_all("xs=>xs.map(x=>x.value)")
            if (steps or not matches(clean(body)) or "バドミントン" not in clean(body)
                    or set(dates)!={d.strftime("%Y%m%d")} or
                    page.locator('form[name="user"][action="sp04004"]').count()!=1):
                raise ValueError("Confirmation mismatch")
            form=page.locator('form[name="user"][action="sp04004"]')
            names=form.evaluate("f=>Array.from(f.elements,e=>e.name).filter(n=>/^[a-zA-Z0-9_]{1,30}$/.test(n))")
            print("CONFIRMATION_FIELD_NAMES",json.dumps(sorted(set(names))),flush=True)
            # Use form.elements: the site's legacy markup can place associated
            # controls outside the form's DOM subtree.
            evidence=form.evaluate("""f=>Array.from(f.elements).filter(e=>
                ['sh_cd','kyo_cd','sy_cd','men','ymd'].includes(e.name)).map(e=>
                [e.name,e.type,/^[0-9]{1,8}$/.test(e.value)?e.value:null])""")
            # Return only a classification of the public field, never arbitrary data.
            men=form.evaluate("""f=>Array.from(f.elements).filter(e=>e.name==='men').map(e=>{
                const v=e.value.normalize('NFKC').trim()
                return v===''?'EMPTY':/^[0-9]{1,3}(面)?$/.test(v)?v:'OTHER'
            })""")
            # Inspect static page logic only. Never invoke Check or infer consent.
            logic=page.evaluate(r"""() => {
                const src=Array.from(document.scripts,s=>s.textContent).join('\n');
                const check=typeof window.Check==='function'?String(window.Check):'';
                const status=s=>/\bmen\s*\.\s*value\s*=\s*(['"]?)1\1\s*(?:;|$)/m.test(s)
                    ?'LITERAL_ONE':/\bmen\b/i.test(s)?'REFERENCED':'NO_REFERENCE';
                return [check?status(check):'NOT_LOADED',status(src)]
            }""")
            print("PUBLIC_MEN_LOGIC",logic,flush=True)
            print("PUBLIC_MEN_CLASS",men,flush=True)
            print("PUBLIC_FIELD_STRUCTURE",json.dumps(evidence),flush=True)
            public={}
            for name,pattern in (("sh_cd",r"[0-9]{4}"),("kyo_cd",r"[0-9]{2}"),("sy_cd",r"[0-9]{3}")):
                vals=[v for k,kind,v in evidence if k==name and kind=="hidden"]
                if len(vals)==1 and re.fullmatch(pattern,vals[0] or ""):
                    public[name]=vals[0]
            print("PUBLIC_FORM_CODES",json.dumps(public),flush=True)
            lines=body.splitlines()
            print("PUBLIC_SINGLE_INSTRUCTION", any(re.search(r"(?:1回|一回|申込|予約).{0,16}(?:1面|一面)",clean(x)) for x in lines),flush=True)
            # A single vacancy on the result row does not prove a requested quantity.
            for value in re.findall(r"(?:空き面数|空面数|空き数|残面数):?[0-9]+面?",result_text):
                lines.append(value)
            for line in lines:
                label=clean(line)
                if len(label)<=70 and re.search("面|数量|単位|コート|利用数|申込数|件数|区分|付属|附属|円",label):
                    print("PUBLIC_LABEL",label,flush=True)
            print("PUBLIC_QUANTITY_CONTROLS",page.locator("select").evaluate_all(
                "xs=>xs.map(x=>x.name).filter(n=>/^[a-zA-Z0-9_]{1,24}$/.test(n))"),flush=True)
            remaining()
            return dict(date=day,venue=venue,time=slot,booking_authorized=False,public_codes=public,**fields(lines))
        finally:
            browser.close()


if __name__=="__main__":
    current=datetime.now(JST)
    seen=json.loads(Path("seen.json").read_text())
    rows=[r for r in seen.values() if 0<=(current-datetime.fromisoformat(r["observed_at"])).total_seconds()<=1800
          and date.fromisoformat(r["date"])>current.date()]
    if not rows:
        raise SystemExit("No fresh vacancy")
    row=min(rows,key=lambda r:(r["venue"]!="昭和SC第1競技場",r["time"]!="18:00-21:00",r["date"]))
    print("PREVIEW_TARGET",row["date"],row["venue"],row["time"],flush=True)
    print("PUBLIC_PREVIEW",json.dumps(preview(row["date"],row["venue"],row["time"]),ensure_ascii=False))
