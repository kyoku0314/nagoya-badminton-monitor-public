#!/usr/bin/env python3
"""Persist monitor state without overwriting concurrent repository changes."""
import json
import os
import subprocess
import time
from pathlib import Path

FILES = ("monitor_year_end.json", "seen.json", "failed_dates.json", "monitor_date_progress.json", "monitor_date_success.json", "monitor_date_response.json", "monitor_desktop_probe.json", "monitor_date_evidence.json", "monitor_channel_health.json")

def git(*args, check=True):
    return subprocess.run(["git", *args], check=check, text=True, capture_output=True)

def read_remote(name):
    result = git("show", f"origin/main:{name}", check=False)
    if result.returncode:
        return [] if name == "failed_dates.json" else {}
    return json.loads(result.stdout)

def merge_successes(previous, attempted, checked, allowed):
    """Only confirmed results advance success time; old runs cannot regress it."""
    merged = {d: stamp for d, stamp in previous.items() if d in allowed}
    for d in set(checked) & set(attempted) & allowed:
        merged[d] = max(merged.get(d, 0), attempted[d])
    return merged


def prepare_queued_scan():
    """Refresh only state files when another run saved results during queueing."""
    if (os.getenv("GITHUB_WORKFLOW") != "Nagoya Badminton Monitor" or
            os.getenv("GITHUB_EVENT_NAME") not in {"workflow_dispatch", "schedule"} or
            os.getenv("GITHUB_REF") != "refs/heads/main"):
        return True
    from datetime import datetime
    from site_calendar import JST
    try:
        local = json.loads(Path("monitor_channel_health.json").read_text())
        subprocess.run(["git", "fetch", "--no-tags", "origin", "main"], timeout=12,
                       check=True, capture_output=True)
        ref = git("rev-parse", "FETCH_HEAD").stdout.strip()
        # The year-end receipt can advance without a new scan timestamp.
        from monitor_recovery import notice_event
        if notice_event(datetime.now(JST)):
            git("restore","--source="+ref,"--worktree","--","monitor_year_end.json")
        latest = json.loads(git("show", ref + ":monitor_channel_health.json").stdout)
        now = time.time()
        end, start = latest["timestamp"], latest["started_at"]
        if not (0 < start <= end <= now and end > local.get("timestamp", 0)):
            return True
        # A delayed copy of a workflow may wake after its replacement. Only a
        # newer, complete, delivered scan can suppress a second site query.
        if (now-start < 300 and datetime.fromtimestamp(start,JST).date() == datetime.fromtimestamp(now,JST).date()
                and latest["confirmed"] == latest["planned"] > 0 and not latest["retry_dates"]
                and latest["slot_audit"]["report_sent"] is True and not latest.get("unavailable_month_count")
                and os.getenv("BOOKING_SHARED_TEST") != "YES"):
            print("DUPLICATE_SCAN_SKIPPED", latest["run_id"], int(now-start), flush=True)
            return False
        git("restore", "--source=" + ref, "--worktree", "--", *FILES)
        print("QUEUED_SCAN_STATE_REFRESHED", ref, flush=True)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as exc:
        print("::warning::Could not refresh state before scan, using checkout", type(exc).__name__, flush=True)
    return True


def require_complete_scan():
    """Apply the Actions gate after uploading artifacts and saving the retry queue."""
    path = Path("monitor_channel_health_run.json")
    if not path.is_file():
        return  # Night, shutdown, or a redundant queued run.
    h = json.loads(path.read_text())
    if (h["run_id"], h["run_attempt"]) != (os.getenv("GITHUB_RUN_ID"), os.getenv("GITHUB_RUN_ATTEMPT")):
        raise RuntimeError("Health belongs to another run")
    if h.get("retry_dates") or h.get("scan_status") == "CRITICAL":
        raise RuntimeError(f"Monitor {h.get('scan_status')}: {h['confirmed']}/{h['planned']} days, "
                           f"{len(h['retry_dates'])} retryable gaps. State saved.")


