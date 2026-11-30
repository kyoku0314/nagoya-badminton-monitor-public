"""Safety-first booking worker. No live booking is possible until the verified site adapter is implemented."""
import datetime as dt
import json
import os
from pathlib import Path

JST = dt.timezone(dt.timedelta(hours=9))
CONFIG = Path(__file__).with_name("config.json")
MODES = {"OFF", "TEST", "AUTO"}

def load_config():
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    mode = os.getenv("BOOKING_MODE", config["mode"]).upper()
    if mode not in MODES:
        raise ValueError("Invalid BOOKING_MODE")
    config["mode"] = mode
    return config

def eligible(slot, config, today=None):
    today = today or dt.datetime.now(JST).date()
    date = dt.date.fromisoformat(slot["date"])
    if not (today <= date < today + dt.timedelta(days=config["days_ahead"])):
        return False
    if slot["area"] not in config["priority_areas"]:
        return False
    if date.weekday() >= 5:
        return True
    start, end = slot["time"].replace("–", "-").replace("〜", "-").split("-")
    return start <= config["weekday_start"] and end >= config["weekday_end"]

def main():
    config = load_config()
    print("Booking mode:", config["mode"])
    if config["mode"] == "OFF":
        print("BOOKING_DISABLED: no credentials used, no site accessed, no reservation submitted")
        return
    # Fail closed until the exact form actions, server response, and terms have been
    # verified in a controlled test. Merely enabling AUTO must never submit a booking.
    raise RuntimeError(
        "NOT_IMPLEMENTED: site-specific reservation adapter has not passed verification. "
        "No reservation was submitted."
    )

if __name__ == "__main__":
    main()
