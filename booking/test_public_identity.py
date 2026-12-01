import unittest
from playwright.sync_api import sync_playwright
from public_identity import visible_identity, extract

class Tests(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(visible_identity(["施設","試験競技場","地域","試験区","供用区分","夜間 18:00～21:00"]),("試験競技場","試験区","18:00-21:00"))
    def test_time_formats(self):
        for period in ("１８：００ ～ ２１：００","18:00 - 21:00","18:00〜21:00","18:00−21:00","18:00–21:00"):
            with self.subTest(period=period):
                self.assertEqual(visible_identity(["施設","A","地域","B","供用区分",period]),("A","B","18:00-21:00"))
    def test_global(self):
        self.assertIsNone(visible_identity(["施設","全地域","地域","試験区","供用区分","18:00-21:00"]))
    def test_duplicate(self):
        self.assertIsNone(visible_identity(["施設","A","施設","B","地域","C","供用区分","18:00-21:00"]))
    def test_bad_time(self):
        self.assertIsNone(visible_identity(["施設","A","地域","B","供用区分","21:00-18:00"]))
    def test_dom(self):
        def fixture(name,code):
            hidden="".join(f'<input type="hidden" name="{k}" value="{v}">' for k,v in dict(sh_cd=code,kyo_cd="05",sy_cd="024",ymd="20261201",sisetunm="全地域").items())
            return f'<section><div>施設</div><div>{name}</div><div>地域</div><div>試験区</div><div>供用区分</div><div>18:00-21:00</div><form>{hidden}</form></section>'
        with sync_playwright() as p:
            browser=p.chromium.launch()
            try:
                page=browser.new_page(java_script_enabled=False)
                page.route("**/*",lambda route:route.abort())
                rows=extract(page,fixture("A","0001")+fixture("B","0002"),"2026-12-01")
                self.assertEqual({(r[1],r[2]) for r in rows},{("A","0001"),("B","0002")})
                self.assertEqual(extract(page,fixture("A","0001"),"2026-12-02"),[])
            finally: browser.close()
if __name__=="__main__": unittest.main()
