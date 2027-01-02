#!/usr/bin/env python3
"""
The Prob — Market Data Fetcher
Pulls top movers from Polymarket and Kalshi, writes to data/markets.json
Runs hourly via GitHub Actions.
"""

import os
import json
from zoneinfo import ZoneInfo
from xml.etree import ElementTree
import math
import base64
import time
import re
import uuid
import difflib
import requests
from datetime import datetime, timezone, timedelta, date

# ── HOUSE STYLE ──────────────────────────────────────────────────────────────
# Rules for ALL generated copy on The Prob.
# When using Claude API for editorial copy, inject HOUSE_STYLE_PROMPT as system prompt.
#
#   1. NO EM DASHES (—). Use a comma, colon, or new sentence instead.
#      Em dashes are a dead giveaway for AI-generated text.
#   2. Short sentences. Max ~20 words per sentence.
#   3. No hedging ("perhaps", "might", "could potentially").
#   4. Numbers as numerals ($2.8M not "two-point-eight million").
#   5. Active voice only.
#
from quality_gate import clean_title, pick_leads, verify_pairs

HOUSE_STYLE_PROMPT = (
    "You write for The Prob, a prediction markets newsletter. "
    "The north star: help readers make money in prediction markets. "
    "Every piece of copy should deliver alpha, not just news. "
    "Ask yourself: what does this price move signal, is the market right, and what would a sharp bettor do? "
    "Voice: sharp, confident, dry wit, slightly irreverent. Like The Hustle meets a trading desk. "
    "Intelligent but not academic. Opinionated but not arrogant. "
    "NEVER use em dashes. Use a comma or start a new sentence instead. "
    "Short sentences. Active voice. Numbers as numerals ($2M, 47%). "
    "No hedging ('perhaps', 'might', 'could potentially'). No fluff. No filler. "
    "Undetectable as AI. Write like a sharp human who has real skin in the game. "
    "CRITICAL: Only state facts you are certain are true. Never invent specific competitors, "
    "dates, events, people, films, companies, or other named entities. If you are not certain "
    "a specific fact is true, leave it out entirely. Use the market data provided, not invented context. "
    "Never claim 'smart money' or 'sharp money' is doing anything."
)

# ── CONFIG ───────────────────────────────────────────────────────────────────
KALSHI_KEY_ID    = os.environ.get("KALSHI_KEY_ID", "")
KALSHI_PRIV_KEY  = os.environ.get("KALSHI_PRIVATE_KEY", "")
KALSHI_BASE      = "https://api.elections.kalshi.com/trade-api/v2"
GAMMA_BASE       = "https://gamma-api.polymarket.com"

MIN_VOLUME_USD         = 50_000
KALSHI_MIN_VOL         = 1_000      # Kalshi volumes are much lower than Polymarket
TOP_MOVERS_COUNT       = 6
HERO_MIN_VOLUME        = 250_000     # Lowered from $1M — don't block explosive movers on low total volume
HERO_MIN_24H_VOLUME    = 2_500       # Must have at least $2.5K trading activity TODAY to be hero-eligible.
                                     # Blocks markets that had a big move weeks ago but are now dead
                                     # (e.g. Anduril IPO: $286K total, $20 today — not a live story).
HERO_SPORTS_MIN_VOLUME      = 25_000_000  # Established sports events (NFL/NBA champions etc)
HERO_SPORTS_MIN_VOLUME_24H  =    500_000  # OR: only genuinely major events — NBA Finals/World Cup level.
                                           # Raised from $50K: obscure matches (tennis, intl soccer)
                                           # were qualifying via this shortcut ahead of NBA/BTC/politics.

# Hero hold: don't replace the current hero unless it has held for this many hours
# OR the challenger beats it by HERO_HOLD_SCORE_MARGIN pts. Prevents a good NBA Finals
# story from getting knocked off by a tennis match just because it moved more at 2pm.
HERO_HOLD_HOURS        = 6
HERO_HOLD_SCORE_MARGIN = 20   # challenger must beat current hero by this much to unseat it early

# Minimum 24h volume to be worth showing — filters MrBeast/micro view-count markets
MIN_INTERESTING_VOLUME = 100_000

# Hero staleness gate: market must have moved at least this many points in 24h
# to be eligible as hero. Prevents the same stale market from winning every day.
HERO_MIN_CHANGE_PTS = 3.0

# Volume-qualified staleness override: if a market has this much 24h volume,
# it only needs HERO_VOLUME_MIN_CHANGE to qualify as hero. Captures markets
# like Iran/Hormuz ($1.8M 24h) where money is clearly rushing in even if the
# price is holding steady — that IS a buzzy market worth featuring.
HERO_VOLUME_GATE           = 500_000  # $500K 24h volume qualifies for relaxed gate
HERO_VOLUME_MIN_CHANGE     = 1.0      # only needs 1pt move if high-volume
HERO_SPORTS_VOLUME_GATE    = 500_000  # sports markets trading $500K+ today get tournament bonus

# Hero repeat penalty: applied per day a topic has appeared in hero_history.
# Cumulative scaling forces genuine variety — a topic that won yesterday takes
# a -40pt hit; one that won 2 days ago takes -70pts (effectively a hard block).
# Extended to 7-day window (was 3) after Ubisoft appeared 4/6 days: the 3-day
# penalty expired too quickly, letting the same stale topic cycle back in.
# After day 3 the penalty is 100pts — a near-absolute block for the rest of the week.
HERO_REPEAT_PENALTY_PER_DAY = [40.0, 70.0, 90.0, 100.0, 100.0, 100.0, 100.0]  # 7-day block

# Question substrings that identify low-quality micro-markets to exclude entirely
JUNK_MARKET_PATTERNS = [
    "million views",
    "million subscribers",
    "mrbeast",                        # Catches "MrBeast's", "mrbeast", etc after lowercasing
    "price of bitcoin be between",    # Micro price-band markets
    "price of bitcoin be above",
    "price of bitcoin be below",
    "price of eth be between",
    "price of eth be above",
    "opens up or down",               # Next-day open direction markets (trivial)
    "post 1", "post 2", "post 3",     # Catches "post 115-139", "post 360" etc (Elon tweet-count)
    "tweets from",                    # Elon weekly tweet-count markets
    "fdv above", "fdv below",         # Obscure token launch FDV markets
    "one day after launch",           # Token launch micro-markets
]

# ── HELPERS ─────────────────────────────────────────────────────────────────

def fmt_volume(v: float) -> str:
    if v >= 1_000_000:
        return f"${v/1_000_000:.1f}M"
    elif v >= 1_000:
        return f"${v/1_000:.0f}K"
    return f"${v:.0f}"

