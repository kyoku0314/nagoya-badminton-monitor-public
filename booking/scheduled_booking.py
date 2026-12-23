"""Scheduled main-branch booking from this run's verified scan only."""
import io
import json
import os
import sys
import time
from contextlib import redirect_stdout, redirect_stderr
from datetime import date,datetime
from pathlib import Path
from one_court import Guard,policy,scheduled,transport
from history import read_history
from live_booking import single_booking
from monitor_delivery import send_discord
from site_calendar import JST,year_end_closed
from smart_simulation import target_counter
from smart_live_test import public_pair,read_public_rows


def select(snapshot,cfg,now):
    if (not os.getenv("GITHUB_RUN_ID") or snapshot["run_id"]!=os.environ["GITHUB_RUN_ID"]
        or snapshot["attempt"]!="1" or snapshot["date"]!=now.date().isoformat()):
        raise ValueError("Wrong scan")
    choices={}
    for row in snapshot["slots"]:
        if row["date"] not in snapshot["verified_dates"]:
            continue
        try:
            policy(cfg,row,now)
        except ValueError:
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
        return f"⚠️ 自动预约已停止，请核对「我的预约」\n{details}\n本轮不再提交。"
    return f"🏸 自动预约成功｜已核对我的预约\n{details}\n新增 1 面，当前共 {n} 面"


def notify(text):
    data={"content":text,"allowed_mentions":{"parse":[]}}
    if not send_discord(data,"booking"):
        raise RuntimeError("Discord receipt missing")


def book(row,cfg,allowance,deadline):
    key=row["date"],row["venue"],row["time"]
    pair=public_pair(row,read_public_rows())
    if not pair:
        raise ValueError("No unique current mobile evidence")
    guard=Guard(key,pair,transport)
    state=transport("/single/status",dict(guard.base,captured=int(time.time()*1000),before=0))
    if state.get("phase") in {"SUPPRESSED","CONFLICT","PENDING"}:
        return 0
    if state.get("accepted") is not False or state.get("phase") not in {"EMPTY","CONFIRMED"}:
        raise ValueError("Unexpected guard state")
    initial=read_history(include_eligibility=True)
    try:
        count=target_counter(key,*initial)
        n=count(*initial)
    except ValueError as exc:
        if str(exc) in ("RESTRICTED_DATE","OVERLAPPING_HISTORY"):
            return 0
        raise
    added=0
    exact="|".join((*key,*pair))
    while n<cfg["max_courts_per_session"] and added<allowance and time.monotonic()<deadline:
        if public_pair(row,read_public_rows())!=pair:
            raise ValueError("Expired or changed evidence")
        os.environ.update(AUTHORIZED_SINGLE_TARGET=exact,FIXED_UNIT_TARGET=exact,EXPECTED_BEFORE=str(n))
        try:
            status,available=single_booking(real=True,target=(*key,"20","07"),fresh_check=True)
        finally:
            for name in ("AUTHORIZED_SINGLE_TARGET","FIXED_UNIT_TARGET","EXPECTED_BEFORE"):
                os.environ.pop(name,None)
        if status!="VERIFIED_ONE":
            raise RuntimeError("Unverified submission")
        n+=1
        added+=1
        notify(message(key,n))
        if available<=1:
            break
    return added


def main():
    cfg=json.loads(Path(__file__).with_name("config.json").read_text())
    now=datetime.now(JST)
    if now.hour<8 or year_end_closed(now.date()) or not cfg.get("scheduled_booking_enabled"):
        print("AUTO inactive")
        return
    if not scheduled(cfg):
        raise SystemExit("Scheduled credentials or event missing")
    active=None
    done=0
    try:
        if transport("/single/check",{})!={"authenticated":True,"enabled":True}:
            raise ValueError("Worker not ready")
        rows=select(json.loads(Path("booking_shared_run.json").read_text()),cfg,now)
        limit=min(4,cfg["max_bookings_per_run"])
        deadline=time.monotonic()+420
        with redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()):
            for row in rows:
                if done>=limit or time.monotonic()>=deadline:
                    break
                active=row["date"],row["venue"],row["time"]
                done+=book(row,cfg,limit-done,deadline)
        print("AUTO cycle complete")
    except (Exception,SystemExit):
        try:
            notify(message(active) if active else "⚠️ 自动预约检查未通过，本轮停止。请检查任务运行状态。")
        finally:
            raise SystemExit("AUTO stopped; check history before any further submission") from None


if __name__=="__main__":
    main()
