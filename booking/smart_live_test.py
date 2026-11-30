"""Manual read-only test. Never imports or invokes booking submission."""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import datetime as dt
import http.cookiejar
import urllib.request
import json
import os
import time
from collections import defaultdict, Counter
from monitor import main as scan_monitor, JST
from history import read_history, norm

def venue_key(s):
    return "".join(norm(s).split())

def main():
    print("Stage: configuration", flush=True)
    cfg=json.loads(Path(__file__).with_name("config.json").read_text())
    if cfg["mode"] != "OFF":
        raise ValueError("Test requires OFF")
    today=dt.datetime.now(JST).date()
    if "--shared" in sys.argv:
        print("Stage: shared snapshot", flush=True)
        snapshot=json.loads(Path("booking_shared_run.json").read_text())
        if not os.environ.get("GITHUB_RUN_ID") or snapshot.get("run_id") != os.environ["GITHUB_RUN_ID"] or snapshot.get("attempt") != os.environ.get("GITHUB_RUN_ATTEMPT"):
            raise ValueError("Snapshot not from current run")
    else:
        snapshot=scan_monitor(snapshot_only=True)
    if not snapshot or snapshot["date"] != today.isoformat():
        raise ValueError("No current scan")
    checked=len(set(snapshot["verified_dates"]))
    if checked == 0:
        raise ValueError("No verified dates")
    groups=defaultdict(dict)
    diag=Counter()
    for row in snapshot["slots"]:
        day=dt.date.fromisoformat(row["date"])
        diag["rows"]+=1
        if row["date"] not in snapshot["verified_dates"]:
            diag["unverified"]+=1
        elif row["area"] not in cfg["priority_areas"]:
            diag["area"]+=1
        elif day.weekday()<5 and row["time"]!="18:00-21:00":
            diag["time"]+=1
        else:
            groups[(row["date"],row["time"])][venue_key(row["venue"])]=row
    print("Stage: reservation history", flush=True)
    from playwright.sync_api import TimeoutError as BrowserTimeout
    for attempt in range(3):
        try:
            history, blocked=read_history(include_eligibility=True)
            break
        except (BrowserTimeout, TimeoutError):
            print(f"History timeout: attempt {attempt+1}/3", flush=True)
            if attempt == 2:
                print("Smart planning skipped: history unavailable; no reservation submitted.", flush=True)
                return
            time.sleep(10)
    print("Stage: candidate planning", flush=True)
    blocked_dates={d for d,v,t in blocked}
    skipped=0
    lines=[]
    full_details=[]
    for (day,slot), venues in sorted(groups.items()):
        if day in blocked_dates:
            skipped+=1
            continue
        existing=defaultdict(int)
        for (d,v,t),n in history.items():
            if d==day and t==slot:
                existing[venue_key(v)]+=n
        if len(existing)>1:
            diag['conflict']+=1
            continue
        options=[(v,row) for v,row in venues.items() if not existing or v in existing]
        if not options:
            diag['conflict']+=1
            continue
        v,row=sorted(options,key=lambda x:(cfg["priority_areas"].index(x[1]["area"]),x[0]))[0]
        n=existing.get(v,0)
        limit=min(4,cfg["max_courts_per_session"])
        room=max(0,limit-n)
        if not room:
            diag['full']+=1
            d=dt.date.fromisoformat(day)
            full_details.append(f"{d:%m/%d}（星期{'一二三四五六日'[d.weekday()]}） {slot}｜{row['area']}・{row['venue']}｜已达预约上限（已有{n}面，上限{limit}面）")
        if room:
            d=dt.date.fromisoformat(day)
            lines.append(f"**{d:%m/%d}（星期{'一二三四五六日'[d.weekday()]}）** {slot.replace(':00','')}\n{row['area']}｜{row['venue']}｜已有{n}面｜最多可补{room}面")
    header=f"🧪 **智能预约联合测试｜未预约**\n查询覆盖 {checked}/{cfg['days_ahead']} 天\n电话预约疑似日期已排除（{skipped}个候选时段）。\n以下为候选；实际空余面数及官网上限尚未核实。"
    header += f"\n空场记录：{diag['rows']}｜非重点区域：{diag['area']}｜时段不符：{diag['time']}｜未验证：{diag['unverified']}\n筛选时段：{len(groups)}｜电话过滤：{skipped}｜场馆冲突：{diag['conflict']}｜已达预约上限：{diag['full']}｜候选：{len(lines)}"
    if checked != cfg["days_ahead"]:
        header += "\n⚠️ 未验证日期已跳过，仅分析成功查询日期。"
        failed = sorted(set(snapshot["failed_dates"]))
        if failed:
            header += "\n跳过：" + "、".join(failed)
    batches=[header+"\n\n"+ "\n\n".join(lines[i:i+8]) for i in range(0,len(lines),8)] or [header+"\n无符合条件的候选"]
    batches.extend("\n".join(full_details[i:i+8]) for i in range(0,len(full_details),8))
    print("Stage: Discord delivery", flush=True)
    for message in batches:
        req=urllib.request.Request(os.environ["DISCORD_WEBHOOK_URL"],data=json.dumps({"content":message,"allowed_mentions":{"parse":[]}}).encode(),headers={"Content-Type":"application/json","User-Agent":"BookingLiveTest/1.0"})
        with urllib.request.urlopen(req,timeout=20):
            pass
    print("Read-only test completed; checked dates:",checked,"candidate sessions:",len(lines))
    if checked == 0:
        raise ValueError("No verified dates")

if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print("Failure category:", type(exc).__name__, flush=True)
        raise SystemExit("Read-only test failed; no reservation submitted.") from None