def fmt_date(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.strftime("%b %-d")
    except Exception:
        return iso[:10]

def change_direction(change_pts: float) -> str:
    if change_pts > 0.5:
        return "up"
    elif change_pts < -0.5:
        return "down"
    return "neutral"

def is_effectively_resolved(m: dict) -> bool:
    """
    Returns True if a market has essentially settled (prob near 0 or 100).
    These generate huge change_pts but are no longer live/interesting.
    Also catches same-day sports results that resolved overnight.
    Threshold: 95/5 (not 98/2) — markets at 95%+ or 5%- have no alpha left.
    """
    prob = m.get("prob", 50)
    if prob >= 95 or prob <= 5:
        return True
    return False


def is_past_close(m: dict) -> bool:
    """
    Returns True if a market's close date has already passed.
    Catches expired markets like 'Will X happen by Feb 28?' on March 3rd.
    Uses end_date_raw (ISO format) for reliable parsing.
    """
    raw = m.get("end_date_raw", "")
    if not raw:
        return False
    days = days_until_close(raw)
    if days is None:
        return False
    return days < 0

def is_dated_game_market(m: dict) -> bool:
    """
    Catches 'Will X win on YYYY-MM-DD?' style markets that aren't
    caught by slug/keyword sports detection.
    """
    q = m.get("question", "")
    return bool(re.search(r'\b(win|beat|cover|score)\b.{0,40}\b20\d\d-\d\d-\d\d\b', q, re.IGNORECASE))

def is_junk_market(m: dict) -> bool:
    """
    Filter out low-quality markets: micro-markets, internal Polymarket tags,
    weather/temperature minutiae, tweet-count markets, etc.
    """
    q = m.get("question", "").lower()
    if any(pattern in q for pattern in JUNK_MARKET_PATTERNS):
        return True
    # Polymarket internal/operational tags signal markets not meant for display
    JUNK_TAG_SLUGS = {"hide-from-new", "opinion", "recurring", "rewards-500-4pt5-50", "pre-market"}
    tag_slugs = set(m.get("tag_slugs", []))
    if tag_slugs & JUNK_TAG_SLUGS:
        return True
    return False

# Slug prefixes that identify esports markets
ESPORTS_SLUG_PREFIXES = ["lol-", "lck-", "lcs-", "lec-", "cs2-", "dota-", "valorant-", "rl-"]

# Keywords in question text that identify esports markets
ESPORTS_QUESTION_PATTERNS = [
    "lol:", "lck:", "lec:", "lcs:", " bo3)", " bo5)", " bo3 ", " bo5 ",
    "esports", "valorant", "overwatch", "dota 2", "counter-strike",
    "league of legends", "rocket league championship",
]

def is_esports_market(m: dict) -> bool:
    """
    Returns True for esports/competitive gaming markets.
    These are excluded from hero — low general-audience relevance vs. real news.
    """
    slug = m.get("slug", "").lower()
    if any(slug.startswith(prefix) for prefix in ESPORTS_SLUG_PREFIXES):
        return True
    q = m.get("question", "").lower()
    if any(pattern in q for pattern in ESPORTS_QUESTION_PATTERNS):
        return True
    return False

def days_until_close(end_date_str: str) -> float | None:
    """Return how many days until market closes. None if unparseable."""
    try:
        dt = datetime.fromisoformat(end_date_str.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (dt - now).total_seconds() / 86400
    except Exception:
        return None

# ── KALSHI RSA SIGNING ───────────────────────────────────────────────────────

def make_kalshi_headers(method: str, path: str) -> dict:
    if not KALSHI_KEY_ID or not KALSHI_PRIV_KEY:
        return {}
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        private_key = serialization.load_pem_private_key(
            KALSHI_PRIV_KEY.encode("utf-8"),
            password=None,
        )
        timestamp_ms = str(int(time.time() * 1000))
        path_without_query = path.split('?')[0]
        message = f"{timestamp_ms}{method}{path_without_query}".encode("utf-8")
        signature = private_key.sign(
            message,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.DIGEST_LENGTH,
            ),
            hashes.SHA256(),
        )
        sig_b64 = base64.b64encode(signature).decode("utf-8")
        return {
            "KALSHI-ACCESS-KEY":       KALSHI_KEY_ID,
            "KALSHI-ACCESS-TIMESTAMP": timestamp_ms,
            "KALSHI-ACCESS-SIGNATURE": sig_b64,
            "Content-Type":            "application/json",
        }
    except Exception as e:
        print(f"[WARN] Kalshi signing failed: {e}")
        return {}

# ── POLYMARKET ───────────────────────────────────────────────────────────────

# Polymarket top-level category tag IDs (from /tags endpoint)
# These are the tags that appear on events, not granular entity tags
POLY_TAG_TO_CATEGORY = {
    # Politics
    "politics":        "Politics",
    "elections":       "Politics",
    "trump":           "Politics",
    "government":      "Politics",
    "geopolitics":     "Politics",
    "world":           "Politics",
    "middle-east":     "Politics",
    "ukraine":         "Politics",
    "us-politics":     "Politics",
    "global-politics": "Politics",
    # World / niche — fine to leave as World bucket
    "weather":         "World",
    "temperature":     "World",
    "natural-disasters": "World",
    "climate-science": "World",
    "new-york":        "World",
    "new-york-city":   "World",
    # Finance / Business
    "economics":       "Finance",
    "finance":         "Finance",
    "business":        "Finance",
    "economy":         "Finance",
    "stocks":          "Finance",
    "investing":       "Finance",
    "investment":      "Finance",
    "markets":         "Finance",
    "companies":       "Finance",
    # Crypto
    "crypto":          "Crypto",
    "cryptocurrency":  "Crypto",
    "bitcoin":         "Crypto",
    "ethereum":        "Crypto",
    "defi":            "Crypto",
    # Tech
    "technology":      "Technology",
    "tech":            "Technology",
    "ai":              "Technology",
    "science":         "Technology",
    "space":           "Technology",
    "artificial-intelligence": "Technology",
    "openai":          "Technology",
    "chatgpt":         "Technology",
    "spacex":          "Technology",
    "big-tech":        "Technology",
    "climate":         "Technology",
    "health":          "Technology",
    "biotech":         "Technology",
    # Sports
    "sports":          "Sports",
    "nba":             "Sports",
    "nfl":             "Sports",
    "mlb":             "Sports",
    "nhl":             "Sports",
    "soccer":          "Sports",
    "tennis":          "Sports",
    "golf":            "Sports",
    "mma":             "Sports",
    "esports":         "Sports",
    "formula-1":       "Sports",
    # Culture — Polymarket's nav uses "pop-culture" as the slug
    "pop-culture":     "Culture",
    "entertainment":   "Culture",
    "culture":         "Culture",
    "celebrities":     "Culture",
    "music":           "Culture",
    "awards":          "Culture",
    "movies":          "Culture",
    "film":            "Culture",
    "tv":              "Culture",
    "television":      "Culture",
    "oscars":          "Culture",
    "academy-awards":  "Culture",
}

def poly_category_from_tags(tags: list) -> str:
    """Map Polymarket event tags to our display_category. First match wins."""
    for t in tags:
        slug  = t.get("slug", "").lower()
        label = t.get("label", "").lower()
        cat = POLY_TAG_TO_CATEGORY.get(slug) or POLY_TAG_TO_CATEGORY.get(label)
        if cat:
            return cat
    return None   # caller will fall back to keyword logic or "World"

def fetch_polymarket() -> list[dict]:
    markets = []
    try:
        all_events = []
        seen_ids   = set()

        fetch_configs = [
            {"order": "volume24hr", "pages": 3},
            {"order": "volume",     "pages": 2},
        ]

        trend_count = 0   # events from the 24h-volume-ordered pass; position = Polymarket trending rank
        for cfg in fetch_configs:
            offset = 0
            for page in range(cfg["pages"]):
                try:
                    r = requests.get(
                        f"{GAMMA_BASE}/events",
                        params={
                            "active":    "true",
                            "closed":    "false",
                            "limit":     100,
                            "order":     cfg["order"],
                            "ascending": "false",
                            "offset":    offset,
                        },
                        timeout=15,
                    )
                    r.raise_for_status()
                    data = r.json()
                    if not data:
                        break
                    new = [e for e in data if e.get("id") not in seen_ids]
                    for e in new:
                        seen_ids.add(e.get("id"))
                    all_events.extend(new)
                    print(f"    Polymarket {cfg['order']} page {page+1}: {len(data)} fetched, {len(new)} new")
                    offset += 100
                except requests.RequestException as e:
                    print(f"    [WARN] Polymarket fetch failed (page {page+1}): {e}")
                    break
            if cfg["order"] == "volume24hr":
                trend_count = len(all_events)

        print(f"  Polymarket unique events after dedup: {len(all_events)}")

        for ev_idx, event in enumerate(all_events):
            poly_trend_rank = ev_idx + 1 if ev_idx < trend_count else None
            # Category comes from the event-level tags
            event_tags  = event.get("tags", []) or []
            display_cat = poly_category_from_tags(event_tags)
            is_sports   = any(str(t.get("id")) == "1" for t in event_tags)
            if is_sports:
                display_cat = "Sports"
            tag_labels = [t.get("label", "").lower() for t in event_tags]
            # Event-level aggregate volumes: for tournaments (NCAA, NBA playoffs) the
            # event total ($19M) is split across 68+ individual team contracts.
            # Storing these lets pick_hero() treat the full event volume as the
            # eligibility signal rather than the per-contract slice.
            ev_volume     = float(event.get("volume", 0) or 0)
            ev_volume_24h = float(event.get("volume24hr", 0) or 0)

            for m in event.get("markets", []):
                try:
                    outcomes  = json.loads(m.get("outcomePrices", "[]"))
                    yes_price = float(outcomes[0]) if outcomes else None
                    if yes_price is None:
                        continue
                    volume     = float(m.get("volume", 0) or 0)
                    volume_24h = float(m.get("volume24hr", 0) or 0)
                    if volume < MIN_VOLUME_USD:
                        continue
                    # FIX: oneDayPriceChange is unreliable — can be the NO token delta.
                    # Validate: implied previous price must be in [0.01, 0.99].
                    # If not, the field is reporting the wrong token — discard it.
                    change_raw = float(m.get("oneDayPriceChange", 0) or 0)
                    implied_prev = yes_price - change_raw
                    if 0.01 <= implied_prev <= 0.99:
                        change_pts = round(change_raw * 100, 1)
                    else:
                        # Wrong token — try flipping the sign (NO token change → YES change)
                        implied_prev_flipped = yes_price + change_raw
                        if 0.01 <= implied_prev_flipped <= 0.99:
                            change_pts = round(-change_raw * 100, 1)
                        else:
                            change_pts = 0.0  # Can't determine direction safely
                    end_date   = m.get("endDate", "") or m.get("endDateIso", "")

                    markets.append({
                        "source":           "Polymarket",
                        "question":         m.get("question", ""),
                        "slug":             m.get("slug", ""),
                        "url":              f"https://polymarket.com/event/{event.get('slug', m.get('slug', ''))}",
                        "prob":             round(yes_price * 100, 1),
                        "change_pts":       change_pts,
                        "direction":        change_direction(change_pts),
                        "volume":           volume,
                        "volume_fmt":       fmt_volume(volume),
                        "volume_24h":       volume_24h,
                        "end_date":         fmt_date(end_date) if end_date else "",
                        "end_date_raw":     end_date,
                        "liquidity":        float(m.get("liquidity", 0) or 0),
                        "category":         tag_labels[0] if tag_labels else "",
                        "is_sports":        is_sports,
                        "display_category": display_cat or "World",
                        "tags":             tag_labels,
                        "tag_slugs":        [t.get("slug","").lower() for t in event_tags],
                        "featured":         bool(event.get("featured", False)),
                        "event_volume":     ev_volume,
                        "event_volume_24h": ev_volume_24h,
                        "poly_trend_rank":  poly_trend_rank,
                    })
                except (ValueError, IndexError, KeyError):
                    continue

        # Deduplicate by slug
        seen_slugs = set()
        deduped = []
        for m in markets:
            if m["slug"] not in seen_slugs:
                seen_slugs.add(m["slug"])
                deduped.append(m)
        markets = deduped

        cats = sorted(set(m["display_category"] for m in markets))
        print(f"  Polymarket display_categories: {cats}")
        # Debug: show tag slugs that fell through to World so we can catch gaps
        world_tags = set()
        for m in markets:
            if m["display_category"] == "World":
                for slug in m.get("tag_slugs", []):
                    if slug not in POLY_TAG_TO_CATEGORY:
                        world_tags.add(slug)
        if world_tags:
            print(f"  Unmapped tags falling to World: {sorted(world_tags)[:20]}")
    except Exception as e:
        print(f"[WARN] Polymarket fetch failed: {e}")
    # ── Date-ladder consolidation ──────────────────────────────────────────
    # Some Polymarket events are date-ladder series: the same question with
    # multiple resolution dates ("US strikes Iran by Feb 28", "by Mar 1", etc.)
    # Each contract has a different probability (cumulative curve) and its own
    # oneDayPriceChange. Comparing change_pts ACROSS contracts is meaningless.
    #
    # Fix: detect date-ladder series by event slug, then keep only ONE contract
    # per series — the one with the highest 24h volume (most active right now).
    # That contract's change_pts reflects its own price history, not a cross-
    # contract comparison.
    #
    # Detection: multiple markets share the same event slug AND their questions
    # differ only by a date suffix (e.g., "by February 28" vs "by March 1").

    DATE_SUFFIX_RE = re.compile(
        r'\b(by|before|on|after)\s+'
        r'(january|february|march|april|may|june|july|august|'
        r'september|october|november|december)\s+\d{1,2}(?:,\s*\d{4})?'
        r'|\b(by|before)\s+\d{1,2}/\d{1,2}(?:/\d{2,4})?'
        r'|\b20\d\d-\d\d-\d\d\b',
        re.IGNORECASE
    )

    def event_slug_from_url(url: str) -> str:
        """Extract the event slug from a Polymarket URL."""
        # https://polymarket.com/event/us-strikes-iran-by → us-strikes-iran-by
        parts = url.rstrip("/").split("/")
        return parts[-1] if parts else url

    def strip_date_from_question(q: str) -> str:
        """Remove date suffixes to get the base topic for grouping."""
        return DATE_SUFFIX_RE.sub("", q).strip(" ,?").lower()

    # Group markets by (event_slug, base_question) to find date-ladders
    from collections import defaultdict
    event_groups: dict[str, list[dict]] = defaultdict(list)
    non_ladder: list[dict] = []

    for m in markets:
        event_slug = event_slug_from_url(m.get("url", ""))
        base_q     = strip_date_from_question(m.get("question", ""))
        group_key  = f"{event_slug}||{base_q}"
        event_groups[group_key].append(m)

    consolidated = []
    ladder_count = 0
    for group_key, group in event_groups.items():
        if len(group) == 1:
            # Single market — no ladder, keep as-is
            consolidated.append(group[0])
        else:
            # Multiple contracts in same event with similar base question.
            # Verify they're actually a date-ladder (questions differ by date only).
            base_questions = set(strip_date_from_question(m["question"]) for m in group)
            if len(base_questions) == 1:
                # True date-ladder: pick the contract with highest 24h volume.
                # That's the one the market is most actively pricing right now.
                best = max(group, key=lambda m: m.get("volume_24h", 0))
                # Recalculate change_pts for this contract only (already done
                # per-contract in fetch loop, so best["change_pts"] is valid).
                consolidated.append(best)
                ladder_count += 1
                if ladder_count <= 5:  # debug first 5 ladders found
                    print(f"  Date-ladder: '{best['question'][:50]}' chosen from {len(group)} contracts (24h vol: {fmt_volume(best['volume_24h'])})")
            else:
                # Same event slug but different topics — keep all
                consolidated.extend(group)

    if ladder_count:
        print(f"  Consolidated {ladder_count} date-ladder series ({len(markets)} → {len(consolidated)} markets)")
    markets = consolidated

    # ── Range-bucket consolidation ──────────────────────────────────────────
    # Some events are range/categorical markets: same question with different
    # outcome buckets ("<120 seats", "120-134 seats", "180+ seats").
    # For movers/ticker: keep only the highest-probability bucket as the
    # representative — that's the crowd's best guess for the actual outcome.
    # (Hero exclusion is handled separately in pick_hero via is_range_bucket_market)
    #
    # Detection: same event slug, questions share a common prefix before the bucket.

    def strip_bucket_from_question(q: str) -> str:
        """Strip range/bucket suffix to get parent event topic."""
        # Remove after "::" (Kalshi-style bucket separator)
        q = re.sub(r'::.+$', '', q)
        # Remove trailing range patterns
        q = RANGE_BUCKET_RE.sub('', q)
        return q.strip(" :?,").lower()

    bucket_groups: dict[str, list[dict]] = defaultdict(list)
    for m in markets:
        if is_range_bucket_market(m):
            event_slug = event_slug_from_url(m.get("url", ""))
            base_q     = strip_bucket_from_question(m.get("question", ""))
            group_key  = f"bucket||{event_slug}||{base_q}"
            bucket_groups[group_key].append(m)
        # non-bucket markets added below

    bucket_consolidated = []
    non_bucket = [m for m in markets if not is_range_bucket_market(m)]
    bucket_series_count = 0

    for group_key, group in bucket_groups.items():
        if len(group) == 1:
            bucket_consolidated.append(group[0])
        else:
            # Pick the highest-probability bucket — that's what the crowd thinks
            # is the most likely outcome range. Use it to represent the event.
            best = max(group, key=lambda m: m.get("prob", 0))
            # Tag it so downstream display knows it's a range market
            best["is_range_bucket"] = True
            best["bucket_count"]    = len(group)
            bucket_consolidated.append(best)
            bucket_series_count += 1

    if bucket_series_count:
        before = len(markets)
        markets = non_bucket + bucket_consolidated
        print(f"  Consolidated {bucket_series_count} range-bucket series ({before} → {len(markets)} markets)")
    
    print(f"  Got {len(markets)} Polymarket markets above volume threshold")
    return markets

# ── KALSHI ───────────────────────────────────────────────────────────────────

def fetch_kalshi() -> list[dict]:
    markets = []
    seen_tickers = set()

    def fetch_kalshi_page(extra_params={}, min_vol=None):
        """Fetch one paginated pass of Kalshi events, return all qualifying markets.
        min_vol: override KALSHI_MIN_VOL for this fetch (pass 0 for near-term markets)."""
        _min_vol = min_vol if min_vol is not None else KALSHI_MIN_VOL
        results = []
        cursor = None
        pages = 0
        while pages < 15:
            params = {
                "limit":               100,
                "status":              "open",
                "with_nested_markets": "true",
                **extra_params,
            }
            if cursor:
                params["cursor"] = cursor
            try:
                kalshi_headers = make_kalshi_headers("GET", "/trade-api/v2/events")
                resp = requests.get(f"{KALSHI_BASE}/events", params=params,
                                    headers=kalshi_headers, timeout=15)
                resp.raise_for_status()
                data   = resp.json()
                events = data.get("events", [])
                if not events:
                    break
                for event in events:
                    category      = event.get("category", "")
                    event_title   = event.get("title", "")
                    series_ticker = event.get("series_ticker", event.get("event_ticker", ""))
                    for m in event.get("markets", []):
                        try:
                            ticker = m.get("ticker", "")
                            if ticker in seen_tickers:
                                continue

                            # ── Kalshi API v2 uses *_dollars fields (0-1 scale strings) ──
                            # bid/ask are now "yes_bid_dollars"/"yes_ask_dollars" in 0–1 range.
                            # We convert to 0–100 percentage points for internal consistency.
                            yes_bid_d = float(m.get("yes_bid_dollars", 0) or 0)
                            yes_ask_d = float(m.get("yes_ask_dollars", 0) or 0)
                            if yes_bid_d == 0 and yes_ask_d == 0:
                                # Fallback for multi-outcome categorical markets (e.g. NCAA
                                # tournament champion, college basketball champion): individual
                                # team contracts show bid/ask = 0 but have a valid last price.
                                # Using last_price_dollars as probability proxy rescues the
                                # $163M NCAA market (and similar) from being silently skipped.
                                last_price_fallback = float(m.get("last_price_dollars", 0) or 0)
                                if last_price_fallback <= 0:
                                    continue
                                prob = round(last_price_fallback * 100, 1)
                            else:
                                yes_bid = round(yes_bid_d * 100, 2)   # 0-1 → 0-100
                                yes_ask = round(yes_ask_d * 100, 2)
                                prob = round((yes_bid + yes_ask) / 2, 1)
                            if prob > 100 or prob < 0:
                                continue

                            # volume_fp / volume_24h_fp are already in USD (confirmed against website)
                            volume_usd = float(m.get("volume_fp", 0) or 0)
                            if volume_usd < _min_vol:
                                continue
                            volume_24h_usd = float(m.get("volume_24h_fp", 0) or 0)
                            close_time = m.get("close_time", "") or ""

                            # Build question: combine event title + market subtitle if distinct
                            market_subtitle = m.get("subtitle", "") or m.get("title", "") or ""
                            if market_subtitle and market_subtitle.lower() != event_title.lower():
                                question = f"{event_title}: {market_subtitle}"
                            else:
                                question = event_title

                            # 24h change: use last_price_dollars vs previous_price_dollars.
                            # Both are 0-1 scale strings; convert to pts after diff.
                            # Snapshot system overrides this later for accuracy.
                            change_pts = 0.0
                            last_price_d = float(m.get("last_price_dollars", 0) or 0)
                            prev_price_d = float(
                                m.get("previous_price_dollars", 0) or
                                m.get("previous_yes_bid_dollars", 0) or 0
                            )
                            if last_price_d > 0 and prev_price_d > 0:
                                change_pts = round((last_price_d - prev_price_d) * 100, 1)
                            # else: snapshot system computes real delta from kalshi_snapshot.json

                            disp_cat = (KALSHI_CATEGORY_MAP.get(category)
                                        if category
                                        else kalshi_category_from_question(question)) or "World"
                            # Spread in percentage points (for score_market liquidity signal)
                            spread = round((yes_ask_d - yes_bid_d) * 100, 2)
                            open_interest_usd = float(m.get("open_interest_fp", 0) or 0)
                            results.append({
                                "source":           "Kalshi",
                                "question":         question,
                                "slug":             ticker,
                                "url":              f"https://kalshi.com/markets/{series_ticker.lower()}",
                                "prob":             prob,
                                "change_pts":       change_pts,
                                "direction":        change_direction(change_pts),
                                "volume":           volume_usd,
                                "volume_fmt":       fmt_volume(volume_usd),
                                "volume_24h":       volume_24h_usd,
                                "end_date":         fmt_date(close_time) if close_time else "",
                                "end_date_raw":     close_time,
                                "liquidity":        volume_usd * 0.1,
                                "category":         category,
                                "is_sports":        category.lower() == "sports",
                                "display_category": disp_cat,
                                "tags":             [category.lower()],
                                "spread":           spread,
                                "open_interest":    open_interest_usd,
                                "kalshi_featured":  bool(event.get("featured", False)),
                            })
                            seen_tickers.add(ticker)
                        except (ValueError, KeyError):
                            continue
                cursor = data.get("cursor")
                if not cursor:
                    break
                pages += 1
                time.sleep(0.3)
            except requests.RequestException as e:
                print(f"[WARN] Kalshi fetch error: {e}")
                break
        return results

    try:
        # 1. General fetch (all categories, sorted by volume)
        markets += fetch_kalshi_page()
        print(f"  Kalshi general fetch: {len(markets)} markets")

        # 2. Category-specific fetches to ensure full coverage of non-World categories.
        # These are the valid top-level category strings the Kalshi API accepts.
        for cat in ["Sports", "Culture", "Crypto", "Technology"]:
            before = len(markets)
            markets += fetch_kalshi_page({"category": cat})
            added = len(markets) - before
            if added:
                print(f"  Kalshi {cat} fetch: +{added} markets")

        # 3. Near-term fetch — dedicated time-based query on the /markets endpoint.
        #
        # WHY /markets NOT /events:
        # The /events endpoint returns results sorted by volume (Kalshi default).
        # New short-duration markets (today's MLB game, this week's Fed decision,
        # tomorrow's CPI release) have LOW total volume because they just opened.
        # They're buried on page 50+ and we never reach them.
        #
        # The /markets endpoint supports max_close_time filtering which returns
        # markets chronologically (soonest-closing first), bypassing volume ranking.
        # This is the only reliable way to find near-term markets.
        try:
            now_utc    = datetime.now(timezone.utc)
            # 21 days: sports game markets (NBA, NHL, MLB) have close_time set
            # ~15 days after game date for resolution, so 7 days misses tonight's games.
            cutoff_21d = now_utc + timedelta(days=21)
            cutoff_str = cutoff_21d.strftime("%Y-%m-%dT%H:%M:%SZ")

            added_nt   = 0
            nt_cursor  = None
            nt_pages   = 0
            while nt_pages < 10:
                nt_params = {
                    "status":          "open",
                    "max_close_time":  cutoff_str,
                    "limit":           200,
                }
                if nt_cursor:
                    nt_params["cursor"] = nt_cursor
                try:
                    kalshi_headers = make_kalshi_headers("GET", "/trade-api/v2/markets")
                    resp = requests.get(f"{KALSHI_BASE}/markets",
                                        params=nt_params,
                                        headers=kalshi_headers,
                                        timeout=15)
                    resp.raise_for_status()
                    nt_data    = resp.json()
                    nt_markets = nt_data.get("markets", [])
                    if not nt_markets:
                        break

                    for m in nt_markets:
                        try:
                            ticker = m.get("ticker", "")
                            if not ticker or ticker in seen_tickers:
                                continue

                            # /markets returns flat market objects (not nested under event)
                            # Fields differ slightly from /events nested markets
                            close_time = m.get("close_time", "") or ""
                            if not close_time:
                                continue
                            try:
                                end = datetime.fromisoformat(close_time.replace("Z", "+00:00"))
                                if not (now_utc < end <= cutoff_7d):
                                    continue  # outside our window
                            except Exception:
                                continue

                            yes_bid_d = float(m.get("yes_bid") or m.get("yes_bid_dollars", 0) or 0)
                            yes_ask_d = float(m.get("yes_ask") or m.get("yes_ask_dollars", 0) or 0)
                            # /markets endpoint may return cents (0-100) or dollars (0-1)
                            # Normalise to 0-100 pct
                            if yes_bid_d > 1 or yes_ask_d > 1:
                                # already in cents
                                prob = round((yes_bid_d + yes_ask_d) / 2, 1)
                            elif yes_bid_d > 0 or yes_ask_d > 0:
                                # dollars → pct
                                prob = round((yes_bid_d + yes_ask_d) / 2 * 100, 1)
                            else:
                                last = float(m.get("last_price") or m.get("last_price_dollars", 0) or 0)
                                if last <= 0:
                                    continue
                                prob = round(last * 100, 1) if last <= 1 else round(last, 1)
                            if not (1 < prob < 99):
                                continue

                            volume_usd     = float(m.get("volume_fp",     0) or 0)
                            volume_24h_usd = float(m.get("volume_24h_fp", 0) or 0)

                            subtitle    = m.get("subtitle", "") or m.get("title", "") or ""
                            event_title = m.get("event_title", "") or subtitle
                            question    = (f"{event_title}: {subtitle}"
                                          if subtitle and subtitle.lower() != event_title.lower()
                                          else event_title or ticker)

                            series_ticker = (m.get("event_ticker") or
                                             m.get("series_ticker") or
                                             ticker.rsplit("-", 1)[0])
                            category     = m.get("category", "") or ""
                            disp_cat     = (KALSHI_CATEGORY_MAP.get(category)
                                            if category
                                            else kalshi_category_from_question(question)) or "World"

                            spread         = round(abs(yes_ask_d - yes_bid_d) * 100, 2)
                            last_p         = float(m.get("last_price") or m.get("last_price_dollars", 0) or 0)
                            prev_p         = float(m.get("previous_price") or m.get("previous_yes_bid_dollars", 0) or 0)
                            change_pts     = round((last_p - prev_p) * 100, 1) if last_p > 0 and prev_p > 0 else 0.0

                            markets.append({
                                "source":           "Kalshi",
                                "question":         question,
                                "slug":             ticker,
                                "url":              f"https://kalshi.com/markets/{series_ticker.lower()}",
                                "prob":             prob,
                                "change_pts":       change_pts,
                                "direction":        change_direction(change_pts),
                                "volume":           volume_usd,
                                "volume_fmt":       fmt_volume(volume_usd),
                                "volume_24h":       volume_24h_usd,
                                "end_date":         fmt_date(close_time),
                                "end_date_raw":     close_time,
                                "liquidity":        volume_usd * 0.1,
                                "category":         category,
                                "is_sports":        category.lower() == "sports",
                                "display_category": disp_cat,
                                "tags":             [category.lower()],
                                "spread":           spread,
                                "open_interest":    float(m.get("open_interest_fp", 0) or 0),
                                "kalshi_featured":  bool(m.get("featured", False)),
                            })
                            seen_tickers.add(ticker)
                            added_nt += 1
                        except Exception:
                            continue

                    nt_cursor = nt_data.get("cursor")
                    if not nt_cursor:
                        break
                    nt_pages += 1
                    time.sleep(0.2)
                except Exception as e_page:
                    print(f"  [WARN] near-term /markets page {nt_pages}: {e_page}")
                    break

            print(f"  Kalshi near-term (≤21d) via /markets endpoint: +{added_nt} markets")

            # Diagnostic: log what we found within 7 days
            near_close = []
            for m in markets:
                if m.get("source") != "Kalshi":
                    continue
                edr = m.get("end_date_raw", "")
                try:
                    end      = datetime.fromisoformat(edr.replace("Z", "+00:00"))
                    days_left = (end - now_utc).total_seconds() / 86400
                    if 0 < days_left <= 7:
                        near_close.append((days_left, m))
                except Exception:
                    pass
            near_close.sort(key=lambda x: x[0])
            print(f"  Kalshi markets closing ≤7 days: {len(near_close)}")
            for dl, m in near_close[:15]:
                print(f"    {dl:.1f}d  {m['prob']}%  ${m['volume_24h']:,.0f}/24h  {m['question'][:55]}")

        except Exception as e_nt:
            print(f"  [WARN] Kalshi near-term fetch error: {e_nt}")

        # 4. Explicit sports game series fetch.
        # Game markets (NBA, NHL, MLB, WC) have close_time set weeks out for
        # resolution, so they survive the 21-day near-term filter above. But
        # on game day they may not yet rank high enough in the volume-sorted
        # general /events fetch. Pull them directly by series ticker so we
        # never miss tonight's game.
        SPORTS_GAME_SERIES = [
            "KXNBAGAME",   # NBA game outcome
            "KXNHLGAME",   # NHL game outcome
            "KXMLBGAME",   # MLB game outcome
            "KXWCGAME",    # FIFA World Cup game
        ]
        for series in SPORTS_GAME_SERIES:
            try:
                before_sg = len(markets)
                sg_cursor = None
                sg_pages  = 0
                while sg_pages < 5:
                    sg_params = {"series_ticker": series, "status": "open", "limit": 100}
                    if sg_cursor:
                        sg_params["cursor"] = sg_cursor
                    kalshi_headers = make_kalshi_headers("GET", "/trade-api/v2/markets")
                    sg_resp = requests.get(f"{KALSHI_BASE}/markets", params=sg_params,
                                           headers=kalshi_headers, timeout=15)
                    sg_resp.raise_for_status()
                    sg_data    = sg_resp.json()
                    sg_markets = sg_data.get("markets", [])
                    if not sg_markets:
                        break
                    for m in sg_markets:
                        try:
                            ticker = m.get("ticker", "")
                            if ticker in seen_tickers:
                                continue
                            volume_usd     = float(m.get("volume_fp", 0) or 0)
                            volume_24h_usd = float(m.get("volume_24h_fp", 0) or 0)
                            if volume_usd < KALSHI_MIN_VOL:
                                continue
                            yes_bid_d = float(m.get("yes_bid_dollars", 0) or 0)
                            yes_ask_d = float(m.get("yes_ask_dollars", 0) or 0)
                            last_d    = float(m.get("last_price_dollars", 0) or 0)
                            if yes_bid_d > 0 or yes_ask_d > 0:
                                prob = round((yes_bid_d + yes_ask_d) / 2 * 100, 1)
                            elif last_d > 0:
                                prob = round(last_d * 100, 1)
                            else:
                                continue
                            if not (1 < prob < 99):
                                continue
                            close_time   = m.get("close_time", "") or ""
                            subtitle     = m.get("subtitle", "") or m.get("yes_sub_title", "") or ""
                            event_title  = m.get("event_title", "") or m.get("title", "") or subtitle
                            question     = (f"{event_title}: {subtitle}"
                                            if subtitle and subtitle.lower() != event_title.lower()
                                            else event_title or ticker)
                            ev_ticker    = m.get("event_ticker", "") or ticker.rsplit("-", 1)[0]
                            category     = m.get("category", "") or "Sports"
                            disp_cat     = (KALSHI_CATEGORY_MAP.get(category)
                                            if category else "Sports") or "Sports"
                            last_p  = float(m.get("last_price_dollars", 0) or 0)
                            prev_p  = float(m.get("previous_yes_bid_dollars", 0) or 0)
                            chg_pts = round((last_p - prev_p) * 100, 1) if last_p > 0 and prev_p > 0 else 0.0
                            seen_tickers.add(ticker)
                            markets.append({
                                "source":           "Kalshi",
                                "question":         question,
                                "slug":             ticker,
                                "url":              f"https://kalshi.com/markets/{series.lower()}",
                                "prob":             prob,
                                "change_pts":       chg_pts,
                                "direction":        change_direction(chg_pts),
                                "volume":           volume_usd,
                                "volume_fmt":       fmt_volume(volume_usd),
                                "volume_24h":       volume_24h_usd,
                                "end_date":         fmt_date(close_time),
                                "end_date_raw":     close_time,
                                "liquidity":        volume_usd * 0.1,
                                "category":         category,
                                "is_sports":        True,
                                "display_category": disp_cat,
                                "tags":             ["sports"],
                                "spread":           round(abs(yes_ask_d - yes_bid_d) * 100, 2),
                                "open_interest":    float(m.get("open_interest_fp", 0) or 0),
                                "kalshi_featured":  bool(m.get("featured", False)),
                            })
                        except Exception:
                            continue
                    sg_cursor = sg_data.get("cursor")
                    if not sg_cursor:
                        break
                    sg_pages += 1
                    time.sleep(0.15)
                added_sg = len(markets) - before_sg
                if added_sg:
                    print(f"  Kalshi {series} game fetch: +{added_sg} markets")
            except Exception as e_sg:
                print(f"  [WARN] Kalshi {series} fetch: {e_sg}")

    except Exception as e:
        print(f"[WARN] Kalshi fetch failed: {e}")

    # Kalshi exposes no trending endpoint we can rely on, so approximate it: group markets
    # by series URL, sum 24h volume, and rank series by that total.
    series_24h: dict[str, float] = {}
    for m in markets:
        series_24h[m["url"]] = series_24h.get(m["url"], 0.0) + (m.get("volume_24h", 0) or 0)
    kalshi_rank = {u: i + 1 for i, (u, _) in enumerate(sorted(series_24h.items(), key=lambda kv: -kv[1]))}
    for m in markets:
        m["question"]           = clean_title(m["question"])
        m["event_volume_24h"]   = series_24h[m["url"]]
        m["kalshi_trend_rank"]  = kalshi_rank[m["url"]]

    print(f"  Got {len(markets)} Kalshi markets total")
    raw_cats  = sorted(set(m.get("category", "EMPTY") for m in markets))
    disp_cats = sorted(set(m.get("display_category", "UNSET") for m in markets))
    print(f"  Kalshi raw categories: {raw_cats}")
    print(f"  Kalshi display_categories: {disp_cats}")
    return markets

# ── SPORTS DETECTION ─────────────────────────────────────────────────────────

# Slug prefixes that definitively identify sports markets
SPORTS_SLUG_PREFIXES = [
    "epl-", "nba-", "nfl-", "mlb-", "nhl-", "mwoh-", "wwoh-",
    "uefa-", "lck-", "lol-", "cs2-", "dota-", "fifa-", "ncaa-",
    "mls-", "pga-", "ufc-", "f1-", "wwe-", "boxing-",
]

# Keywords that identify sports questions
SPORTS_KEYWORDS = [
    " vs ", " vs.", " v ",
    "nba", "nfl", "nhl", "mlb", "epl", "mls",
    "premier league", "bundesliga", "serie a", "la liga",
    "champions league", "europa league",
    "stanley cup", "super bowl", "world series", "march madness",
    "ncaa", "knockout", "bo3)", "bo5)", "lol:", "lck",
    "esports", "valorant", "overwatch",
    "fc win", "will win on 20",
    # ── ADDED: Olympic / winter sports ──
    "ice hockey", "gold medal", "olympic", "olympics",
    "world cup", "tour de france", "wimbledon",
    "grand slam", "formula 1", "formula one",
    "ufc", "mma", "boxing match", "fight night",
]

# Regex to detect range-bucket questions: numeric ranges like "<120", "120-134", "180+"
# Also catches price bands like "$60K-$80K", "between 3% and 5%", "above $100"
RANGE_BUCKET_RE = re.compile(
    r'(?:'
    r'\d[\d,]*\s*[-–]\s*\d[\d,]*'          # "120-134", "60,000-80,000"
    r'|\d[\d,]*\s*\+'                        # "180+"
    r'|<\s*\d[\d,]*'                         # "<120"
    r'|>\s*\d[\d,]*'                         # ">180"
    r'|between\s+\d'                         # "between 3%..."
    r'|above\s+\$?\d'                        # "above $100"
    r'|below\s+\$?\d'                        # "below $50"
    r'|at\s+least\s+\$?\d'                      # "at least 5..." or "at least $100K"
    r'|at\s+most\s+\$?\d'                       # "at most 3..."
    r'|more\s+than\s+\$?\d'                     # "more than 10..."
    r'|fewer\s+than\s+\$?\d'                    # "fewer than 120..."
    r'|less\s+than\s+\$?\d'                     # "less than 50..."
    r'|past\s+\d'                            # "Past 10AM..." (Kalshi shutdown length)
    r')',
    re.IGNORECASE
)

def is_range_bucket_market(m: dict) -> bool:
    """
    Returns True if this market is one bucket in a range/categorical series.
    Examples:
      - "Will the People's Party win fewer than 120 seats?"
      - "# of seats won by PPLE: 120-134"
      - "How low will Bitcoin get: below $40K"
      - "How long will the shutdown last?: :: Past 10AM 4/5"
    These are meaningful in movers/ticker but misleading as hero because
    no single bucket represents the full story.
    """
    q = m.get("question", "")

    # Fast path: "::" is always a bucket separator (Kalshi range markets)
    if "::" in q:
        return True

    if not RANGE_BUCKET_RE.search(q):
        return False

    # Has a range pattern — now confirm it's a bucket not a normal question.
    # Key signal: the range/quantity pattern is the *resolution condition*,
    # not just a reference. Check if it appears after ":" or near end of question.
    after_colon = q.split(":")[-1] if ":" in q else q
    if RANGE_BUCKET_RE.search(after_colon):
        return True

    # Short questions dominated by the range condition
    clean = q.strip("?. ")
    if len(clean) < 60 and RANGE_BUCKET_RE.search(clean):
        return True

    return False

def is_sports_market(m: dict) -> bool:
    # Kalshi: trust category field
    if m["source"] == "Kalshi":
        return m.get("is_sports", False)
    # Polymarket: trust tag ID=1
    if m.get("is_sports", False):
        return True
    q    = m["question"].lower()
    slug = m.get("slug", "").lower()
    # Slug prefix check (most reliable for Polymarket)
    if any(slug.startswith(p) for p in SPORTS_SLUG_PREFIXES):
        return True
    # Dated game pattern: "Will X win on 2026-02-22?" → always sports
    if is_dated_game_market(m):
        return True
    # Keyword check
    return any(w in q for w in SPORTS_KEYWORDS)

# ── TRENDING TOPICS ──────────────────────────────────────────────────────────

# Words too common/generic to be useful for trend matching.
# Key principle: only specific proper nouns and meaningful topic words should survive.
# Any word that appears in a wide variety of market questions must be blocked here
# or it creates spurious matches (e.g. "world" alone matches all World Cup markets).
TRENDS_STOPWORDS = {
    # Core function words
    'the', 'a', 'an', 'of', 'in', 'on', 'at', 'by', 'for', 'to', 'and', 'or',
    'is', 'are', 'was', 'were', 'be', 'been', 'being', 'have', 'has', 'had',
    'do', 'does', 'did', 'will', 'would', 'could', 'should', 'may', 'might',
    'this', 'that', 'these', 'those', 'with', 'from', 'as', 'into', 'about',
    'what', 'who', 'when', 'where', 'why', 'how', 'which', 'they', 'their',
    'after', 'before', 'during', 'over', 'under', 'between', 'up', 'down',
    'out', 'off', 'no', 'not', 'but', 'so', 'if', 'then', 'than', 'more',
    'most', 'also', 'just', 'only', 'even', 'back', 'new', 'now', 'year',
    'time', 'day', 'week', 'month', 'game', 'team', 'show', 'next', 'last',
    'open', 'make', 'take', 'gets', 'goes', 'says', 'said', 'news',
    'dies', 'born', 'wins', 'lost', 'win', 'lose', 'here',
    # Year tokens — never discriminate between markets (all markets have years)
    '2024', '2025', '2026', '2027', '2028', '2029', '2030',
    # Over-broad geographic/scope words — appear in huge swaths of market questions
    'world', 'global', 'united', 'states', 'american', 'national',
    # Common action/state words that survive the 4-char filter but aren't specific
    'some', 'both', 'each', 'much', 'many', 'very', 'good', 'well', 'like',
    'long', 'high', 'life', 'work', 'part', 'same', 'them', 'film', 'race',
    'lead', 'vote', 'come', 'came', 'went', 'gave', 'used', 'give', 'look',
    'call', 'hold', 'head', 'play', 'beat', 'sign', 'deal', 'bill', 'plan',
    'read', 'puts', 'sets', 'gets', 'runs', 'used', 'pass', 'past', 'left',
    'meet', 'keep', 'send', 'stop', 'move', 'stay', 'loss', 'gain', 'area',
    'form', 'home', 'hand', 'side', 'face', 'turn', 'live', 'role', 'case',
    'rate', 'rise', 'fall', 'drop', 'step', 'test', 'true', 'list', 'rank',
    'said', 'says', 'best', 'rest', 'less', 'able', 'line', 'city', 'town',
    'days', 'they', 'them', 'from', 'with', 'that', 'this', 'been', 'have',
    'help', 'need', 'want', 'know', 'feel', 'seem', 'went', 'meet', 'left',
    'hold', 'late', 'huge', 'real', 'full', 'free', 'page', 'site', 'name',
}

def extract_trend_keywords(topic: str) -> frozenset:
    """
    Extract meaningful keywords from a trending topic title.
    Filters stopwords and short tokens so 'Iran nuclear deal' → {'iran', 'nuclear', 'deal'}.
    """
    words = re.sub(r'[^\w\s]', ' ', topic.lower()).split()
    return frozenset(w for w in words if len(w) >= 4 and w not in TRENDS_STOPWORDS)


def fetch_trending_topics() -> list[str]:
    """
    Fetch trending topics from two sources and return merged list of topic titles.

    Source 1 — Wikipedia top articles (yesterday): steady signal for geopolitics,
      sports, hard news. Top 75 articles by pageview via Wikimedia REST API.

    Source 2 — Google Trends realtime (last 4 hours, US): fast-breaking signal for
      pop culture, viral events, and sudden news. Uses pytrends realtime_trending_searches().
      Equivalent to: https://trends.google.com/trending?geo=US&hours=4

    Both sources fail independently — pipeline continues with whatever is available.
    """
    topics: list[str] = []

    # ── Source 1: Wikipedia trending articles ────────────────────────────────
    try:
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1))
        wiki_url  = (
            f"https://wikimedia.org/api/rest_v1/metrics/pageviews/top/"
            f"en.wikipedia.org/all-access/"
            f"{yesterday.year}/{yesterday.month:02d}/{yesterday.day:02d}"
        )
        r = requests.get(wiki_url, timeout=10,
                         headers={"User-Agent": "TheProbNewsletter/1.0 (theprob.ai)"})
        r.raise_for_status()
        articles = r.json().get("items", [{}])[0].get("articles", [])
        skip = {"Main_Page", "Special:", "Wikipedia:", "File:", "Portal:", "Help:", "Template:"}
        wiki_topics = [
            a["article"].replace("_", " ")
            for a in articles[:100]
            if not any(s in a.get("article", "") for s in skip)
        ][:75]
        topics.extend(wiki_topics)
        print(f"  Trending: Wikipedia {len(wiki_topics)} articles (top by pageviews yesterday)")
    except Exception as e:
        print(f"  [WARN] Wikipedia trending fetch failed: {e}")

    # ── Source 2: Google Trends (US) via pytrends ────────────────────────────
    # NOTE (Mar 10 2026): Google has deprecated all programmatic Trends endpoints.
    # Both realtime and daily APIs return 404 even with browser User-Agent.
    # Keeping this block so it auto-recovers if Google re-enables the API.
    # Wikipedia alone carries the trending signal in the meantime.
    try:
        from pytrends.request import TrendReq
        pt = TrendReq(hl='en-US', tz=300, timeout=(10, 25))
        df = pt.trending_searches(pn='united_states')
        if df is not None and not df.empty:
            gtrends = [t for t in df[0].tolist() if t and isinstance(t, str)][:25]
            topics.extend(gtrends)
            print(f"  Trending: Google Trends {len(gtrends)} daily searches (US)")
        else:
            print("  [info] Google Trends: no data returned")
    except Exception:
        pass  # silently skip — Wikipedia alone is sufficient

    return topics


