"""One public preview bracketed by two read-only personal history snapshots."""
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from datetime import datetime,date
import os
from confirmation_preview import preview,JST
from history import read_history_retry
from safety_controller import safety_config
from one_court import policy
from smart_simulation import target_counter
from stable_guard import StableGuard


def history():
    with redirect_stdout(StringIO()):
        return read_history_retry(include_eligibility=True,attempts=1)


def main():
    now=datetime.now(JST)
    if not safety_config() or os.getenv("BOOKING_SINGLE_TEST")!="NO" or now.hour<8:
        raise ValueError("CLOSED_OR_UNSAFE")
    cfg=json.loads(Path(__file__).with_name("config.json").read_text())
    # Old records can only seed a fresh official lookup, never a booking.
    rows=json.loads(Path("seen.json").read_text()).values()
    candidates=[]
    for row in rows:
        age=(now-datetime.fromisoformat(row["observed_at"])).total_seconds()
        if not 0<=age<=1800 or (date.fromisoformat(row["date"])-now.date()).days<3:
            continue
        try:
            policy(cfg,row,now)
            eligible=True
        except ValueError:
            eligible=False
        candidates.append((not eligible,row["date"],row["venue"],row["time"]))
    if not candidates:
        raise RuntimeError("NO_PREVIEW_SEED")
    diagnostic,day,venue,slot=min(candidates)
    print("PUBLIC_CHECK",day,venue,slot,"DIAGNOSTIC_ONLY" if diagnostic else "IN_POLICY",flush=True)
    first,restricted=history()
    print("INITIAL_HISTORY_OK",flush=True)
    try:
        result=preview(day,venue,slot)
    except Exception:
        after,blocked=history()
        if dict(first)!=dict(after) or restricted!=blocked:
            raise RuntimeError("HISTORY_CHANGED") from None
        print("FINAL_HISTORY_STABLE NO_SUBMISSION",flush=True)
        raise
    if result.get("booking_authorized") is not False:
        raise RuntimeError("NOT_READ_ONLY")
    print("REQUESTED_SINGLE_VERIFIED",type(result["requested"]) is int and result["requested"]==1,flush=True)
    try:
        n=target_counter((day,venue,slot),first,restricted)(first,restricted)
    except ValueError:
        print("STATUS_SKIPPED_POLICY",flush=True)
    else:
        if n<4:
            print("REHEARSAL_STATUS",StableGuard(day,venue,slot).inspect(n),flush=True)
    after,blocked=history()
    if dict(first)!=dict(after) or restricted!=blocked:
        raise RuntimeError("HISTORY_CHANGED")
    print("FINAL_HISTORY_STABLE NO_SUBMISSION",flush=True)


if __name__=="__main__":
    main()
