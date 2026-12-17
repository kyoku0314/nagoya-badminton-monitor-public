"""Read-only desktop HTTP date query using observed public form and Check() labels."""
import http.cookiejar
import urllib.request
import urllib.parse
from html.parser import HTMLParser
from desktop_date import HOME, ENTRY, RESULT, norm

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        raise ValueError("Desktop redirect denied")

class Form(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active=False
        self.found=False
        self.fields={}
        self.options={}
        self.select=None
        self.option=None
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=="form":
            self.active=a.get("name")=="user"
            if self.active:
                if a.get("method","").lower()!="post" or urllib.parse.urljoin(ENTRY,a.get("action",""))!=RESULT:
                    raise ValueError("Unexpected desktop form action")
                self.found=True
        if not self.active or "disabled" in a: return
        if tag=="input" and a.get("name"):
            if a.get("type","").lower() not in ("radio","checkbox") or "checked" in a:
                self.fields[a["name"]]=a.get("value","")
        if tag=="select":
            self.select=a.get("name")
            if self.select: self.options[self.select]={}
        if tag=="option" and self.select and "value" in a:
            self.option=a["value"]
            self.options[self.select][self.option]=""
    def handle_data(self,data):
        if self.active and self.select and self.option is not None:
            self.options[self.select][self.option]+=data
    def handle_endtag(self,tag):
        if tag=="option": self.option=None
        if tag=="select": self.select=None
        if tag=="form": self.active=False
    def payload(self,day,whole,pair=False):
        if not self.found: raise ValueError("Desktop form missing")
        fields=dict(self.fields)
        values={"syumoku":"024","month":day.strftime("%m"),"day":day.strftime("%d"),"kyoyo1":"07" if whole else "05","kyoyo2":"00","chiiki":"20"}
        labels={"syumoku":"バドミントン","kyoyo1":"全供用" if whole else "夜間","chiiki":"全地域"}
        for k,v in values.items():
            if v not in self.options.get(k,{}): raise ValueError("Missing observed option "+k)
            if k in labels and norm(self.options[k][v])!=labels[k]: raise ValueError("Option label mismatch "+k)
            fields[k]=v
        for k in ("syumoku","chiiki","kyoyo1","kyoyo2"):
            if k+"nm" not in fields: raise ValueError("Missing label field "+k)
            fields[k+"nm"]=self.options[k][values[k]]
        fields.update(joken="2" if pair else "1",button="照会")
        return fields

class DesktopHTTP:
    def __init__(self):
        self.jar=http.cookiejar.CookieJar()
        self.opener=urllib.request.build_opener(NoRedirect(),urllib.request.HTTPCookieProcessor(self.jar))
        self.form=None
    def fetch(self,url,fields=None):
        if url not in (HOME,ENTRY,RESULT) or (fields is not None)!=(url==RESULT):
            raise ValueError("Desktop public endpoint denied")
        data=None if fields is None else urllib.parse.urlencode(fields,encoding="shift_jis").encode("ascii")
        req=urllib.request.Request(url,data=data,headers={"User-Agent":"Mozilla/5.0","Referer":ENTRY,"Origin":"https://www.net.city.nagoya.jp"})
        with self.opener.open(req,timeout=8) as r:
            if r.geturl()!=url: raise ValueError("Unexpected result URL")
            return r.read().decode("cp932",errors="strict")
    def query(self,day,whole,pair=False):
        try:
            if self.form is None:
                self.jar.clear()
                self.fetch(HOME)
                self.form=Form()
                self.form.feed(self.fetch(ENTRY))
            return self.fetch(RESULT,self.form.payload(day,whole,pair))
        except Exception:
            self.form=None
            raise