def compute_trends_bonus(m: dict, trend_kw_sets: list[frozenset]) -> float:
    """
    Score how well this market question overlaps with today's trending topics.
    Each matching trend contributes +2pts; total capped at +4pts.

    Design intent: strong enough to lift a relevant market over a similarly-scored
    non-trending market, but not enough to override a genuinely buzzy mover.
    A market with zero price action won't beat a market that moved 10pts today —
    but among markets with comparable buzz, trending ones surface first.

    Matching threshold:
      Single-keyword trend topics (e.g. "Beyoncé") → require 1 match.
      Multi-keyword trend topics (e.g. "Iran nuclear deal") → require 2+ matches.
    This prevents generic words like "election" or "united" from matching ~60%
    of all markets and defeating the purpose of the signal.

    Sports cross-context filter (Mar 10 fix):
      Single-keyword trends are almost always geopolitical or cultural proper nouns
      (country names, celebrity names) trending for non-sports reasons.
      Applying them to Sports markets creates false positives — e.g. "Iran" trending
      because of the US conflict boosting "Will Iran win the FIFA World Cup?".
      Fix: single-keyword trends do NOT boost Sports category markets.
      Multi-keyword trends (e.g. "Super Bowl", "Oilers Avalanche") still do.
    """
    if not trend_kw_sets:
        return 0.0
    is_sports = m.get("display_category") == "Sports"
    q_words = frozenset(re.sub(r'[^\w\s]', ' ', m.get("question", "").lower()).split())
    bonus = 0.0
    for kw_set in trend_kw_sets:
        if not kw_set:
            continue
        # Single-keyword trends don't cross into Sports — geopolitical/cultural
        # proper nouns trending for news reasons shouldn't boost sports markets.
        if len(kw_set) == 1 and is_sports:
            continue
        intersection = kw_set & q_words
        min_required = 2 if len(kw_set) >= 2 else 1
        if len(intersection) >= min_required:
            bonus += 2.0
    return min(bonus, 8.0)


# ── US AUDIENCE RELEVANCE ────────────────────────────────────────────────────

# The Prob targets American prediction market traders.
# These keyword sets identify markets a US audience is likely to care about.

# US-direct: American political institutions, companies, sports leagues
_US_DIRECT_KW = [
    # US political / government
    'trump', 'biden', 'harris', 'congress', 'senate', 'white house',
    'federal reserve', 'supreme court', 'republican', 'democrat', 'gop',
    'tariff', 'u.s. ', ' us ', 'united states', 'american',
    # Major US states that trade heavily
    'california', 'new york', 'florida', 'texas',
    # US economic indicators
    'cpi', 'nonfarm', 'fed rate', 's&p 500', 'nasdaq', 'dow jones',
    # US tech / major companies
    'apple', 'microsoft', 'google', 'alphabet', 'amazon', 'tesla',
    'nvidia', 'meta', 'openai', 'anthropic', 'spacex', 'elon musk',
    'anduril', 'palantir',
    # US sports leagues & events
    'nba', 'nfl', 'mlb', 'nhl', 'ncaa', 'march madness',
    'super bowl', 'world series', 'stanley cup', 'nba finals',
    'mls', 'ufc', 'pga', 'masters tournament',
]

# Globally significant: topics US audiences actively follow internationally
_US_GLOBAL_KW = [
    'iran', 'ukraine', 'israel', 'gaza', 'china', 'russia',
    'north korea', 'nato', 'bitcoin', 'crypto', 'ethereum',
    ' ai ', 'artificial intelligence',
]

def us_audience_bonus(m: dict) -> float:
    """
    Score bonus for markets relevant to a US-based prediction market audience.

      +4pts — clearly US-focused (US politics, US sports, US companies/economy)
      +2pts — globally significant topics Americans actively follow
       0pts — international/regional with no clear US connection

    Design intent: prevent niche international markets (German state elections,
    French mayoral races) from beating US/global topics for hero or trade picks.
    Complements the trends_bonus (which uses US-biased Wikipedia/Google data)
    with a direct editorial relevance check.
    """
    q = m.get("question", "").lower()
    tag_slugs = set(m.get("tag_slugs", []))

    # Polymarket tag-level check (fastest, most reliable)
    US_TAGS = {"us-politics", "trump", "government", "nba", "nfl", "mlb",
               "ncaa", "nhl", "mls", "pga", "ufc", "boxing", "mma"}
    if tag_slugs & US_TAGS:
        return 4.0

    # Question keyword checks
    if any(kw in q for kw in _US_DIRECT_KW):
        return 4.0
    if any(kw in q for kw in _US_GLOBAL_KW):
        return 2.0

    return 0.0


# ── BUZZ / INTEREST SCORING ──────────────────────────────────────────────────

HERO_MIN_ATTENTION_24H = 25_000   # non-sports hero needs >= $25K traded TODAY across its whole event

def attention_24h(m: dict) -> float:
    """
    24h trading attention for a market. Non-sports: the larger of the contract's own
    24h volume and its parent event's 24h volume, because a hot event (a movie release,
    an election) splits its activity across many contracts. Polymarket's Trending ranks
    by event-level volume for the same reason. Sports keep contract-level volume, which
    has its own tournament tuning elsewhere.
    """
    vol = m.get("volume_24h", 0) or 0
    if is_sports_market(m):
        return vol
    return max(vol, m.get("event_volume_24h", 0) or 0)


def score_market(m: dict) -> float:
    """
    Composite buzz score prioritising:
      1. Big absolute price moves (breaking news signal)
      2. High 24h volume (money rushing in = hot topic)
      3. Total volume (legitimacy / market size)
      4. Conviction probability (crowd has picked a side = more actionable)
      5. Closing soon (urgency)
      6. Recency surge (24h vol spike vs total)
      7. Trade eligibility bonus (aligns hero with paper portfolio gate)
      8. Platform curation signal — Polymarket featured flag (+6pts)
      9. Kalshi bid-ask spread signal — tight spread = liquid market (+0–1pt)
     10. Trending topic match — Wikipedia + Google Trends overlap (+2pt/match, cap +8pt)
     11. US audience relevance — US politics/sports/companies +4pts, global topics +2pts
     12. Resolution distance penalty — far-future markets penalized: -0.5pt (30-90d),
         -2pts (90-180d), -4pts (180d+). Hero should be about what's happening NOW.

    Upgrade notes (Mar 7 2026):
      - move_score cap raised 20→30pts: better discrimination between 6pt moves (noise)
        and 25pt moves (breaking news). Old cap made them near-identical.
      - vol_24h_score weight doubled (×3→×6): money rushing in is the best real-time
        relevance signal. Was underweighted vs move_score.
      - prob_interest reshaped: OLD formula rewarded 50% (coin flips). NEW formula
        rewards conviction — markets at 70%+ or 30%- score highest because the crowd
        has picked a side and the story is clearer. Inverted V shape → U shape.
      - trade_bonus: +1.5pt if market qualifies for paper portfolio (prob ≥65 or ≤35).
        Directly aligns hero selection with the 65/35 trade gate so the hero is
        more likely to also generate a paper trade.

    Upgrade notes (Mar 8 2026):
      - featured_bonus: +6pts if Polymarket has flagged the event as featured (raised
        from +2 on Mar 10 — at +2 it couldn't compete with a 10pt move_score). Their
        editorial team curates this — it's a strong signal the market is timely/relevant.
      - spread_signal: Kalshi bid-ask spread (yes_ask - yes_bid) is a direct liquidity
        measure. A 2pt spread means the market is actively traded; a 20pt spread means
        thin order book. Score: max(0, 1 - spread/10) gives 1pt at 0 spread, 0pt at 10+.
        Only applies to Kalshi markets (Polymarket uses AMM, no spread concept).

    Upgrade notes (Mar 10 2026):
      - 7-day repeat block: hero_history extended from 3 to 7 days. After Ubisoft
        appeared as hero 4/6 days, it was clear 3 days wasn't enough — once the
        penalty expired the same topic cycled right back in. Days 4-7 get -100pts,
        a near-absolute block for the rest of the week.

    Upgrade notes (Mar 28 2026):
      - move_cap tightened for <$50K 24h markets: cap drops from 12pts to 6pts.
        Low-activity markets were maxing the cap on noise moves (Tom Steyer +4.2pts,
        $45K 24h scoring 10.5 on move_score alone). At $50K+ the cap stays 12-30.
      - Resolution distance penalty added (signal #12): markets closing >180 days
        out now get -4pts, keeping hero picks focused on live/breaking stories.
      - pick_hero() fresh_movers gate: removed the 1pt minimum change requirement
        from volume gates. $500K+ 24h IS the story, even with 0pt price change.
        This was blocking Iran ($3.5M 24h, featured) and March Madness games from
        entering the primary hero pool while Tom Steyer ($45K 24h, 4.2pt) won.
    """
    abs_change  = abs(m["change_pts"])
    # For tournament markets, use the larger of individual contract volume or event
    # aggregate. NCAA team contracts split $19M (Poly) / $163M (Kalshi) across many
    # contracts — using event_volume restores the full event scale for scoring.
    volume      = max(m["volume"], m.get("event_volume", 0))
    volume_24h  = attention_24h(m)
    prob        = m["prob"]

    # 1. Price-move signal — volume-tiered cap (tightened Mar 28 2026).
    #    A 15pt move on $55K 24h is a thinner signal than 15pts on $1M.
    #    Thin markets were dominating hero via big % swings on low activity
    #    (e.g. Tom Steyer +4.2pts, $45K 24h beating Iran $3.5M 24h 0pt move).
    #    Cap now scales more aggressively with 24h volume:
    #      < $50K 24h  → cap 6pts   (low-activity: moves are mostly noise)
    #      $50K–$75K   → cap 12pts  (mid-low, was cap for all <$75K)
    #      $75K–$250K  → cap 20pts  (mid-tier active markets)
    #      $250K+      → cap 30pts  (large, well-traded markets)
    if volume_24h >= 250_000:
        move_cap = 30.0
    elif volume_24h >= 75_000:
        move_cap = 20.0
    elif volume_24h >= 50_000:
        move_cap = 12.0
    else:
        move_cap = 6.0   # <$50K 24h: cap cut in half — low-activity moves are noise
    move_score = min(abs_change * 2.5, move_cap)

    # 2. 24h volume surge — doubled weight (0–6 pts, was 0–3 pts).
    #    A market with $500K rushing in today is very hot — this was underweighted.
    vol_24h_score = math.log10(max(volume_24h, 1)) / 10 * 6

    # 3. Total volume legitimacy (0–2 pts)
    vol_total_score = math.log10(max(volume, 1)) / 10

    # 4. Conviction probability — U-shape rewards markets where crowd has picked a side.
    #    OLD: 1 - abs(prob-50)/50  → peaked at 50% (coin flip), penalised 70%+ markets
    #    NEW: (abs(prob-50)/50)^0.6 → peaks at 0%/100%, rewards 65%+ and 35%- markets
    #    Scaled 0–1pt. Markets at 70% score ~0.74; markets at 50% score 0.
    prob_interest = (abs(prob - 50) / 50) ** 0.6

    # 5. Trade eligibility bonus — aligns hero selection with paper portfolio gate.
    #    Markets qualifying for a trade (≥65% or ≤35%) get a direct boost so the
    #    hero pick and the portfolio pick stay in sync.
    trade_bonus = 1.5 if (prob >= 65 or prob <= 35) else 0.0

    # 6. Urgency bonus — closing within 7 days gets up to 1.5 pts
    urgency = 0.0
    raw_end = m.get("end_date_raw", "")
    if raw_end:
        days = days_until_close(raw_end)
        if days is not None and 0 < days <= 7:
            urgency = 1.5 * (1 - days / 7)

    # 7. Recency bonus — 24h/total vol ratio spike signals breaking story
    recency_bonus = 0.0
    if volume > 0 and volume_24h > 0:
        ratio = volume_24h / volume
        if ratio > 0.15:   # >15% of all volume in last 24h = breaking
            recency_bonus = min(ratio * 5, 3.0)

    # 8. Platform curation signal — editorial teams at Poly and/or Kalshi spotlighted this.
    #    Single platform: +20pts. Both platforms agree: +35pts (near-override).
    #    Two competing exchanges independently choosing the same market is strong signal
    #    that it's the story a general audience cares about right now (e.g. NBA Finals).
    #    Raised from +10/+25 (Jun 8): a -26pt tennis swing was scoring ~40 on move alone,
    #    drowning out an $836K featured NBA Finals market. +20 single / +35 dual ensures
    #    editorially curated markets reliably beat niche sports noise.
    poly_feat   = bool(m.get("featured", False))
    kalshi_feat = bool(m.get("kalshi_featured", False))
    if poly_feat and kalshi_feat:
        featured_bonus = 35.0   # consensus: both platforms spotlighting it
    elif poly_feat or kalshi_feat:
        featured_bonus = 20.0   # one platform's editorial pick
    else:
        featured_bonus = 0.0
    # A curation flag only matters if people are actually trading it today. A featured
    # market with under $25K of event activity in 24h gets a quarter of the bonus.
    if featured_bonus and volume_24h < HERO_MIN_ATTENTION_24H:
        featured_bonus *= 0.25

    # 8b. Platform trending rank. Polymarket and Kalshi have far more traffic data than we do
    #     on what deserves the top of a page. Polymarket rank = position in its 24h-volume
    #     ordering; Kalshi rank = series ranked by combined 24h volume (approximation).
    #     Top 3: +12, top 10: +8, top 25: +4. Sports get half (their own tuning applies).
    def _rank_pts(rank):
        if not rank:
            return 0.0
        return 12.0 if rank <= 3 else 8.0 if rank <= 10 else 4.0 if rank <= 25 else 0.0
    trend_pts = _rank_pts(m.get("poly_trend_rank")) + _rank_pts(m.get("kalshi_trend_rank"))
    trend_rank_bonus = min(trend_pts, 15.0) * (0.5 if is_sports_market(m) else 1.0)

    # 9. Kalshi bid-ask spread signal — tight spread means active order book.
    #    Formula: max(0, 1 - spread/10) → 1pt at 0 spread, 0pt at 10+ spread.
    #    Kalshi-only (Polymarket uses AMM, spread not applicable).
    spread_signal = 0.0
    if m.get("source") == "Kalshi":
        spread = m.get("spread")
        if spread is not None:
            spread_signal = max(0.0, 1.0 - spread / 10.0)

    # 10. Trending topic match — pre-computed in main() via compute_trends_bonus().
    #     +2pts per matching trending topic (Wikipedia + Google Trends), capped at +8pts.
    #     Lifts markets that are both financially active AND what people are searching for.
    trends_bonus = m.get("trends_bonus", 0.0)

    # 11. US audience relevance bonus — The Prob targets American traders.
    #     Prevents niche international markets (German state elections, French
    #     mayoral races) from beating US/global topics for hero or trade picks.
    #     Pre-computed via us_audience_bonus() above.
    us_bonus = us_audience_bonus(m)

    # 12. Resolution distance penalty — hero should be about what's happening NOW.
    #     Far-future markets (closing months out) are less compelling as daily hero.
    #     A 4pt move on a Nov 2026 market is less exciting than $3.5M flowing into
    #     a market that resolves in 3 days. Penalty scales with months out:
    #       > 180 days  (6+ months):  -4pts  heavy penalty
    #       > 90 days   (3-6 months): -2pts
    #       > 30 days   (1-3 months): -0.5pt slight nudge
    #       ≤ 30 days: no penalty (short-term markets are fine)
    resolution_penalty = 0.0
    if raw_end:
        days_out = days_until_close(raw_end)
        if days_out is not None:
            if days_out > 180:
                resolution_penalty = -4.0
            elif days_out > 90:
                resolution_penalty = -2.0
            elif days_out > 30:
                resolution_penalty = -0.5

    return (move_score + vol_24h_score + vol_total_score + prob_interest
            + trade_bonus + urgency + recency_bonus
            + featured_bonus + trend_rank_bonus + spread_signal + trends_bonus + us_bonus
            + resolution_penalty)

