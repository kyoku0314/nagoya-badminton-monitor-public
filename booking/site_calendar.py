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
    return near + later[:(len(later) + 1) // 2]
