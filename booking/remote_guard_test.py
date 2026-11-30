"""Read-only history and remote synthetic lock test. No booking imports."""
import os, json, urllib.request, urllib.error, sys, re
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import time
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
        match = re.search(r"(?:error code[: ]+|error\s+)(1[0-9]{3})\b", raw, re.I)
        ray = e.headers.get("CF-Ray", "")
        ray = ray if re.fullmatch(r"[a-fA-F0-9]+-[A-Z]{3}", ray) else "unavailable"
        category = {401:"authentication rejected",403:"access forbidden; inspect Cloudflare security or Access rules",404:"route missing",429:"rate limited"}.get(e.code,"unexpected HTTP response")
        raise GuardError(f"{action}: HTTP {e.code}; {category}; CF-Ray={ray}; CF-code={match.group(1) if match else 'unknown'}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise GuardError(f"{action}: network/TLS/timeout ({type(e).__name__})") from None
    except (ValueError, UnicodeError):
        raise GuardError(f"{action}: invalid JSON response") from None

def notify(message):
    url = os.environ.get("DISCORD_WEBHOOK_URL", "")
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in ("discord.com", "discordapp.com", "canary.discord.com", "ptb.discord.com") or not parts.path.startswith("/api/webhooks/"):
        raise GuardError("Discord webhook missing or invalid")
    req = urllib.request.Request(url, data=json.dumps({"content":message,"allowed_mentions":{"parse":[]}}).encode(), headers={"Content-Type":"application/json","User-Agent":"NagoyaBookingGuardDiagnostic/1.0"})
    for attempt in range(3):
        try:
            with urllib.request.build_opener(NoRedirect()).open(req, timeout=20) as response:
                print("Discord notification HTTP", response.status, flush=True)
                return
        except urllib.error.HTTPError as e:
            detail = f"Discord HTTP {e.code}"
            retry = e.code == 429 or 500 <= e.code < 600
            delay = 10
            if e.code == 429:
                try:
                    delay = max(10, float(e.headers.get("Retry-After", "10")))
                except ValueError:
                    pass
                if delay > 60:
                    retry = False
        except (urllib.error.URLError, TimeoutError) as e:
            detail = "Discord network failure: " + type(e).__name__
            retry, delay = True, 10
        print(detail, "attempt", attempt+1, flush=True)
        if not retry or attempt == 2:
            raise GuardError(detail) from None
        time.sleep(delay)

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
    if phase == "begin":
        if status.get("state") is not None:
            raise GuardError("Synthetic ID already exists; use verify or a new ID")
        if call("/begin", body).get("accepted") is not True:
            raise GuardError("Synthetic begin rejected")
        guard_result = "模拟锁定已保存"
    else:
        if (status.get("state") or {}).get("phase") != "pending":
            raise GuardError("Expected persisted pending state missing")
        if call("/begin", body).get("accepted") is not False:
            raise GuardError("Duplicate protection failed")
        guard_result = "跨运行锁定保留｜重复请求已阻止"
    print("Cloudflare synthetic test PASS:", guard_result, flush=True)
    now = datetime.now(ZoneInfo("Asia/Tokyo"))
    print("Japan local time:", now.isoformat(), flush=True)
    if now.hour < 8:
        history_result = "官网闭站，跳过只读核对（未验证）"
        print("Official history SKIPPED_CLOSED; not verified", flush=True)
    else:
        try:
            from history import read_history
            counts = read_history()
            history_result = f"官网只读核对成功｜{len(counts)}场"
            print("Official history PASS; sessions:", len(counts), flush=True)
        except Exception as exc:
            raise GuardError("Cloudflare PASS; official history FAILED: "+type(exc).__name__) from None
    notify("🧪 "+guard_result+"｜"+history_result+"｜未执行真实预约")
    print("Synthetic test complete; real booking prohibited", flush=True)

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        detail = str(exc) if isinstance(exc, GuardError) else type(exc).__name__
        print("Guard diagnostic failed:", detail, flush=True)
        try:
            notify("⚠️ 预约保护模拟测试异常｜"+detail+"｜未执行真实预约")
        except Exception as alert:
            print("Discord alert delivery failed:", str(alert) if isinstance(alert, GuardError) else type(alert).__name__, flush=True)
        sys.exit(1)