def get_series_key(m: dict) -> str:
    """
    Normalize a market slug to its parent event series for deduplication.
    Strips date suffixes, price ranges, and dangling prepositions so that
    variants like "Iran by Mar 7" and "Iran by Mar 31" collapse to the same key.
    """
    slug = m.get("slug", "")
    if m["source"] == "Kalshi":
        return m.get("url", slug)
    key = re.sub(
        r'-(20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]|january|february|march|'
        r'april|may|june|july|august|september|october|november|december).*$',
        '', slug
    )
    key = re.sub(r'-(above|below|between|over|under)[-0-9a-z]*$', '', key)
    key = re.sub(r'-[0-9]+-[0-9]+.*$', '', key)
    key = re.sub(r'-[0-9]+.*$', '', key)
    key = re.sub(r'-(reach|dip|hit|drop|fall|rise|surge|crash|pump|dump)(-to|-by)?$', '', key)
    # Strip dangling prepositions left after date removal: "-by", "-in", "-before", "-after", "-on"
    key = re.sub(r'-(by|in|before|after|on|through|within)$', '', key)
    return key or " ".join(m.get("question", "").lower().split()[:5])


def get_topic_key(m: dict) -> str:
    """
    Coarser deduplication for hero selection only.
    Strips stopwords, date/time phrases, and common question scaffolding,
    then returns the 4 most meaningful remaining words as a topic fingerprint.

    Goal: "US strikes Iran by Mar 7" and "US or Israel strike Iran by Mar 31"
    should both produce a key containing "iran" and "strike/strikes" so they
    collapse to one topic and only the best variant competes for hero.
    """
    q = m.get("question", "").lower()

    # Remove date phrases and resolution windows
    q = re.sub(
        r'\b(by|before|after|in|on|through|within|until)\s+'
        r'(january|february|march|april|may|june|july|august|september|october|november|december)'
        r'[^?]*',
        '', q
    )
    q = re.sub(r'\b(by|before|after|in|on)\s+20\d\d\b', '', q)
    q = re.sub(r'\b20\d\d(-\d\d(-\d\d)?)?\b', '', q)
    q = re.sub(r'\b(q[1-4]|fy\d+|h[12])\b', '', q)

    # Strip question scaffolding and stopwords
    stopwords = {
        'will', 'would', 'can', 'does', 'is', 'are', 'has', 'have',
        'did', 'was', 'were', 'the', 'a', 'an', 'or', 'and', 'to',
        'be', 'been', 'being', 'its', 'it', 'of', 'for', 'as',
        'at', 'by', 'from', 'with', 'that', 'this', 'not',
    }

    # Strip price targets and numeric thresholds BEFORE tokenizing.
    # Without this, "Bitcoin dip to $45,000" and "Bitcoin reach $120,000" produce
    # different keys because the dollar amounts survive as distinct tokens.
    # Goal: all "Bitcoin price direction" questions collapse to the same fingerprint.
    q = re.sub(r'\$[\d,]+(?:\.\d+)?[KkMmBb]?', '', q)   # $45,000 / $2.5M / $80K
    q = re.sub(r'\b[\d,]+(?:\.\d+)?[KkMmBb]?\b', '', q) # bare numbers / 45000 / 1.5m

    # Normalize price-direction verbs → "price" so "dip to", "reach", "hit", "surge past" all merge
    q = re.sub(r'\b(dip|dips|reach|reaches|hit|hits|drop|drops|fall|falls|rise|rises|'
               r'surge|surges|crash|crashes|pump|pumps|dump|dumps|above|below|exceed|'
               r'exceeds|cross|crosses|touch|touches)\b', 'price', q)

    # Normalize verb forms
    q = re.sub(r'\bstrikes\b', 'strike', q)
    q = re.sub(r'\bstruck\b', 'strike', q)
    q = re.sub(r'\bnominated\b', 'nominate', q)
    q = re.sub(r'\bacquired\b', 'acquire', q)
    # Normalize actor coalitions: "us or israel", "us and allies", etc. → "us"
    # These all represent the same geopolitical actor for topic purposes
    q = re.sub(r'\bus (or|and) israel\b', 'us', q)
    q = re.sub(r'\bisrael (or|and) us\b', 'us', q)
    q = re.sub(r'\bthe us\b', 'us', q)
    q = re.sub(r'\bthe united states\b', 'us', q)
    q = re.sub(r'\bunited states\b', 'us', q)

    words = [w.strip('?,.()') for w in q.split() if w.strip('?,.()') not in stopwords and len(w) > 1]
    # Sort so "iran strike" and "strike iran" produce the same key
    key_words = sorted(words[:4])  # 4-word cap keeps fingerprint coarse enough to catch near-synonyms
    return " ".join(key_words)

def get_mover_anchor(m: dict) -> str:
    """
    2-word topic anchor for movers dedup. Picks the two rarest/longest content
    words so that 'Trump blockade of Strait of Hormuz' and 'Strait of Hormuz
    traffic returns' both anchor on 'hormuz strait' rather than names.
    """
    q = m.get("question", "").lower()
    q = re.sub(r'\b20\d\d\b', '', q)
    q = re.sub(r'\$[\d,]+[kmb]?', '', q)
    # Generic words that add no topic signal
    stopwords = {
        'will', 'would', 'can', 'does', 'is', 'are', 'has', 'have', 'did',
        'was', 'were', 'the', 'a', 'an', 'or', 'and', 'to', 'be', 'been',
        'its', 'it', 'of', 'for', 'as', 'at', 'by', 'from', 'with', 'that',
        'this', 'not', 'any', 'all', 'win', 'wins', 'won', 'vs', 'end',
        'june', 'july', 'august', 'before', 'after', 'through', 'normal',
        'return', 'returns', 'traffic', 'announce', 'lifted', 'send', 'transit',
        # Common actor names that obscure the real topic
        'trump', 'donald', 'biden', 'harris', 'united', 'states', 'america',
        # Action/event verbs that aren't the topic (the noun is)
        'blockade', 'strike', 'invade', 'attack', 'confirm', 'announce',
        'agree', 'sign', 'lift', 'impose', 'sanction', 'release',
    }
    words = [w.strip('?,.()') for w in q.split()
             if len(w.strip('?,.()')) > 3 and w.strip('?,.()') not in stopwords]
    # Prefer longer words (more specific entity names) over shorter ones
    words.sort(key=len, reverse=True)
    return ' '.join(sorted(words[:2]))


# ── HERO SELECTION ───────────────────────────────────────────────────────────

def pick_hero(markets: list[dict], recent_topics: list[str] | None = None,
              recent_categories: list[str] | None = None) -> dict | None:
    """
    The hero is the single most buzzworthy non-sports market.

    Scoring = buzz_score - repeat_penalty - category_penalty
      - Pure market signal: no category bonus — biggest mover wins
      - Hard staleness gate: must have moved >= HERO_MIN_CHANGE_PTS in 24h
      - Series deduplication: only highest-move variant of each topic enters
      - Rolling 7-day repeat penalty: any topic that won in the last 7 days
        gets escalating penalty [40,70,90,100,100,100,100pts]
      - Category diversity penalty: -10pts if same display_category won yesterday,
        -5pts if it won 2 days ago. Soft nudge toward editorial variety.

    Fallback: if nothing clears the staleness gate, use any mover >= 1 pt.
    Final fallback: best candidate regardless of movement.
    """
    recent_topics     = recent_topics or []
    recent_categories = recent_categories or []
    base_candidates = [
        m for m in markets
        # Volume gate: use whichever is larger — individual contract volume or the
        # parent event aggregate. For tournaments (NCAA, NBA playoffs) individual
        # team contracts split a large event total: NCAA $19M Poly / $163M Kalshi
        # shows as $550K per Poly contract or ~$11M per Kalshi contract. Using
        # event_volume collapses these back to the true event scale.
        if (max(m["volume"], m.get("event_volume", 0)) >= HERO_MIN_VOLUME
            or (is_sports_market(m) and m.get("volume_24h", 0) >= HERO_SPORTS_MIN_VOLUME_24H))
        and attention_24h(m) >= (HERO_MIN_24H_VOLUME if is_sports_market(m) else HERO_MIN_ATTENTION_24H)  # must be actively trading TODAY
        and not is_effectively_resolved(m)
        and not is_past_close(m)
        and not is_junk_market(m)
        and not is_range_bucket_market(m)   # range buckets are misleading as hero
        and not is_esports_market(m)        # esports excluded — low general audience relevance
        and (not is_sports_market(m)
             or max(m["volume"], m.get("event_volume", 0)) >= HERO_SPORTS_MIN_VOLUME
             or m.get("volume_24h", 0) >= HERO_SPORTS_MIN_VOLUME_24H)  # hot tournament markets
    ]

    def hero_score(m: dict) -> float:
        base = score_market(m)
        # Cumulative repeat penalty: scales by how recently the topic won.
        # recent_topics is ordered [yesterday, 2 days ago, ...up to 7 days ago].
        if recent_topics:
            key = get_topic_key(m)
            for i, topic in enumerate(recent_topics):
                if key == topic:
                    penalty = HERO_REPEAT_PENALTY_PER_DAY[min(i, len(HERO_REPEAT_PENALTY_PER_DAY) - 1)]
                    # Dominant story relief: cap repeat penalty for actively-traded markets.
                    # Gate 1: high move AND volume (breaking news relief)
                    # Gate 2: sports/finance with massive 24h volume ($500K+) even without a big move
                    #   — the Knicks in the Finals is still the story even if odds held flat
                    if (m.get("volume_24h", 0) >= 300_000
                            and abs(m.get("change_pts", 0)) >= 20):
                        penalty = min(penalty, 40.0)
                    # Gate 3: event-level attention of $250K+ in 24h (e.g. a blockbuster's
                    # release day). The story is still the story; don't bury it.
                    elif attention_24h(m) >= 250_000:
                        penalty = min(penalty, 40.0)
                    elif (m.get("volume_24h", 0) >= 500_000
                          and m.get("display_category", "") in ("Sports", "Finance", "Politics")):
                        penalty = min(penalty, 40.0)
                    base -= penalty
                    break
        # Category diversity penalty: soft nudge toward editorial variety.
        # -10pts if same category won yesterday, -5pts if it won 2 days ago.
        # Not a hard block — a big enough move can still overcome this.
        if recent_categories:
            cat = m.get("display_category", "")
            if cat and cat == recent_categories[0]:
                base -= 10.0
            elif cat and len(recent_categories) > 1 and cat == recent_categories[1]:
                base -= 5.0
        # Tournament activity bonus: tiered by 24h volume — more money = bigger story.
        # $1M+: Finals/championship game happening RIGHT NOW → +20pts
        # $250K+: Major tournament game → +12pts
        # $75K+:  Active tournament market → +8pts
        vol24 = m.get("volume_24h", 0)
        if is_sports_market(m):
            if vol24 >= 1_000_000:
                base += 20.0
            elif vol24 >= 250_000:
                base += 12.0
            elif vol24 >= HERO_SPORTS_VOLUME_GATE:
                base += 8.0

        # Unfeatured sports move cap: prevent a random tennis/golf match with a big
        # price swing (e.g. -26pt HSBC) from beating genuinely newsworthy markets.
        # If a sports market has no platform curation signal, cap its contribution
        # from price movement at 15pts. Featured sports markets are uncapped.
        poly_feat_h   = bool(m.get("featured", False))
        kalshi_feat_h = bool(m.get("kalshi_featured", False))
        if is_sports_market(m) and not poly_feat_h and not kalshi_feat_h:
            # Recalculate what the move_score component contributed and cap it
            change = abs(m.get("change_pts", 0))
            raw_move = min(change, 30.0) * (3.0 if change >= 15 else (2.0 if change >= 5 else 1.5))
            capped_move = min(raw_move, 15.0)
            # Subtract the excess move score above the cap
            excess = raw_move - capped_move
            if excess > 0:
                base -= excess

        return base

    # Topic-level dedup for hero: collapse all variants of the same real-world
    # event into a single candidate. Uses get_topic_key (coarser than series key)
    # so that "US strikes Iran by Mar 7" AND "US or Israel strike Iran by Mar 31"
    # both count as one "iran strike" topic.
    # IMPORTANT: pick the highest-buzz variant (not highest total volume) so that
    # a -69pt mover beats a stale +1pt variant of the same topic.
    seen_topics: dict[str, dict] = {}
    for m in base_candidates:
        key = get_topic_key(m)
        existing = seen_topics.get(key)
        if existing is None:
            seen_topics[key] = m
        else:
            # Prefer the variant with the bigger absolute price move today.
            # Tiebreak on hero_score (buzz score minus any repeat penalty).
            if abs(m["change_pts"]) > abs(existing["change_pts"]):
                seen_topics[key] = m
            elif abs(m["change_pts"]) == abs(existing["change_pts"]) and hero_score(m) > hero_score(existing):
                seen_topics[key] = m
    deduped_candidates = list(seen_topics.values())

    # Primary pool: markets that moved meaningfully today,
    # OR high-volume markets where money is clearly flowing even without a big price move.
    #
    # KEY FIX (Mar 28 2026): The old conditions required a minimum price change (1pt) even
    # on $500K+ 24h markets. This excluded Iran ($3.5M 24h, -0.5pt) and March Madness games
    # ($3.4M 24h, 0pt) from fresh_movers entirely, letting tiny low-volume markets with any
    # 3pt move (Tom Steyer, $45K 24h) win hero by default.
    #
    # Fix: volume IS the signal. If $500K+ is flowing in 24h, that IS a live story regardless
    # of whether the price has moved. Same for sports games: $75K+ on a live game means it's
    # happening RIGHT NOW. Remove the minimum change requirements from volume gates.
    fresh_movers = [
        c for c in deduped_candidates
        if abs(c["change_pts"]) >= HERO_MIN_CHANGE_PTS          # meaningful price move, OR
        or attention_24h(c) >= HERO_VOLUME_GATE                 # $500K+ 24h: money IS the story
        or (is_sports_market(c) and c.get("volume_24h", 0) >= HERO_SPORTS_VOLUME_GATE)  # live game/tournament
    ]

    # Fallback pool 1: anything with any movement
    soft_movers = [c for c in deduped_candidates if abs(c["change_pts"]) >= 1]

    pool = fresh_movers or soft_movers or deduped_candidates

    if not pool:
        return None, []

    winner = max(pool, key=hero_score)

    # Debug output so you can see why a market won
    print(f"\n  Hero selection pool: {len(pool)} unique topics (gates: ≥{HERO_MIN_CHANGE_PTS}pt move OR ≥${HERO_VOLUME_GATE//1000}K 24h vol OR sports ≥${HERO_SPORTS_VOLUME_GATE//1000}K 24h, deduped from {len(base_candidates)} candidates)")
    if recent_topics:
        print(f"  Repeat penalty (cumulative: {HERO_REPEAT_PENALTY_PER_DAY}) applied to: {recent_topics}")
    # Trending trio: max 2 per category so one franchise can't fill the whole carousel.
    ranked = sorted(pool, key=hero_score, reverse=True)
    top3, cat_counts = [], {}
    for c in ranked:
        cat = c.get("display_category", "")
        if cat_counts.get(cat, 0) >= 2:
            continue
        top3.append(c)
        cat_counts[cat] = cat_counts.get(cat, 0) + 1
        if len(top3) == 3:
            break
    for c in ranked:
        if len(top3) == 3:
            break
        if c not in top3:
            top3.append(c)
    for i, m in enumerate(top3):
        penalty = 0
        if recent_topics:
            key = get_topic_key(m)
            for j, topic in enumerate(recent_topics):
                if key == topic:
                    penalty = HERO_REPEAT_PENALTY_PER_DAY[min(j, len(HERO_REPEAT_PENALTY_PER_DAY) - 1)]
                    break
        penalty_str = f" - repeat={penalty}" if penalty else ""
        print(f"    {'* ' if i == 0 else '  '}{m['question'][:60]}")
        print(f"       buzz={score_market(m):.1f}{penalty_str} = total={hero_score(m):.1f} | Δ={m['change_pts']}pts vol={m['volume_fmt']}")

    return winner, top3

# ── CATEGORY MAPPING ─────────────────────────────────────────────────────────

