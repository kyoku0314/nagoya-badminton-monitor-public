"""Desktop public query transport. Never submits booking or follows redirects."""
import http.cookiejar
import urllib.request
import urllib.parse
from html.parser import HTMLParser

BASE = "https://www.net.city.nagoya.jp/cgi-bin/"
FILTER = set("syorikbn area kana shselect sisetu smselect syumoku month day time virtline tran_div system1 system2".split())
ENTRY = set("sisetu syumoku page month day time virtline tran_div system1 system2 sisetunm syumokunm timenm rimon riday sub0".split())

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RuntimeError("Redirect denied")

class Session:
    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def request(self, path, fields=None):
        if path not in ("sp05001", "sp05002"):
            raise ValueError("Read-only endpoint denied")
        if fields is None:
            if path != "sp05001":
                raise ValueError("Missing query")
        elif path == "sp05001":
            if set(fields) != FILTER or fields["syorikbn"] not in ("02", "04", "05"):
                raise ValueError("Invalid filter")
        elif set(fields) != ENTRY or fields["syumoku"] != "024" or fields["time"] != "1" or fields["sub0"] != "0" or fields["page"].strip():
            raise ValueError("Invalid public query")
        data = None if fields is None else urllib.parse.urlencode(fields, encoding="shift_jis").encode("ascii")
        req = urllib.request.Request(BASE + path, data=data, headers={"User-Agent":"Mozilla/5.0", "Referer":BASE+"sp05001", "Origin":"https://www.net.city.nagoya.jp"})
        with self.opener.open(req, timeout=25) as response:
            if response.geturl() != BASE + path:
                raise RuntimeError("Unexpected URL")
            return response.read().decode("cp932", errors="strict")

if __name__ == "__main__":
    html = Session().request("sp05001")
    if "sp05002" not in html or "virtline" not in html:
        raise RuntimeError("Desktop entry form not recognized")
    print("Desktop public entry verified; no booking submitted")
