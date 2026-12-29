"""Post-delivery coverage and history audit of public slots. No HTTP or account access."""
import csv
import html
import io
import json
import os
import re
import subprocess
from collections import Counter, defaultdict
from datetime import date, datetime
from itertools import chain
from pathlib import Path

from monitor_desktop import (TARGETS, SHOWA, RECHECK_AGE, current_probe, norm, relevant_slots,
                             monitored_slot, recent_measurement, _observations, _valid_cell)
from site_calendar import JST, is_holiday, venue_closed
from monitor_recovery import comparison_label

WEEK = 7 * 86400
REPORT = Path("coverage")
CODES = {"有空场":"有", "明确无场":"零", "范围外":"外", "未开放":"未", "查询失败":"错", "待复核":"?"}
DESK = {"AVAILABLE":"有空场", "NO_VACANCY":"明确无场", "UNPUBLISHED":"未开放",
        "UNAVAILABLE_MARK":"不可用符号", "QUERY_FAILED":"补查失败", "":"未实测"}
MOBILE = {"listed":"列出", "not_listed":"全区未列出", "compound_empty":"无场或范围外",
          "pending_removal":"消失待复核", "outside_range":"范围外", "transport":"查询失败",
          "deferred":"未执行", "incomplete":"结果不完整", "ambiguous":"待复核"}
ISSUES = {"电脑有空，手机未列出", "手机有空，电脑为零", "汇总未确认送达"}
CLOCK = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d|(?:[01]\d|2[0-3]):[0-5]\d-24:00")
REPO = "https://github.com/kyoku0314/nagoya-badminton-monitor-public"


def local(stamp):
    return datetime.fromtimestamp(stamp, JST)


def stamp_text(stamp):
    return local(stamp).strftime("%Y-%m-%d %H:%M:%S") if stamp else ""


def coordinates(rows):
    """Never derive a court, time, count or code from a missing or partial row."""
    for row in rows:
        if not isinstance(row,(tuple,list)) or len(row)!=4:
            continue
        if not all(isinstance(s,str) and 0<len(s)<=120 and not any(ord(c)<32 for c in s) for s in row):
            continue
        day, area, venue, slot = row
        try:
            if date.fromisoformat(day).isoformat()!=day:
                continue
        except ValueError:
            continue
        if CLOCK.fullmatch(slot) and slot[:5]<slot[-5:]:
            yield day, norm(area), norm(venue), slot


def mobile_status(key, listed, pending, evidence, compound_dates=()):
    if key in listed:
        return "listed"
    if key in pending:
        return "pending_removal"
    entry = evidence.get(key[0])
    if not entry:
        return "deferred"
    reason = entry["reason"]
    if reason in ("confirmed_matching","confirmed_empty"):
        return "not_listed"
    if reason == "pending_removal":
        # The date-level flag concerns only the exact slots in pending.
        return "compound_empty" if key[0] in compound_dates else "not_listed"
    return reason if reason in MOBILE else "ambiguous"


def classify(mobile, desktop):
    # A city search lists matching positives. Silence is not a measured
    # facility zero. A dash never proves that a venue is closed.
    if (mobile == "listed" and desktop in ("NO_VACANCY","UNPUBLISHED","UNAVAILABLE_MARK")
            or mobile == "pending_removal"
            or desktop == "AVAILABLE" and mobile in ("outside_range","not_listed","compound_empty")):
        return "待复核"
    if mobile == "listed" or desktop == "AVAILABLE":
        return "有空场"
    if mobile == "outside_range":
        return "范围外"
    if desktop == "NO_VACANCY":
        return "明确无场"
    if desktop == "UNPUBLISHED":
        return "未开放"
    if mobile == "transport" or desktop == "QUERY_FAILED":
        return "查询失败"
    return "待复核"


