#!/usr/bin/env python3
"""Persist monitor state without overwriting concurrent repository changes."""
import json
import subprocess
import time
from pathlib import Path

FILES = ("seen.json", "failed_dates.json", "monitor_date_progress.json", "monitor_date_success.json", "monitor_date_response.json", "monitor_desktop_probe.json", "monitor_date_evidence.json", "monitor_channel_health.json")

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


def main():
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