def save_notice():
    from monitor_recovery import NOTICE, PENDING_NOTICE, notice_event
    from datetime import datetime
    from site_calendar import JST
    if not PENDING_NOTICE.exists():
        return
    receipt=json.loads(PENDING_NOTICE.read_text())
    if (type(receipt.get("at")) is not int or not receipt.get("event") or
            notice_event(datetime.fromtimestamp(receipt["at"],JST))!=receipt["event"]):
        raise ValueError("Invalid annual notification receipt")
    git("config","user.name","github-actions[bot]")
    git("config","user.email","41898282+github-actions[bot]@users.noreply.github.com")
    for attempt in range(3):
        git("fetch","origin","main")
        previous=read_remote(str(NOTICE))
        if previous.get("event")==receipt["event"] or previous.get("at",0)>=receipt["at"]:
            return
        # Build the commit from the remote tree in an isolated index. Do not
        # overwrite the scan files awaiting the normal state merge.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            env=dict(os.environ,GIT_INDEX_FILE=str(Path(tmp)/"index"))
            def isolated(*args):
                return subprocess.run(["git",*args],env=env,text=True,capture_output=True,check=True).stdout.strip()
            parent=isolated("rev-parse","origin/main")
            isolated("read-tree",parent)
            blob=isolated("hash-object","-w",str(PENDING_NOTICE))
            isolated("update-index","--add","--cacheinfo","100644",blob,str(NOTICE))
            commit=isolated("commit-tree",isolated("write-tree"),"-p",parent,
                            "-m","Record annual Discord receipt [skip ci]")
            if git("push","origin",commit+":refs/heads/main",check=False).returncode==0:
                return
        time.sleep(attempt+1)
    raise RuntimeError("Could not save annual notification receipt")