def matrix(health, evidence, probes, cache, targets=TARGETS):
    stamp = health["timestamp"]
    now = local(stamp)
    audit = health["slot_audit"]
    listed = set(coordinates(audit["listed"]))
    pending = set(coordinates(audit["pending"]))
    compound_dates = set(health.get("compound_dates",[]))
    days = sorted(set(evidence) | set(health["deferred_dates"]))
    if len(days) != health["planned"]:
        raise ValueError("Date plan and run evidence disagree")
    venues = {(norm(a),norm(n)) for n,a in targets.items()}
    extra = defaultdict(set)
    for d, area, venue, slot in listed | pending:
        if d in days:
            venues.add((area,venue))
            extra[d,area,venue].add(slot)
    output = []
    for area, venue in sorted(venues):
        known = targets.get(venue)==area
        historical = _observations(cache.get(venue,{}),stamp) if known else {}
        probe = probes.get(venue,{}) if known else {}
        current = current_probe(probe,health["started_at"],stamp)
        for d in days:
            day = date.fromisoformat(d)
            live = probe.get("dates",{}).get(d,{}) if current and probe.get("state")=="EVIDENCE" else {}
            observed = {s for source in (live,historical.get(d,{})) for s,c in source.items()
                        if monitored_slot(day,s) and _valid_cell(c)}
            for slot in sorted(relevant_slots(day) | extra[d,area,venue] | observed):
                if day<now.date() or (day==now.date() and slot[-5:]<=now.strftime("%H:%M")):
                    continue
                key = d,area,venue,slot
                mobile = mobile_status(key,listed,pending,evidence,compound_dates)
                desk, count, checked = "", None, None
                cell = live.get(slot)
                if _valid_cell(cell):
                    desk, count, checked = cell["status"], cell["count"], probe["at"]
                elif current and probe.get("state")=="QUERY_FAILED" and probe.get("start"):
                    if 0 <= (day-date.fromisoformat(probe["start"])).days < 14:
                        desk, checked = "QUERY_FAILED", probe["at"]
                old = historical.get(d,{}).get(slot,{})
                # Keep the prior measurement in separate columns. It can never
                # set the current classification or supply a current count.
                closed=venue_closed(venue,day) and mobile not in ("listed","pending_removal") and desk!="AVAILABLE"
                output.append(dict(day=d,area=area,venue=venue,slot=slot,mobile=mobile,closed=closed,
                    mobile_at=evidence.get(d,{}).get("at"),desktop=desk,desktop_at=checked,
                    count=count,state="未开放" if closed else classify(mobile,desk),
                    direct=not closed and (mobile=="listed" or desk in ("AVAILABLE","NO_VACANCY")),
                    prior=old.get("status",""),prior_at=old.get("at")))
    return output


def read_json(path, default=None):
    p = Path(path)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def git(*args, data=None):
    return subprocess.run(["git", *args], check=True, input=data, stdout=subprocess.PIPE).stdout


def snapshots(stamp):
    """Read the last week in one local Git batch, including a baseline before the cutoff."""
    paths = ("monitor_channel_health.json","seen.json")
    lines = git("log","--first-parent",f"--since=@{int(stamp-WEEK-86400)}",
                "--format=%H %ct", "--", *paths).decode().splitlines()
    commits = [l.split() for l in reversed(lines)]
    if not commits:
        return
    refs = "".join(f"{sha}:{p}\n" for sha,_ in commits for p in paths)
    stream = io.BytesIO(git("cat-file","--batch",data=refs.encode()))
    for sha, commit_at in commits:
        values=[]
        for _ in paths:
            header=stream.readline().split()
            if header[-1:]==[b"missing"]:
                values.append(None)
                continue
            if len(header)!=3 or header[1]!=b"blob":
                raise ValueError("Invalid public history entry")
            raw=stream.read(int(header[2]))
            if stream.read(1)!=b"\n":
                raise ValueError("Truncated public history")
            try:
                values.append(json.loads(raw))
            except (ValueError,TypeError):
                values.append(None)
        health, seen = values
        if isinstance(seen,dict):
            yield int(commit_at),sha[:10],health if isinstance(health,dict) else {},seen


