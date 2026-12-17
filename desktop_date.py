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

def parse_desktop(body, tables, day, whole):
    compact=norm(body)
    slot="全供用" if whole else "夜間"
    if "空き検索結果" not in compact or "サービス時間外" in compact:
        raise ValueError("Desktop result marker missing")
    if not re.search(r"希望日[:：]?0?"+str(day.month)+r"月0?"+str(day.day)+r"日",compact):
        raise ValueError("Desktop date not echoed")
    if "バドミントン" not in compact or "全地域" not in compact or not re.search("供用区分1[:：]?"+slot,compact):
        raise ValueError("Desktop query scope not echoed")
    if re.search(r"翌日|次ページ|次へ|次のページ",compact):
        raise ValueError("Desktop result may span dates or pages")
    if "空き施設がないか、空き照会可能期間外です" in compact:
        return []
    rows=[]
    for table in tables:
        header=None
        for row in table:
            cells=[norm(x) for x in row]
            if all(any(label in x for x in cells) for label in ("施設","地域","供用区分")):
                header=[next(i for i,x in enumerate(cells) if label in x) for label in ("施設","地域","供用区分")]
                continue
            if header is None or len(cells)<=max(header):
                continue
            venue,area,period=[cells[i] for i in header]
            m=re.search(r"(\d{1,2}):(\d{2})[-−ー~～〜–—](\d{1,2}):(\d{2})",period)
            if not m or not venue or not area:
                raise ValueError("Desktop incomplete row")
            h,mi,j,n=map(int,m.groups())
            if not (0<=h<24 and 0<=j<=24 and 0<=mi<60 and 0<=n<60 and h*60+mi<j*60+n and (j<24 or n==0)):
                raise ValueError("Desktop invalid time")
            rows.extend(["No.","施設",venue,"地域",area,"供用区分",f"{h:02}:{mi:02}-{j:02}:{n:02}"])
    if not rows:
        raise ValueError("Desktop result table unrecognized")
    return rows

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
            if pair: raise ValueError("Pair result parser not yet verified")
            rows=parse_desktop(body,tables,day,whole)
            self.home_first=False
            return rows
        except Exception:
            self.home_first=True
            raise