def kalshi_category_from_question(question: str) -> str:
    """Keyword-based fallback for Kalshi markets with empty category strings."""
    q = question.lower()
    sports_kw = [
        "nba", "nfl", "mlb", "nhl", "nba finals", "super bowl", "world series",
        "wimbledon", "us open", "french open", "roland garros", "australian open",
        "masters", "pga", "golf", "tennis", "soccer", "football", "basketball",
        "baseball", "hockey", "mls", "premier league", "champions league", "la liga",
        "bundesliga", "serie a", "ufc", "mma", "wrestling", "olympics", "world cup",
        "copa", "euro ", "ncaa", "march madness", "playoffs", "championship",
        "vs.", " vs ", "game ", "match ", "open:", "prix", "gp ", "formula",
        "knicks", "lakers", "celtics", "warriors", "spurs", "nets", "bulls",
        "patriots", "cowboys", "eagles", "chiefs", "packers", "yankees", "red sox",
        "cubs", "dodgers", "mets", "braves", "astros", "thunder", "cavaliers",
    ]
    finance_kw = [
        "ipo", "stock", "nasdaq", "s&p", "dow jones", "gdp", "recession",
        "fed rate", "interest rate", "inflation", "bitcoin", "ethereum", "crypto",
        "microstrategy", "spacex valuation", "market cap", "earnings", "revenue",
        "merger", "acquisition", "bankruptcy", "sec", "treasury", "bonds",
    ]
    tech_kw = [
        "ai model", "openai", "anthropic", "google", "microsoft", "apple", "meta",
        "nvidia", "deepseek", "gpt", "chatgpt", "gemini", "claude", "llm",
        "spacex", "starship", "starlink", "tesla", "neuralink", "robot",
        "software", "chip", "semiconductor", "cybersecurity", "quantum",
    ]
    culture_kw = [
        "oscar", "grammy", "emmy", "golden globe", "award", "movie", "film",
        "tv show", "album", "song", "music", "celebrity", "kardashian",
        "eurovision", "viral", "streaming", "netflix", "disney", "box office",
    ]
    for kw in sports_kw:
        if kw in q:
            return "Sports"
    for kw in finance_kw:
        if kw in q:
            return "Finance"
    for kw in tech_kw:
        if kw in q:
            return "Technology"
    for kw in culture_kw:
        if kw in q:
            return "Culture"
    return "World"


KALSHI_CATEGORY_MAP = {
    # Empty string handled by kalshi_category_from_question() — do not add "" here
    # Politics
    "Politics":               "Politics",
    "Elections":              "Politics",
    # Business/Finance
    "Economics":              "Finance",
    "Finance":                "Finance",
    "Financials":             "Finance",
    "Companies":              "Finance",
    "Big Tech & Business":    "Finance",
    # Tech — Kalshi API uses these subcategory strings
    "Technology":             "Technology",
    "Science and Technology": "Technology",
    "Tech & Science":         "Technology",
    "Tech and Science":       "Technology",
    "Science":                "Technology",
    "AI":                     "Technology",
    "Space":                  "Technology",
    "Education":              "Technology",
    "Energy":                 "Technology",
    "Medicine":               "Technology",
    "Physics & Math":         "Technology",
    # Crypto
    "Crypto":                 "Crypto",
    "Cryptocurrency":         "Crypto",
    # Sports — Kalshi uses sport-specific subcategories, not the parent "Sports"
    "Sports":                 "Sports",
    "Basketball":             "Sports",
    "Baseball":               "Sports",
    "Football":               "Sports",
    "Soccer":                 "Sports",
    "Tennis":                 "Sports",
    "Hockey":                 "Sports",
    "Golf":                   "Sports",
    "MMA":                    "Sports",
    "Cricket":                "Sports",
    "Esports":                "Sports",
    "Motorsport":             "Sports",
    "Boxing":                 "Sports",
    "Rugby":                  "Sports",
    # Culture — Kalshi subcategories
    "Culture":                "Culture",
    "Entertainment":          "Culture",
    "Social":                 "Culture",
    "Mentions":               "Culture",
    "Movies":                 "Culture",
    "Music":                  "Culture",
    "Awards":                 "Culture",
    "Television":             "Culture",
    "People":                 "Culture",
    "Video Games":            "Culture",
    "Love Island":            "Culture",
    # World/Other
    "Climate and Weather":    "World",
    "Climate":                "World",
    "Weather":                "World",
    "World":                  "World",
    "Health":                 "World",
}

POLITICS_KEYWORDS = [
    "president", "congress", "senate", "election", "vote",
    "trump", "biden", "harris", "republican", "democrat",
    "government", "prime minister", "minister", "parliament",
    "tariff", "executive order", "supreme court", "impeach",
    "fed chair", "cabinet", "orbán", "orban", "zelensky",
    "ceasefire", "sanctions", "nato", "un security",
]
FINANCE_KEYWORDS = [
    "fed ", "interest rate", "inflation", "gdp", "recession",
    "unemployment", "treasury", "rate cut", "rate hike",
    "fomc", "cpi", "jobs report", "s&p", "nasdaq", "dow",
    "ipo", "acquisition", "merger", "stock price", "market cap",
    "earnings", "revenue", "valuation", "bankrupt",
]
TECH_KEYWORDS = [
    "artificial intelligence", "chatgpt", "gpt", "openai",
    "spacex", "starship", "apple", "google", "microsoft",
    "tesla", "meta ", "nvidia", "semiconductor", "chip",
    "self-driving", "autonomous", "deepmind", "anthropic",
]
CRYPTO_KEYWORDS = [
    "bitcoin", "btc", "ethereum", "eth", "solana", "sol",
    "crypto", "token", "altcoin", "defi", "nft", "blockchain",
    "coinbase", "binance", "stablecoin", "memecoin", "web3",
]
CULTURE_KEYWORDS = [
    "oscar", "academy award", "emmy", "grammy", "golden globe",
    "bafta", "tony award", "best picture", "best actor", "best actress",
    "best director", "best supporting", "best costume", "best score",
    "survivor", "bachelor", "bachelorette", "reality tv",
    "super bowl halftime", "world cup winner", "miss universe",
    "box office", "box-office", "movie", "film", "album",
    "chart", "billboard", "spotify", "streaming",
    "frankenstein", "sinners", "hamnet", "wicked",
    "nfl draft", "nba draft", "mlb draft",
    "pope", "dalai lama", "king charles", "royal",
    "taylor swift", "beyonce", "kanye", "drake",
]
WORLD_KEYWORDS = [
    "strike", "war", "ceasefire", "military", "troops",
    "iran", "russia", "ukraine", "china", "north korea",
    "missile", "nuclear", "sanctions", "treaty",
]

def get_category_label(m: dict) -> str:
    """Fallback only — Polymarket markets should already have display_category from poly_category_from_tags."""
    if m["source"] == "Kalshi":
        raw = m.get("category", "World")
        return KALSHI_CATEGORY_MAP.get(raw, "World")
    # Polymarket safety net
    if is_sports_market(m):
        return "Sports"
    slug = m.get("slug", "").lower()
    if any(slug.startswith(p) for p in ["btc-","eth-","crypto-","bitcoin-","solana-","xrp-"]):
        return "Crypto"
    return "World"

# ── MOVER SELECTION ──────────────────────────────────────────────────────────

def pick_movers(markets: list[dict], exclude_slug: str = "") -> list[dict]:
    candidates = [
        m for m in markets
        if m["slug"] != exclude_slug
        and not is_effectively_resolved(m)
        and not is_past_close(m)
        and not is_junk_market(m)
        and not is_range_bucket_market(m)   # exclude :: separator markets (e.g. Kalshi shutdown length buckets)
        and (abs(m["change_pts"]) > 0 or m["source"] == "Kalshi")
        # Must have real activity today — filters markets with big historic moves but no
        # current trading (e.g. Anduril -22pts on $1K 24h, DHS funding -6pts on $1K 24h).
        # Kalshi markets get a lower threshold ($1K min vs Polymarket's $2.5K) because
        # their volumes are structurally smaller than Polymarket.
        and (m.get("volume_24h", 0) >= HERO_MIN_24H_VOLUME or
             (m["source"] == "Kalshi" and m.get("volume_24h", 0) >= 1_000))
    ]
    candidates.sort(key=score_market, reverse=True)

    # Deduplicate by event series and topic anchor
    seen_series: dict[str, bool] = {}
    seen_anchors: dict[str, bool] = {}
    deduped = []
    for c in candidates:
        slug = c.get("slug", "")
        if c["source"] == "Kalshi":
            series_key = c.get("url", slug)
        else:
            series_key = re.sub(
                r'-(20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]|january|february|march|'
                r'april|may|june|july|august|september|october|november|december).*$',
                '', slug
            )
        if not series_key:
            series_key = " ".join(c["question"].lower().split()[:5])
        anchor = get_mover_anchor(c)
        if series_key in seen_series or (anchor and anchor in seen_anchors):
            continue
        seen_series[series_key] = True
        if anchor:
            seen_anchors[anchor] = True
        c["display_category"] = c.get("display_category") or get_category_label(c)
        deduped.append(c)

    # Score floor: filter out markets with negative composite scores.
    # These are far-future Kalshi markets with tiny volume + no real movement
    # (resolution_penalty brings them below zero). Not worth showing as movers.
    deduped = [c for c in deduped if score_market(c) >= 0]

    # Slot layout: Culture replaces World — World slot rarely had good candidates
    # (mostly obscure Kalshi markets with far future resolution dates).
    slot_categories = ["Politics", "Sports", "Finance", "Culture", "Technology", "Sports"]
    result = []
    used_slugs = set()
    sports_count = 0
    MAX_SPORTS_IN_MOVERS = 2

    # Minimum score to fill any slot — keeps weak/stale markets out even when
    # a slot category has no ideal candidate. Markets below this floor are skipped
    # entirely rather than shown as editorial picks.
    MIN_SLOT_SCORE = 5.0

    for slot_cat in slot_categories:
        filled = False
        for c in deduped:
            if c["slug"] in used_slugs:
                continue
            if c["display_category"] == slot_cat and score_market(c) >= MIN_SLOT_SCORE:
                if slot_cat == "Sports" and sports_count >= MAX_SPORTS_IN_MOVERS:
                    break
                result.append(c)
                used_slugs.add(c["slug"])
                if slot_cat == "Sports":
                    sports_count += 1
                filled = True
                break
        if not filled:
            # Fallback: use the next best market from any category, but still enforce floor
            for c in deduped:
                if (c["slug"] not in used_slugs and c["display_category"] != "Sports"
                        and score_market(c) >= MIN_SLOT_SCORE):
                    result.append(c)
                    used_slugs.add(c["slug"])
                    filled = True
                    break
            if not filled:
                for c in deduped:
                    if c["slug"] not in used_slugs and score_market(c) >= MIN_SLOT_SCORE:
                        if is_sports_market(c) and sports_count >= MAX_SPORTS_IN_MOVERS:
                            continue
                        result.append(c)
                        used_slugs.add(c["slug"])
                        if is_sports_market(c):
                            sports_count += 1
                        break

    # Fill remaining slots beyond the 6-slot layout up to TOP_MOVERS_COUNT.
    # The slot layout only covers 6 categories; extra slots get the next best
    # markets by score regardless of category (sports cap still applies).
    while len(result) < TOP_MOVERS_COUNT:
        filled = False
        for c in deduped:
            if c["slug"] in used_slugs:
                continue
            if is_sports_market(c) and sports_count >= MAX_SPORTS_IN_MOVERS:
                continue
            result.append(c)
            used_slugs.add(c["slug"])
            if is_sports_market(c):
                sports_count += 1
            filled = True
            break
        if not filled:
            break  # No more eligible markets

    # Guarantee at least 2 Kalshi markets
    kalshi_count = sum(1 for m in result if m["source"] == "Kalshi")
    if kalshi_count < 2:
        kalshi_needed = 2 - kalshi_count
        for c in deduped:
            if c["slug"] not in used_slugs and c["source"] == "Kalshi":
                non_kalshi_slots = [
                    (i, m) for i, m in enumerate(result)
                    if m["source"] != "Kalshi"
                ]
                if non_kalshi_slots:
                    worst_idx = min(non_kalshi_slots, key=lambda x: score_market(x[1]))[0]
                    used_slugs.discard(result[worst_idx]["slug"])
                    result[worst_idx] = c
                    used_slugs.add(c["slug"])
                    kalshi_needed -= 1
            if kalshi_needed == 0:
                break

    return result[:TOP_MOVERS_COUNT]

# ── TICKER SELECTION ─────────────────────────────────────────────────────────

def pick_ticker(markets: list[dict]) -> list[dict]:
    """
    Ticker: 10 markets by buzz score with:
    - Series dedup (no duplicate date/price variants of same event)
    - Max 3 sports
    - Max 2 from any single category (max 1 for Tech to prevent AI model flood)
    - Resolved and junk markets excluded
    """
    MAX_SPORTS_IN_TICKER = 3
    CATEGORY_CAPS = {
        "Technology": 1,
        "Crypto":     2,
        "Politics":   2,
        "Finance":    2,
        "World":      2,
        "Culture":    1,
        "Sports":     3,
    }
    DEFAULT_CAP = 2

    scored = sorted(
        [m for m in markets if not is_effectively_resolved(m) and not is_past_close(m) and not is_junk_market(m) and not is_range_bucket_market(m)],
        key=score_market, reverse=True
    )

    seen_slugs      = set()
    seen_series     = set()
    category_counts = {}
    sports_count    = 0
    ticker          = []

    for m in scored:
        slug       = m.get("slug", "")
        series_key = get_series_key(m)

        if slug in seen_slugs or series_key in seen_series:
            continue

        is_sport = is_sports_market(m)
        cat      = get_category_label(m)

        if is_sport and sports_count >= MAX_SPORTS_IN_TICKER:
            continue
        cat_cap = CATEGORY_CAPS.get(cat, DEFAULT_CAP)
        if not is_sport and category_counts.get(cat, 0) >= cat_cap:
            continue

        ticker.append(m)
        seen_slugs.add(slug)
        seen_series.add(series_key)
        if is_sport:
            sports_count += 1
        else:
            category_counts[cat] = category_counts.get(cat, 0) + 1

        if len(ticker) >= 10:
            break

    return ticker

# ── HERO EDITORIAL TAKE ──────────────────────────────────────────────────────

def strip_em_dashes(text: str) -> str:
    """House style: never use em dashes. Replace with comma, colon, or period."""
    text = text.replace(" \u2014 ", ", ")
    text = text.replace("\u2014", ", ")
    return text

def generate_daily_take(hero: dict, movers: list[dict]) -> dict:
    """
    Generate 'The Prob's Daily Take' using Claude API.
    Returns a dict with: headline, deck, category_label, sidebar (list of 3 items), date.
    Falls back to template if API unavailable.
    """
    ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

    q      = hero.get("question", "")
    prob   = hero.get("prob", 50)
    change = hero.get("change_pts", 0)
    vol    = hero.get("volume_fmt", "")
    cat    = hero.get("display_category", "World")
    source = hero.get("source", "")

    sidebar_context = ""
    for i, m in enumerate(movers[:3], 1):
        sidebar_context += (
            f"{i}. {m['question']} | "
            f"{m['prob']}% ({'+' if m['change_pts'] > 0 else ''}{m['change_pts']}pts) | "
            f"${m['volume_fmt']} vol | {m.get('display_category','')}\n"
        )

    prompt = f"""You are writing today's featured editorial for The Prob, a prediction markets newsletter.

The Prob's north star: deliver alpha. Help readers make money in prediction markets.
Every line should answer: what moved, why it moved, is the price right, and what's the play.

Today's hero market:
- Question: {q}
- Current odds: {prob}%
- 24h change: {'+' if change > 0 else ''}{change} pts
- Total volume: ${vol}
- Category: {cat}
- Source: {source}

Today's other notable markets:
{sidebar_context}

Write the following in The Prob's voice (sharp, confident, dry wit, no em dashes, active voice):

1. HEADLINE: A punchy headline that signals the alpha opportunity, not just the news. 10-15 words max. Make it feel like insider information, not a press release.

2. DECK: 2-3 sentences. Lead with what moved and why. Then give the sharp take: is the market right or wrong? What would a smart bettor do? No em dashes. No hedging. No filler.

3. CATEGORY_LABEL: One short label like "Deep Dive · Politics" or "Alpha Play · Finance"

4. SIDEBAR_1_HEADLINE: One sharp sentence on market 1. Focus on the alpha angle: what's mispriced, what just moved, what to watch. Not a restatement of the question.
5. SIDEBAR_1_LABEL: Short label showing current odds like "Viking Therapeutics: 40.5%"

6. SIDEBAR_2_HEADLINE: Same alpha-first approach for market 2.
7. SIDEBAR_2_LABEL: Short label with current odds.

8. SIDEBAR_3_HEADLINE: Same for market 3.
9. SIDEBAR_3_LABEL: Short label with current odds.

Respond in this exact format, one item per line:
HEADLINE: ...
DECK: ...
CATEGORY_LABEL: ...
SIDEBAR_1_HEADLINE: ...
SIDEBAR_1_LABEL: ...
SIDEBAR_2_HEADLINE: ...
SIDEBAR_2_LABEL: ...
SIDEBAR_3_HEADLINE: ...
SIDEBAR_3_LABEL: ..."""

    if ANTHROPIC_API_KEY:
        try:
            import requests as req
            r = req.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key":         ANTHROPIC_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type":      "application/json",
                },
                json={
                    "model":      "claude-haiku-4-5-20251001",
                    "max_tokens": 600,
                    "system":     HOUSE_STYLE_PROMPT,
                    "messages":   [{"role": "user", "content": prompt}],
                },
                timeout=25,
            )
            if r.ok:
                raw = r.json()["content"][0]["text"].strip()
                parsed = {}
                key_pattern = re.compile(
                    r'^(HEADLINE|DECK|CATEGORY_LABEL|'
                    r'SIDEBAR_1_HEADLINE|SIDEBAR_1_LABEL|'
                    r'SIDEBAR_2_HEADLINE|SIDEBAR_2_LABEL|'
                    r'SIDEBAR_3_HEADLINE|SIDEBAR_3_LABEL)'
                    r':\s*(.+)$',
                    re.MULTILINE
                )
                for m in key_pattern.finditer(raw):
                    parsed[m.group(1)] = strip_em_dashes(m.group(2).strip())

                now_et = datetime.now(timezone.utc) + timedelta(hours=-5)
                return {
                    "headline":        parsed.get("HEADLINE", q),
                    "deck":            parsed.get("DECK", ""),
                    "category_label":  parsed.get("CATEGORY_LABEL", f"Market Watch · {cat}"),
                    "date":            now_et.strftime("%b %-d, %Y"),
                    "hero_url":        hero.get("url", ""),
                    "sidebar": [
                        {
                            "headline": parsed.get("SIDEBAR_1_HEADLINE", movers[0]["question"] if len(movers) > 0 else ""),
                            "label":    parsed.get("SIDEBAR_1_LABEL", ""),
                            "url":      movers[0].get("url", "") if len(movers) > 0 else "",
                        },
                        {
                            "headline": parsed.get("SIDEBAR_2_HEADLINE", movers[1]["question"] if len(movers) > 1 else ""),
                            "label":    parsed.get("SIDEBAR_2_LABEL", ""),
                            "url":      movers[1].get("url", "") if len(movers) > 1 else "",
                        },
                        {
                            "headline": parsed.get("SIDEBAR_3_HEADLINE", movers[2]["question"] if len(movers) > 2 else ""),
                            "label":    parsed.get("SIDEBAR_3_LABEL", ""),
                            "url":      movers[2].get("url", "") if len(movers) > 2 else "",
                        },
                    ],
                }
            else:
                print(f"  [WARN] Daily Take API failed: {r.status_code} {r.text[:100]}")
        except Exception as e:
            import traceback
            print(f"  [WARN] Daily Take generation failed: {e}")
            traceback.print_exc()

    # Fallback
    now_et = datetime.now(timezone.utc) + timedelta(hours=-5)
    direction = "up" if change > 0 else "down"
    deck = (
        f"The crowd has ${vol} riding on this one. "
        f"Odds are {prob}%, {abs(change)} points {direction} today. "
        f"Here's what the market is telling you."
    )
    return {
        "headline":       q,
        "deck":           strip_em_dashes(deck),
        "category_label": f"Market Watch · {cat}",
        "date":           now_et.strftime("%b %-d, %Y"),
        "sidebar": [
            {
                "headline": m["question"],
                "label":    f"{m['prob']}% {'▲' if m['change_pts'] > 0 else '▼' if m['change_pts'] < 0 else ''}",
                "url":      m.get("url", ""),
            }
            for m in movers[:3]
        ],
    }


def take_context(hero: dict) -> tuple:
    """(prompt lines on today's date, deadline and headlines; days left or None)."""
    today = datetime.now(ZoneInfo("America/New_York")).date()
    lines = [f"Today: {today:%B %-d, %Y}"]
    days = None
    try:
        end = datetime.fromisoformat(str(hero.get("end_date_raw", "")).replace("Z", "+00:00")).date()
        stated = re.search(r"by (\w+ \d{1,2}, \d{4})", hero.get("question", ""))
        if stated:
            end = datetime.strptime(stated.group(1), "%B %d, %Y").date()
        days = (end - today).days
        lines.append(f"Deadline: {end:%B %-d, %Y} ({days} days from today)")
    except ValueError:
        pass
    titles = market_headlines(hero.get("question", ""))
    if titles:
        lines.append("News from the last 2 days about this market:\n" + "\n".join(f"- {t}" for t in titles))
    else:
        lines.append("No news found. Do not say whether anything has or has not happened.")
    return "\n".join(lines), days


def market_headlines(question: str, limit: int = 8) -> list:
    """Recent news titles for one market's subject."""
    query = re.sub(r"\b(by|before|through|in) [A-Z][a-z]+( \d{1,2})?,? ?\d{0,4}|\?|^Will ", "", question).strip()
    try:
        r = requests.get("https://news.google.com/rss/search", timeout=15,
                         params={"q": f"{query} when:2d", "hl": "en-US", "gl": "US", "ceid": "US:en"})
        r.raise_for_status()
        return [t.text for t in ElementTree.fromstring(r.content).findall(".//item/title")[:limit]]
    except Exception as e:
        print(f"  [WARN] No headlines for '{query[:40]}': {e}")
        return []


