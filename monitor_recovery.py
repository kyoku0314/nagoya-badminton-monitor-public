"""Scheduling hints and notice receipts. None of this data authorizes a booking."""
import json
from datetime import datetime
from pathlib import Path
import time
from site_calendar import JST

NOTICE = Path("monitor_year_end.json")
PENDING_NOTICE = Path("monitor_year_end_run.json")


class MobilePacer:
    """Space public query starts across both transports, including retries.

    A bucket holds five starts and refills one every three seconds.
    Slow calls and cooldowns replenish it across transports. This local
    pacing choice is independent of server-directed backoff.
    """
    BURST = 5
    INTERVAL = 3.

    def __init__(self):
        self.starts = 0
        self.last = None
        self.tokens = self.BURST
        self.waited = 0.

    def ready(self, deadline, reserve):
        now = time.monotonic()
        tokens = self.tokens
        if self.last is not None:
            tokens = min(self.BURST, tokens + (now-self.last)/self.INTERVAL)
        delay = max(0., (1-tokens)*self.INTERVAL)
        if now+delay+reserve >= deadline:
            return False
        if delay:
            time.sleep(delay)
            self.waited += delay
            now = time.monotonic()
            if now+reserve >= deadline:
                return False
        self.last = now
        self.tokens = max(0., tokens-1)
        self.starts += 1
        return True


def notice_event(now):
    """One shutdown and one reopening per winter, across independent Actions runners."""
    if now.month == 12 and now.day >= 29:
        return f"{now.year}-closed"
    if now.month == 1 and now.day <= 3:
        return f"{now.year-1}-closed"
    if now.month == 1 and now.day >= 4:
        return f"{now.year-1}-open"
    return None


def notice_due(now):
    event = notice_event(now)
    if not event:
        return False
    saved = json.loads(NOTICE.read_text()) if NOTICE.exists() else {}
    if event.endswith("-open") and now.day > 4 and saved.get("event") != f"{now.year-1}-closed":
        return False
    return saved.get("event") != event


def acknowledge_notice(now):
    # Persist only after a positive Discord receipt. The Actions state writer
    # runs even if a later job step fails or no date scan occurred.
    PENDING_NOTICE.write_text(json.dumps({"event":notice_event(now),"at":int(now.timestamp())})+"\n")


def streaks(health, retry_dates):
    old = health.get("gap_streaks", {})
    old = old if isinstance(old,dict) else {}
    def previous(day):
        count = old.get(day)
        if type(count) is int and 0 < count <= 999:
            return count
        previous_dates = health.get("retry_dates")
        return int(isinstance(previous_dates,list) and day in previous_dates)
    return {day:min(999,previous(day)+1) for day in retry_dates}


def urgent_dates(health, successes, offered, now):
    """Prioritize consecutive misses and dates about to exceed 30 min.
    Ignore timestamps from the overnight break to preserve pair efficiency.
    """
    misses = streaks(health, offered)
    repeated = {d for d,n in misses.items() if n>=3}  # already missed twice
    stale = {d for d in offered if d in successes and
             1200 <= now.timestamp()-successes[d] and
             datetime.fromtimestamp(successes[d],JST).date()==now.date()}
    return repeated,stale


def comparison_history(previous, queue, conflicts, calendars, now):
    """Count distinct live desktop checks. Carry context only while the exact
    discrepancy remains open. Cache hits and repeated copies never increment it.
    """
    active = {(r["date"],r["venue"],r["time"]) for r in queue}
    history = {}
    for row in previous if isinstance(previous,list) else ():
        if not isinstance(row,dict):
            continue
        key = tuple(row.get(k) for k in ("date","venue","time"))
        if (all(isinstance(k,str) for k in key) and key in active and
                type(row.get("last")) is int and 0<=now.timestamp()-row["last"]<86400 and
                type(row.get("checks")) is int and row["checks"]>0 and
                type(row.get("count")) is int and row["count"]>=0):
            history[key] = row
    changed = {(d,v,s) for d,s,v,_ in conflicts}
    for probe in calendars:
        venue = probe["venue"]
        for day,slots in probe["dates"].items():
            for slot,cell in slots.items():
                key = day,venue,slot
                if key not in active:
                    continue
                # A new zero invalidates any older positive even when the
                # mobile source still cannot prove agreement.
                if key not in changed:
                    if cell["status"] in ("NO_VACANCY","AVAILABLE","UNPUBLISHED","UNAVAILABLE_MARK"):
                        history.pop(key,None)
                    continue
                count = cell["count"]
                old = history.get(key,{})
                at = int(probe["at"])
                if at <= old.get("last",0) or type(count) is not int or count<0:
                    continue
                same_direction = (count>0)==(old.get("count",0)>0)
                checks = old.get("checks",0)+1 if same_direction else 1
                history[key] = dict(date=day,venue=venue,time=slot,last=at,count=count,checks=checks)
    return [history[k] for k in sorted(history)]


def comparison_label(row, history, now, *, listed=False):
    for item in history:
        if all(row[k]==item[k] for k in ("date","venue","time")):
            stamp=datetime.fromtimestamp(item["last"], JST)
            if not 0<=now.timestamp()-stamp.timestamp()<86400:
                break
            if listed and item["count"]>0:
                direction = "本轮手机已列出，待电脑复核"
            else:
                prior = "电脑有场、手机未列出" if item["count"] else "手机有场、电脑为零"
                direction = f"此前比对{prior} {item['checks']} 次"
            return (f" · {direction}"
                    f" · 上次电脑实测 {stamp:%m/%d %H:%M} {item['count']} 面（仅供复核）")
    return " · 本轮手机已列出，待电脑复核" if listed else ""
