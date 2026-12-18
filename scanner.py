"""
Call options data grabber for the phone page.

Reads the stock list from tickers.json, pulls call option prices (about 1 month
out to a little over 3 years) from Yahoo, and saves them to docs/results.json.
The phone page (docs/index.html) does all the picking and maths itself, so your
budget and targets can change without waiting for a new scan.

If Yahoo comes back empty for one stock, that stock's previous contracts are
kept and stamped with the time they were fetched. If every stock comes back
empty, the old file is left untouched and this still exits successfully.

GitHub runs this 3 times a day on weekdays (see .github/workflows/scan.yml).
You can also run it on your PC:  python scanner.py
"""

import copy
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
TICKERS_FILE = os.path.join(HERE, "tickers.json")
OUT_FILE = os.path.join(HERE, "docs", "results.json")

MIN_DAYS = 20        # ignore expiries sooner than this
MAX_DAYS = 1300      # equity LEAPS can be listed ~39 months out; 800 could drop the newest ones
MIN_STRIKE = 0.6     # keep strikes from 60% of the share price...
MAX_STRIKE = 3.0     # ...up to 300% of the share price

# Target update times, US Eastern (minutes after midnight): 9:45, 12:30 and 15:30.
# GitHub's timer often runs late or skips runs, so it is triggered every 15 minutes
# and this check decides if an update is due: a scheduled run only does the scan if
# the latest target time has passed and the saved results are older than that time.
# Full-day US market holidays are skipped. On early-close days the 1:00pm close
# drops any later slot, so the 3:30pm run does not happen. 9:45 and 12:30 still do.
ET_SLOTS = [9 * 60 + 45, 12 * 60 + 30, 15 * 60 + 30]
LAST_RUN_MINUTE = 16 * 60 + 30   # no scheduled scans after 4:30pm Eastern
EARLY_CLOSE_MINUTE = 13 * 60     # 1:00pm Eastern, the usual short-day close


def nth_weekday(year, month, weekday, n):
    """weekday: Monday is 0. n is 1-based, so 3 is the third one that month."""
    first = date(year, month, 1)
    shift = (weekday - first.weekday()) % 7
    return first + timedelta(days=shift + (n - 1) * 7)


def last_weekday(year, month, weekday):
    if month == 12:
        cursor = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        cursor = date(year, month + 1, 1) - timedelta(days=1)
    return cursor - timedelta(days=(cursor.weekday() - weekday) % 7)


def easter_sunday(year):
    """Gregorian Easter. Good Friday is two days earlier."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def observed_holiday(day):
    """A Saturday holiday is taken on Friday, a Sunday holiday on Monday."""
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def market_holidays(year):
    """Full-day NYSE closures. New Year's Day is not taken when it falls on a Saturday."""
    closed = set()
    new_year = date(year, 1, 1)
    if new_year.weekday() != 5:
        closed.add(observed_holiday(new_year))
    closed.add(nth_weekday(year, 1, 0, 3))          # Martin Luther King Jr. Day
    closed.add(nth_weekday(year, 2, 0, 3))          # Washington's Birthday
    closed.add(easter_sunday(year) - timedelta(days=2))  # Good Friday
    closed.add(last_weekday(year, 5, 0))            # Memorial Day
    closed.add(observed_holiday(date(year, 6, 19)))  # Juneteenth
    closed.add(observed_holiday(date(year, 7, 4)))   # Independence Day
    closed.add(nth_weekday(year, 9, 0, 1))          # Labor Day
    closed.add(nth_weekday(year, 11, 3, 4))         # Thanksgiving
    closed.add(observed_holiday(date(year, 12, 25)))  # Christmas
    return closed


def is_market_holiday(day):
    return day in market_holidays(day.year)


def is_early_close(day):
    """1:00pm Eastern: the Friday after Thanksgiving, Christmas Eve, and July 3
    when that day is a normal weekday and not already a full-day holiday."""
    if day.weekday() >= 5 or is_market_holiday(day):
        return False
    thanksgiving = nth_weekday(day.year, 11, 3, 4)
    if day == thanksgiving + timedelta(days=1):
        return True
    if day == date(day.year, 12, 24):
        return True
    if day == date(day.year, 7, 3) and date(day.year, 7, 4).weekday() < 5:
        return True
    return False


def slots_for(day):
    """Update times still worth running. Empty on weekends and full holidays."""
    if day.weekday() >= 5 or is_market_holiday(day):
        return []
    if is_early_close(day):
        return [m for m in ET_SLOTS if m <= EARLY_CLOSE_MINUTE]
    return list(ET_SLOTS)


def update_due(now_et, last_update_utc):
    """now_et: aware datetime in New York. last_update_utc: aware datetime or None."""
    slots = slots_for(now_et.date())
    if not slots:
        return False
    mins = now_et.hour * 60 + now_et.minute
    passed = [m for m in slots if m <= mins]
    if not passed or mins > LAST_RUN_MINUTE:
        return False
    slot_m = passed[-1]
    slot = now_et.replace(hour=slot_m // 60, minute=slot_m % 60, second=0, microsecond=0)
    return last_update_utc is None or last_update_utc < slot


def due_now():
    """True when a scheduled run should scan.

    Skips weekends, full-day US market holidays, and any slot after an early
    close. On a short day the 9:45 and 12:30 updates still run.
    """
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("America/New_York"))
    last = None
    try:
        with open(OUT_FILE, encoding="utf-8") as f:
            last = datetime.fromisoformat(json.load(f)["updated_utc"])
    except Exception:
        pass
    due = update_due(now, last)
    if not due and now.weekday() < 5 and is_market_holiday(now.date()):
        print("US market holiday - not scanning.")
    elif not due and is_early_close(now.date()) and now.hour * 60 + now.minute > EARLY_CLOSE_MINUTE:
        print("Early close today - the 3:30pm update is skipped.")
    return due


