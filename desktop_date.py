"""Anonymous desktop date search; fail closed on unknown form or result."""
import re
import time
import unicodedata
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright

HOME="https://www.net.city.nagoya.jp/sporec/index.html"
ENTRY="https://www.net.city.nagoya.jp/cgi-bin/sp04001"
RESULT="https://www.net.city.nagoya.jp/cgi-bin/sp04002"

def norm(s):
    return "".join(unicodedata.normalize("NFKC",s).split())

def parse_desktop_dates(body,tables,day,whole,*,pair=False):
    import datetime as dt
    compact=norm(body)
    slot="全供用" if whole else "夜間"
    expected=[day,day+dt.timedelta(days=1)] if pair else [day]
    if "空き検索結果" not in compact or "サービス時間外" in compact:
        raise ValueError("Desktop result marker missing")
    header=r"希望日[:：]?0?"+str(day.month)+r"月0?"+str(day.day)+r"日"+("とその翌日" if pair else "(?!とその翌日)")
    if not re.search(header,compact) or "バドミントン全地域" not in compact or not re.search("供用区分1[:：]?"+slot,compact):
        raise ValueError("Desktop query scope not echoed")
    if re.search(r"次ページ|次へ|次のページ",compact):
        raise ValueError("Desktop result may span pages")
    result={d:[] for d in expected}
    empty="空き施設がないか、空き照会可能期間外です" in compact
    found_table=False
    for table in tables:
        header=None
        for row in table:
            cells=[norm(x) for x in row]
            labels=("No.","地域","施設","月日","供用区分")
            if all(x in cells for x in labels):
                if found_table: raise ValueError("Multiple desktop result tables")
                found_table=True
                header=[cells.index(x) for x in labels]
                continue
            if header is None: continue
            if not any(cells): continue
            if len(cells)<=max(header): raise ValueError("Incomplete desktop row")
            number,area,venue,date,period=[cells[i] for i in header]
            m=re.fullmatch(r"(\d{1,2})月(\d{1,2})日",date)
            matches=[d for d in expected if m and (d.month,d.day)==tuple(map(int,m.groups()))]
            t=re.search(r"(\d{1,2}):(\d{2})[-−ー~～〜–—](\d{1,2}):(\d{2})",period)
            if len(matches)!=1 or not number.isdigit() or not area or not venue or not t:
                raise ValueError("Desktop row date or fields invalid")
            h,mi,j,n=map(int,t.groups())
            if not (0<=h<24 and 0<=j<=24 and 0<=mi<60 and 0<=n<60 and h*60+mi<j*60+n and (j<24 or n==0)):
                raise ValueError("Desktop invalid time")
            result[matches[0]].extend(["No.","施設",venue,"地域",area,"供用区分",f"{h:02}:{mi:02}-{j:02}:{n:02}"])
    if empty:
        if found_table: raise ValueError("Conflicting desktop empty and table")
        # A compound empty response does not establish both dates independently.
        return {} if pair else result
    if not found_table or not any(result.values()):
        raise ValueError("Desktop result table unrecognized")
    # Dates absent from a pair response require independent confirmation.
    return {d:rows for d,rows in result.items() if rows}

def parse_desktop(body,tables,day,whole):
    return parse_desktop_dates(body,tables,day,whole)[day]

class DesktopDateSession:
    def __init__(self):
        self.p=sync_playwright().start()
        self.browser=self.p.chromium.launch(headless=True)
        self.context=self.browser.new_context(locale="ja-JP",timezone_id="Asia/Tokyo")
        self.page=self.context.new_page()
        self.home_first=True
        def guard(route):
            req=route.request
            u=urlsplit(req.url)
            if req.method not in ("GET","HEAD") and (req.method!="POST" or req.url!=RESULT):
                return route.abort()
            if req.is_navigation_request() and req.url not in (HOME,ENTRY,RESULT):
                return route.abort()
            return route.continue_()
        self.context.route("**/*",guard)
    def close(self):
        self.browser.close()
        self.p.stop()
    def query(self,day,whole,deadline,*,pair=False,evidence=False):
        def limit(ms):
            remaining=int((deadline-time.monotonic())*1000)
            if remaining<=0: raise TimeoutError("Desktop date budget")
            return min(ms,remaining)
        p=self.page
        try:
            if self.home_first:
                print("DESKTOP_DATE_HOME_REENTRY",flush=True)
                p.goto(HOME,wait_until="domcontentloaded",timeout=limit(8000))
                link=p.locator('a[href$="sp04001"]')
                if link.count()!=1: raise ValueError("Homepage menu not unique")
                link.click(timeout=limit(5000))
                p.wait_for_url(ENTRY,timeout=limit(8000))
            else:
                p.goto(ENTRY,wait_until="domcontentloaded",timeout=limit(8000))
            for name,label in (("syumoku","バドミントン"),("kyoyo1","全供用" if whole else "夜間"),("chiiki","全地域")):
                el=p.locator(f'select[name="{name}"]').filter(visible=True)
                if el.count()!=1: raise ValueError("Desktop select missing "+name)
                options=el.locator("option").evaluate_all("(es)=>es.map(e=>({v:e.value,t:e.textContent}))")
                matches=[o["v"] for o in options if norm(o["t"])==label]
                print("DESKTOP_DATE_OPTIONS",name,options,flush=True)
                if len(matches)!=1: raise ValueError("Desktop option not uniquely verified: "+name+" "+label)
                el.select_option(value=matches[0],timeout=limit(3000))
            for name,value in (("month",day.month),("day",day.day)):
                el=p.locator(f'select[name="{name}"]').filter(visible=True)
                options=el.locator("option").evaluate_all("(es)=>es.map(e=>e.value)")
                matches=[v for v in options if v.isdigit() and int(v)==value]
                if len(matches)!=1: raise ValueError("Desktop date option missing")
                el.select_option(value=matches[0],timeout=limit(3000))
            radio=p.locator('input[type="radio"][name="joken"][value="'+("2" if pair else "1")+'"]').filter(visible=True)
            if radio.count()!=1: raise ValueError("Desktop single date control missing")
            radio.check(timeout=limit(3000))
            optional=p.locator('select[name="kyoyo2"]').filter(visible=True)
            if optional.count()==1:
                options=optional.locator("option").evaluate_all("(es)=>es.map(e=>({v:e.value,t:e.textContent}))")
                blank=[o["v"] for o in options if o["v"]=="00" and norm(o["t"]) in ("","--","−−","ーー","未選択")]
                if len(blank)!=1: raise ValueError("Desktop optional slot unknown")
                optional.select_option(value=blank[0],timeout=limit(3000))
            submit=p.locator('input[value="照会"], input[type="image"][alt="照会"], button:has-text("照会")').filter(visible=True)
            if submit.count()!=1: raise ValueError("Desktop inquiry control missing")
            submit.click(timeout=limit(5000))
            p.wait_for_url(RESULT,timeout=limit(8000))
            p.get_by_text("空き検索結果",exact=False).first.wait_for(state="attached",timeout=limit(5000))
            body=p.locator("body").inner_text(timeout=limit(3000))
            tables=p.locator("table").evaluate_all("(ts)=>ts.map(t=>Array.from(t.rows).map(r=>Array.from(r.cells).map(c=>c.innerText)))")
            if evidence:
                self.home_first=False
                return {"body":body,"tables":tables,"html":p.content(),"pair":pair}
            rows=parse_desktop_dates(body,tables,day,whole,pair=True) if pair else parse_desktop(body,tables,day,whole)
            self.home_first=False
            return rows
        except Exception:
            self.home_first=True
            raise