def wrong_window(take: str, days) -> bool:
    """True if the take talks about a longer time span than the market has left."""
    if days is None:
        return False
    spans = [int(n) * size for n, unit in re.findall(r"(\d+)[\s-]*(day|week|month|year)s?\b", take.lower())
             for size in [{"day": 1, "week": 7, "month": 30, "year": 365}[unit]]]
    return any(s > days + 31 for s in spans) or (days < 300 and "next year" in take.lower())


def generate_hero_take(hero: dict) -> dict:
    """
    Generate a 2-sentence Hustle-style take on the hero market via Claude API,
    plus a trade direction signal (YES / NO / NO_PLAY) for The Prob Portfolio.
    Returns {"take": str, "direction": "YES"|"NO"|"NO_PLAY"}.
    Falls back to a clean template if API is unavailable.
    """
    ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

    q      = hero.get("question", "")
    prob   = hero.get("prob", 50)
    change = hero.get("change_pts", 0)
    vol    = hero.get("volume_fmt", "")
    cat    = hero.get("display_category", "World")
    source = hero.get("source", "")

    if ANTHROPIC_API_KEY:
        try:
            import requests as req
            # Build probability-aware framing guidance
            if prob >= 85:
                prob_framing = (
                    f"The market is at {prob}% — that is near-certainty. "
                    "Do NOT frame a small move as a crisis or a wake-up call. "
                    "Lead with what the high consensus actually means: the crowd has essentially decided. "
                    "Treat the daily change as minor texture, not the story."
                )
            elif prob <= 15:
                prob_framing = (
                    f"The market is at {prob}% — the crowd has largely ruled this out. "
                    "Do NOT frame a small move as a revival. "
                    "Lead with what near-zero probability means for the outcome. "
                    "Treat the daily change as minor texture, not the story."
                )
            elif 40 <= prob <= 60:
                prob_framing = (
                    f"The market is at {prob}% — genuinely uncertain territory. "
                    "The move is meaningful here because the crowd has no conviction. "
                    "Lead with what the uncertainty signals."
                )
            else:
                prob_framing = (
                    f"The market is at {prob}%. "
                    "Lead with what that probability level means — is the crowd right, or is this mispriced?"
                )

            context, days_left = take_context(hero)
            prompt = (
                f"{context}\n\n"
                f"Market: {q}\n"
                f"Odds: {prob}%\n"
                f"24h change: {'+' if change > 0 else ''}{change} points\n"
                f"Volume: {vol}\n"
                f"Category: {cat}\n"
                f"Source: {source}\n\n"
                f"Framing guidance: {prob_framing}\n\n"
                "Write exactly 2 sentences for The Prob's hero market card.\n"
                "Sentence 1: what the current probability level tells a trader — lead with the odds, not just the move.\n"
                "Sentence 2: the alpha angle — is the current price right, what is mispriced, or what catalyst to watch next.\n"
                "No em dashes. No hedging. No 'This market' opener. Write like someone with real skin in the game.\n"
                "Any time span you mention must match the deadline above. "
                "Use a headline only if it is directly about this market. If headlines report the deciding "
                "event, lead with that, attributed to who said it, and say if unconfirmed. Never say "
                "something has not happened when headlines report it. Write soberly, with no jokes, about death or war. "
                "IMPORTANT: Only use facts present above. Do NOT invent or assume specific "
                "competing films, events, companies, people, dates, or other named entities. "
                "If you want to reference context beyond the data provided, keep it generic "
                "(e.g. 'competing franchises' not 'Avatar 3 and a new Star Wars film'). "
                "A wrong specific fact destroys credibility. When in doubt, leave it out.\n\n"
                "Then on a new line write exactly one of:\n"
                "DIRECTION: YES   (if you'd bet this resolves YES at current price)\n"
                "DIRECTION: NO    (if you'd bet this resolves NO at current price)\n"
                "DIRECTION: NO_PLAY  (if price is fair or signal is unclear)\n"
                "Just the 2 sentences then the DIRECTION line. Nothing else."
            )
            r = req.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key":         ANTHROPIC_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type":      "application/json",
                },
                json={
                    "model":      "claude-haiku-4-5-20251001",
                    "max_tokens": 220,
                    "system":     HOUSE_STYLE_PROMPT,
                    "messages":   [{"role": "user", "content": prompt}],
                },
                timeout=15,
            )
            if r.ok:
                raw = r.json()["content"][0]["text"].strip()
                # Parse direction tag
                direction = "NO_PLAY"
                take_text = raw
                if "DIRECTION:" in raw:
                    parts = raw.split("DIRECTION:")
                    take_text = parts[0].strip()
                    dir_part  = parts[1].strip().upper()
                    if dir_part.startswith("NO_PLAY"):
                        direction = "NO_PLAY"
                    elif dir_part.startswith("NO"):
                        direction = "NO"
                    elif dir_part.startswith("YES"):
                        direction = "YES"
                if not wrong_window(take_text, days_left):
                    return {"take": strip_em_dashes(take_text), "direction": direction}
                print("  [WARN] Hero take had the wrong time window; using the template")
            else:
                print(f"  [WARN] Hero take API failed: {r.status_code}")
        except Exception as e:
            print(f"  [WARN] Hero take generation failed: {e}")

    # Fallback template
    money_line    = vol if vol else "real money"
    odds_word     = "likely" if prob > 65 else "unlikely" if prob < 35 else "a toss-up"
    dir_word      = f"up {change} pts" if change > 5 else f"down {abs(change)} pts" if change < -5 else "steady"
    s1 = f"The crowd has {money_line} on this at {prob}%, calling it {odds_word}."
    s2 = f"Odds are {dir_word} today. Worth watching."
    return {"take": strip_em_dashes(f"{s1} {s2}"), "direction": "NO_PLAY"}

# ── PORTFOLIO ────────────────────────────────────────────────────────────────

PORTFOLIO_FILE          = "data/portfolio.json"
PORTFOLIO_START_BALANCE = 1000.0
TRADE_AMOUNT            = 100.0
TRADE_MAX_DAYS          = 14    # Portfolio trades must resolve within this many days.
                                 # Keeps the feedback loop tight — wins/losses confirmed
                                 # within 2 weeks, not months. Hero is editorial (any
                                 # duration); trade is separate and always short-term.

def pick_trade(markets: list[dict], exclude_slugs: set | None = None) -> dict | None:
    """
    Select the best short-duration market for today's portfolio trade.

    Completely decoupled from hero selection:
      - Hero = editorial interest (any duration, most buzzworthy story)
      - Trade = fast feedback (must resolve within TRADE_MAX_DAYS)

    Gates (must pass all):
      1. end_date_raw exists and is within TRADE_MAX_DAYS from today
      2. prob >= 65% (YES) or <= 35% (NO) — no coin flips
      3. Not resolved, junk, or range-bucket
      4. Not excluded (e.g. already the hero)
      5. Sports only allowed at championship/tournament volume (same as hero gate)
         — blocks game-level props (Oilers vs Avalanche, player O/U rebounds)

    Scoring: conviction × 24h activity × price movement.
    Conviction is the dominant factor — the further the crowd has moved from 50%,
    the cleaner the trade signal.
    """
    today   = datetime.now(timezone.utc).date()
    cutoff  = today + timedelta(days=TRADE_MAX_DAYS)
    exclude = exclude_slugs or set()

    candidates = []
    for m in markets:
        end_raw = m.get("end_date_raw")
        if not end_raw:
            continue
        try:
            end_date = datetime.fromisoformat(str(end_raw).replace("Z", "+00:00")).date()
        except (ValueError, AttributeError):
            continue
        if end_date <= today or end_date > cutoff:  # must close tomorrow or later
            continue

        prob = m.get("prob", 50)
        if not (prob >= 65 or prob <= 35):
            continue

        if is_effectively_resolved(m):
            continue
        if is_junk_market(m):
            continue
        if is_range_bucket_market(m):
            continue
        if (m.get("slug") or m.get("url", "")) in exclude:
            continue
        # Block low-activity sports markets; allow large championships OR hot tournament markets
        if (is_sports_market(m)
                and m.get("volume", 0) < HERO_SPORTS_MIN_VOLUME
                and m.get("volume_24h", 0) < HERO_SPORTS_MIN_VOLUME_24H):
            continue

        candidates.append(m)

    if not candidates:
        return None

    def trade_score(m: dict) -> float:
        prob       = m.get("prob", 50)
        conviction = abs(prob - 50) / 50          # 0→1; higher = crowd picked a side
        activity   = math.log10(m.get("volume_24h", 1) + 1)
        movement   = abs(m.get("change_pts", 0)) * 0.5
        return conviction * 3 + activity + movement

    winner = max(candidates, key=trade_score)
    days_left = (datetime.fromisoformat(
        str(winner.get("end_date_raw", "")).replace("Z", "+00:00")
    ).date() - today).days
    print(f"  Trade pick: '{winner['question'][:55]}' "
          f"prob={winner['prob']}% | resolves in {days_left}d")
    return winner


def pick_trade_b(markets: list[dict], exclude_slugs: set | None = None) -> dict | None:
    """
    Model B — The Contrarian.
    Fade longshots: systematically bet NO when the crowd prices an event at <= 30%.
    Exploits well-documented longshot bias: crowds consistently overprice unlikely events.
    Only short-duration markets (TRADE_MAX_DAYS) for fast feedback.
    """
    today   = datetime.now(timezone.utc).date()
    cutoff  = today + timedelta(days=TRADE_MAX_DAYS)
    exclude = exclude_slugs or set()

    candidates = []
    for m in markets:
        end_raw = m.get("end_date_raw")
        if not end_raw:
            continue
        try:
            end_date = datetime.fromisoformat(str(end_raw).replace("Z", "+00:00")).date()
        except (ValueError, AttributeError):
            continue
        if end_date <= today or end_date > cutoff:  # must close tomorrow or later
            continue

        prob = m.get("prob", 50)
        if prob > 30:               # only fade genuine longshots
            continue

        if is_effectively_resolved(m) or is_junk_market(m) or is_range_bucket_market(m):
            continue
        if (m.get("slug") or m.get("url", "")) in exclude:
            continue
        if (is_sports_market(m)
                and m.get("volume", 0) < HERO_SPORTS_MIN_VOLUME
                and m.get("volume_24h", 0) < HERO_SPORTS_MIN_VOLUME_24H):
            continue

        candidates.append(m)

    if not candidates:
        return None

    # Prefer most liquid (highest volume) — better data quality on liquid markets
    winner = max(candidates, key=lambda m: m.get("volume", 0))
    days_left = (datetime.fromisoformat(
        str(winner.get("end_date_raw", "")).replace("Z", "+00:00")
    ).date() - today).days
    print(f"  [B] Trade pick: '{winner['question'][:55]}' "
          f"prob={winner['prob']}% | resolves in {days_left}d | direction=NO")
    return winner


def pick_trade_c(spread_markets: list[dict], all_markets: list[dict],
                 exclude_slugs: set | None = None) -> tuple[dict | None, str]:
    """
    Model C — The Arb.
    When Polymarket and Kalshi disagree by >= 10pts on the same market, one platform
    is mispriced. Bet YES on whichever platform shows the LOWER probability (the
    'lagging' platform that should converge upward toward the other).
    Only use pairs where the lower-prob side is itself <= 60% (not already high).
    """
    today   = datetime.now(timezone.utc).date()
    cutoff  = today + timedelta(days=30)       # Arb can look 30 days out (wider window)
    exclude = exclude_slugs or set()

    # Build a lookup of end_date_raw from all_markets by URL
    url_to_end: dict[str, str] = {}
    for m in all_markets:
        u = m.get("url", "")
        if u and m.get("end_date_raw"):
            url_to_end[u] = m["end_date_raw"]

    for pair in spread_markets:
        gap = pair.get("gap_pts", 0)
        if gap < 10:
            continue

        # Choose the lagging (lower-prob) side
        lower_platform = pair.get("lower_platform", "")
        lower_prob     = pair.get("lower_prob", 50)
        if lower_prob > 60:
            continue   # too expensive, not interesting as an arb entry

        url = pair.get("poly_url") if lower_platform == "Polymarket" else pair.get("kalshi_url")
        if not url or url in exclude:
            continue

        # Reconstruct a trade-compatible market dict from the spread pair
        end_raw = url_to_end.get(url, "")
        if end_raw:
            try:
                end_date = datetime.fromisoformat(str(end_raw).replace("Z", "+00:00")).date()
                if end_date < today or end_date > cutoff:
                    continue
            except (ValueError, AttributeError):
                pass   # no end_date known — allow it

        question = (pair.get("poly_question") if lower_platform == "Polymarket"
                    else pair.get("kalshi_question"))
        trade_market = {
            "question":         question or pair.get("display_title", ""),
            "url":              url,
            "source":           lower_platform,
            "display_category": "Finance",   # spread trades are cross-market, generic cat
            "prob":             lower_prob,
            "change_pts":       gap,          # gap as a proxy for "move potential"
            "end_date_raw":     end_raw,
            "end_date":         pair.get("end_date", ""),
            "slug":             url,
            "volume":           pair.get("poly_volume" if lower_platform == "Polymarket"
                                         else "kalshi_volume", 0),
            "volume_24h":       0,
        }
        days_left_str = ""
        if end_raw:
            try:
                dl = (datetime.fromisoformat(str(end_raw).replace("Z", "+00:00")).date() - today).days
                days_left_str = f" | resolves in {dl}d"
            except Exception:
                pass
        print(f"  [C] Trade pick: '{question[:50]}' "
              f"prob={lower_prob}% (gap={gap}pts vs {pair.get('higher_platform')})"
              f"{days_left_str} | direction=YES")
        return trade_market, "YES"

    print("  [C] Trade: NO_PLAY — no qualifying arb pairs today")
    return None, "NO_PLAY"


def pick_trade_exp3_b(markets: list[dict], exclude_slugs: set | None = None) -> dict | None:
    """
    Experiment 3 Model B — The Contrarian.
    Fade consensus: YES when crowd says NO (prob <= 35%), NO when crowd says YES (prob >= 65%).
    Thesis: the crowd overcorrects. Bet against high conviction.
    """
    today   = datetime.now(timezone.utc).date()
    cutoff  = today + timedelta(days=TRADE_MAX_DAYS)
    exclude = exclude_slugs or set()

    candidates = []
    for m in markets:
        end_raw = m.get("end_date_raw")
        if not end_raw:
            continue
        try:
            end_date = datetime.fromisoformat(str(end_raw).replace("Z", "+00:00")).date()
        except (ValueError, AttributeError):
            continue
        if end_date <= today or end_date > cutoff:
            continue

        prob = m.get("prob", 50)
        if not (prob <= 35 or prob >= 65):
            continue

        if is_effectively_resolved(m) or is_junk_market(m) or is_range_bucket_market(m):
            continue
        if (m.get("slug") or m.get("url", "")) in exclude:
            continue
        if (is_sports_market(m)
                and m.get("volume", 0) < HERO_SPORTS_MIN_VOLUME
                and m.get("volume_24h", 0) < HERO_SPORTS_MIN_VOLUME_24H):
            continue

        candidates.append(m)

    if not candidates:
        return None

    winner = max(candidates, key=lambda m: m.get("volume", 0))
    days_left = (datetime.fromisoformat(
        str(winner.get("end_date_raw", "")).replace("Z", "+00:00")
    ).date() - today).days
    tp = winner['prob']
    direction = "YES" if tp <= 35 else "NO"
    print(f"  [exp3_b] Trade pick: '{winner['question'][:55]}' "
          f"prob={tp}% | resolves in {days_left}d | direction={direction} (fade)")
    return winner


def pick_trade_exp3_c(markets: list[dict], exclude_slugs: set | None = None) -> dict | None:
    """
    Experiment 3 Model C — The Sharp Crowd.
    Follow consensus (65/35 gate) but only on high-volume markets (volume > 50K).
    Thesis: more money means smarter signals. Only trust markets the crowd has actually read.
    """
    today   = datetime.now(timezone.utc).date()
    cutoff  = today + timedelta(days=TRADE_MAX_DAYS)
    exclude = exclude_slugs or set()
    MIN_VOLUME = 50_000

    candidates = []
    for m in markets:
        end_raw = m.get("end_date_raw")
        if not end_raw:
            continue
        try:
            end_date = datetime.fromisoformat(str(end_raw).replace("Z", "+00:00")).date()
        except (ValueError, AttributeError):
            continue
        if end_date <= today or end_date > cutoff:
            continue

        prob = m.get("prob", 50)
        if not (prob >= 65 or prob <= 35):
            continue

        if m.get("volume", 0) < MIN_VOLUME:
            continue

        if is_effectively_resolved(m) or is_junk_market(m) or is_range_bucket_market(m):
            continue
        if (m.get("slug") or m.get("url", "")) in exclude:
            continue

        candidates.append(m)

    if not candidates:
        return None

    def trade_score(m: dict) -> float:
        prob       = m.get("prob", 50)
        conviction = abs(prob - 50) / 50
        activity   = math.log10(m.get("volume_24h", 1) + 1)
        movement   = abs(m.get("change_pts", 0)) * 0.5
        return conviction * 3 + activity + movement

    winner = max(candidates, key=trade_score)
    days_left = (datetime.fromisoformat(
        str(winner.get("end_date_raw", "")).replace("Z", "+00:00")
    ).date() - today).days
    tp = winner['prob']
    direction = "YES" if tp >= 65 else "NO"
    print(f"  [exp3_c] Trade pick: '{winner['question'][:55]}' "
          f"prob={tp}% vol={winner.get('volume',0):,} | resolves in {days_left}d | direction={direction}")
    return winner


def pick_trade_d(markets: list[dict], exclude_slugs: set | None = None) -> dict | None:
    """
    Model D — The Sharp Crowd.
    Tighter conviction gate: YES >= 75%, NO <= 25%.
    Thesis: stricter filtering removes noise and improves return-per-trade.
    Fewer trades, higher quality. Same 14-day window as Model A.
    """
    today   = datetime.now(timezone.utc).date()
    cutoff  = today + timedelta(days=TRADE_MAX_DAYS)
    exclude = exclude_slugs or set()

    candidates = []
    for m in markets:
        end_raw = m.get("end_date_raw")
        if not end_raw:
            continue
        try:
            end_date = datetime.fromisoformat(str(end_raw).replace("Z", "+00:00")).date()
        except (ValueError, AttributeError):
            continue
        if end_date <= today or end_date > cutoff:
            continue

        prob = m.get("prob", 50)
        if not (prob >= 75 or prob <= 25):   # tighter than Model A's 65/35
            continue

        if is_effectively_resolved(m) or is_junk_market(m) or is_range_bucket_market(m):
            continue
        if (m.get("slug") or m.get("url", "")) in exclude:
            continue
        if (is_sports_market(m)
                and m.get("volume", 0) < HERO_SPORTS_MIN_VOLUME
                and m.get("volume_24h", 0) < HERO_SPORTS_MIN_VOLUME_24H):
            continue

        candidates.append(m)

    if not candidates:
        return None

    def trade_score(m: dict) -> float:
        prob       = m.get("prob", 50)
        conviction = abs(prob - 50) / 50
        activity   = math.log10(m.get("volume_24h", 1) + 1)
        movement   = abs(m.get("change_pts", 0)) * 0.5
        return conviction * 3 + activity + movement

    winner = max(candidates, key=trade_score)
    days_left = (datetime.fromisoformat(
        str(winner.get("end_date_raw", "")).replace("Z", "+00:00")
    ).date() - today).days
    print(f"  [D] Trade pick: '{winner['question'][:55]}' "
          f"prob={winner['prob']}% | resolves in {days_left}d")
    return winner


def pick_trade_e(markets: list[dict], exclude_slugs: set | None = None) -> dict | None:
    """
    Model E — The Momentum Crowd.
    Same 65/35 gate as Model A, but also requires today's crowd is moving
    in the trade direction (change_pts >= +3 for YES, <= -3 for NO).
    Thesis: crowd conviction plus fresh price movement beats stale conviction alone.
    """
    today   = datetime.now(timezone.utc).date()
    cutoff  = today + timedelta(days=TRADE_MAX_DAYS)
    exclude = exclude_slugs or set()

    candidates = []
    for m in markets:
        end_raw = m.get("end_date_raw")
        if not end_raw:
            continue
        try:
            end_date = datetime.fromisoformat(str(end_raw).replace("Z", "+00:00")).date()
        except (ValueError, AttributeError):
            continue
        if end_date <= today or end_date > cutoff:
            continue

        prob    = m.get("prob", 50)
        change  = m.get("change_pts", 0)

        # Same base gate as Model A
        if prob >= 65:
            if change < 3:     # must have moved UP at least 3pts today
                continue
            direction = "YES"
        elif prob <= 35:
            if change > -3:    # must have moved DOWN at least 3pts today
                continue
            direction = "NO"
        else:
            continue

        if is_effectively_resolved(m) or is_junk_market(m) or is_range_bucket_market(m):
            continue
        if (m.get("slug") or m.get("url", "")) in exclude:
            continue
        if (is_sports_market(m)
                and m.get("volume", 0) < HERO_SPORTS_MIN_VOLUME
                and m.get("volume_24h", 0) < HERO_SPORTS_MIN_VOLUME_24H):
            continue

        candidates.append((m, direction))

    if not candidates:
        return None

    def trade_score(pair: tuple) -> float:
        m = pair[0]
        prob       = m.get("prob", 50)
        conviction = abs(prob - 50) / 50
        activity   = math.log10(m.get("volume_24h", 1) + 1)
        momentum   = abs(m.get("change_pts", 0)) * 1.0   # weight momentum more than A
        return conviction * 3 + activity + momentum

    winner_pair = max(candidates, key=trade_score)
    winner, direction = winner_pair
    days_left = (datetime.fromisoformat(
        str(winner.get("end_date_raw", "")).replace("Z", "+00:00")
    ).date() - today).days
    print(f"  [E] Trade pick: '{winner['question'][:55]}' "
          f"prob={winner['prob']}% chg={winner.get('change_pts',0):+}pts | resolves in {days_left}d | direction={direction}")
    # Store resolved direction on the market dict so the caller can read it
    winner = dict(winner)
    winner["_resolved_direction"] = direction
    return winner


