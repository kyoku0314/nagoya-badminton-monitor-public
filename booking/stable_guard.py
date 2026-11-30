"""Stable rehearsal namespace; never authorizes actual reservations."""
import hashlib
import json
import re
import unicodedata
from datetime import date
from remote_guard_test import call

def session_id(day, venue, slot, count):
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError("Invalid date")
    venue = "".join(unicodedata.normalize("NFKC", venue).split())
    slot = unicodedata.normalize("NFKC", slot).replace("−","-").replace("–","-")
    if not venue or not re.fullmatch(r"[0-9]{2}:[0-9]{2}-[0-9]{2}:[0-9]{2}",slot):
        raise ValueError("Invalid session")
    a,b = [tuple(map(int,t.split(":"))) for t in slot.split("-")]
    if not (0 <= a[0] < 24 and 0 <= a[1] < 60 and 0 <= b[1] < 60 and b[0] <= 24 and a < b <= (24,0)):
        raise ValueError("Invalid time")
    if type(count) is not int or not 0 <= count < 4:
        raise ValueError("Court cap")
    raw=json.dumps(["rehearsal-v1",day,venue,slot,count],ensure_ascii=False,separators=(",",":"))
    return "test-"+str(int.from_bytes(hashlib.sha256(raw.encode()).digest(),"big"))

class StableGuard:
    def __init__(self,day,venue,slot,transport=call):
        self.session=(day,venue,slot)
        self.transport=transport
    def body(self,n):
        return {"id":session_id(*self.session,n),"before":n}
    def status(self,n):
        response=self.transport("/status",self.body(n))
        if "state" not in response:
            raise ValueError("Missing guard state")
        state=response["state"]
        if state is not None and (not isinstance(state,dict) or state.get("phase") not in ("pending","confirmed") or state.get("before") != n):
            raise ValueError("Unrecognized guard state")
        return state
    def inspect(self,n):
        # Actual venue history is read-only: never create or confirm a lock here.
        return "CLEAR_REHEARSAL_ONLY" if self.status(n) is None else "BLOCKED"