def timeline(history, stamp, desktop_totals=None):
    """Report transitions and observable disagreements, not inferred bookings."""
    events=[]
    processed=set()
    prior=None
    removed_at={}
    runs=0
    first=None
    for commit_at, ref, health, seen in history:
        t = health.get("timestamp",commit_at)
        if type(t) is not int or t>stamp:
            continue
        run = str(health.get("run_id") or ref)
        attempt = str(health.get("run_attempt") or "1")
        if (run,attempt) in processed:
            continue
        processed.add((run,attempt))
        snapshot=set(coordinates([[v.get(k) for k in ("date","area","venue","time")]
                                  for v in seen.values() if isinstance(v,dict)]))
        before=prior
        prior=snapshot
        visible=t>stamp-WEEK
        if visible:
            first = first or t
            runs+=1
        if desktop_totals is not None and t>stamp-86400:
            service=health.get("desktop_service")
            if isinstance(service,dict):
                desktop_totals.update({k:v for k,v in service.items() if type(v) is int and v>=0})
                if type(health.get("desktop_early_attempt")) is bool:
                    phase = "early" if health["desktop_early_attempt"] else "late"
                    for key in ("probes","calendars"):
                        value = service.get(key)
                        if type(value) is int and value>=0:
                            desktop_totals[phase+"_"+key] += value
        audit=health.get("slot_audit")
        def emit(kind, key, origin):
            day,area,venue,slot=key
            if visible:
                events.append((t,run,attempt,kind,day,area,venue,slot,origin))
        # Diff only acknowledged snapshots. A retained pending slot is not
        # considered a fresh sighting. Ignore natural expiry and day rollovers.
        if before is not None:
            zero_removals = set(coordinates((audit or {}).get("desktop_zero_removals",[])))
            for key in sorted(before - snapshot):
                if key[0]+" "+key[-1][-5:] <= local(t).strftime("%Y-%m-%d %H:%M"):
                    continue
                removed_at[key]=t
                emit("不再显示",key,"手机复查合并提示，电脑版确认 0 面" if key in zero_removals else "通知快照")
            for key in sorted(snapshot - before):
                if key[0]+" "+key[-1][-5:] <= local(t).strftime("%Y-%m-%d %H:%M"):
                    continue
                recent = key in removed_at and 0<=t-removed_at[key]<=1800
                emit("30 分钟内再现" if recent else "新增",key,"通知快照")
        if not visible:
            continue
        for row in health.get("desktop_conflicts",[]):
            if not isinstance(row,list) or len(row)!=4:
                continue
            day,slot,venue,kind=row
            label={"desktop_positive_mobile_not_listed":"电脑有空，手机未列出",
                   "mobile_positive_desktop_zero":"手机有空，电脑为零"}.get(kind)
            if label and venue in TARGETS:
                for key in coordinates([[day,TARGETS[venue],venue,slot]]):
                    emit(label,key,"同轮两端对比")
        if audit:
            for field,kind in (("recovered","消失复查找回"),("pair_recovered","双日缺项补查找回"),
                               ("desktop_recovered","电脑提示后手机补查找回"),
                               ("queued_recovered","差异队列手机补查找回"),
                               ("pending","消失待复核")):
                for key in coordinates(audit.get(field,[])):
                    emit(kind,key,"本轮复查")
            if not audit.get("report_sent"):
                for key in coordinates(audit.get("listed",[])):
                    emit("汇总未确认送达",key,"汇总回执")
        elif health.get("pair_missing_check_summary",{}).get("matching_positive"):
            emit("双日缺项补查找回",("","","",""),"旧版仅有汇总")
    return list(reversed(events)),runs,first


def safe(value):
    value = "" if value is None else str(value)
    return "'"+value if value.lstrip().startswith(("=","+","-","@")) else value


def csv_file(path, header, rows):
    with path.open("w",newline="",encoding="utf-8-sig") as f:
        w=csv.writer(f)
        w.writerow(header)
        for row in rows:
            w.writerow([safe(v) for v in row])


