"""What Kalshi and Polymarket are promoting on their own front pages right now."""

import json
import re
from datetime import datetime, timezone

import requests

GAMMA = "https://gamma-api.polymarket.com"
KALSHI_TRENDING = "https://api.elections.kalshi.com/v1/search/series?order_by=trending&page_size=20"
UA = {"User-Agent": "Mozilla/5.0 (compatible; newsletter-bot)"}
# Short-window price tickers are promoted heavily but are not stories
NOISE = re.compile(r"up or down|price (today|tomorrow)|\bperp\b|\b\d+ ?min\b", re.I)
SPORTS = re.compile(r"\b(sports?|nba|nfl|mlb|nhl|ncaa\w*|soccer|football|basketball|tennis|golf|ufc|esports)\b|\bvs\.? ", re.I)


def _get(url: str):
    r = requests.get(url, headers=UA, timeout=20)
    r.raise_for_status()
    return r


def _money(v: float) -> str:
    return f"${v / 1e6:.1f}M" if v >= 1e6 else f"${v / 1e3:.0f}K"


def _item(source, question, prob, change, volume, volume_24h, end_iso, url, slug, topic, place):
    end = (end_iso or "")[:10]
    # A date written in the question beats the exchange's end date, which is often stale
    stated = re.search(r"\b(?:by|through|before) ([A-Z][a-z]+ \d{1,2}, \d{4})", question)
    if stated:
        try:
            end = end_iso = datetime.strptime(stated.group(1), "%B %d, %Y").strftime("%Y-%m-%d")
        except ValueError:
            pass
    try:
        when = datetime.strptime(end, "%Y-%m-%d")
        this_year = datetime.now(timezone.utc).year
        end_label = when.strftime("%b %-d" if when.year == this_year else "%b %-d, %Y")
    except ValueError:
        end_label = ""
    change = round(change, 1)
    return {
        "source": source, "question": question, "prob": round(prob, 1), "change_pts": change,
        "direction": "up" if change > 0 else "down" if change < 0 else "flat",
        "volume": volume, "volume_fmt": _money(volume), "volume_24h": volume_24h,
        "end_date": end_label, "end_date_raw": end_iso or "", "url": url, "slug": slug,
        "liquidity": 0, "category": topic, "display_category": topic or "World",
        "tags": [], "tag_slugs": [], "featured": True,
        "is_sports": bool(SPORTS.search(f"{topic} {question}")),
        "spotlight": [place],
    }


def _poly_event(event: dict, place: str):
    """Represent an event by its most traded market that is still undecided."""
    live = []
    for m in event.get("markets", []):
        try:
            prob = float(json.loads(m["outcomePrices"])[0]) * 100
        except (KeyError, ValueError, TypeError):
            continue
        change = (m.get("oneDayPriceChange") or 0) * 100
        # Near-certain counts only if it just got there
        if not m.get("closed") and (3 <= prob <= 97 or (abs(change) >= 30 and 0.5 < prob < 99.5)):
            live.append((m, prob, change))
    if not live:
        return None
    movers = [x for x in live if abs(x[2]) >= 5]
    m, prob, change = max(movers or live, key=lambda x: x[0].get("volume24hr") or 0)
    tags = [t.get("label", "") for t in event.get("tags", [])]
    topic = next((t for t in tags if SPORTS.search(t)), tags[0] if tags else "")
    return _item("Polymarket", m["question"], prob, change,
                 float(event.get("volume") or 0), float(event.get("volume24hr") or 0),
                 m.get("endDate"), f"https://polymarket.com/event/{event['slug']}",
                 m.get("slug", event["slug"]), topic, place)


def _events(slugs: list, place: str) -> list:
    out = []
    for slug in slugs:
        found = _get(f"{GAMMA}/events?slug={slug}").json()
        if found:
            out.append(_poly_event(found[0], place))
    return out


def poly_carousel() -> list:
    page = _get("https://polymarket.com/").text
    top = page[:page.find("All markets")] if "All markets" in page else page[:len(page) // 2]
    slugs = list(dict.fromkeys(re.findall(r'href="/event/([a-z0-9-]+)', top)))
    return _events(slugs[:12], "Polymarket homepage")


def poly_breaking() -> list:
    rows = _get("https://polymarket.com/api/biggest-movers").json()["markets"][:8]
    slugs = [r["events"][0]["slug"] for r in rows if r.get("events")]
    return _events(list(dict.fromkeys(slugs)), "Polymarket breaking news")


def poly_featured() -> list:
    events = _get(f"{GAMMA}/events?featured=true&closed=false&order=volume24hr&ascending=false&limit=12").json()
    return [_poly_event(e, "Polymarket featured") for e in events]


def poly_surging() -> list:
    """Huge same-day swings on heavy money, whether or not anyone is promoting them."""
    events = _get(f"{GAMMA}/events?closed=false&order=volume24hr&ascending=false&limit=40").json()
    out = [_poly_event(e, "Polymarket surging") for e in events
           if (e.get("volume24hr") or 0) >= 1e6]
    return [i for i in out if i and abs(i["change_pts"]) >= 30]


def kalshi_trending() -> list:
    out = []
    for e in _get(KALSHI_TRENDING).json()["current_page"]:
        live = [m for m in e.get("markets", []) if 3 <= (m.get("last_price") or 0) <= 97]
        if not live:
            continue
        m = max(live, key=lambda m: m.get("volume") or 0)
        title, side = e.get("event_title", ""), m.get("yes_subtitle", "")
        if re.search(r" vs\.? ", title):
            question = f"Will {side} win? ({title})"
        elif e.get("total_market_count", 1) > 1 and side:
            question = f"{title.rstrip('?')}: {side}?"
        else:
            question = title
        out.append(_item("Kalshi", question, m["last_price"], m.get("price_delta") or 0,
                         float(e.get("total_volume") or 0), float(e.get("recent_volume") or 0),
                         m.get("expected_expiration_ts") or m.get("close_ts"),
                         f"https://kalshi.com/markets/{e['series_ticker'].lower()}",
                         m.get("ticker", ""), (e.get("product_metadata_derived") or {}).get("competition") or e.get("category", ""),
                         "Kalshi trending"))
    return out


def fetch_spotlight() -> list:
    """All promoted markets, merged by URL. A feed that fails is skipped, not fatal."""
    merged = {}
    for feed in (poly_carousel, kalshi_trending, poly_breaking, poly_featured, poly_surging):
        try:
            items = [i for i in feed() if i and not NOISE.search(i["question"])]
        except Exception as e:
            print(f"  [WARN] Spotlight {feed.__name__} failed: {e}")
            continue
        print(f"  Spotlight {feed.__name__}: {len(items)} markets")
        for i in items:
            seen = merged.get(i["url"])
            if seen:
                seen["spotlight"] += [p for p in i["spotlight"] if p not in seen["spotlight"]]
            else:
                merged[i["url"]] = i
    return list(merged.values())
