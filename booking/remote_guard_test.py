"""Read-only history and remote synthetic lock test. No booking imports."""
import os, json, urllib.request, urllib.error, sys, re
from pathlib import Path
from urllib.parse import urlsplit

class GuardError(Exception):
    pass

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def call(action, body):
    url = os.environ["GUARD_URL"].rstrip("/")
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "nagoya-booking-guard.kyoku0314.workers.dev" or parts.path or parts.query or parts.fragment:
        raise GuardError("GUARD_URL must match deployed HTTPS Worker origin")
    req = urllib.request.Request(url + action, data=json.dumps(body).encode(), headers={
        "Authorization": "Bearer " + os.environ["GUARD_TOKEN"],
        "Content-Type": "application/json", "User-Agent": "NagoyaBookingGuardDiagnostic/1.0"})
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=20) as r:
            result = json.load(r)
            if not isinstance(result, dict):
                raise GuardError("Unexpected response format")
            print("Guard", action, "HTTP", r.status, flush=True)
            return result
    except urllib.error.HTTPError as e:
        raw = e.read(8192).decode("utf-8", "replace")
        match = re.search(r"(?:error code[: ]+|error\\s+)(1[0-9]{3})\\b", raw, re.I)
        ray = e.headers.get("CF-Ray", "")
        ray = ray if re.fullmatch(r"[a-fA-F0-9]+-[A-Z]{3}", ray) else "unavailable"
        category = {401:"authentication rejected",403:"access forbidden; inspect Cloudflare security or Access rules",404:"route missing",429:"rate limited"}.get(e.code,"unexpected HTTP response")
        raise GuardError(f"{action}: HTTP {e.code}; {category}; CF-Ray={ray}; CF-code={match.group(1) if match else 'unknown'}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise GuardError(f"{action}: network/TLS/timeout ({type(e).__name__})") from None
    except (ValueError, UnicodeError):
        raise GuardError(f"{action}: invalid JSON response") from None

def notify(message):
    req = urllib.request.Request(os.environ["DISCORD_WEBHOOK_URL"], data=json.dumps({"content":message,"allowed_mentions":{"parse":[]}}).encode(), headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(req, timeout=20):
        pass

def main():
    cfg = json.loads(Path(__file__).with_name("config.json").read_text())
    if cfg["mode"] != "OFF" or cfg["single_live_test_enabled"] is not False or os.getenv("BOOKING_SUBMIT") != "NO" or os.getenv("BOOKING_MODE") != "OFF":
        raise GuardError("Unsafe configuration")
    phase = sys.argv[1]
    if phase not in ("begin", "verify") or not re.fullmatch(r"[0-9]{1,30}", os.environ["TEST_ID"]):
        raise GuardError("Invalid synthetic test input")
    body = {"id":"test-"+os.environ["TEST_ID"],"before":0}
    status = call("/status", body)
    print("Authenticated read-only connectivity verified", flush=True)
    from history import read_history
    counts = read_history()
    print("Official history read-only verified; sessions:", len(counts), flush=True)
    if phase == "begin":
        if status.get("state") is not None:
            raise GuardError("Synthetic ID already exists; use verify or a new ID")
        if call("/begin", body).get("accepted") is not True:
            raise GuardError("Synthetic begin rejected")
        print("Synthetic pending state saved")
    else:
        if (status.get("state") or {}).get("phase") != "pending":
            raise GuardError("Expected persisted pending state missing")
        if call("/begin", body).get("accepted") is not False:
            raise GuardError("Duplicate protection failed")
        notify("🧪 跨运行模拟安全锁定｜官网预约表只读核对成功｜重复请求已阻止｜未真实预约")
        print("Cross-run duplicate blocked")

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        detail = str(exc) if isinstance(exc, GuardError) else type(exc).__name__
        print("Guard diagnostic failed:", detail, flush=True)
        try:
            notify("⚠️ 预约保护模拟测试异常｜"+detail+"｜未执行真实预约")
        except Exception:
            print("Discord alert delivery failed", flush=True)
        sys.exit(1)
