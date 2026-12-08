"""
Kalshi esports longshot WATCHER
Checks open esports match markets on Kalshi every few minutes and notifies
you when a game is priced underdog < 10c vs favorite > 90c.

Notifications:
  - Always: printed in the terminal + a beep
  - Desktop pop-up: pip install plyer
  - Phone push: install the free "ntfy" app, subscribe to a topic name,
    and put that same name in NTFY_TOPIC below

Usage:
    pip install requests plyer
    python kalshi_esports_watch.py
Leave the terminal open; press Ctrl+C to stop.
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone

import requests

BASE = "https://api.elections.kalshi.com/trade-api/v2"

# ---- Settings you can tweak -------------------------------------------------
UNDERDOG_MAX = 11      # underdog price must be below this (cents)
FAVORITE_MIN = 89      # favorite price must be above this (cents)
POLL_MINUTES = 10      # how often to check
SKIP_NEAR_DECIDED = True  # skip games at 1-2c / 98-99c (usually already live
                          # and nearly over); set False to include them
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")  # set via environment variable

ESPORTS_KEYWORDS = [
    "league of legends", "lol", "counter-strike", "cs2", "csgo", "dota",
    "valorant", "call of duty", "overwatch", "rocket league",
    "rainbow six", "r6", "esports", "honor of kings", "mobile legends",
]
SKIP_LIVE_GAMES = True    # don't alert on games that have already started
GAME_HOURS_GUESS = 3      # used only if Kalshi gives no start time: assume
                          # the game starts this many hours before it's
                          # expected to resolve
SEEN_FILE = "kalshi_alerted.json"   # remembers games already alerted
# -----------------------------------------------------------------------------

session = requests.Session()


def get(path, params=None):
    for attempt in range(5):
        r = session.get(BASE + path, params=params, timeout=30)
        if r.status_code == 429:
            time.sleep(1.5 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"Rate-limited on {path}")


def cents(market, field):
    """Read a price in cents whether Kalshi sends cents or a dollar string."""
    if market.get(field) is not None:
        return float(market[field])
    if market.get(field + "_dollars") is not None:
        return float(market[field + "_dollars"]) * 100
    return None


def current_price(m):
    """Last traded price, or the bid/ask midpoint if nothing has traded."""
    last = cents(m, "last_price")
    if last:
        return last
    bid, ask = cents(m, "yes_bid"), cents(m, "yes_ask")
    if bid is not None and ask:
        return (bid + ask) / 2
    return None


def find_esports_series():
    series = get("/series").get("series", []) or []
    hits = [s for s in series
            if any(k in f"{s.get('title', '')} {s.get('ticker', '')}".lower()
                   for k in ESPORTS_KEYWORDS)]
    game = [s for s in hits if "GAME" in s.get("ticker", "").upper()]
    return game or hits


GAME_NAMES = [  # checked in order, most specific first
    ("valorant", "VALORANT"), ("overwatch", "OVERWATCH"),
    ("league of legends", "LEAGUE OF LEGENDS"), ("lol", "LEAGUE OF LEGENDS"),
    ("counter-strike", "CS2"), ("cs2", "CS2"), ("csgo", "CS2"),
    ("dota", "DOTA 2"), ("call of duty", "CALL OF DUTY"),
    ("rocket league", "ROCKET LEAGUE"), ("rainbow six", "RAINBOW SIX SIEGE"),
    ("r6", "RAINBOW SIX SIEGE"), ("honor of kings", "HONOR OF KINGS"),
    ("mobile legends", "MOBILE LEGENDS"),
]


def game_name(series):
    text = f"{series.get('title', '')} {series.get('ticker', '')}".lower()
    for key, label in GAME_NAMES:
        if key in text:
            return label
    return (series.get("title") or series.get("ticker", "ESPORTS")).upper()


def open_events(series_ticker):
    """Returns (events, {event_ticker: scheduled start time})."""
    events, starts, cursor = [], {}, None
    while True:
        params = {"series_ticker": series_ticker, "status": "open",
                  "with_nested_markets": "true", "with_milestones": "true",
                  "limit": 200}
        if cursor:
            params["cursor"] = cursor
        data = get("/events", params)
        events.extend(data.get("events", []) or [])
        for ms in data.get("milestones", []) or []:
            start = parse_ts(ms.get("start_date"))
            if start:
                for t in ms.get("related_event_tickers", []) or []:
                    starts[t] = start
        cursor = data.get("cursor")
        if not cursor:
            return events, starts
        time.sleep(0.2)


def parse_ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def game_start(event, starts):
    """Best guess at when the game starts (UTC), or None if unknown."""
    if event.get("event_ticker") in starts:
        return starts[event["event_ticker"]]
    for m in event.get("markets", []):
        t = parse_ts(m.get("occurrence_datetime"))
        if t:
            return t
    ends = [parse_ts(m.get("expected_expiration_time"))
            for m in event.get("markets", [])]
    ends = [e for e in ends if e]
    if ends:
        return min(ends) - timedelta(hours=GAME_HOURS_GUESS)
    return None


def notify(title, message):
    print(f"\a\n*** {title} ***\n{message}\n")
    try:
        from plyer import notification
        notification.notify(title=title, message=message, timeout=15)
    except Exception:
        pass
    if NTFY_TOPIC:
        try:
            requests.post(f"https://ntfy.sh/{NTFY_TOPIC}",
                          data=message.encode("utf-8"),
                          headers={"Title": title}, timeout=10)
        except Exception as e:
            print("ntfy failed:", e)


def load_seen():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE) as f:
            return set(json.load(f))
    return set()


def save_seen(seen):
    with open(SEEN_FILE, "w") as f:
        json.dump(sorted(seen), f)


def check_once(series, seen):
    found = 0
    for s in series:
        events, starts = open_events(s["ticker"])
        now = datetime.now(timezone.utc)
        for ev in events:
            key = ev.get("event_ticker")
            if key in seen:
                continue
            start = game_start(ev, starts)
            if SKIP_LIVE_GAMES and start and start <= now:
                continue  # game already underway
            # Only real team-vs-team matches: exactly two sides and a "vs" title.
            # This drops props like "Longest Game Length".
            markets = ev.get("markets", [])
            if len(markets) != 2 or " vs" not in ev.get("title", "").lower():
                continue
            sides = []
            for m in markets:
                p = current_price(m)
                if p is not None:
                    sides.append((m.get("yes_sub_title") or m["ticker"], p))
            if len(sides) < 2:
                continue
            dog = min(sides, key=lambda x: x[1])
            fav = max(sides, key=lambda x: x[1])
            if SKIP_NEAR_DECIDED and (dog[1] <= 2 or fav[1] >= 98):
                continue
            if dog[1] < UNDERDOG_MAX and fav[1] > FAVORITE_MIN:
                game = game_name(s)
                notify(f"{game} - Kalshi longshot",
                       f"{game}\n"
                       f"{ev.get('title', key)}\n"
                       f"Underdog: {dog[0]} @ {dog[1]:.0f}c\n"
                       f"Favorite: {fav[0]} @ {fav[1]:.0f}c"
                       + (f"\nStarts: {start.astimezone():%a %I:%M %p}" if start else ""))
                seen.add(key)
                found += 1
    save_seen(seen)
    return found


def main():
    series = find_esports_series()
    if not series:
        print("No esports series found on Kalshi.")
        return
    print("Watching:", ", ".join(s["ticker"] for s in series))
    seen = load_seen()
    while True:
        try:
            n = check_once(series, seen)
            print(f"[{datetime.now():%H:%M}] checked, {n} new alert(s). "
                  f"Next check in {POLL_MINUTES} min.")
        except Exception as e:
            print(f"[{datetime.now():%H:%M}] error: {e} (will retry)")
        time.sleep(POLL_MINUTES * 60)


if __name__ == "__main__":
    main()
