import re
from collections import defaultdict, Counter
from history import read_history, norm
from safety_controller import safety_config
from remote_guard_test import notify
from datetime import datetime
from zoneinfo import ZoneInfo

def classify(rows):
    candidates=defaultdict(set)
    incomplete=set()
    for row in rows:
        if norm(row["sport"])!="バドミントン": continue
        name="".join(norm(row["venue"]).split())
        fields=defaultdict(set)
        for key,value in row["fields"]:
            if key in ("facility","arena","slot") and re.fullmatch(r"[A-Za-z0-9_-]{1,32}",value):
                fields[key].add(value)
        if not name or any(len(fields[k])!=1 for k in ("facility","arena","slot")):
            incomplete.add(name)
            continue
        candidates[name].add(tuple(next(iter(fields[k])) for k in ("facility","arena")))
    reverse=defaultdict(set)
    for name,ids in candidates.items():
        for identity in ids: reverse[identity].add(name)
    names=set(candidates)|incomplete
    return {name:("BLOCKED_INCOMPLETE" if name in incomplete else "BLOCKED_AMBIGUOUS" if len(candidates[name])!=1 or any(len(reverse[x])!=1 for x in candidates[name]) else "CANDIDATE_METADATA_ONLY") for name in names}

def main():
    if not safety_config(): raise RuntimeError("UNSAFE_CONFIG")
    if datetime.now(ZoneInfo("Asia/Tokyo")).hour<8: raise RuntimeError("OFFICIAL_CLOSED")
    rows=[]; again=[]
    a=read_history(identity_rows=rows)
    b=read_history(identity_rows=again)
    if not a or a!=b or rows!=again: raise RuntimeError("HISTORY_OR_METADATA_CHANGED")
    mapping=classify(rows)
    summary=Counter(mapping.get("".join(norm(v).split()),"BLOCKED_MISSING") for d,v,s in a)
    print("Identity diagnostic sessions:",len(a),"summary:",dict(summary),flush=True)
    # Metadata field names alone are not proof of official semantics.
    # All identities remain blocked until independently verified against a code table.
    notify("🧪 场馆编号只读诊断｜"+str(len(a))+"个时段｜"+str(dict(summary))+"｜全部禁止真实预约；候选编号待独立验证")
if __name__=="__main__":
    try: main()
    except Exception as exc:
        print("Identity diagnostic failed:",type(exc).__name__,flush=True)
        try: notify("⚠️ 场馆编号诊断失败｜未预约")
        except Exception: print("Discord alert failed",flush=True)
        raise SystemExit(1) from None
