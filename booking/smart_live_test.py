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
from site_calendar import is_holiday
from history import read_history_retry, HistoryReadError, norm

def venue_key(s):
    return "".join(norm(s).split())

def public_pair(row, rows):
    """Only a unique date/venue/area/slot match is useful. Never infer IDs."""
    key = venue_key(row["venue"])
    slot = row["time"]
    area = venue_key(row["area"])
    matches = {(sh,kyo) for d,v,sh,kyo,t,_,a in rows
               if (d,v,t,venue_key(a)) == (row["date"],key,slot,area)}
    if len(matches) != 1:
        return None
    pair = next(iter(matches))
    for _,v,sh,kyo,t,_,a in rows:
        same = (v,t,venue_key(a)) == (key,slot,area)
        if same != ((sh,kyo) == pair):
            return None
    return pair


def read_public_rows(started=None):
    from monitor_identity_export import PATH, validate
    try:
        if PATH.stat().st_size > 2_000_000:
            return []
        data=json.loads(PATH.read_text(encoding="utf-8"))
        rows=validate(data,dt.datetime.now(JST))
        if started and dt.datetime.fromisoformat(data["observed"]) < started:
            return []
        return rows
    except (OSError, ValueError, KeyError, AttributeError, TypeError, OverflowError):
        return []


