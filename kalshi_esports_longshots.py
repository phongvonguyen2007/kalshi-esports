"""
Kalshi esports longshot finder
Finds the most recent settled esports match markets on Kalshi where the
opening price was lopsided (underdog < 10c, favorite > 90c) and prints
who actually won.

"Opening price" = price of the first trade in each team's market.
Read-only, public endpoints -- no API key needed.

Usage:
    pip install requests
    python kalshi_esports_longshots.py
"""

import time
from datetime import datetime, timezone

import requests

BASE = "https://api.elections.kalshi.com/trade-api/v2"

# ---- Settings you can tweak -------------------------------------------------
UNDERDOG_MIN = 3       # underdog opening price range, in cents (inclusive):
UNDERDOG_MAX = 11      #   3c to 11c
FAVORITE_MIN = 89      # favorite opening price range, in cents (inclusive):
FAVORITE_MAX = 97      #   89c to 97c
HOW_MANY = 20          # how many qualifying games to report
MAX_EVENT_PAGES = 5    # pages of settled events to pull per series (200 each)
ESPORTS_KEYWORDS = [
    "league of legends", "lol", "counter-strike", "cs2", "csgo", "dota",
    "valorant", "call of duty", "overwatch", "rocket league",
    "rainbow six", "r6", "esports", "honor of kings", "mobile legends",
]
# -----------------------------------------------------------------------------

session = requests.Session()


def get(path, params=None):
    """GET with simple retry on rate limits."""
    for attempt in range(5):
        r = session.get(BASE + path, params=params, timeout=30)
        if r.status_code == 429:
            time.sleep(1.5 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"Rate-limited too many times on {path}")


def parse_ts(s):
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def trade_price_cents(trade):
    """Kalshi has used both cents ints and dollar strings; handle either."""
    if trade.get("yes_price") is not None:
        return float(trade["yes_price"])
    if trade.get("yes_price_dollars") is not None:
        return float(trade["yes_price_dollars"]) * 100
    if trade.get("price") is not None:
        p = float(trade["price"])
        return p * 100 if p <= 1 else p
    return None


def find_esports_series():
    data = get("/series")
    series = data.get("series", []) or []
    hits = []
    for s in series:
        text = f"{s.get('title', '')} {s.get('ticker', '')}".lower()
        if any(k in text for k in ESPORTS_KEYWORDS):
            hits.append(s)
    # Prefer single-match winner series (tickers usually end in GAME)
    game_series = [s for s in hits if "GAME" in s.get("ticker", "").upper()]
    return game_series or hits


def settled_events(series_ticker):
    events, cursor = [], None
    for _ in range(MAX_EVENT_PAGES):
        params = {"series_ticker": series_ticker, "status": "settled",
                  "with_nested_markets": "true", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        data = get("/events", params)
        events.extend(data.get("events", []) or [])
        cursor = data.get("cursor")
        if not cursor:
            break
        time.sleep(0.2)
    return events


def all_trades(ticker, path):
    trades, cursor = [], None
    while True:
        params = {"ticker": ticker, "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        try:
            data = get(path, params)
        except requests.HTTPError:
            return trades
        trades.extend(data.get("trades", []) or [])
        cursor = data.get("cursor")
        if not cursor:
            return trades
        time.sleep(0.2)


def opening_price(ticker):
    """Price of the earliest trade; falls back to the historical endpoint."""
    trades = all_trades(ticker, "/markets/trades")
    if not trades:
        trades = all_trades(ticker, "/historical/trades")
    if not trades:
        return None
    first = min(trades, key=lambda t: t.get("created_time", ""))
    return trade_price_cents(first)


def event_end(event):
    times = [parse_ts(m.get("close_time")) for m in event.get("markets", [])]
    times = [t for t in times if t]
    return max(times) if times else datetime.min.replace(tzinfo=timezone.utc)


def main():
    series = find_esports_series()
    if not series:
        print("No esports series found. Print get('/series') and check titles.")
        return
    print("Esports series found:", ", ".join(s["ticker"] for s in series))

    events = []
    for s in series:
        events.extend(settled_events(s["ticker"]))
    events.sort(key=event_end, reverse=True)
    print(f"Scanning {len(events)} settled matches, newest first...\n")

    results = []
    for ev in events:
        markets = [m for m in ev.get("markets", []) if m.get("result") in ("yes", "no")]
        if len(markets) < 2:
            continue

        sides = []
        for m in markets:
            p = opening_price(m["ticker"])
            sides.append({"team": m.get("yes_sub_title") or m["ticker"],
                          "open": p, "won": m.get("result") == "yes"})

        # If only one side ever traded, infer the other from it
        priced = [s for s in sides if s["open"] is not None]
        if not priced:
            continue
        if len(sides) == 2 and len(priced) == 1:
            other = sides[0] if sides[1] is priced[0] else sides[1]
            other["open"] = 100 - priced[0]["open"]

        sides = [s for s in sides if s["open"] is not None]
        dog = min(sides, key=lambda s: s["open"])
        fav = max(sides, key=lambda s: s["open"])
        if (UNDERDOG_MIN <= dog["open"] <= UNDERDOG_MAX
                and FAVORITE_MIN <= fav["open"] <= FAVORITE_MAX):
            winner = next((s["team"] for s in sides if s["won"]), "?")
            results.append({
                "date": event_end(ev).strftime("%Y-%m-%d"),
                "match": ev.get("title", ev.get("event_ticker")),
                "dog": f"{dog['team']} ({dog['open']:.0f}c)",
                "fav": f"{fav['team']} ({fav['open']:.0f}c)",
                "winner": winner,
                "upset": "YES" if dog["won"] else "no",
            })
            print(f"  found {len(results)}/{HOW_MANY}: {ev.get('title')}")
            if len(results) >= HOW_MANY:
                break

    print("\n" + "=" * 100)
    print(f"{'Date':<11}{'Match':<38}{'Underdog (open)':<24}{'Favorite (open)':<24}{'Upset'}")
    print("-" * 100)
    for r in results:
        print(f"{r['date']:<11}{r['match'][:37]:<38}{r['dog'][:23]:<24}{r['fav'][:23]:<24}{r['upset']}")
    print("-" * 100)
    upsets = sum(r["upset"] == "YES" for r in results)
    print(f"{upsets} of {len(results)} underdogs won.")


if __name__ == "__main__":
    main()
