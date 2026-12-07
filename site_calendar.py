"""Public sports-center query dates in Japan local time."""
from calendar import monthrange
from datetime import date, timedelta


def year_end_closed(day):
    # Nagoya Sporec guidebook: annual system suspension, both endpoints included.
    return (day.month == 12 and day.day >= 29) or (day.month == 1 and day.day <= 3)


def query_days(today, lead=0):
    month = today.month % 12 + 1
    year = today.year + (today.month == 12)
    end = date(year, month, monthrange(year, month)[1])
    days = (today + timedelta(days=i) for i in range(lead, (end - today).days + 1))
    return [day for day in days if not year_end_closed(day)]


def monitor_plan(today, months, attempts, failed):
    days = [day for day in query_days(today) if day.month in months]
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
    print("OFFLINE MONITOR ROTATION PASSED")


if __name__ == "__main__":
    selftest()
