"""Read-only date diagnostics. These classifications never authorize booking
or advance official full-area coverage except through monitor's confirmed path."""
import datetime as dt
import json
from collections import Counter
from pathlib import Path

STATE=Path("monitor_date_evidence.json")
RUN_STATE=Path("monitor_date_evidence_run.json")
WIDE_COOLDOWN_SECONDS=1800
NAMES={
    "confirmed_matching":"已确认有匹配空场",
    "confirmed_empty":"已确认无匹配空场",
    "compound_empty":"官网合并提示（无场或范围外）",
    "pending_removal":"历史空场消失待复核",
    "outside_range":"官网明确超出查询范围",
    "mobile_date_open":"手机版全天有其他时段（日期可查）",
    "desktop_available":"部分场馆有空余",
    "desktop_zero":"部分场馆明确0面",
    "desktop_unpublished":"部分场馆未公布标记",
    "desktop_unavailable":"部分场馆不可用标记",
    "ambiguous_unknown":"尚无独立佐证",
    "transport":"连接/页面异常",
    "incomplete":"分页或结果数量不符",
}
SOURCES={"mobile","desktop_current","desktop_cache"}
DESKTOP_STATUS={"AVAILABLE":"desktop_available","NO_VACANCY":"desktop_zero",
                "UNPUBLISHED":"desktop_unpublished","UNAVAILABLE_MARK":"desktop_unavailable"}

def read_state():
    try:
        x=json.loads(STATE.read_text())
        return x if isinstance(x,dict) else {}
    except (OSError,ValueError):
        return {}

def _stamp(value,now):
    return type(value) in (int,float) and 0<=value<=now

def wide_due(day,state,now):
    info=state.get(day,{})
    stamp=info.get("wide_probe_at") if isinstance(info,dict) else None
    return not _stamp(stamp,now) or now-stamp>=WIDE_COOLDOWN_SECONDS

def _desktop_by_day(days,state,info,today,now):
    from monitor_desktop import TARGETS,_observations,relevant_slots,CACHE_TTL_SECONDS,_valid_cell
    evidence={d:[] for d in days}
    for venue in TARGETS:
        calendar=_observations(state.get(venue,{}),now)
        for day in days:
            for slot,item in calendar.get(day,{}).items():
                if slot in relevant_slots(dt.date.fromisoformat(day)) and 0<=now-item["at"]<=CACHE_TTL_SECONDS:
                    evidence[day].append(("desktop_cache",item["status"],item["at"],venue,slot))
    probes=info.get("probes",[info]) if isinstance(info,dict) else []
    for info in probes:
        if isinstance(info,dict) and info.get("state")=="EVIDENCE" and info.get("venue") in TARGETS and _stamp(info.get("at"),now) and now-info["at"]<=CACHE_TTL_SECONDS:
            venue=info["venue"]
            for day,slots in info.get("dates",{}).items():
                if day not in evidence:
                    continue
                for slot,item in slots.items():
                    if slot not in relevant_slots(dt.date.fromisoformat(day)) or not _valid_cell(item):
                        continue
                    # The current observation replaces cache of this exact venue/slot.
                    if any((r[3],r[4])==(venue,slot) and r[2]>info["at"] for r in evidence[day]):
                        continue
                    evidence[day]=[r for r in evidence[day] if (r[3],r[4])!=(venue,slot)]
                    evidence[day].append(("desktop_current",item["status"],info["at"],venue,slot))
    return evidence

def classify(attempted,responded,verified,found,ambiguous,outside,mobile_open,
             wide_attempted,desktop_state,desktop_info,today,now):
    """Produce exactly one reason per attempted date; never change verified."""
    matching={v.get("date") for v in found.values()}
    desk=_desktop_by_day(set(attempted)-set(verified)-set(outside),desktop_state,desktop_info,today,now)
    output={}
    rank={"AVAILABLE":0,"NO_VACANCY":1,"UNPUBLISHED":2,"UNAVAILABLE_MARK":3}
    for day,stamp in sorted(attempted.items()):
        source="mobile"
        observed=responded.get(day,stamp)
        if day in verified:
            reason="confirmed_matching" if day in matching else "confirmed_empty"
        elif day in outside:
            reason="outside_range"
        elif day in ambiguous or desk.get(day):
            current=sorted((r for r in desk.get(day,[]) if r[0]=="desktop_current"),key=lambda r:rank[r[1]])
            cached=sorted((r for r in desk.get(day,[]) if r[0]=="desktop_cache"),key=lambda r:rank[r[1]])
            if current and current[0][1]=="AVAILABLE":
                chosen=current[0]
                source,marker,observed=chosen[:3]; reason=DESKTOP_STATUS[marker]
            elif day in mobile_open:
                reason="mobile_date_open"; observed=mobile_open[day]
            elif current or cached:
                source,marker,observed=(current or cached)[0][:3]
                reason=DESKTOP_STATUS[marker]
            else:
                reason="ambiguous_unknown"
        else:
            reason="transport"
        output[day]={"at":stamp,"evidence_at":observed,"reason":reason,"source":source}
        if day in wide_attempted:
            output[day]["wide_probe_at"]=wide_attempted[day]
    return output

def merge_state(previous, new, allowed, now):
    """Latest diagnostic by attempt time, but preserve independent wide cooldown."""
    merged={}
    for source_state in (previous,new):
        if not isinstance(source_state,dict):
            continue
        for day,info in source_state.items():
            if day not in allowed or not isinstance(info,dict):
                continue
            if (info.get("reason") not in NAMES or info.get("source") not in SOURCES or
                not _stamp(info.get("at"),now) or not _stamp(info.get("evidence_at"),now)):
                continue
            prior=merged.get(day,{})
            wide=max((v for v in (prior.get("wide_probe_at"),info.get("wide_probe_at")) if _stamp(v,now)),default=None)
            if info["at"]>=prior.get("at",-1):
                prior={k:info[k] for k in ("at","evidence_at","reason","source")}
            if wide is not None:
                prior["wide_probe_at"]=wide
            merged[day]=prior
    return merged

def counts(evidence):
    return dict(Counter(e["reason"] for e in evidence.values()))

def report(evidence):
    c=counts(evidence)
    unresolved=[k for k in NAMES if k not in ("confirmed_matching","confirmed_empty","compound_empty","transport","outside_range")]
    reasons="｜".join(f"{NAMES[k]} {c.get(k,0)}天" for k in unresolved if c.get(k))
    current=sum(e["source"]=="desktop_current" for e in evidence.values())
    cache=sum(e["source"]=="desktop_cache" for e in evidence.values())
    line=f"\n🔎 全区已查：有匹配 {c.get('confirmed_matching',0)}天｜无匹配 {c.get('confirmed_empty',0)}天｜明确范围外 {c.get('outside_range',0)}天"
    if c.get("compound_empty"):
        line+=f"｜官网合并提示 {c['compound_empty']}天"
    if reasons:
        line+=f"\n📋 不明确细分：{reasons}"
    if current or cache:
        line+=f"\n🖥️ 上述单场馆证据：本轮 {current}天｜近期缓存 {cache}天（非全区确认）"
    return line