def venue_coverage(rows,health):
    """One denominator per venue. History never changes the live matrix."""
    stamp = health["timestamp"]
    totals = defaultdict(Counter)
    measured = ("AVAILABLE","NO_VACANCY")
    for row in rows:
        stats = totals[row["area"],row["venue"]]
        if row.get("closed"):
            stats["closed"]+=1
            continue
        stats["slots"] += 1
        stats["listed"] += row["mobile"]=="listed"
        stats["current"] += row["desktop"] in measured
        # Use the latest observation per coordinate. A new marker supersedes
        # a previous count. A failed request supplied no observation.
        state,at = row["desktop"],row["desktop_at"]
        if state in ("","QUERY_FAILED"):
            state,at = row["prior"],row["prior_at"]
        if recent_measurement(state,at,stamp):
            stats["recent"] += 1
            stats["last"] = max(stats["last"],at)
        elif row["mobile"]=="listed":
            stats["unmeasured_listings"] += 1
    for item in health.get("comparison_queue",[]):
        key = TARGETS.get(item["venue"]),item["venue"]
        if key in totals:
            totals[key]["queued"] += 1
            totals[key]["overdue"] += stamp-item["at"] >= RECHECK_AGE
    return dict(totals)


def rate(value,total):
    return f"{value/total:.1%}" if total else "休馆"


def export(rows,events,venues):
    csv_file(REPORT/"slots.csv",["场次日期","星期","祝日","区域","场馆","时段","本轮状态","手机全区",
            "手机查询时间 JST","电脑日历","电脑查询时间 JST","本轮电脑面数","此前电脑标记","此前观察时间 JST","公告休馆"],
        ((r["day"],"一二三四五六日"[date.fromisoformat(r["day"]).weekday()],
          "祝" if is_holiday(date.fromisoformat(r["day"])) else "",r["area"],r["venue"],r["slot"],r["state"],
          MOBILE[r["mobile"]],stamp_text(r["mobile_at"]),DESK[r["desktop"]],stamp_text(r["desktop_at"]),
          r["count"],DESK.get(r["prior"],"") if r["prior"] else "",stamp_text(r["prior_at"]),"是" if r.get("closed") else "") for r in rows))
    csv_file(REPORT/"changes.csv",["观察时间 JST","运行或提交","尝试","事件","场次日期","区域","场馆","时段","证据"],
             ((stamp_text(t),*rest) for t,*rest in events))
    csv_file(REPORT/"venues.csv",["区域","场馆","目标时段","本轮手机列出","本轮电脑实测","本轮电脑实测率",
              "近24小时电脑实测","近24小时电脑实测率","最近实测 JST","双端差异待复核","已满30分钟",
              "手机列出且近24小时无电脑面数"],
             ((area,name,v["slots"],v["listed"],v["current"],rate(v['current'],v['slots']),
               v["recent"],rate(v['recent'],v['slots']),stamp_text(v["last"]),v["queued"],v["overdue"],
               v["unmeasured_listings"])
              for (area,name),v in sorted(venues.items())))


def cell_code(row):
    if row["state"]!="待复核":
        return CODES[row["state"]]
    if row["direct"] or row["mobile"]=="pending_removal":
        return "!"
    if not row["desktop"]:
        return {"compound_empty":"合","not_listed":"·"}.get(row["mobile"],"?")
    return "?"


def md(value):
    return html.escape(str(value)).replace("|","&#124;").replace("[","&#91;").replace("]","&#93;")


