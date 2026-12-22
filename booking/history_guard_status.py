"""Bounded, status-only integration check. Never authorize a reservation."""
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from time import monotonic
from zoneinfo import ZoneInfo
import os

from history import norm, read_history_retry
from remote_guard_test import call
from safety_controller import safety_config
from stable_guard import StableGuard


def status_only(action, body):
    if action != "/status":
        raise RuntimeError("STATUS_ONLY")
    response = call(action, body)
    if not isinstance(response, dict) or "state" not in response or response.get("error") or response.get("ok") is False:
        raise RuntimeError("BAD_STATUS")
    state = response["state"]
    if state is not None and (not isinstance(state, dict) or type(state.get("before")) is not int):
        raise RuntimeError("INVALID_STATE")
    return response


def check(read, transport, clock=monotonic):
    before, restricted = read()
    start = clock()
    if not before:
        raise RuntimeError("NO_HISTORY")
    excluded = {d for d, _, _ in restricted}
    candidates = []
    seen = set()
    for (day, venue, slot), count in sorted(before.items()):
        key = day, "".join(norm(venue).split()), slot
        if key in seen or not key[1] or type(count) is not int or count < 1:
            raise RuntimeError("AMBIGUOUS_HISTORY")
        seen.add(key)
        if day not in excluded and count < 4:
            candidates.append((key, count))
    if not candidates:
        raise RuntimeError("NO_ELIGIBLE_STATUS_SAMPLE")
    locked = False
    for key, count in candidates[:3]:
        if clock() - start > 120:
            raise RuntimeError("STALE_HISTORY")
        if StableGuard(*key, transport=transport).inspect(count) != "CLEAR_REHEARSAL_ONLY":
            locked = True
            break
    after, final_restricted = read()
    if clock() - start > 120:
        raise RuntimeError("STALE_HISTORY")
    if dict(before) != dict(after) or restricted != final_restricted:
        raise RuntimeError("HISTORY_CHANGED")
    return "BLOCKED" if locked else "CLEAR_REHEARSAL_ONLY"


def main():
    if not safety_config() or os.getenv("BOOKING_SINGLE_TEST") != "NO":
        raise SystemExit("UNSAFE_CONFIG")
    if not all(os.getenv(k) for k in ("NAGOYA_USER_ID","NAGOYA_PASSWORD","GUARD_URL","GUARD_TOKEN")):
        raise SystemExit("MISSING_CONFIGURATION")
    from pathlib import Path
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from site_calendar import year_end_closed
    local = datetime.now(ZoneInfo("Asia/Tokyo"))
    if local.hour < 8 or year_end_closed(local.date()):
        raise SystemExit("CLOSED")
    stage = "INITIAL_HISTORY"

    def read():
        nonlocal stage
        stage = "INITIAL_HISTORY" if stage=="INITIAL_HISTORY" else "FINAL_HISTORY"
        with redirect_stdout(StringIO()):
            result = read_history_retry(include_eligibility=True, attempts=1)
        print(stage, "OK", flush=True)
        stage = "VALIDATION"
        return result

    def inspect(action, body):
        nonlocal stage
        stage = "GUARD_STATUS"
        with redirect_stdout(StringIO()):
            return status_only(action, body)

    try:
        result = check(read, inspect)
    except Exception as exc:
        safe = {"NO_HISTORY","AMBIGUOUS_HISTORY","NO_ELIGIBLE_STATUS_SAMPLE","STALE_HISTORY",
                "HISTORY_CHANGED","BAD_STATUS","INVALID_STATE","STATUS_ONLY"}
        code = str(exc) if str(exc) in safe else type(exc).__name__
        raise SystemExit(f"STOP {stage} {code}") from None
    print("HISTORY_STABLE STATUS_READ",result,"BOOKING_AUTHORIZED_FALSE")
    if result == "BLOCKED":
        raise SystemExit("STOP LOCK_PRESENT")


if __name__ == "__main__":
    main()