def _blank_variant(name: str, strategy: str, thesis: str, start_date: str) -> dict:
    return {
        "name":             name,
        "strategy":         strategy,
        "thesis":           thesis,
        "current_balance":  PORTFOLIO_START_BALANCE,
        "total_pnl":        0.0,
        "ytd_return_pct":   0.0,
        "win_count":        0,
        "loss_count":       0,
        "open_count":       0,
        "start_date":       start_date,
        "last_updated":     start_date,
        "trades":           [],
    }

def load_portfolio() -> dict:
    if os.path.exists(PORTFOLIO_FILE):
        with open(PORTFOLIO_FILE) as f:
            data = json.load(f)
        if data.get("version") == 2:
            return data
        # Migrate v1 → v2: archive old data as legacy_test_1
        return {
            "version":        2,
            "start_date":     "2026-03-17",
            "starting_balance": PORTFOLIO_START_BALANCE,
            "variants": {
                "a": _blank_variant("The Crowd",       "Follow consensus: YES \u226565%, NO \u226435%",         "Smart money is already priced in. Ride the conviction.", "2026-03-17"),
                "b": _blank_variant("The Contrarian",  "Fade longshots: always NO when crowd says \u226430%",   "Crowds overprice long shots. Sell the overpriced tickets.", "2026-03-17"),
                "c": _blank_variant("The Arb",         "Trade Poly vs Kalshi gaps: bet the lagging platform when gap \u226510pts", "When two liquid markets disagree by 10+ points, one is wrong.", "2026-03-17"),
                "a2": _blank_variant("The Crowd (Control)", "Follow consensus: YES \u226565%, NO \u226435%",     "Unchanged from Experiment 1. The benchmark to beat.", "2026-10-01"),
                "d":  _blank_variant("The Sharp Crowd",     "Tighter gate: YES \u226575%, NO \u226425%",         "Stricter conviction filters noise. Fewer trades, higher quality.", "2026-10-01"),
                "e":  _blank_variant("The Momentum Crowd",  "65/35 gate + crowd must be moving 3pts+ in trade direction", "Conviction plus fresh momentum beats stale conviction alone.", "2026-10-01"),
            },
            "legacy_test_1": {"note": "Migrated from v1 automatically.", "trades": data.get("trades", [])},
        }
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return {
        "version":        2,
        "start_date":     today,
        "starting_balance": PORTFOLIO_START_BALANCE,
        "variants": {
            "a": _blank_variant("The Crowd",       "Follow consensus: YES \u226565%, NO \u226435%",         "Smart money is already priced in. Ride the conviction.", today),
            "b": _blank_variant("The Contrarian",  "Fade longshots: always NO when crowd says \u226430%",   "Crowds overprice long shots. Sell the overpriced tickets.", today),
            "c": _blank_variant("The Arb",         "Trade Poly vs Kalshi gaps: bet the lagging platform when gap \u226510pts", "When two liquid markets disagree by 10+ points, one is wrong.", today),
            "a2": _blank_variant("The Crowd (Control)", "Follow consensus: YES \u226565%, NO \u226435%",     "Unchanged from Experiment 1. The benchmark to beat.", "2026-10-01"),
            "d":  _blank_variant("The Sharp Crowd",     "Tighter gate: YES \u226575%, NO \u226425%",         "Stricter conviction filters noise. Fewer trades, higher quality.", "2026-10-01"),
            "e":  _blank_variant("The Momentum Crowd",  "65/35 gate + crowd must be moving 3pts+ in trade direction", "Conviction plus fresh momentum beats stale conviction alone.", "2026-10-01"),
        },
    }

def save_portfolio(portfolio: dict) -> None:
    with open(PORTFOLIO_FILE, "w") as f:
        json.dump(portfolio, f, indent=2)

def official_outcome(trade: dict) -> bool | None:
    """True if YES won, False if NO won, None until the exchange has settled the market."""
    mid = trade.get("market_id", "")
    try:
        if trade.get("source") == "Kalshi":
            for path in ("markets/", "historical/markets/"):
                r = requests.get("https://api.elections.kalshi.com/trade-api/v2/" + path + mid, timeout=20)
                if r.ok:
                    return {"yes": True, "no": False}.get(r.json().get("market", {}).get("result"))
            return None
        r = requests.get("https://gamma-api.polymarket.com/markets",
                         params={"slug": mid, "closed": "true"}, timeout=20)
        r.raise_for_status()
        rows = r.json()
        if not rows:
            return None
        first = float(json.loads(rows[0].get("outcomePrices") or "[]")[0])
        return {1.0: True, 0.0: False}.get(first)
    except Exception as e:
        print(f"  [WARN] No official result for {mid[:40]}: {e}")
        return None


def traded_ids(key: str) -> set:
    """Markets a variant has already bought, so it never buys one twice."""
    variant = load_portfolio().get("variants", {}).get(key, {})
    return {t["market_id"] for t in variant.get("trades", [])}


def update_portfolio_variant(variant: dict, trade_market: dict | None, trade_direction: str,
                              market_lookup: dict, today_str: str, label: str) -> dict:
    """
    Update a single portfolio variant dict in-place.
    1. Close open trades whose market has an official result. Nothing else closes a trade.
    2. Open a new $100 trade if direction is not NO_PLAY and the market is new to this variant.
    Returns updated variant dict.
    """
    # ── 1. Check open trades for an official result ──────────────────────────
    for trade in variant["trades"]:
        if trade["status"] != "open":
            continue
        yes_won  = official_outcome(trade)
        resolved = yes_won is not None
        if resolved:
            win          = (trade["direction"] == "YES") == yes_won
            current_prob = 100 if yes_won else 0

        if resolved:
            ep  = trade["entry_prob"] / 100.0
            ep  = max(min(ep, 0.99), 0.01)
            if win:
                pnl = round(TRADE_AMOUNT * (1 - ep) / ep, 2) if trade["direction"] == "YES" \
                      else round(TRADE_AMOUNT * ep / (1 - ep), 2)
            else:
                pnl = -TRADE_AMOUNT
            trade["status"]    = "closed"
            trade["exit_prob"] = current_prob
            trade["exit_date"] = today_str
            trade["pnl"]       = pnl
            if win:
                variant["win_count"] += 1
            else:
                variant["loss_count"] += 1
            variant["current_balance"] = round(variant["current_balance"] + pnl, 2)
            variant["total_pnl"]       = round(variant["total_pnl"] + pnl, 2)
            print(f"  [{label}] CLOSED '{trade['question'][:40]}' "
                  f"{'WIN' if win else 'LOSS'} ${pnl:+.2f} "
                  f"(bal: ${variant['current_balance']:.2f})")

    # ── 2. Open new trade ─────────────────────────────────────────────────────
    if trade_market and trade_direction != "NO_PLAY":
        trade_id     = trade_market.get("slug") or trade_market.get("url", "")
        already_traded = any(t["market_id"] == trade_id for t in variant["trades"])
        if not already_traded:
            trade = {
                "trade_id":         str(uuid.uuid4())[:8],
                "market_id":        trade_id,
                "question":         trade_market.get("question", ""),
                "url":              trade_market.get("url", ""),
                "source":           trade_market.get("source", ""),
                "display_category": trade_market.get("display_category", ""),
                "entry_prob":       trade_market.get("prob", 50),
                "direction":        trade_direction,
                "amount":           TRADE_AMOUNT,
                "entry_date":       today_str,
                "end_date_raw":     trade_market.get("end_date_raw", ""),
                "end_date":         trade_market.get("end_date", ""),
                "status":           "open",
                "exit_prob":        None,
                "exit_date":        None,
                "pnl":              None,
            }
            variant["trades"].append(trade)
            print(f"  [{label}] NEW TRADE '{trade_market['question'][:40]}' "
                  f"{trade_direction} @ {trade_market.get('prob')}%"
                  f" | closes {trade_market.get('end_date', '?')}")

    # ── 3. Refresh summary stats ──────────────────────────────────────────────
    variant["open_count"]     = sum(1 for t in variant["trades"] if t["status"] == "open")
    variant["last_updated"]   = today_str
    variant["ytd_return_pct"] = round(
        (variant["current_balance"] - PORTFOLIO_START_BALANCE)
        / PORTFOLIO_START_BALANCE * 100, 1
    )
    return variant

# ── MAIN ─────────────────────────────────────────────────────────────────────

def compute_spread(poly_markets: list, kalshi_markets: list) -> list:
    """
    Match Polymarket and Kalshi markets by title similarity.
    Return the top 8 pairs sorted by interest score (gap + volume + uncertainty).
    Flags pairs where |poly_prob - kalshi_prob| >= 8 points.
    The crowd disagrees with itself — here's where.
    """
    MATCH_THRESHOLD    = 0.35    # raised from 0.35 — range-bucket filter now handles most false positives
    SPREAD_MIN_GAP_PTS = 8
    SPREAD_MIN_VOL     = 10_000   # combined minimum to filter noise
    SPREAD_MAX_RESULTS = 8

    def _norm(title: str) -> str:
        # Keep year tokens — "2026 champion" vs "2027 champion" are different markets
        stopwords = {
            "will", "the", "a", "an", "be", "is", "are", "was", "were",
            "in", "on", "at", "by", "to", "of", "for", "with", "and",
            "or", "not", "it", "its", "this", "that", "which", "who",
            "than",
        }
        t = title.lower()
        t = re.sub(r"[^\w\s]", " ", t)
        return " ".join(w for w in t.split() if w not in stopwords and len(w) > 1)

    def _sim(a: str, b: str) -> float:
        na, nb = _norm(a), _norm(b)
        seq = difflib.SequenceMatcher(None, na, nb).ratio()
        wa, wb = set(na.split()), set(nb.split())
        if not wa or not wb:
            return seq
        jaccard = len(wa & wb) / len(wa | wb)
        return seq * 0.4 + jaccard * 0.6   # Jaccard weighted higher for short titles

    pairs = []
    used_kalshi = set()

    for pm in poly_markets:
        # Skip range-bucket, expired, near-certain, or too-small Poly markets
        if is_range_bucket_market(pm) or is_effectively_resolved(pm) or is_past_close(pm):
            continue
        poly_prob = pm.get("prob")
        poly_vol  = pm.get("volume", 0) or 0
        if poly_prob is None or poly_vol < SPREAD_MIN_VOL / 2:
            continue
        if not (5 <= poly_prob <= 95):   # skip near-certain markets
            continue

        best_score, best_km = 0.0, None
        for km in kalshi_markets:
            if km.get("slug") in used_kalshi:
                continue
            # Skip range-bucket (:: separator), expired, or near-certain Kalshi markets
            if is_range_bucket_market(km) or is_effectively_resolved(km) or is_past_close(km):
                continue
            kalshi_prob = km.get("prob")
            kalshi_vol  = km.get("volume", 0) or 0
            if kalshi_prob is None or kalshi_vol < SPREAD_MIN_VOL / 2:
                continue
            if not (5 <= kalshi_prob <= 95):
                continue
            s = _sim(pm["question"], km["question"])
            if s > best_score:
                best_score, best_km = s, km

        if best_score < MATCH_THRESHOLD or best_km is None:
            continue

        # Reject matches where end dates differ by more than 90 days
        try:
            poly_end   = datetime.strptime(pm.get("end_date_raw", ""), "%Y-%m-%d")
            kalshi_end = datetime.strptime(best_km.get("end_date_raw", ""), "%Y-%m-%d")
            if abs((poly_end - kalshi_end).days) > 90:
                continue
        except (ValueError, TypeError):
            pass  # If dates are missing or unparseable, allow the match

        kalshi_prob  = best_km["prob"]
        gap          = abs(poly_prob - kalshi_prob)
        combined_vol = poly_vol + (best_km.get("volume", 0) or 0)

        if gap < SPREAD_MIN_GAP_PTS or combined_vol < SPREAD_MIN_VOL:
            continue

        # Score: wider gap + more volume + nearer to 50% = more interesting
        mid              = (poly_prob + kalshi_prob) / 2
        uncertainty_bonus = max(0, 25 - abs(mid - 50)) * 0.5
        interest_score   = gap * 2 + math.log10(max(combined_vol, 1)) + uncertainty_bonus

        pairs.append({
            "display_title":   pm["question"],
            "poly_question":   pm["question"],
            "kalshi_question": best_km["question"],
            "poly_prob":       round(poly_prob, 1),
            "kalshi_prob":     round(kalshi_prob, 1),
            "gap_pts":         round(gap, 1),
            "higher_platform": "Polymarket" if poly_prob > kalshi_prob else "Kalshi",
            "lower_platform":  "Kalshi" if poly_prob > kalshi_prob else "Polymarket",
            "higher_prob":     round(max(poly_prob, kalshi_prob), 1),
            "lower_prob":      round(min(poly_prob, kalshi_prob), 1),
            "poly_volume":     poly_vol,
            "kalshi_volume":   best_km.get("volume", 0) or 0,
            "kalshi_volume_24h": best_km.get("volume_24h", 0) or 0,
            "kalshi_oi":       best_km.get("open_interest", 0) or 0,
            "combined_volume": combined_vol,
            "poly_url":        pm.get("url", ""),
            "kalshi_url":      best_km.get("url", ""),
            "kalshi_ticker":   best_km.get("slug", ""),
            "kalshi_end_date_raw": best_km.get("end_date_raw", ""),
            "match_score":     round(best_score, 3),
            "interest_score":  round(interest_score, 2),
        })
        used_kalshi.add(best_km["slug"])

    pairs.sort(key=lambda x: x["interest_score"], reverse=True)
    return pairs[:SPREAD_MAX_RESULTS]


