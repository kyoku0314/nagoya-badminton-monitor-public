"""One Discord webhook message per scan. Only the final receipt advances seen.json."""
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor


class PreviewUncertain(Exception):
    """Discord may have saved the POST, but did not return a usable ID."""


def _body(message):
    data = dict(message) if isinstance(message, dict) else {"content": message}
    full = data.pop("_full_report", None)
    if full is None:
        return json.dumps(data, ensure_ascii=False).encode(), "application/json"
    boundary = uuid.uuid4().hex
    data["attachments"] = [{"id": 0, "filename": "monthly-vacancies.txt"}]
    payload = b"".join([
        f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\nContent-Type: application/json\r\n\r\n'.encode(),
        json.dumps(data, ensure_ascii=False).encode(),
        f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="files[0]"; filename="monthly-vacancies.txt"\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n'.encode(),
        full.encode(), f'\r\n--{boundary}--\r\n'.encode()])
    return payload, "multipart/form-data; boundary=" + boundary


def send_discord(message, label, *, message_id=None, fast=False):
    """Request a saved message receipt. Never retry an uncertain POST in a loop."""
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook:
        print(f"Discord webhook missing; {label} not sent", flush=True)
        return None
    try:
        url = urllib.parse.urlsplit(webhook)
        params = dict(urllib.parse.parse_qsl(url.query))
        path = url.path.rstrip("/")
        if message_id is not None:
            if not re.fullmatch(r"[0-9]{1,22}", str(message_id)):
                return None
            path += "/messages/" + str(message_id)
            params.pop("wait", None)
            message = {**message, "allowed_mentions": {"parse": []}}
        else:
            params["wait"] = "true"
        endpoint = url._replace(path=path, query=urllib.parse.urlencode(params), fragment="").geturl()
        payload, mime = _body(message)
        req = urllib.request.Request(endpoint, data=payload, method="PATCH" if message_id else "POST",
                    headers={"Content-Type": mime, "User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        for attempt in range(2):
            try:
                with urllib.request.urlopen(req, timeout=5 if fast else 15) as response:
                    print(f"Discord {label} status: {response.status}", flush=True)
                    receipt = json.loads(response.read())
                    mid = receipt.get("id") if isinstance(receipt, dict) else None
                    if (response.status == 200 and isinstance(mid, str)
                            and re.fullmatch(r"[0-9]{1,22}", mid)
                            and (message_id is None or mid == message_id)):
                        return mid
                    print("Discord receipt missing or mismatched", flush=True)
                    if fast and message_id is None:
                        raise PreviewUncertain()
                    return None
            except urllib.error.HTTPError as exc:
                print(f"Discord {label} rejected: HTTP {exc.code}", flush=True)
                if fast or attempt:
                    return None
                if exc.code == 429:
                    delay = float(exc.headers.get("Retry-After", "2"))
                    if not 0 <= delay <= 10:
                        return None
                elif message_id and 500 <= exc.code < 600:
                    delay = 1
                else:
                    return None
            except (OSError, http.client.HTTPException) as exc:
                print(f"Discord {label} network error: {type(exc).__name__}", flush=True)
                if fast and message_id is None:
                    raise PreviewUncertain() from None
                if fast or attempt or not message_id:
                    return None
                delay = 1
            time.sleep(delay)
    except (ValueError, TypeError, UnicodeError) as exc:
        print(f"Discord {label} invalid request or receipt: {type(exc).__name__}", flush=True)
        if fast and message_id is None:
            raise PreviewUncertain() from None
    return None


def _preview(rows, user):
    mention = f"<@{user}> " if user.isdigit() else ""
    lines = []
    for v in rows:
        star = "⭐️ " if v["area"] in {"昭和区", "東区", "中区", "千種区", "熱田区"} else ""
        line = f'{v["date"][5:].replace("-", "/")} {v["time"]}  {star}{v["area"]} · {v["venue"]}'
        if len(("\n".join(lines) + line).encode("utf-16-le")) > 3500:
            lines.append("其余新增场次见稍后的分月汇总。")
            break
        lines.append(line)
    return {"content": mention + f"🏸 新增空场 {len(rows)} 条｜仍在扫描，稍后更新本条消息\n" + "\n".join(lines),
            "allowed_mentions": {"users": [user]} if user.isdigit() else {"parse": []}}


class RoundUpdates:
    """Serialize POST/PATCH off the scan thread. Coalesce bursts into the latest view."""
    def __init__(self, send, user):
        self.send = send
        self.user = user
        self.message_id = None
        self.rows = {}
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.finishing = threading.Event()
        self.last_sent = None
        self.future = None
        self.first_ack_ms = None
        self.uncertain = False

    def add(self, rows):
        before = len(self.rows)
        self.rows.update(rows)
        if len(self.rows) == before:
            return
        if self.future:
            self.future.cancel()  # never interrupts a running request
        self.future = self.worker.submit(self._publish, list(self.rows.values()), time.monotonic())

    def _publish(self, rows, started):
        if self.last_sent is not None:
            # A failed preview falls back to the normal end-of-scan report.
            if not self.message_id or self.finishing.wait(max(0, self.last_sent + 2 - time.monotonic())):
                return
        try:
            receipt = self.send(_preview(rows, self.user), "vacancy alert",
                                message_id=self.message_id, fast=True)
            if receipt and not self.message_id:
                self.message_id = receipt
                self.first_ack_ms = round((time.monotonic()-started)*1000)
                print("FIRST_VACANCY_ALERT_ACK_MS", self.first_ack_ms, flush=True)
        except PreviewUncertain:
            self.uncertain = True
            print("::warning::Vacancy alert receipt uncertain. No duplicate POST this round.", flush=True)
        except Exception as exc:
            print("DISCORD_PREVIEW_ERROR", type(exc).__name__, flush=True)
        finally:
            self.last_sent = time.monotonic()

    def finish(self, report):
        self.finishing.set()
        self.worker.shutdown(wait=True)
        if self.uncertain:
            return None
        # No preview edit may outlive, or overwrite, the full monthly report.
        return self.send(report, "monthly monitoring report", message_id=self.message_id)