def main():
    save_notice()
    attempt_file = Path("monitor_attempts_run.json")
    if not attempt_file.exists():
        print("No completed scan to persist")
        return
    attempted = json.loads(attempt_file.read_text())
    health_path = Path("monitor_channel_health_run.json")
    health_run = json.loads(health_path.read_text()) if health_path.exists() else {}
    report_path = Path("coverage/monitor_coverage.md")
    report = report_path.read_text(encoding="utf-8") if report_path.is_file() else None
    response_file = Path("monitor_responses_run.json")
    responses = json.loads(response_file.read_text()) if response_file.exists() else {}
    if not isinstance(responses, dict):
        raise ValueError("Unexpected monitor response state format")
    desktop_run_path = Path("monitor_desktop_probe_run.json")
    desktop_run = json.loads(desktop_run_path.read_text()) if desktop_run_path.exists() else {}
    if not isinstance(desktop_run, dict):
        raise ValueError("Unexpected desktop probe state")
    from monitor_desktop import merge_state as merge_desktop_state
    from monitor_evidence import RUN_STATE as evidence_run_path, merge_state as merge_evidence_state
    evidence_run=json.loads(evidence_run_path.read_text()) if evidence_run_path.exists() else {}
    from datetime import datetime, timedelta, timezone
    from site_calendar import query_days
    now = datetime.now(timezone(timedelta(hours=9)))
    allowed = {day.isoformat() for day in query_days(now)}
    local_seen = json.loads(Path("seen.json").read_text(encoding="utf-8"))
    local_failed = json.loads(Path("failed_dates.json").read_text(encoding="utf-8"))
    checked_path = Path("checked_dates_run.json")
    local_checked = set(json.loads(checked_path.read_text(encoding="utf-8"))) if checked_path.exists() else set()
    if not isinstance(local_seen, dict) or not isinstance(local_failed, list):
        raise ValueError("Unexpected monitor state format")
    git("config", "user.name", "github-actions[bot]")
    git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    for attempt in range(1, 4):
        git("fetch", "origin", "main")
        remote_seen = read_remote("seen.json")
        remote_failed = read_remote("failed_dates.json")
        if not isinstance(remote_seen, dict) or not isinstance(remote_failed, list):
            raise ValueError("Unexpected remote monitor state format")
        progress = read_remote("monitor_date_progress.json")
        current = {day for day, stamp in attempted.items() if day in allowed
                   and stamp >= progress.get(day, 0)}
        verified = local_checked & current
        successes = merge_successes(read_remote("monitor_date_success.json"), attempted, local_checked, allowed)
        # Valid responses include the ambiguous official message, but never
        # update confirmed coverage or erase historical vacancies.
        response_progress = merge_successes(read_remote("monitor_date_response.json"), responses, responses, allowed)
        response_progress = merge_successes(response_progress, successes, successes, allowed)
        desktop_state = merge_desktop_state(read_remote("monitor_desktop_probe.json"), desktop_run, time.time())
        date_evidence=merge_evidence_state(read_remote("monitor_date_evidence.json"),evidence_run,allowed,time.time())
        merged_seen = dict(remote_seen)
        if Path("snapshot_ready_run.json").exists():
            merged_seen = {k:v for k,v in remote_seen.items() if v.get("date") not in verified}
            merged_seen.update({k:v for k,v in local_seen.items() if v.get("date") in verified})
            merged_seen = {k:v for k,v in merged_seen.items() if v.get("date") in allowed}
        merged_failed = sorted(((set(remote_failed) | (set(local_failed) & current)) - verified) & allowed)
        progress.update({day: attempted[day] for day in current})
        progress = {day: stamp for day, stamp in progress.items() if day in allowed}
        health = read_remote("monitor_channel_health.json")
        newest = health_run.get("timestamp", 0) > health.get("timestamp", 0)
        if newest:
            health = health_run
        git("reset", "--hard", "origin/main")
        Path("monitor_channel_health.json").write_text(json.dumps(health, sort_keys=True, indent=2) + "\n")
        Path("seen.json").write_text(json.dumps(merged_seen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        Path("failed_dates.json").write_text(json.dumps(merged_failed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        Path("monitor_date_progress.json").write_text(json.dumps(progress, sort_keys=True, indent=2) + "\n")
        Path("monitor_date_success.json").write_text(json.dumps(successes, sort_keys=True, indent=2) + "\n")
        Path("monitor_date_response.json").write_text(json.dumps(response_progress, sort_keys=True, indent=2) + "\n")
        Path("monitor_desktop_probe.json").write_text(json.dumps(desktop_state, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
        Path("monitor_date_evidence.json").write_text(json.dumps(date_evidence,ensure_ascii=False,sort_keys=True,indent=2)+"\n")
        git("add", *FILES)
        if newest and report and report.startswith(f"<!-- scan {health_run['timestamp']} -->\n"):
            Path("monitor_coverage.md").write_text(report, encoding="utf-8")
            git("add", "monitor_coverage.md")
        if git("diff", "--cached", "--quiet", check=False).returncode:
            committed = git("commit", "-m", "Update monitor state [skip ci]", check=False)
            if committed.returncode:
                # A concurrent index update or an empty commit must not be
                # mistaken for a monitoring failure. Keep genuine errors visible.
                pending = git("diff", "--cached", "--quiet", check=False)
                if pending.returncode == 0:
                    print("No state changes remain to commit")
                    return
                print(f"Commit attempt {attempt} failed (exit {committed.returncode})")
                print("stdout:", committed.stdout.strip())
                print("stderr:", committed.stderr.strip())
                if attempt == 3:
                    raise RuntimeError("Unable to commit monitor state")
                time.sleep(attempt * 2)
                continue
            pushed = git("push", "origin", "HEAD:main", check=False)
            if pushed.returncode == 0:
                print("Monitor state saved successfully")
                return
            print(f"Push attempt {attempt} failed: {pushed.stderr.strip()}")
        else:
            print("State already up to date")
            return
        time.sleep(attempt * 2)
    raise RuntimeError("Unable to save monitor state after 3 attempts")

if __name__ == "__main__":
    main()
    require_complete_scan()