def desktop_checks(snapshot,rows,now):
    """Compare only current-run public observations. No history or cached fallback."""
    from monitor_desktop import RUN_STATE, TARGETS, linked_pair, current_probe
    run,attempt=os.getenv("GITHUB_RUN_ID"),os.getenv("GITHUB_RUN_ATTEMPT")
    if not run or not attempt or (run,attempt)!=(snapshot.get("run_id"),snapshot.get("attempt")):
        return {}
    try:
        probes=json.loads(RUN_STATE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    result={}
    for row in snapshot["slots"]:
        day,v,t=row["date"],venue_key(row["venue"]),row["time"]
        if day not in snapshot["verified_dates"] or TARGETS.get(v)!=venue_key(row["area"]):
            continue
        p=probes.get(v,{})
        if ((p.get("run_id"),p.get("attempt"))!=(run,attempt) or p.get("state")!="EVIDENCE"
                or not current_probe(p,now-1800,now)):
            continue
        cell=p.get("dates",{}).get(day,{}).get(t)
        if not cell:
            continue
        mobile,desktop=public_pair(row,rows),linked_pair(cell)
        if cell.get("status")=="NO_VACANCY":
            state="VACANCY_CONFLICT"
        elif not mobile or not desktop:
            state="INCOMPLETE"
        elif mobile!=desktop:
            state="CODE_CONFLICT"
        else:
            state="PUBLIC_MATCH"
        result[(day,v,t)]=state
        print("PUBLIC_CROSSCHECK",day,v,t,state,"booking_authorized=False",flush=True)
    return result


def main():
    print("Stage: configuration", flush=True)
    cfg=json.loads(Path(__file__).with_name("config.json").read_text())
    if cfg["mode"] != "OFF" or cfg.get("single_live_test_enabled") is not False or os.getenv("BOOKING_SUBMIT") != "NO" or os.getenv("BOOKING_MODE") != "OFF":
        raise ValueError("Test requires OFF")
    if "--cloud-readonly" in sys.argv and dt.datetime.now(JST).hour < 8:
        raise HistoryReadError("SKIPPED_CLOSED: official history not verified")
    today=dt.datetime.now(JST).date()
    from site_calendar import year_end_closed, venue_closed
    if year_end_closed(today):
        print("Scheduled year-end closure (JST); skipping official site.")
        return
    min_days=cfg["min_days_ahead"]
    if type(min_days) is not int or not 3 <= min_days < cfg["days_ahead"]:
        raise ValueError("Invalid booking lead time")
    print("Stage: reservation history priority verification", flush=True)
    initial_history, initial_blocked=read_history_retry(include_eligibility=True)
    print("Priority history verified; sessions:",len(initial_history),flush=True)
    started=None
    if "--shared" in sys.argv:
        print("Stage: shared snapshot", flush=True)
        snapshot=json.loads(Path("booking_shared_run.json").read_text())
        if not os.environ.get("GITHUB_RUN_ID") or snapshot.get("run_id") != os.environ["GITHUB_RUN_ID"] or snapshot.get("attempt") != os.environ.get("GITHUB_RUN_ATTEMPT"):
            raise ValueError("Snapshot not from current run")
    else:
        # A standalone scan must produce its own anonymous evidence.
        started=dt.datetime.now(JST)
        os.environ["PUBLIC_VACANCY_EXPORT"]="YES"
        snapshot=scan_monitor(snapshot_only=True)
    if not snapshot or snapshot["date"] != today.isoformat():
        raise ValueError("No current scan")
    checked=len(set(snapshot["verified_dates"]))
    if checked == 0:
        raise ValueError("No verified dates")
    groups=defaultdict(dict)
    diag=Counter()
    details=[]
    def reason(row, why):
        line=f"{row['date']} {row['time']}｜{row['area']}｜{row['venue']}｜{why}"
        details.append(line)
        print("FILTER:",line,flush=True)
    for row in snapshot["slots"]:
        day=dt.date.fromisoformat(row["date"])
        diag["rows"]+=1
        if not today <= day < today + dt.timedelta(days=cfg["days_ahead"]) or row["date"] not in snapshot["verified_dates"]:
            diag["unverified"]+=1
            reason(row,"日期未验证或超出范围")
        elif year_end_closed(day) or venue_closed(row["venue"],day):
            diag["unverified"]+=1
            reason(row,"公告休馆")
        elif day < today + dt.timedelta(days=min_days):
            diag["too_soon"]+=1
            reason(row,"当天、明天、后天不参与自动预约")
        elif row["area"] not in cfg["priority_areas"]:
            diag["area"]+=1
            reason(row,"非重点区域")
        elif day.weekday()<5 and not is_holiday(day) and row["time"]!="18:00-21:00":
            diag["time"]+=1
            reason(row,"工作日时段不符")
        else:
            groups[(row["date"],row["time"])][venue_key(row["venue"])]=row
    print("Stage: reservation history refresh after scan", flush=True)
    history, blocked=read_history_retry(include_eligibility=True)
    if history != initial_history or blocked != initial_blocked:
        raise HistoryReadError("Reservation records changed during scan; rehearsal frozen")
    print("Stage: candidate planning", flush=True)
    from live_booking import overlaps
    from confirmation_preview import preview
    from smart_simulation import topup_controller, target_counter
    from threading import Lock
    probe_done=False
    probe_report="未找到可验证候选"
    shadow=Counter({(d,venue_key(v),t):n for (d,v,t),n in history.items()})
    if len(shadow)!=len(history) or any(type(n) is not int or n<=0 for n in shadow.values()):
        raise HistoryReadError("Ambiguous personal history")
    rows=read_public_rows(started)
    checks=desktop_checks(snapshot,rows,dt.datetime.now(JST).timestamp()) if "--shared" in sys.argv else {}
    for (day,slot),venues in groups.items():
        for v,row in list(venues.items()):
            status=checks.get((day,v,slot))
            if status and status!="PUBLIC_MATCH":
                reason(row,"双端核对未通过，停止该场次演练 "+status)
                del venues[v]
                diag["cross_blocked"]+=1
    groups={k:v for k,v in groups.items() if v}
    # Audit even near-term public vacancies, without sending them to confirmation.
    for item in snapshot["slots"]:
        if item["date"] in snapshot["verified_dates"]:
            pair=public_pair(item,rows)
            print("PUBLIC_SLOT",item["date"],item["venue"],item["time"],
                  "/".join(pair) if pair else "UNVERIFIED","booking_authorized=False",flush=True)
    confirmed_key=None
    budget=min(4,cfg["max_bookings_per_run"])
    initial_budget=budget
    skipped=0
    lines=[]
    full_details=[]
    for (day,slot), venues in sorted(groups.items()):
        if any(d==day and overlaps(t,slot) for d,_,t in blocked):
            skipped+=1
            for row in venues.values(): reason(row,"已有预约与此时段重叠")
            continue
        existing=defaultdict(int)
        for (d,v,t),n in history.items():
            if d==day and t==slot:
                existing[venue_key(v)]+=n
        if len(existing)>1:
            diag['conflict']+=1
            for row in venues.values(): reason(row,"不同场馆时间冲突")
            continue
        options=[(v,row) for v,row in venues.items() if (not existing or v in existing) and not any(d==day and n>0 and (other!=v or t!=slot) and overlaps(t,slot) for (d,other,t),n in shadow.items())]
        if not options:
            diag['conflict']+=1
            continue
        v,row=sorted(options,key=lambda x:(cfg["priority_areas"].index(x[1]["area"]),x[0]))[0]
        for other, candidate in venues.items():
            if other != v:
                reason(candidate,"同时间场馆冲突或未被优先选中")
        n=existing.get(v,0)
        limit=min(1,cfg["max_courts_per_session"])
        room=max(0,limit-n)
        if not room:
            diag['full']+=1
            reason(row,f"已有{n}面，达到上限")
            d=dt.date.fromisoformat(day)
            full_details.append(f"{d:%m/%d}（星期{'一二三四五六日'[d.weekday()]}） {slot}｜{row['area']}・{row['venue']}｜已达预约上限（已有{n}面，上限{limit}面）")
        if room:
            reason(row,f"候选通过，已有{n}面")
            if "--cloud-readonly" in sys.argv:
                from stable_guard import StableGuard
                guard=StableGuard(day,row["venue"],slot)
                cloud=guard.inspect(n)
                reason(row,"云端只读状态："+cloud)
                if cloud=="BLOCKED":
                    continue
                probe_report="云端状态只读核对；未提交、未确认锁"
            key=(day,v,slot)
            pair=public_pair(row,rows)
            if not pair:
                reason(row,"缺少唯一的本轮公开参数，跳过确认及模拟")
            if pair and not probe_done and "--cloud-readonly" not in sys.argv:
                probe_done=True
                try:
                    verified=preview(day,row["venue"],slot)
                    if (verified.get("booking_authorized") is not False or
                            (verified["date"],venue_key(verified["venue"]),verified["time"])!=key or
                            (verified.get("requested") is not None and
                             (type(verified["requested"]) is not int or verified["requested"]!=1)) or verified.get("available")==0):
                        raise ValueError("Preview mismatch")
                    free=verified.get("available")
                    if free is not None and (type(free) is not int or free<1):
                        raise ValueError("Invalid available court count")
                    if free is not None:
                        room=min(room,free)
                    def amount(field):
                        value=verified.get(field)
                        return f"{value:,}円" if type(value) is int and value>=0 else "未确认"
                    confirmed_key=key
                    probe_report=(f"{day} {v} {slot} 确认页通过（只读）"
                                  f"｜空余面数 {free if free is not None else '未确认'}"
                                  f"｜申请面数 {verified.get('requested') or '未确认'}")
                    if cfg.get("notify_price") is True:
                        probe_report+=(f"｜使用料 {amount('fee_yen')}｜附属料金 {amount('additional_yen')}"
                                       f"｜合计 {amount('total_yen')}")
                except (Exception,SystemExit) as exc:
                    probe_report="候选确认页未核实："+type(exc).__name__
            simulated=0
            if budget > 0 and confirmed_key == key:
                final_history, final_blocked=read_history_retry(include_eligibility=True)
                if dict(final_history)!=dict(history) or final_blocked!=blocked:
                    raise HistoryReadError("Personal history changed during preview")
                read_count=target_counter(key,history,blocked)
                before=read_count(shadow,blocked)
                def mock_submit():
                    shadow[key]+=1
                    return "SUCCESS"
                status=topup_controller(lambda:read_count(shadow,blocked),lambda:1 if shadow[key]-before<min(room,budget) else 0,mock_submit,print,Lock(),limit)
                if status!="DONE":
                    raise ValueError("Simulation stopped")
                simulated=shadow[key]-before
                budget-=simulated
            d=dt.date.fromisoformat(day)
            lines.append(f"**{d:%m/%d}（星期{'一二三四五六日'[d.weekday()]}）** {slot.replace(':00','')}\n{row['area']}｜{row['venue']}｜已有{n}面｜最多可约{room}面｜{'已核对确认页' if confirmed_key==key else '未核对确认页'}｜模拟新增{simulated}面")
    header=f"🧪 **智能预约联合测试｜未预约**\n查询覆盖 {checked}/{cfg['days_ahead']} 天\n重叠的受限时段已排除（{skipped}个候选时段）。\n以下仅为模拟，未确认余量时按持续有空场估算，官网上限待核实。"
    header += f"\n双端公开编号一致 {list(checks.values()).count('PUBLIC_MATCH')} 场｜拦截 {diag['cross_blocked']} 场｜其余未双端验证"
    header += f"\n公开参数记录：{len(rows)} 条（不授权预约）"
    header += f"\n只读验证：{probe_report}｜模拟总新增：{initial_budget-budget}面（非实际预约）"
    header += f"\n空场记录：{diag['rows']}｜近期排除：{diag['too_soon']}｜非重点区域：{diag['area']}｜时段不符：{diag['time']}｜未验证：{diag['unverified']}\n筛选时段：{len(groups)}｜受限时段：{skipped}｜场馆冲突：{diag['conflict']}｜已达预约上限：{diag['full']}｜候选：{len(lines)}"
    if checked != cfg["days_ahead"]:
        header += "\n⚠️ 未验证日期已跳过，仅分析成功查询日期。"
        failed = sorted(set(snapshot["failed_dates"]))
        if failed:
            header += "\n跳过：" + "、".join(failed)
    batches=[header+"\n\n"+ "\n\n".join(lines[i:i+8]) for i in range(0,len(lines),8)] or [header+"\n无符合条件的候选"]
    batches.extend("\n".join(full_details[i:i+8]) for i in range(0,len(full_details),8))
    batches.extend("🔎 筛选明细｜未预约\n"+"\n".join(details[i:i+6]) for i in range(0,len(details),6))
    print("Filter totals:",dict(diag),flush=True)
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
        detail = str(exc) if isinstance(exc, HistoryReadError) else type(exc).__name__
        print("Failure category:", detail, flush=True)
        try:
            from remote_guard_test import notify
            notify("⚠️ 智能预约只读演练失败｜"+detail+"｜未执行真实预约")
        except Exception:
            print("Discord alert delivery failed", flush=True)
        raise SystemExit("Read-only test failed; no reservation submitted.") from None
