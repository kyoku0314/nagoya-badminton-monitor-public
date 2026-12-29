"""Scheduled main-branch booking from this run's verified scan only."""
import io
import json
import os
import time
from contextlib import redirect_stdout, redirect_stderr
from datetime import date,datetime
from pathlib import Path
from one_court import Guard,OutsidePolicy,policy,scheduled,transport
from booking_report import Decisions
from history import read_history,preflight_history
import booking_trace as trace
from live_booking import single_booking
from monitor_delivery import send_discord
from site_calendar import JST,year_end_closed
from smart_simulation import target_counter
from smart_live_test import public_pair,read_public_rows,venue_key


def select(snapshot,cfg,now,report=None):
    if (not os.getenv("GITHUB_RUN_ID") or snapshot["run_id"]!=os.environ["GITHUB_RUN_ID"]
        or snapshot["attempt"]!="1" or snapshot["date"]!=now.date().isoformat()):
        raise ValueError("Wrong scan")
    choices={}
    for row in snapshot["slots"]:
        try:
            if row["date"] not in snapshot["verified_dates"]:
                raise OutsidePolicy("UNVERIFIED")
            policy(cfg,row,now)
        except OutsidePolicy as exc:
            if report is not None:
                report.filtered[exc.reason]+=1
            continue
        key=row["date"],row["venue"],row["time"]
        if key in choices:
            raise ValueError("Duplicate slot")
        choices[key]=row
    return sorted(choices.values(),key=lambda r:(r["date"],r["time"],cfg["priority_areas"].index(r["area"]),r["venue"]))


def message(key,n=None):
    day,venue,slot=key
    weekday="一二三四五六日"[date.fromisoformat(day).weekday()]
    details=f"{day}（周{weekday}） {slot} 日本时间\n{venue} · 羽毛球"
    if n is None:
        return details
    return f"🏸 自动预约成功｜已核对我的预约\n{details}\n新增 1 面，当前共 {n} 面"


def notify(text):
    data={"content":text,"allowed_mentions":{"parse":[]}}
    if not send_discord(data,"booking"):
        raise RuntimeError("DISCORD_NO_RECEIPT")


def book(row,cfg,allowance,deadline,report=None):
    """One candidate, one verified court at most. Never replay an uncertain POST."""
    trace.start()
    def skip(reason):
        return report.skip(reason,row) if report is not None else 0
    if allowance <= 0 or time.monotonic() >= deadline:
        return skip("LIMIT" if allowance <= 0 else "TIMEOUT")
    key=row["date"],row["venue"],row["time"]
    trace.mark("EVIDENCE")
    evidence=read_public_rows()
    if not evidence:
        # A missing, malformed or expired scan is a run-wide error.
        raise ValueError("EVIDENCE_UNAVAILABLE")
    pair=public_pair(row,evidence)
    if not pair:
        # Skip only a missing mapping BEFORE any lock, history read or POST.
        # A conflict in a present mapping can affect other venues too.
        if any((d,v,t)==(key[0],venue_key(key[1]),key[2]) for d,v,_,_,t,_,_ in evidence):
            raise ValueError("NO_UNIQUE_EVIDENCE")
        return skip("MISSING")
    trace.mark("STATUS")
    guard=Guard(key,pair,transport)
    state=transport("/single/status",dict(guard.base,captured=int(time.time()*1000),before=0))
    if state.get("accepted") is not False:
        raise ValueError("GUARD_STATUS_INVALID")
    if state.get("phase") in {"SUPPRESSED","CONFLICT","PENDING","CONFIRMED"}:
        return skip(state["phase"])
    if state.get("phase")!="EMPTY":
        raise ValueError("GUARD_STATUS_INVALID")
    trace.mark("HISTORY")
    initial=preflight_history(read_history,deadline=deadline)
    try:
        count=target_counter(key,*initial)
        n=count(*initial)
    except ValueError as exc:
        if str(exc) in ("RESTRICTED_SLOT","OVERLAPPING_HISTORY"):
            return skip("OCCUPIED")
        raise
    if n or time.monotonic()>=deadline:
        return skip("OCCUPIED" if n else "TIMEOUT")
    trace.mark("EVIDENCE")
    if public_pair(row,read_public_rows())!=pair:
        raise ValueError("EVIDENCE_CHANGED")
    exact="|".join((*key,*pair))
    os.environ.update(AUTHORIZED_SINGLE_TARGET=exact,FIXED_UNIT_TARGET=exact,EXPECTED_BEFORE="0")
    trace.mark("SEARCH")
    try:
        status,_=single_booking(real=True,target=(*key,"20","07"),fresh_check=True)
    finally:
        for name in ("AUTHORIZED_SINGLE_TARGET","FIXED_UNIT_TARGET","EXPECTED_BEFORE"):
            os.environ.pop(name,None)
    if status!="VERIFIED_ONE":
        raise RuntimeError(status)
    if report is not None:
        report.success+=1
    trace.mark("DISCORD")
    notify(message(key,1))
    return 1


