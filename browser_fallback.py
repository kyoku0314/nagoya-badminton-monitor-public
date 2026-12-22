"""Fallback query using a real Chromium browser, without logging in or booking."""
from playwright.sync_api import sync_playwright, TimeoutError as BrowserTimeout
import time

SUBMIT_ATTEMPTS = 0

HOME = "https://www.net.city.nagoya.jp/sporec/index.html"
SEARCH = "https://www.net.city.nagoya.jp/cgi-bin/sp/sps04001"


class PublicPageError(RuntimeError):
    def __init__(self, stage, response):
        super().__init__(f"Public {stage} HTTP {response.status}")
        self.code = response.status
        self.retry_after = response.headers.get("retry-after")


class BrowserSession:
    def __init__(self, *, home_first=False):
        self.home_first = home_first
        self.query_page = None
        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(headless=True)
        self.context = self.browser.new_context(locale="ja-JP", timezone_id="Asia/Tokyo",
            user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")

    def close(self):
        self.browser.close()
        self.playwright.stop()

    def search_page(self, page, limit):
        # Direct public entry avoids the slow homepage-link navigation on every
        # recovery. If the direct form is unavailable, use the official menu.
        if getattr(self, "home_first", False):
            self.home_first = False
        else:
            try:
                response = page.goto(SEARCH, wait_until="domcontentloaded", timeout=limit(8000))
                if response is not None and type(response.status) is int and response.status >= 400:
                    raise PublicPageError("search", response)
                page.locator('form[name="user"]').wait_for(state="attached", timeout=limit(3000))
                return
            except PublicPageError as exc:
                # A busy server needs the monitor's cooldown. Avoid another
                # immediate GET to the same host, and preserve Retry-After.
                if exc.code in (403,429,502,503,504) or exc.retry_after is not None:
                    raise
                print("Browser direct search HTTP", exc.code, flush=True)
            except Exception as exc:
                print("Browser direct search unavailable:", type(exc).__name__, flush=True)
        print("BROWSER_HOME_REENTRY", flush=True)
        response = page.goto(HOME, wait_until="domcontentloaded", timeout=limit(8000))
        if response is not None and response.status >= 400:
            raise PublicPageError("homepage", response)
        link = page.locator('a:has-text("利用日ごとの検索・予約"), a:has(img[alt*="利用日ごと"]), a[href*="sps04001"]')
        try:
            link.first.wait_for(state="attached", timeout=limit(3000))
        except Exception as exc:
            raise RuntimeError("Public search menu missing after DOM wait") from exc
        link.first.click(timeout=limit(8000))
        page.locator('form[name="user"]').wait_for(state="attached", timeout=limit(5000))

    def initial_form(self, deadline):
        def limit(ms):
            remaining = int((deadline-time.monotonic())*1000)
            if remaining <= 0:
                raise TimeoutError("Browser entry budget reached")
            return min(ms, remaining)
        page = self.context.new_page()
        try:
            self.search_page(page, limit)
            return page.content()
        finally:
            page.close()

    def query(self, day, fields, deadline=None):
        def limit(milliseconds):
            if deadline is None:
                return milliseconds
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining <= 0:
                raise TimeoutError("Monitor scan budget reached")
            return min(milliseconds, remaining)
        limit(1000)
        page = getattr(self, 'query_page', None)
        if page is None or page.is_closed():
            page = self.context.new_page()
            self.query_page = page
        else:
            print('BROWSER_PAGE_REUSE', flush=True)
        try:
            page.set_default_timeout(limit(20000))
            self.search_page(page, limit)
            # The site's markup contains multiple forms; the visible date
            # selects are not necessarily descendants of form[name="user"].
            # Resolve visible controls globally rather than by form ancestry.
            for name in ("syumoku", "month", "day", "joken", "kyoyo1", "kyoyo2", "chiiki"):
                page.set_default_timeout(limit(20000))
                value = fields.get(name)
                if value is None:
                    continue
                candidates = page.locator(f'select[name="{name}"], input[name="{name}"]')
                visible = candidates.filter(visible=True)
                if name != "kyoyo2":
                    visible.first.wait_for(state="visible", timeout=limit(15000))
                if not visible.count():
                    if name == "kyoyo2":
                        continue
                    raise RuntimeError(f"Visible control missing: {name}; DOM matches={candidates.count()}")
                element = visible.first
                tag = element.evaluate("(el) => el.tagName.toLowerCase()")
                kind = element.get_attribute("type")
                if tag == "select":
                    element.select_option(value=str(value), timeout=limit(5000))
                elif kind in ("radio", "checkbox"):
                    option = page.locator(f'input[name="{name}"][value="{value}"]').filter(visible=True)
                    if not option.count():
                        raise RuntimeError(f"Option missing: {name}={value}")
                    option.first.check(timeout=limit(5000))
                else:
                    element.fill(str(value), timeout=limit(5000))
            page.set_default_timeout(limit(20000))
            selected = page.evaluate("""() => Object.fromEntries(
                ['syumoku','month','day','joken','kyoyo1','kyoyo2','chiiki'].map(n => {
                    const items = Array.from(document.querySelectorAll('[name="' + n + '"]'));
                    const el = items.find(e => e.getClientRects().length && e.type !== 'hidden');
                    return [n, el?.type === 'radio'
                        ? items.find(e => e.checked)?.value ?? null : el?.value ?? null];
                })
            )""")
            print(f"Browser form selections: {selected}", flush=True)
            for name in ("syumoku", "month", "day", "joken", "kyoyo1", "chiiki"):
                if selected.get(name) != fields.get(name):
                    raise RuntimeError(f"Selection mismatch: {name}={selected.get(name)} expected {fields.get(name)}")
            submit = page.locator('input[name="button"], button[name="button"]').filter(visible=True)
            if not submit.count():
                raise RuntimeError("Visible public query submit missing")
            # Use the actual submit control so the site's validation and
            # hidden label population execute before the POST.
            global SUBMIT_ATTEMPTS
            SUBMIT_ATTEMPTS += 1
            print("MOBILE_BROWSER_QUERY_SUBMIT_ATTEMPT", flush=True)
            with page.expect_response(lambda response: response.request.method == "POST"
                    and response.url.split("?")[0].endswith("/sps04002"), timeout=limit(15000)) as pending:
                submit.first.click(timeout=limit(12000))
            response = pending.value
            print("BROWSER_QUERY_RESPONSE", response.status, flush=True)
            if response.status != 200:
                raise PublicPageError("query", response)
            # A click can trigger a delayed navigation. Wait for the actual
            # results marker, not merely the previous page's load state.
            page.get_by_text("空き検索結果", exact=False).first.wait_for(
                state="attached", timeout=limit(15000)
            )
            page.wait_for_load_state("domcontentloaded", timeout=limit(15000))
            return page.content()
        except Exception as exc:
            # Screenshots on failed navigation consumed another five seconds
            # and were not published. Log a short safe diagnostic instead.
            print("Browser query failed:", type(exc).__name__, str(exc).splitlines()[0][:180] if isinstance(exc, RuntimeError) else "", flush=True)
            self.home_first = True
            self.query_page = None
            page.close()
            raise