def main():
    now_utc     = datetime.now(timezone.utc)
    now_et      = now_utc + timedelta(hours=-5)
    updated_str = now_et.strftime("%b %-d, %Y · %-I:%M %p ET")

    print("Fetching Polymarket…")
    poly_markets = fetch_polymarket()

    print("Fetching Kalshi…")
    kalshi_markets = fetch_kalshi()

    all_markets = poly_markets + kalshi_markets
    print(f"  Total: {len(all_markets)} markets")

    if not all_markets:
        print("ERROR: No markets fetched. Aborting.")
        return

    # Debug: show top 15 by buzz score with filtering decisions
    top_by_buzz = sorted(all_markets, key=score_market, reverse=True)[:15]
    print("\n  Top 15 by buzz score (pre-filter):")
    for i, m in enumerate(top_by_buzz, 1):
        is_sport   = is_sports_market(m)
        resolved   = is_effectively_resolved(m)
        junk       = is_junk_market(m)
        hero_ok    = not is_sport or m["volume"] >= HERO_SPORTS_MIN_VOLUME
        stale      = abs(m["change_pts"]) < HERO_MIN_CHANGE_PTS
        flags = []
        if is_sport:    flags.append("SPORTS")
        if resolved:    flags.append("RESOLVED")
        if junk:        flags.append("JUNK")
        if not hero_ok: flags.append("HERO-BLOCKED")
        if stale:       flags.append("STALE")
        flag_str = f" [{', '.join(flags)}]" if flags else ""
        print(f"    {i}. [{m['source']}] {m['question'][:55]}{flag_str}")
        print(f"       prob={m['prob']}% Δ={m['change_pts']}pts vol={m['volume_fmt']} 24h={fmt_volume(m['volume_24h'])} score={score_market(m):.2f}")

    # Load recent data for:
    #   1. Rolling 7-day hero repeat-penalty (prevents same topic dominating all week)
    #   2. Kalshi price snapshot (API doesn't return previous_price reliably)
    recent_hero_topics     = []   # up to last 7 hero topic keys
    recent_hero_categories = []   # up to last 3 hero display_categories (for soft diversity penalty)
    kalshi_prev_probs      = {}   # ticker -> prob from last run
    try:
        with open("data/markets.json") as f:
            prev = json.load(f)
        # Collect hero topic history (today's markets.json has yesterday's hero)
        def _topic(q):
            return get_topic_key({"question": q, "source": "Polymarket"}) if q else ""
        prev_hero     = prev.get("hero") or {}
        prev_question = prev_hero.get("question", "")
        prev_cat      = prev_hero.get("display_category", "")
        if prev_question:
            recent_hero_topics.append(_topic(prev_question))
        if prev_cat:
            recent_hero_categories.append(prev_cat)
        # Load prior days from hero_history list if present
        for q in prev.get("hero_history", []):
            t = _topic(q)
            if t and t not in recent_hero_topics:
                recent_hero_topics.append(t)
                if len(recent_hero_topics) >= 7:
                    break
        # Load prior day categories for diversity penalty (last 3 days is enough)
        for cat in prev.get("hero_category_history", []):
            if cat and cat not in recent_hero_categories:
                recent_hero_categories.append(cat)
                if len(recent_hero_categories) >= 3:
                    break
        if recent_hero_topics:
            print(f"  Rolling hero block ({len(recent_hero_topics)} days): {recent_hero_topics}")
        if recent_hero_categories:
            print(f"  Recent hero categories: {recent_hero_categories}")
        pass  # Kalshi snapshot loaded separately below
    except Exception:
        pass  # First run or missing file

    # Load dedicated Kalshi price snapshot (all markets, not just catalog subset)
    try:
        with open("data/kalshi_snapshot.json") as f:
            kalshi_prev_probs = json.load(f)
        print(f"  Loaded {len(kalshi_prev_probs)} Kalshi prices from snapshot for delta calc")
    except FileNotFoundError:
        print("  [INFO] No Kalshi snapshot yet — will create on this run")
    except Exception as e:
        print(f"  [WARN] Kalshi snapshot load failed: {e}")

    # Apply yesterday's prices to compute real Kalshi change_pts
    # (Kalshi API returns previous_price=0 — unusable — so we use our own snapshot)
    kalshi_fixed = 0
    for m in kalshi_markets:
        prev_prob = kalshi_prev_probs.get(m["slug"])
        if prev_prob is not None:
            real_change = round(m["prob"] - prev_prob, 1)
            m["change_pts"] = real_change
            m["direction"]  = change_direction(real_change)
            kalshi_fixed += 1
    if kalshi_fixed:
        print(f"  Fixed change_pts for {kalshi_fixed} Kalshi markets using stored prices")
    elif kalshi_prev_probs:
        print(f"  [WARN] Kalshi snapshot loaded but no tickers matched current markets")

    # Rebuild all_markets with corrected Kalshi data
    all_markets = poly_markets + kalshi_markets

    # Compute The Spread — surfaces where Poly and Kalshi disagree by 8+ pts
    print("\nComputing The Spread...")
    candidates = compute_spread(poly_markets, kalshi_markets)
    spread_markets = verify_pairs(candidates[:60])
    print(f"  Spread check: {len(spread_markets)} of {len(candidates)} pairs are the same question")
    if spread_markets:
        top = spread_markets[0]
        print(f"  Found {len(spread_markets)} divergence pair(s). "
              f"Top gap: {top['gap_pts']}pts on '{top['display_title'][:55]}'")
    else:
        print("  No significant Poly/Kalshi divergences found this run")

    # Fetch trending topics and inject trends_bonus into every market dict.
    # Must happen BEFORE pick_hero/pick_movers so scoring reflects trends.
    print("\nFetching trending topics...")
    trending_topics = fetch_trending_topics()
    trend_kw_sets   = [kws for t in trending_topics if (kws := extract_trend_keywords(t))]
    for m in all_markets:
        m["trends_bonus"] = compute_trends_bonus(m, trend_kw_sets)
    trend_matches = sorted(
        [(m["question"][:65], m["trends_bonus"]) for m in all_markets if m.get("trends_bonus", 0) > 0],
        key=lambda x: -x[1]
    )
    if trend_matches:
        print(f"  Trends bonus: {len(trend_matches)} markets matched. Top hits:")
        for q, b in trend_matches[:8]:
            print(f"    +{b:.0f}pt: {q}")
    else:
        print("  Trends bonus: no market matches (both sources may have failed)")

    candidate_hero, hero_top3 = pick_hero(all_markets, recent_topics=recent_hero_topics, recent_categories=recent_hero_categories)

    # 6-hour hero hold: keep the current hero unless it has been showing for >= HERO_HOLD_HOURS
    # OR the challenger beats it by HERO_HOLD_SCORE_MARGIN pts. This prevents a good NBA Finals
    # story from being knocked off by a random tennis match that just had a big price swing.
    hero = candidate_hero
    try:
        prev_hero_data = prev.get("hero") if 'prev' in dir() else None
        # Hold only applies to markets worth protecting: featured or non-sports.
        # An unfeatured sports market (random tennis match) should never block rotation.
        incumbent_is_holdable = (
            prev_hero_data and (
                prev_hero_data.get("featured")
                or prev_hero_data.get("kalshi_featured")
                or not prev_hero_data.get("is_sports", False)
            )
        )
        if prev_hero_data and candidate_hero and incumbent_is_holdable:
            held_since_iso = prev_hero_data.get("held_since") or prev.get("updated_iso", "")
            if held_since_iso:
                held_since = datetime.fromisoformat(held_since_iso.replace("Z", "+00:00"))
                hours_held = (now_utc - held_since).total_seconds() / 3600
                same_topic = get_topic_key(prev_hero_data) == get_topic_key(candidate_hero)
                challenger_score = score_market(candidate_hero)
                incumbent_score  = score_market(prev_hero_data)
                if hours_held < HERO_HOLD_HOURS and not same_topic:
                    if challenger_score - incumbent_score < HERO_HOLD_SCORE_MARGIN:
                        # Keep the incumbent — challenger hasn't earned the swap yet
                        hero = prev_hero_data
                        hero["held_since"] = held_since_iso   # preserve original timestamp
                        print(f"  Hero HELD ({hours_held:.1f}h < {HERO_HOLD_HOURS}h, margin {challenger_score - incumbent_score:.1f} < {HERO_HOLD_SCORE_MARGIN}): {hero['question'][:60]}")
                    else:
                        print(f"  Hero UNSEATED early (margin +{challenger_score - incumbent_score:.1f}): {candidate_hero['question'][:60]}")
                else:
                    if not same_topic:
                        print(f"  Hero ROTATED after {hours_held:.1f}h: {candidate_hero['question'][:60]}")
    except Exception as e:
        print(f"  [WARN] hero hold check failed: {e}")

    # The exchanges' own front pages decide the hero; the buzz score above is the fallback
    try:
        best, _ = pick_leads({"all_markets": all_markets})
        if best:
            previous = (prev.get("hero") or {}) if 'prev' in dir() else {}
            kept = next((m for m in best if m.get("url") == previous.get("url")), None)
            # Hold the current hero while it stays in the top three, so it does not flicker
            # A huge swing on heavy money is the story, so it breaks the hold
            if "Polymarket surging" in best[0].get("spotlight", []):
                kept = None
            hero = dict(kept or best[0])
            hero["held_since"] = previous.get("held_since") if kept else None
            hero_top3 = [hero] + [m for m in best if m.get("url") != hero.get("url")][:2]
            print(f"  Spotlight hero: {hero['question'][:70]} {hero.get('spotlight')}")
    except Exception as e:
        print(f"  [WARN] Spotlight hero failed, using buzz score: {e}")

    # Stamp held_since on new heroes so hold logic knows when they first appeared
    if hero and not hero.get("held_since"):
        hero = dict(hero)
        hero["held_since"] = now_utc.isoformat()

    hero_slug = hero["slug"] if hero else ""
    movers    = pick_movers(all_markets, exclude_slug=hero_slug)
    ticker    = pick_ticker(all_markets)

    print(f"\n  Hero:   {hero['question'][:70] if hero else 'none'}")
    print(f"  Movers ({len(movers)}):")
    for m in movers:
        print(f"    [{m['display_category']}] {m['question'][:55]} ({m['source']})")
    print(f"  Ticker ({len(ticker)}):")
    for m in ticker:
        print(f"    [{m.get('display_category', '?')}] {m['question'][:55]} ({m['source']})")

    # Build full market catalog for category pages
    catalog = []
    seen_poly_slugs  = set()
    seen_kalshi_urls = set()

    all_sorted = sorted(all_markets, key=score_market, reverse=True)
    for m in all_sorted:
        if is_junk_market(m):
            continue
        if is_effectively_resolved(m):
            continue
        if is_past_close(m):
            continue
        if m["source"] == "Kalshi":
            url = m.get("url", m.get("slug", ""))
            if url in seen_kalshi_urls:
                continue
            seen_kalshi_urls.add(url)
        else:
            slug = m.get("slug", "")
            if slug in seen_poly_slugs:
                continue
            seen_poly_slugs.add(slug)
        if not m.get("display_category"):
            m["display_category"] = get_category_label(m)

        # ── Trading signal classification ────────────────────────────────────
        # Surfaces actionable markets for traders on category pages.
        # Priority: knife_edge > momentum > volume_spike > active > stale
        # Kalshi markets run at 10-20x lower volumes than Polymarket, so
        # thresholds are scaled down to avoid marking everything as stale.
        prob      = m.get("prob", 50)
        change    = abs(m.get("change_pts", 0))
        vol       = m.get("volume", 0)
        vol_24h   = m.get("volume_24h", 0)
        vol_ratio = vol_24h / vol if vol > 0 else 0
        is_kalshi = m.get("source") == "Kalshi"

        ke_vol_gate     = 5_000  if is_kalshi else 50_000
        spike_vol_gate  = 500    if is_kalshi else 10_000
        stale_vol_gate  = 3_000  if is_kalshi else 25_000

        if 40 <= prob <= 60 and vol >= ke_vol_gate:
            trading_signal = "knife_edge"    # max uncertainty + liquid = most tradeable
        elif change >= 5:
            trading_signal = "momentum"      # big move today — momentum play
        elif vol_ratio >= 0.20 and vol_24h >= spike_vol_gate:
            trading_signal = "volume_spike"  # heavy recent activity — something is happening
        elif vol < stale_vol_gate and change < 2:
            trading_signal = "stale"         # low vol, no move — not actionable
        else:
            trading_signal = "active"

        m["trading_signal"] = trading_signal

        # ── Category trading rank ─────────────────────────────────────────────
        # Sort score for category pages, optimized for traders.
        # Weights recent activity heavily vs buzz score (which uses total volume).
        move_score    = change * 3
        activity_score = (math.log10(vol_24h + 1) * 2) if vol_24h > 0 else 0
        ke_bonus      = 8 if trading_signal == "knife_edge" else 0
        stale_penalty = -20 if trading_signal == "stale" else 0
        m["cat_rank"] = round(move_score + activity_score + ke_bonus + stale_penalty, 2)

        catalog.append(m)

    # Sort catalog by cat_rank so frontend gets trading-optimized order by default
    catalog.sort(key=lambda m: m.get("cat_rank", 0), reverse=True)

    # Generate hero "The Prob's Take" (editorial — direction still shown in newsletter
    # but no longer drives the portfolio trade)
    if hero:
        take_result       = generate_hero_take(hero)
        hero["prob_take"] = take_result["take"]
        hero_direction    = take_result["direction"]
        hero_prob_val     = hero.get("prob", 50)
        if not (hero_prob_val >= 65 or hero_prob_val <= 35):
            hero_direction = "NO_PLAY"
            print(f"  Hero direction: NO_PLAY (prob {hero_prob_val}% in coin-flip zone)")
        else:
            print(f"  Hero direction: {hero_direction} (prob {hero_prob_val}%)")
    else:
        hero_direction = "NO_PLAY"

    # Propagate hero take back to hero_top3[0] (hero is a copy, so set it explicitly)
    if hero and hero_top3 and hero_top3[0].get("slug") == hero.get("slug"):
        hero_top3[0]["prob_take"] = hero.get("prob_take", "")

    # Generate takes for trending slots 2 and 3
    for m in hero_top3[1:]:
        try:
            t = generate_hero_take(m)
            m["prob_take"] = t["take"]
        except Exception as e:
            print(f"  [WARN] Hero take failed for trending slot: {e}")
            m["prob_take"] = ""

    # ── Pick trades for all 3 portfolio variants ─────────────────────────────
    print("\nPicking trades (3 variants)...")
    today_str = now_utc.strftime("%Y-%m-%d")
    hero_id   = hero.get("slug") or hero.get("url", "") if hero else ""
    excl      = {hero_id} if hero_id else set()

    # Model A — The Crowd: follow 65/35 conviction
    trade_market_a = pick_trade(all_markets, exclude_slugs=excl)
    if trade_market_a:
        tp = trade_market_a.get("prob", 50)
        trade_direction_a = "YES" if tp >= 65 else "NO"
        print(f"  [A] direction: {trade_direction_a} (prob {tp}%)")
    else:
        trade_direction_a = "NO_PLAY"
        print("  [A] NO_PLAY — no qualifying short-duration market today")

    # Model B — The Contrarian: fade longshots (prob <= 30%, always NO)
    trade_market_b = pick_trade_b(all_markets, exclude_slugs=excl)
    trade_direction_b = "NO" if trade_market_b else "NO_PLAY"
    if not trade_market_b:
        print("  [B] NO_PLAY — no qualifying longshot market today")

    # Model C — The Arb: bet the lagging platform on Poly/Kalshi divergences
    trade_market_c, trade_direction_c = pick_trade_c(spread_markets, all_markets, exclude_slugs=excl)

    # ── Pick trades for Experiment 2 variants (D and E) ─────────────────────
    trade_market_d = pick_trade_d(all_markets, exclude_slugs=excl)
    if trade_market_d:
        tp = trade_market_d.get("prob", 50)
        trade_direction_d = "YES" if tp >= 75 else "NO"
        print(f"  [D] direction: {trade_direction_d} (prob {tp}%)")
    else:
        trade_direction_d = "NO_PLAY"
        print("  [D] NO_PLAY — no qualifying high-conviction market today")

    trade_market_e = pick_trade_e(all_markets, exclude_slugs=excl)
    if trade_market_e:
        trade_direction_e = trade_market_e.pop("_resolved_direction", "NO_PLAY")
        print(f"  [E] direction: {trade_direction_e}")
    else:
        trade_direction_e = "NO_PLAY"
        print("  [E] NO_PLAY — no qualifying momentum market today")

    # ── Pick trades for Experiment 3 variants (exp3_a, exp3_b, exp3_c) ───────
    # exp3_a: same as Model A (follow consensus 65/35)
    trade_market_exp3_a = pick_trade(all_markets, exclude_slugs=excl | traded_ids("exp3_a"))
    if trade_market_exp3_a:
        tp = trade_market_exp3_a.get("prob", 50)
        trade_direction_exp3_a = "YES" if tp >= 65 else "NO"
        print(f"  [exp3_a] direction: {trade_direction_exp3_a} (prob {tp}%)")
    else:
        trade_direction_exp3_a = "NO_PLAY"
        print("  [exp3_a] NO_PLAY — no qualifying market today")

    # exp3_b: fade consensus (YES when prob <= 35%, NO when prob >= 65%)
    trade_market_exp3_b = pick_trade_exp3_b(all_markets, exclude_slugs=excl | traded_ids("exp3_b"))
    if trade_market_exp3_b:
        tp = trade_market_exp3_b.get("prob", 50)
        trade_direction_exp3_b = "YES" if tp <= 35 else "NO"
        print(f"  [exp3_b] direction: {trade_direction_exp3_b} (prob {tp}%)")
    else:
        trade_direction_exp3_b = "NO_PLAY"
        print("  [exp3_b] NO_PLAY — no qualifying fade market today")

    # exp3_c: follow consensus only on high-volume markets (volume > 50K)
    trade_market_exp3_c = pick_trade_exp3_c(all_markets, exclude_slugs=excl | traded_ids("exp3_c"))
    if trade_market_exp3_c:
        tp = trade_market_exp3_c.get("prob", 50)
        trade_direction_exp3_c = "YES" if tp >= 65 else "NO"
        print(f"  [exp3_c] direction: {trade_direction_exp3_c} (prob {tp}%)")
    else:
        trade_direction_exp3_c = "NO_PLAY"
        print("  [exp3_c] NO_PLAY — no qualifying high-volume market today")

    # ── Update portfolio (close resolved, open new trades) ────────────────────
    print("\nUpdating Portfolio...")
    portfolio = load_portfolio()

    today_date = now_utc.date()
    EXPERIMENT_1_END   = date(2026, 6, 9)
    EXPERIMENT_2_START = date(2026, 10, 1)
    EXPERIMENT_2_END   = date(2026, 10, 31)
    # Grace window: allow open trades to resolve up to 14 days after experiment ends
    EXPERIMENT_2_GRACE = EXPERIMENT_2_END + timedelta(days=14)
    EXPERIMENT_3_START = date(2026, 12, 1)
    EXPERIMENT_3_END   = date(2026, 12, 31)
    EXPERIMENT_3_GRACE = EXPERIMENT_3_END + timedelta(days=14)

    # Build market probability lookup once, shared across all variants
    market_lookup: dict[str, float] = {}
    for m in all_markets:
        key = m.get("slug") or m.get("url", "")
        if key:
            market_lookup[key] = m.get("prob", None)

    # Experiment 1 (A/B/C) — frozen after June 9
    if today_date <= EXPERIMENT_1_END:
        portfolio["variants"]["a"] = update_portfolio_variant(
            portfolio["variants"]["a"], trade_market_a, trade_direction_a, market_lookup, today_str, "A")
        portfolio["variants"]["b"] = update_portfolio_variant(
            portfolio["variants"]["b"], trade_market_b, trade_direction_b, market_lookup, today_str, "B")
        portfolio["variants"]["c"] = update_portfolio_variant(
            portfolio["variants"]["c"], trade_market_c, trade_direction_c, market_lookup, today_str, "C")
        print("  Experiment 1 variants updated.")
    else:
        print("  Experiment 1 locked (ended 2026-06-09). A/B/C frozen.")

    # Experiment 2 (A/D/E) — active Oct 1–31; grace window closes open trades through Nov 14
    if EXPERIMENT_2_START <= today_date <= EXPERIMENT_2_GRACE:
        # After Oct 31: pass NO_PLAY to stop new trades, but keep closing open ones
        allow_new = today_date <= EXPERIMENT_2_END
        portfolio["variants"]["a2"] = update_portfolio_variant(
            portfolio["variants"]["a2"],
            trade_market_a if allow_new else None,
            trade_direction_a if allow_new else "NO_PLAY",
            market_lookup, today_str, "A2")
        portfolio["variants"]["d"] = update_portfolio_variant(
            portfolio["variants"]["d"],
            trade_market_d if allow_new else None,
            trade_direction_d if allow_new else "NO_PLAY",
            market_lookup, today_str, "D")
        portfolio["variants"]["e"] = update_portfolio_variant(
            portfolio["variants"]["e"],
            trade_market_e if allow_new else None,
            trade_direction_e if allow_new else "NO_PLAY",
            market_lookup, today_str, "E")
        if not allow_new:
            print("  Experiment 2: Oct 31 passed — no new trades. Closing open positions only.")
        else:
            print("  Experiment 2 variants updated.")
    elif today_date < EXPERIMENT_2_START:
        print(f"  Experiment 2 not started yet. Launches {EXPERIMENT_2_START}.")
    else:
        print("  Experiment 2 grace window closed. All variants frozen.")

    # Experiment 3 (exp3_a/b/c) — active Dec 1–31; grace window through Jan 14 2027
    if EXPERIMENT_3_START <= today_date <= EXPERIMENT_3_GRACE:
        allow_new = today_date <= EXPERIMENT_3_END
        portfolio["variants"]["exp3_a"] = update_portfolio_variant(
            portfolio["variants"]["exp3_a"],
            trade_market_exp3_a if allow_new else None,
            trade_direction_exp3_a if allow_new else "NO_PLAY",
            market_lookup, today_str, "exp3_a")
        portfolio["variants"]["exp3_b"] = update_portfolio_variant(
            portfolio["variants"]["exp3_b"],
            trade_market_exp3_b if allow_new else None,
            trade_direction_exp3_b if allow_new else "NO_PLAY",
            market_lookup, today_str, "exp3_b")
        portfolio["variants"]["exp3_c"] = update_portfolio_variant(
            portfolio["variants"]["exp3_c"],
            trade_market_exp3_c if allow_new else None,
            trade_direction_exp3_c if allow_new else "NO_PLAY",
            market_lookup, today_str, "exp3_c")
        if not allow_new:
            print("  Experiment 3: Dec 31 passed — no new trades. Closing open positions only.")
        else:
            print("  Experiment 3 variants updated.")
    elif today_date < EXPERIMENT_3_START:
        print(f"  Experiment 3 not started yet. Launches {EXPERIMENT_3_START}.")
    else:
        print("  Experiment 3 grace window closed. All variants frozen.")

    save_portfolio(portfolio)

    for k, label in [("a", "A-Crowd"), ("b", "B-Contrarian"), ("c", "C-Arb"),
                     ("a2", "A2-Control"), ("d", "D-Sharp"), ("e", "E-Momentum"),
                     ("exp3_a", "3A-Crowd"), ("exp3_b", "3B-Contrarian"), ("exp3_c", "3C-SharpCrowd")]:
        if k not in portfolio.get("variants", {}):
            continue
        v = portfolio["variants"][k]
        print(f"  [{label}] ${v['current_balance']:.2f} "
              f"({v['ytd_return_pct']:+.1f}%) | "
              f"W{v['win_count']}/L{v['loss_count']} | {v['open_count']} open")

    # Expose today's trade_market for newsletter (use Model A as the "featured" trade)
    trade_market  = trade_market_a
    trade_direction = trade_direction_a

    # Generate "The Prob's Daily Take"
    print("\nGenerating Daily Take (Claude API)...")
    daily_take = generate_daily_take(hero, movers) if hero else None
    if daily_take:
        print(f"  Headline: {daily_take['headline'][:70]}")

    # Build rolling hero history (keep last 7 days for repeat-penalty)
    hero_question = hero.get("question", "") if hero else ""
    hero_cat      = hero.get("display_category", "") if hero else ""
    new_hero_topic = get_topic_key({"question": hero_question, "source": ""}) if hero_question else ""
    prev_hero_topic = recent_hero_topics[0] if recent_hero_topics else ""

    # Only advance penalty position when the hero actually CHANGES.
    # If the same hero wins two consecutive runs, it stays at index 0 (−40pts)
    # rather than moving to index 1 (−70pts). The penalty escalates only when
    # something genuinely unseats the current hero — designed for daily cycles,
    # not hourly ones where the same big story should stay front-and-centre.
    if new_hero_topic and new_hero_topic == prev_hero_topic:
        # Hero unchanged — keep history as-is so penalty clock doesn't advance
        hero_history_keys = list(recent_hero_topics)
    else:
        # New winner — prepend and push others back
        hero_history_keys = ([new_hero_topic] if new_hero_topic else [])
        hero_history_keys += [t for t in recent_hero_topics if t not in hero_history_keys]
        hero_history_keys  = hero_history_keys[:7]   # cap at 7 days
    # Store category history (last 3 days for diversity penalty)
    hero_cat_history = ([hero_cat] if hero_cat else [])
    hero_cat_history += [c for c in recent_hero_categories if c not in hero_cat_history]
    hero_cat_history  = hero_cat_history[:3]

    # Portfolio summary for frontend — all 3 variants, trades newest-first
    def _variant_summary(v: dict) -> dict:
        return {
            "name":             v["name"],
            "strategy":         v["strategy"],
            "thesis":           v["thesis"],
            "current_balance":  v["current_balance"],
            "ytd_return_pct":   v["ytd_return_pct"],
            "win_count":        v["win_count"],
            "loss_count":       v["loss_count"],
            "open_count":       v["open_count"],
            "start_date":       v.get("start_date", ""),
            "trades":           list(reversed(v["trades"])),
        }

    portfolio_summary = {
        "starting_balance": PORTFOLIO_START_BALANCE,
        "active_experiment": portfolio.get("active_experiment", 3),
        "variants": {
            "a": _variant_summary(portfolio["variants"]["a"]),
            "b": _variant_summary(portfolio["variants"]["b"]),
            "c": _variant_summary(portfolio["variants"]["c"]),
            "exp3_a": _variant_summary(portfolio["variants"]["exp3_a"]),
            "exp3_b": _variant_summary(portfolio["variants"]["exp3_b"]),
            "exp3_c": _variant_summary(portfolio["variants"]["exp3_c"]),
        },
    }

    output = {
        "updated":               updated_str,
        "updated_iso":           now_utc.isoformat(),
        "hero":                  hero,
        "hero_trending":         hero_top3,      # top 3 markets for the trending carousel
        "trade":                 trade_market,   # today's portfolio trade (short-duration, ≤14 days)
        "hero_history":          hero_history_keys,
        "hero_category_history": hero_cat_history,
        "trending_topics":       trending_topics[:30],
        "movers":                movers,
        "ticker":                ticker,
        "daily_take":            daily_take,
        "all_markets":           catalog,
        "portfolio":             portfolio_summary,
        "the_spread":            spread_markets,
    }

    os.makedirs("data", exist_ok=True)
    with open("data/markets.json", "w") as f:
        json.dump(output, f, indent=2)

    # Save full Kalshi price snapshot for tomorrow's delta calculation
    # Must save ALL fetched markets (427), not just the catalog subset
    kalshi_snapshot = {m["slug"]: m["prob"] for m in kalshi_markets}
    with open("data/kalshi_snapshot.json", "w") as f:
        json.dump(kalshi_snapshot, f)
    print(f"  Saved {len(kalshi_snapshot)} Kalshi prices to kalshi_snapshot.json")

    print(f"\n✓ Wrote data/markets.json")
    print(f"  Updated: {updated_str}")

if __name__ == "__main__":
    main()