def run_candidates(rows,cfg,deadline,report=None):
    report=report if report is not None else Decisions()
    report.candidates=len(rows)
    limit=min(4,cfg["max_bookings_per_run"])
    reserved=set()
    for row in rows:
        interval=row["date"],row["time"]
        if interval in reserved:
            report.skip("SAME",row)
        elif interval in report.occupied:
            # Only a confirmed veto is shared within this scan. Never cache
            # permission to submit or infer occupancy from a missing mapping.
            report.skip("OCCUPIED",row)
        elif len(reserved)>=limit:
            report.skip("LIMIT",row)
        elif time.monotonic()>=deadline:
            report.skip("TIMEOUT",row)
        elif book(row,cfg,limit-len(reserved),deadline,report):
            reserved.add(interval)
    return report


def main():
    cfg=json.loads(Path(__file__).with_name("config.json").read_text())
    now=datetime.now(JST)
    if now.hour<8 or year_end_closed(now.date()) or not cfg.get("scheduled_booking_enabled"):
        print("AUTO inactive")
        return
    if not scheduled(cfg):
        raise SystemExit("Scheduled credentials or event missing")
    trace.start()
    report=Decisions()
    try:
        if transport("/single/check",{})!={"authenticated":True,"enabled":True}:
            raise ValueError("GUARD_NOT_READY")
        trace.mark("SCAN")
        snapshot=json.loads(Path("booking_shared_run.json").read_text())
        rows=select(snapshot,cfg,now,report)
        print("AUTO_PUBLIC_FILTER",len(rows),dict(report.filtered),flush=True)
        # Keep portal output (including personal history) out of public logs.
        with redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()):
            run_candidates(rows,cfg,time.monotonic()+420,report)
        trace.mark("DISCORD")
        if not report.attach(snapshot,send_discord):
            raise RuntimeError("DISCORD_NO_RECEIPT")
        print("AUTO cycle complete; summary acknowledged")
    except (Exception,SystemExit) as exc:
        stage,code,sent=trace.failure(exc)
        print(f"::error::AUTO_STOP stage={stage} reason={code}",flush=True)
        # A failed Discord receipt can mean Discord already accepted the POST.
        # Do not post a second misleading failure or repeat the reservation.
        if stage!="DISCORD":
            hint="提交状态待核对，请查看「我的预约」，禁止重试。" if sent else "此候选尚未提交。"
            try:
                alert=f"⚠️ 自动预约本轮中止 · {trace.STAGES[stage]}（{code}）\n{hint}后续轮次保持开启。"
                if report.candidates:
                    alert+="\n"+report.text(stopped=True)
                notify(alert)
            except Exception:
                print("::error::AUTO_ALERT_RECEIPT_MISSING",flush=True)
        raise SystemExit("AUTO stopped for this run") from None


if __name__=="__main__":
    main()
