"""Public sports-center query dates in Japan local time."""
from calendar import monthrange
from datetime import date, datetime, time, timedelta, timezone

JST = timezone(timedelta(hours=9))
RELEASE_DAY = 16
RELEASE_TIME = time(8)



# Official city notices under /kankou/sports/1017437/1017446/<id>.html.
# Apply to play dates and exact venues, never to the citywide search.
NAKA_DATES = ((date(2027,1,29),date(2027,2,5)),
              (date(2027,2,10),date(2027,2,10)),
              (date(2027,2,12),date(2027,2,12)))
VENUE_CLOSURES = {
    "緑SC第1競技場": ((date(2026,12,15),date(2027,3,31)),),  # 1055322
    "千種SC第1競技場": ((date(2027,1,4),date(2027,2,28)),),  # 1056064
    "中SC第1競技場": NAKA_DATES,  # 1054704
    "中SC第2競技場": NAKA_DATES,
}


def venue_closed(venue, day):
    return any(first <= day <= last for first,last in VENUE_CLOSURES.get(venue,()))


def year_end_closed(day):
    # Nagoya Sporec guidebook: annual system suspension, both endpoints included.
    return (day.month == 12 and day.day >= 29) or (day.month == 1 and day.day <= 3)


def jst_moment(value):
    """Use Japan local time; date-only callers conservatively mean midnight."""
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise ValueError("Query calendar requires a timezone-aware datetime")
        return value.astimezone(JST)
    return datetime.combine(value, time.min, tzinfo=JST)


def query_end(now):
    """Next month until the 16th at 08:00 JST, then the month after next."""
    now = jst_moment(now)
    released = now.day > RELEASE_DAY or (now.day == RELEASE_DAY and now.time() >= RELEASE_TIME)
    offset = 2 if released else 1
    year, month0 = divmod(now.year * 12 + now.month - 1 + offset, 12)
    month = month0 + 1
    return date(year, month, monthrange(year, month)[1])


def query_days(now, lead=0):
    today = jst_moment(now).date()
    end = query_end(now)
    days = (today + timedelta(days=i) for i in range(lead, (end - today).days + 1))
    return [day for day in days if not year_end_closed(day)]


def monitor_plan(now, months, attempts, failed):
    """Every run selects every policy-eligible date offered by the website."""
    today = jst_moment(now).date()
    days = [day for day in query_days(now) if day.month in months]
    # Older / unattempted dates first so an interrupted run does not starve
    # the far end. Failed dates win ties; no date is omitted for freshness.
    return sorted(days, key=lambda d: (
        attempts.get(d.isoformat(), 0), d.isoformat() not in failed,
        (d-today).days >= 30, d))


def release_dates(now):
    """Latest policy-opened month's full date set (including year rollover)."""
    end = query_end(now)
    return [d for d in query_days(now) if (d.year, d.month) == (end.year, end.month)]


def release_stamp(now):
    moment = jst_moment(now)
    start = moment.replace(day=RELEASE_DAY, hour=8, minute=0, second=0, microsecond=0)
    if moment < start:
        start = (start.replace(day=1) - timedelta(days=1)).replace(day=RELEASE_DAY)
    return int(start.timestamp())


def coverage_plan(now, months, attempts, successes, failed):
    """Full range every run; first pass of a newly opened month goes first.

    All remaining dates are ordered oldest attempt first to resume budget-
    deferred dates on the next run. No 30-day cut or alternating far tail.
    """
    today = jst_moment(now).date()
    days = [d for d in query_days(now) if d.month in months]
    newest = set(release_dates(now)) & set(days)
    opened = release_stamp(now)
    first_pass = {d for d in newest if attempts.get(d.isoformat(), 0) < opened}
    def order(d):
        k = d.isoformat()
        return (0 if d in first_pass else 1, attempts.get(k, 0),
                k not in failed, (d-today).days >= 30, successes.get(k, 0), d)
    return sorted(days, key=order)


def monthly_run_stats(days, attempted, responded, verified):
    """This run only: count unique planned dates by month and outcome."""
    result = {}
    for day in set(days):
        row = result.setdefault(day.strftime("%Y-%m"), {"planned": 0, "attempted": 0,
                                "responded": 0, "confirmed": 0})
        key = day.isoformat()
        row["planned"] += 1
        row["attempted"] += key in attempted
        row["responded"] += key in responded
        row["confirmed"] += key in verified
    return dict(sorted(result.items()))


def coverage_stats(now, months, successes):
    today = jst_moment(now).date()
    stamp = jst_moment(now).timestamp()
    days = [d for d in query_days(now) if d.month in months]
    near = [d for d in days if (d-today).days < 30]
    far = [d for d in days if (d-today).days >= 30]
    newest = release_dates(now)
    def fresh(ds, seconds):
        return sum(0 <= stamp-successes.get(d.isoformat(), 0) <= seconds for d in ds)
    return {
        "near": (fresh(near, 900), len(near)),
        "far": (fresh(far, 900), len(far)),
        "full": (fresh(days, 900), len(days)),
        "new": (sum(release_stamp(now) <= successes.get(d.isoformat(), 0) <= stamp
                    for d in newest), len(newest)),
        "offered": bool(newest and newest[0].month in months),
    }


def selftest():
    today = date(2026, 12, 7)
    failed = {"2026-12-14", "2027-01-20"}
    first = monitor_plan(today, {12, 1}, {}, failed)
    assert first[0] == date(2026, 12, 14)
    attempts = {d.isoformat(): 1 for d in first}
    second = monitor_plan(today, {12, 1}, attempts, failed)
    assert set(first) == set(second) == set(query_days(today))
    assert not any(year_end_closed(d) for d in first + second)

    before = datetime(2026, 12, 16, 7, 59, tzinfo=JST)
    opening = before + timedelta(minutes=1)
    assert query_end(before) == date(2027, 1, 31)
    assert query_end(opening) == date(2027, 2, 28)
    assert query_end(opening.astimezone(timezone.utc)) == date(2027, 2, 28)
    assert all(d.month != 2 for d in monitor_plan(opening, {12, 1}, {}, set()))
    first = monitor_plan(opening, {12, 1, 2}, {}, set())
    second = monitor_plan(opening, {12, 1, 2}, {d.isoformat(): 1 for d in first}, set())
    assert set(first) == set(second) == set(query_days(opening))
    assert len(first) == len(second) == 69
    print("OFFLINE FULL-RANGE MONITOR AND MONTHLY RELEASE PASSED")


if __name__ == "__main__":
    selftest()


# Official Cabinet Office published holidays, including statutory substitute days.
# https://www8.cao.go.jp/chosei/shukujitsu/gaiyou.html
HOLIDAYS = {
    2026: "01-01 01-12 02-11 02-23 03-20 04-29 05-03 05-04 05-05 05-06 07-20 08-11 09-21 09-22 09-23 10-12 11-03 11-23",
    2027: "01-01 01-11 02-11 02-23 03-21 03-22 04-29 05-03 05-04 05-05 07-19 08-11 09-20 09-23 10-11 11-03 11-23",
}

def is_holiday(day):
    return day.strftime("%m-%d") in HOLIDAYS.get(day.year, "").split()

def all_day_monitor(day):
    # Conservative full-day scan for years not yet in the published snapshot.
    return day.weekday() >= 5 or day.year not in HOLIDAYS or is_holiday(day)

