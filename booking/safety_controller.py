"""No live submission adapter. All decisions explicitly prohibit real booking."""
import time
import os
import json
from pathlib import Path

def safety_config():
    c=json.loads(Path(__file__).with_name("config.json").read_text())
    return c.get("mode")=="OFF" and c.get("single_live_test_enabled") is False and os.getenv("BOOKING_MODE")=="OFF" and os.getenv("BOOKING_SUBMIT")=="NO"

def preflight(body, transport, alert, *, clock=time.time):
    def stop(reason):
        try: alert("⚠️ 预约安全演练停止｜"+reason+"｜未实际预约")
        except Exception: print("Alert delivery failed",flush=True)
        return {"decision":reason,"real_submit":False}
    try:
        if not safety_config(): return stop("UNSAFE_CONFIG")
        if body.get("complete") is not True: return stop("INCOMPLETE")
        captured=body.get("captured")
        now=int(clock()*1000)
        if type(captured) is not int or not 0<=now-captured<=120000: return stop("STALE")
        count=body.get("count")
        if type(count) is not int or not 0<=count<4: return stop("CAP_OR_INVALID")
        # cloud observation and ledger status, no begin/verify or booking request
        r=transport("/sync/observe",body)
        s=r.get("state")
        if r.get("accepted") is not True or r.get("eligible") is not False or not isinstance(s,dict): return stop("SYNC_REJECTED")
        if s.get("frozen") is not False or s.get("count")!=count or s.get("captured")!=captured: return stop("FROZEN_OR_MISMATCH")
        status=transport("/sync/status",body)
        if status.get("state")!=s or status.get("eligible") is not False: return stop("STATE_CHANGED")
        if not 0<=int(clock()*1000)-captured<=120000: return stop("STALE_AFTER_CHECK")
        return {"decision":"REHEARSAL_ONLY","real_submit":False}
    except Exception:
        return stop("CLOUD_OR_VALIDATION_FAILURE")

def review_freeze(state, first, second, *, now, acknowledged=False):
    """Advisory review only. Never mutates persistent freeze or unlocks."""
    try:
        if acknowledged is not True or state.get("frozen") is not True: return "REVIEW_DENIED"
        if state.get("reason") not in ("MANUAL_CHANGE","LEDGER_MISMATCH","PREVIOUS_FREEZE"): return "REVIEW_DENIED"
        for snap in (first,second):
            if snap.get("complete") is not True or type(snap.get("captured")) is not int or not 0<=now-snap["captured"]<=120000: return "REVIEW_DENIED"
            if type(snap.get("count")) is not int or not 0<=snap["count"]<4 or snap.get("pending") is not False or snap.get("ledger_match") is not True: return "REVIEW_DENIED"
        if first["captured"]<=state["captured"] or second["captured"]-first["captured"]<1000 or first["count"]!=second["count"] or first["count"]!=state["count"]: return "REVIEW_DENIED"
        if any(first.get(k)!=second.get(k) or not first.get(k) for k in ("day","venue","slot")): return "REVIEW_DENIED"
        return "MANUAL_REVIEW_REQUIRED_NO_UNLOCK"
    except Exception:
        return "REVIEW_DENIED"