def num(value, default=0.0):
    try:
        import pandas as pd
        if value is None or pd.isna(value):
            return default
        return float(value)
    except Exception:
        return default


def get_spot(tk):
    try:
        return float(tk.fast_info["last_price"])
    except Exception:
        hist = tk.history(period="5d")
        return float(hist["Close"].iloc[-1])


def scan_ticker(yf, symbol):
    tk = yf.Ticker(symbol)
    spot = get_spot(tk)
    today = date.today()
    expiries = []

    for exp in tk.options:
        days = (datetime.strptime(exp, "%Y-%m-%d").date() - today).days
        if days < MIN_DAYS or days > MAX_DAYS:
            continue
        calls = tk.option_chain(exp).calls
        rows = []
        for _, c in calls.iterrows():
            strike = float(c["strike"])
            if strike < spot * MIN_STRIKE or strike > spot * MAX_STRIKE:
                continue
            bid = num(c.get("bid"))
            ask = num(c.get("ask"))
            last = num(c.get("lastPrice"))
            if ask <= 0 and last <= 0:
                continue
            # [strike, bid, ask, last, implied volatility, volume, open interest]
            rows.append([
                round(strike, 2), round(bid, 2), round(ask, 2), round(last, 2),
                round(num(c.get("impliedVolatility")), 3),
                int(num(c.get("volume"))), int(num(c.get("openInterest"))),
            ])
        if rows:
            expiries.append({"date": exp, "days": days, "calls": rows})
        time.sleep(0.3)

    return {"ticker": symbol, "spot": round(spot, 2), "expiries": expiries, "error": None}


def load_saved(path):
    """The last results file, or None if it is missing or unreadable."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if isinstance(data, dict) and isinstance(data.get("tickers"), list):
        return data
    return None


def has_contracts(ticker):
    for expiry in ticker.get("expiries") or []:
        if expiry.get("calls"):
            return True
    return False


def keep_previous_where_empty(fresh, previous, as_of):
    """Use the new scan, but put back the previous contracts when a ticker came back empty.

    Returns (tickers, any_fresh). any_fresh is False when nothing new arrived,
    in which case the caller leaves the old file alone.
    """
    prev_by = {}
    prev_stamp = previous.get("updated_utc") if previous else None
    for old in (previous or {}).get("tickers") or []:
        symbol = str(old.get("ticker") or "").strip().upper()
        if symbol:
            prev_by[symbol] = old

    merged = []
    any_fresh = False
    for ticker in fresh:
        symbol = str(ticker.get("ticker") or "").strip().upper()
        if has_contracts(ticker):
            ticker["as_of_utc"] = as_of
            merged.append(ticker)
            any_fresh = True
            continue
        old = prev_by.get(symbol)
        if old and has_contracts(old) and old.get("spot"):
            kept = copy.deepcopy(old)
            kept["name"] = ticker.get("name") or kept.get("name") or symbol
            kept["error"] = None
            if not kept.get("as_of_utc"):
                kept["as_of_utc"] = prev_stamp
            merged.append(kept)
            print(f"  {symbol}: no new prices, keeping the contracts from {kept.get('as_of_utc')}")
            continue
        merged.append(ticker)
    return merged, any_fresh


def build_payload(fresh, previous, as_of):
    """The file to save, or None when there is nothing new and the old file should stay."""
    tickers, any_fresh = keep_previous_where_empty(fresh, previous, as_of)
    if not any_fresh:
        return None
    return {
        "updated_utc": as_of,
        "fields": ["strike", "bid", "ask", "last", "iv", "volume", "open_interest"],
        "tickers": tickers,
    }


def main():
    is_scheduled = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    if is_scheduled and not due_now():
        print("No update due right now - skipping.")
        return 0

    import yfinance as yf

    with open(TICKERS_FILE, encoding="utf-8") as f:
        stocks = json.load(f)

    tickers = []
    for s in stocks:
        symbol = s["symbol"].strip().upper()
        print(f"Scanning {symbol} ...")
        try:
            result = scan_ticker(yf, symbol)
        except Exception as e:  # keep going if one stock fails
            print(f"  Failed: {e}")
            result = {"ticker": symbol, "spot": None, "expiries": [], "error": str(e)[:200]}
        result["name"] = s.get("name", symbol)
        n = sum(len(x["calls"]) for x in result["expiries"])
        print(f"  {len(result['expiries'])} expiries, {n} calls")
        tickers.append(result)
        time.sleep(1)

    as_of = datetime.now(timezone.utc).isoformat(timespec="seconds")
    payload = build_payload(tickers, load_saved(OUT_FILE), as_of)
    if payload is None:
        print("Nothing came back for any stock - keeping the old results.")
        return 0

    os.makedirs(os.path.dirname(OUT_FILE), exist_ok=True)
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, separators=(",", ":"))
    print(f"Saved {OUT_FILE} ({os.path.getsize(OUT_FILE) // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
