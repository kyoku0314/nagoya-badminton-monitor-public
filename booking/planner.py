"""Pure planning only; no network or booking submission.
Inputs must be normalized and verified against the official site.
venue_id identifies the sports center, court_id an independent bookable unit.
"""
from collections import defaultdict

def plan(candidates, existing, official_limit, config, *, history_verified=False):
    if config.get("mode") == "OFF":
        return []
    if not history_verified or type(official_limit) is not int or official_limit < 1:
        return []
    cap = min(4, config.get("max_courts_per_session", 4), official_limit)
    def key(s):
        return (s["date"], s["time"])
    def identity(s):
        return (s["date"], s["time"], s["venue_id"], s["court_id"])
    occupied = defaultdict(list)
    seen = set()
    for s in existing:
        if identity(s) not in seen:
            occupied[key(s)].append(s)
            seen.add(identity(s))
    groups = defaultdict(list)
    for s in candidates:
        if not s.get("venue_id") or not s.get("court_id"):
            continue
        groups[key(s)].append(s)
    selected = []
    for session, slots in sorted(groups.items()):
        current = occupied[session]
        venues = {s["venue_id"] for s in current}
        if len(venues) > 1:
            continue
        by_venue = defaultdict(dict)
        for s in slots:
            if identity(s) not in seen and (not venues or s["venue_id"] in venues):
                by_venue[s["venue_id"]][identity(s)] = s
        if not by_venue:
            continue
        venue = sorted(by_venue, key=lambda v: (-len(by_venue[v]), v))[0]
        room = max(0, cap - len(current))
        selected.extend(list(by_venue[venue].values())[:room])
    return selected[:config.get("max_bookings_per_run", 4)]