def grid(by_venue):
    days=sorted({d for v in by_venue.values() for d in v})
    lines=[]
    for month in sorted({d[:7] for d in days}):
        lines += [f"<details><summary>{month} 逐日明细</summary>",""]
        dates=[d for d in days if d.startswith(month)]
        for i in range(0,len(dates),7):
            batch=dates[i:i+7]
            labels=[]
            for d in batch:
                day=date.fromisoformat(d)
                labels.append(d[-2:]+"一二三四五六日"[day.weekday()]+("祝" if is_holiday(day) else ""))
            lines += ["|场馆|"+"|".join(labels)+"|","|---|"+"---|"*len(batch)]
            for (_,venue),by_date in by_venue.items():
                codes=["".join(cell_code(r) for r in by_date[d]) or "—" for d in batch]
                lines.append("|"+md(venue)+"|"+"|".join(codes)+"|")
            lines.append("")
        lines += ["</details>",""]
    return lines


def build_report(health, rows, events, runs, first, desktop_totals=None, venues=None):
    stamp=health["timestamp"]
    if venues is None:
        venues = venue_coverage(rows,health)
    eligible_slots = sum(v["slots"] for v in venues.values())
    closed_count = len(rows)-eligible_slots
    current_slots = sum(v["current"] for v in venues.values())
    recent_slots = sum(v["recent"] for v in venues.values())
    recent_venues = sum(v["recent"]>0 for v in venues.values())
    unseen = sorted((area,name) for (area,name),v in venues.items()
                    if v["listed"] and not v["recent"] and TARGETS.get(name)==area)
    gaps = sum(v["unmeasured_listings"] for v in venues.values())
    crosschecks = health.get("desktop_mobile_rechecks",{})
    recovered = len(health.get("slot_audit",{}).get("desktop_recovered",[]))
    by_venue=defaultdict(lambda:defaultdict(list))
    for r in rows:
        by_venue[r["area"],r["venue"]][r["day"]].append(r)
    states=Counter(r["state"] for r in rows)
    counts=Counter(e[3] for e in events)
    issues=[e for e in events if e[3] in ISSUES]
    direct=sum(r["direct"] for r in rows)
    pending=sum(r["mobile"]=="pending_removal" for r in rows)
    unmapped=sorted({(area,venue) for _,area,venue,_ in coordinates(health.get("slot_audit",{}).get("listed",[]))
                     if TARGETS.get(venue)!=area})
    run=health.get("run_id")
    link=f"[运行 {run}]({REPO}/actions/runs/{run})" if str(run).isdigit() else "本地回放"
    comparisons = health.get("comparison_queue",[])
    queue=len(comparisons)
    overdue=sum(stamp-v["at"]>=RECHECK_AGE for v in comparisons)
    summary=[
        "## 名古屋羽毛球场馆覆盖与近 7 天变化","",
        f"{stamp_text(stamp)} JST · {link} · 运行页的 venue-coverage 包含场馆、时段和变化三份 CSV。","",
        f"全区查询已确认 **{health['confirmed']}/{health['planned']} 天**，"
        f"其中 {len(health.get('compound_dates',[]))} 天出现过“无场或范围外”合并提示。"
        f"另有 {health.get('unavailable_month_count',0)} 天官网未提供月份选项。","",
        f"共 **{len(by_venue)} 馆，{len(rows)} 个未结束的场馆时段**。"
        f"本轮 {direct} 个有逐馆空场记录或明确零面。"
        f"消失待复核 {pending} 个，两端差异复查队列 {queue} 项，其中已满 30 分钟 {overdue} 项。","",
        f"电脑版本轮实测 **{current_slots}/{eligible_slots}** 个时段。近 24 小时按场馆、日期和时段去重，"
        f"有 **{recent_venues}/{len(venues)}** 馆、**{recent_slots}/{eligible_slots}** 个时段有明确面数。","",
        " · ".join(f"{k} {states[k]}" for k in CODES),"",
        "全区未列出和合并提示都归到待复核。只有本轮电脑日历明确显示 0 面才记为零。"
        "历史记录只供对照，不参与本轮判定。","",
        f"近 7 天可回读 **{runs} 份快照**，最早一份为 {stamp_text(first) or '未知'} JST。"
        f"新增 {counts['新增']}，不再显示 {counts['不再显示']}，30 分钟内再现 {counts['30 分钟内再现']}。"
        f"两端结果不同 {counts['电脑有空，手机未列出']+counts['手机有空，电脑为零']} 条，"
        f"汇总回执未确认 {counts['汇总未确认送达']} 条。","",
        f"单日补查找回 {counts['双日缺项补查找回']} 条，消失复查找回 {counts['消失复查找回']} 条，"
        f"电脑提示后手机补查找回 {counts['电脑提示后手机补查找回']} 条。"
        "仅统计已保存的快照及本轮结果。旧版缺少逐馆复查和回执记录，短时再现也可能是场地重新放出。","",
    ]
    if health.get("scan_status"):
        label={"HEALTHY":"🟢 正常","PARTIAL":"🟡 部分异常","CRITICAL":"🔴 严重异常"}.get(health["scan_status"],"未知")
        delta=health.get("scan_interval_seconds")
        interval=f"启动间隔 {delta//60} 分 {delta%60:02d} 秒" if type(delta) is int else "没有当天上一轮启动记录"
        receipt="已送达" if health.get("slot_audit",{}).get("report_sent") else "未确认送达"
        stop={"cooldown_limit":"达到累计等待上限","scan_deadline":"预留收尾时间"}.get(health.get("recovery_stop"))
        line=(f"**本轮监控 {label}** · {interval} · Discord {receipt} · "
              f"连接或页面异常 {health.get('transport_failed',0)} 天 · 未执行 {len(health.get('deferred_dates',[]))} 天 · "
              f"待补查 {len(health.get('retry_dates',[]))} 天 · 冷却等待 {health.get('recovery_wait_seconds',0)} 秒")
        summary[4:4]=[line+(f"（{stop}）" if stop else ""),""]
    if closed_count:
        summary += [f"官方临时休馆 {closed_count} 个时段，标为未开放，已从电脑实测率分母排除。",""]
    if health.get("gap_streaks"):
        summary += ["待补查日期和连续缺口轮数 "+"、".join(
            f"{day} × {n}" for day,n in sorted(health["gap_streaks"].items())),""]
    if unseen:
        names = "、".join(md(name) for _,name in unseen)
        summary += [f"本轮手机列出空场、近 24 小时电脑尚无明确面数的场馆有 {names}。优先补查，仍遵守冷却。",""]
    if crosschecks:
        deferred = sum(v=="deferred" for v in crosschecks.values())
        summary += [f"本轮根据电脑空场复查手机结果，已查 {len(crosschecks)-deferred} 天，"
                    f"延后 {deferred} 天，按区域、场馆、日期和时段匹配找回 {recovered} 条。",""]
    if health.get("queued_mobile_rechecks"):
        scopes=health.get("mobile_recheck_scopes",{})
        nights=sum(scopes.get(d)=="night" for d in health["queued_mobile_rechecks"])
        n=len(health.get("slot_audit",{}).get("queued_recovered",[]))
        summary += [f"差异队列触发夜间补查 {nights} 天，手机找回 {n} 条。历史面数不计入本轮实测。",""]
    if "mobile_pacing_seconds" in health:
        summary += [f"手机版主动控制请求间隔共等待 {health['mobile_pacing_seconds']} 秒，已计入本轮耗时。",""]
    if "mobile_timeouts" in health:
        summary += [f"本轮手机版日期查询返回 503 共 {health.get('mobile_503',0)} 次，"
                    f"超时 {health['mobile_timeouts']} 次。单次异常可在本轮内恢复。",""]
    if unmapped:
        names="、".join(f"{md(area)} {md(venue)}" for area,venue in unmapped)
        summary += [f"手机版列出但尚未匹配电脑版补查名单的场馆有 {names}。空场提醒已保留。",""]
    if health.get("final_retries"):
        summary += [f"最后一轮手机补查 {health['final_retries']} 天，"
                    f"补齐 {health['final_retry_confirmed']} 天。",""]
    if desktop_totals:
        stats=desktop_totals
        summary += ["### 电脑版补查 · 近 24 小时","",
                    f"已取得有效日历 **{stats['calendars']}/{stats['probes']} 次**。"
                    f"入口返回 503 共 {stats['entry_503']} 次，超时 {stats['entry_timeouts']} 次。"
                    f"重试 {stats['retries']} 次，其中 {stats['recovered']} 次拿到有效日历。"
                    f"冷却跳过 {stats['paused']} 轮。仅统计启用此记录后的补查。",""]
        phases = [f"{label} {stats.get(key+'_calendars',0)}/{stats[key+'_probes']} 次"
                  for key,label in (("early","提前补查"),("late","全区扫描后补查")) if stats.get(key+"_probes")]
        if phases:
            summary += ["分时机统计有效日历，"+"，".join(phases)+"。",""]
    if health.get("single_first_since"):
        days="、".join(sorted(health["single_first_since"]))
        summary += [f"近期有空场经复查找回，本轮优先单独查询 {days}，仍按原时段筛选。",""]
    details=["### 本轮空场与分歧",""]
    if comparisons:
        details += ["|待复核日期|时段|场馆|首次发现 JST|等待时间|","|---|---|---|---|---|"]
        listed=set(coordinates(health.get("slot_audit",{}).get("listed",[])))
        for v in sorted(comparisons,key=lambda r:r["at"]):
            age = int(stamp-v["at"])
            flag = " · 优先" if age>=RECHECK_AGE else ""
            present=(v["date"],TARGETS.get(v["venue"]),v["venue"],v["time"]) in listed
            flag += comparison_label(v,health.get("comparison_history",[]),local(stamp),listed=present)
            details.append(f"|{v['date']}|{v['time']}|{md(v['venue'])}|{stamp_text(v['at'])}|{age//60} 分钟{flag}|")
        details += ["","差异次数只统计两端同轮比对。历史面数仅供复核。",""]
    positives=sorted((r for r in rows if r["state"]=="有空场" or cell_code(r)=="!"),
                     key=lambda r:(r["day"],r["slot"],r["area"],r["venue"]))
    if positives:
        details += ["|日期|时段|场馆|结论|手机全区|电脑日历|","|---|---|---|---|---|---|"]
        for r in positives:
            d=date.fromisoformat(r["day"])
            label=r["day"]+" 周"+"一二三四五六日"[d.weekday()]+("祝" if is_holiday(d) else "")
            desktop=DESK[r["desktop"]] if r["count"] is None else f'{r["count"]} 面'
            details.append(f"|{label}|{r['slot']}|{md(r['area'])} {md(r['venue'])}|{r['state']}|"
                           f"{MOBILE[r['mobile']]}|{desktop}|")
        details.append("")
    else:
        details+=["本轮没有直接观察到的空场。如有未查完的日期或复查项，请参考下表。",""]
    order=sorted(by_venue,key=lambda k:(k[1] not in SHOWA,k))
    details+=["### 各馆电脑版实测率","",
              "分母为未结束的计划时段，含官网另列的时段，排除公告休馆。实测只计明确面数（含 0 面），每个时段取最新观察。"
              "未开放、横线和连接失败不计作实测。近 24 小时含本轮，历史面数仅供核对。","",
              "|区域|场馆|目标时段|手机列出|本轮实测|近 24 小时实测|差异待复核|已满 30 分钟|",
              "|---|---|---:|---:|---:|---:|---:|---:|"]
    for area,venue in order:
        v=venues[area,venue]
        details.append(f"|{md(area)}|{md(venue)}|{v['slots']}|{v['listed']}|"
                       f"{v['current']} ({rate(v['current'],v['slots'])})|"
                       f"{v['recent']} ({rate(v['recent'],v['slots'])})|{v['queued']}|{v['overdue']}|")
    details+=["","### 本轮场馆明细","","|区域|场馆|有空场|明确零面|全区未列出¹|合并提示¹|其余待复核|查询失败|未开放或范围外|",
              "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    for area,venue in order:
        counter=Counter(cell_code(r) for batch in by_venue[area,venue].values() for r in batch)
        stats=[counter[x] for x in ("有","零","·","合")]+[
            counter["?"]+counter["!"],counter["错"],counter["未"]+counter["外"]]
        details.append(f"|{md(area)}|{md(venue)}|"+"|".join(map(str,stats))+"|")
    details+=["","¹ 这两列只统计没有本轮电脑日历结论的时段。电脑补查失败时，手机全区结果仍保留在 slots.csv。","",
              "### 逐日矩阵","",
              "工作日看 18–21 点，周末和日本祝日按 09、12、15、18 点顺序排列。"
              "今天已结束的时段省略，官网额外列出的时段按开始时间插入，准确起止时间见 slots.csv。","",
              "有为空场，零为明确零面，外为范围外，未为未开放，错为查询失败。"
              "待复核细分为 · 全区未列出，合 无场或范围外，! 结果有分歧或待复查，? 其他证据不足。",""]
    details+=grid({k:by_venue[k] for k in order})
    for heading,subset in (("近期需要核对的记录",issues[:8]),("最近变化",events[:12])):
        if not subset:
            continue
        details += ["### "+heading,"","|观察时间 JST|事件|场次日期|场馆|时段|",
                    "|---|---|---|---|---|"]
        for t,_,_,kind,d,_,venue,slot,_ in subset:
            details.append(f"|{stamp_text(t)[5:]}|{kind}|{d or '旧版汇总'}|{md(venue)}|{slot}|")
        details.append("")
    metrics=dict(planned=health["planned"],confirmed=health["confirmed"],venues=len(by_venue),
                 scan_status=health.get("scan_status"),scan_interval_seconds=health.get("scan_interval_seconds"),
                 retry_dates=health.get("retry_dates",[]),recovery_wait_seconds=health.get("recovery_wait_seconds"),
                 slots=len(rows),closed_slots=closed_count,eligible_slots=eligible_slots,direct=direct,states=dict(states),queued=queue,pending_removals=pending,
                 unmapped_venues=len(unmapped),comparison_overdue=overdue,
                 desktop_slots_current=current_slots,desktop_slots_24h=recent_slots,desktop_venues_24h=recent_venues,
                 unmeasured_listings=gaps,listed_venues_without_measurement=len(unseen),
                 desktop_mobile_rechecks=len(crosschecks),desktop_recovered=recovered,
                 desktop_24h=dict(desktop_totals or {}),
                 snapshots=runs,events=dict(counts),first_jst=stamp_text(first))
    return "\n".join(summary), "\n".join(details), metrics


def main():
    health=read_json("monitor_channel_health_run.json")
    if not health:
        print("No complete scan to audit")
        return
    run=os.environ.get("GITHUB_RUN_ID")
    if run and (run!=health.get("run_id") or os.environ.get("GITHUB_RUN_ATTEMPT")!=health.get("run_attempt")):
        raise ValueError("Report does not belong to this run")
    stamp=health["timestamp"]
    rows=matrix(health,read_json("monitor_date_evidence_run.json",{}),
                read_json("monitor_desktop_probe_run.json",{}),read_json("monitor_desktop_probe.json",{}))
    current=(stamp,str(health.get("run_id") or "local"),health,read_json("seen.json",{}))
    totals=Counter()
    events,runs,first=timeline(chain(snapshots(stamp),[current]),stamp,totals)
    venues=venue_coverage(rows,health)
    summary,details,metrics=build_report(health,rows,events,runs,first,totals,venues)
    REPORT.mkdir(exist_ok=True)
    export(rows,events,venues)
    (REPORT/"monitor_coverage.md").write_text(f"<!-- scan {stamp} -->\n"+summary+"\n"+details, encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a",encoding="utf-8") as out:
            out.write("\n"+summary+"\n")
    print("VENUE_COVERAGE",json.dumps(metrics,ensure_ascii=False),flush=True)


if __name__=="__main__":
    main()
