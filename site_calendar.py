"""Public sports-center query dates in Japan local time."""
from calendar import monthrange
from datetime import date, datetime, time, timedelta, timezone

JST = timezone(timedelta(hours=9))
RELEASE_DAY = 16
RELEASE_TIME = time(8)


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
    today = jst_moment(now).date()
    days = [day for day in query_days(now) if day.month in months]
    near = [day for day in days if (day - today).days < 30]
    later = sorted(days[len(near):], key=lambda day: (
        attempts.get(day.isoformat(), 0), day.isoformat() not in failed, day))
    # The oldest half goes first, even if a scheduled run was missed.
    # Round up so an odd-sized tail is covered within two completed scans.
    selected = near + later[:(len(later) + 1) // 2]
    # Prioritize failed dates within the selected coverage, without starving the rotation.
    return sorted(selected, key=lambda day: (day.isoformat() not in failed, (day-today).days >= 30, day))


def selftest():
    today = date(2026, 12, 7)
    failed = {"2026-12-14", "2027-01-20"}
    first = monitor_plan(today, {12, 1}, {}, failed)
    assert first[0] == date(2026, 12, 14)
    attempts = {d.isoformat(): 1 for d in first}
    second = monitor_plan(today, {12, 1}, attempts, failed)
    assert set(first + second) == set(query_days(today))
    assert not any(year_end_closed(d) for d in first + second)

    before = datetime(2026, 12, 16, 7, 59, tzinfo=JST)
    opening = before + timedelta(minutes=1)
    assert query_end(before) == date(2027, 1, 31)
    assert query_end(opening) == date(2027, 2, 28)
    assert query_end(opening.astimezone(timezone.utc)) == date(2027, 2, 28)
    assert all(d.month != 2 for d in monitor_plan(opening, {12, 1}, {}, set()))
    first = monitor_plan(opening, {12, 1, 2}, {}, set())
    second = monitor_plan(opening, {12, 1, 2}, {d.isoformat(): 1 for d in first}, set())
    assert set(first + second) == set(query_days(opening))
    print("OFFLINE MONITOR ROTATION AND MONTHLY RELEASE PASSED")


if __name__ == "__main__":
    selftest()
