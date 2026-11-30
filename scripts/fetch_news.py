#!/usr/bin/env python3
"""
fetch_news.py
Fetches prediction market news from Google News RSS.
Generates 2-sentence Hustle-style summaries via Claude API.
Writes data/news.json — runs 4x daily via GitHub Actions.

HOUSE STYLE (see fetch_markets.py):
  - No em dashes. Ever.
  - Short sentences. Active voice.
  - Numbers as numerals.
  - Confident, not hedging.
"""

import os
import json
import time
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from urllib.parse import quote
import requests

# ── CONFIG ────────────────────────────────────────────────────────────────────

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL      = "claude-haiku-4-5"

MAX_ARTICLES      = 12   # Total articles in news.json (news.html shows all)
HOMEPAGE_COUNT    = 3    # Articles surfaced on the homepage Daily Brief
CACHE_HOURS       = 5    # Minimum hours before re-fetching existing article

# Search queries — ordered by priority
# Each pulls up to ~10 results; we merge, dedup by URL, keep best MAX_ARTICLES
SEARCH_QUERIES = [
    "Polymarket prediction market",
    "Kalshi prediction market",
    "prediction markets news",
]

GNEWS_BASE   = "https://news.google.com/rss/search"
MAX_AGE_DAYS = 7   # Drop articles older than this

# ── JUNK FILTERS ──────────────────────────────────────────────────────────────

# Domains producing affiliate/promo/odds-aggregator content, not journalism
JUNK_DOMAINS = {
    "silive.com", "nj.com", "pennlive.com", "masslive.com", "al.com",
    "oregonlive.com", "newyorkupstate.com", "syracuse.com",
    "sportsbettingdime.com", "pickswise.com", "vegasinsider.com",
    "oddschecker.com", "actionnetwork.com", "covers.com",
    "bettingnews.com", "bookies.com", "dimers.com", "sportsnaut.com",
    "lineups.com", "betmgm.com", "draftkings.com", "fanduel.com",
    "bestodds.com", "oddstrader.com", "thelines.com",
}

# Title patterns signaling promo codes, odds pages, or non-editorial content
JUNK_TITLE_PATTERNS = [
    r"promo code",
    r"bonus code",
    r"referral code",
    r"referral promo",
    r"\$\d+\s*(bonus|credit|referral)",
    r"opens up or down",
    r"up or down.{0,30}\d+ minutes",
    r"up or down.{0,30}\d+ hours",
    r"predictions?\s*&\s*odds",
    r"odds\s*&\s*predictions?",
    r"best odds",
    r"how many inches",
    r"inches of (snow|rain)",
    r"weather forecast",
    r"temperature.{0,20}predict",
    r"free picks",
    r"trading odds",
]

def is_junk_article(a: dict) -> bool:
    """Return True if article is SEO/affiliate/promo content, not real journalism."""
    title  = a.get("title",  "").lower()
    url    = a.get("url",    "").lower()
    source = a.get("source", "").lower()
    # Check URL (works for non-Google-redirected links)
    for domain in JUNK_DOMAINS:
        if domain in url:
            return True
    # Check source name — Google News wraps URLs in redirects so domain
    # never appears in the URL string; source name is extracted from the title
    for domain in JUNK_DOMAINS:
        domain_root = domain.split(".")[0]  # "oregonlive" from "oregonlive.com"
        if domain_root in source:
            return True
    for pattern in JUNK_TITLE_PATTERNS:
        if re.search(pattern, title, re.IGNORECASE):
            return True
    return False

def is_stale_article(a: dict) -> bool:
    """Return True if article is older than MAX_AGE_DAYS."""
    try:
        pub = datetime.fromisoformat(a.get("pub_iso", ""))
        if pub.tzinfo is None:
            pub = pub.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - pub).days > MAX_AGE_DAYS
    except Exception:
        return False

HOUSE_STYLE_SYSTEM = (
    "You write for The Prob, a prediction markets newsletter. "
    "Voice: sharp, confident, dry wit, slightly irreverent. Like The Hustle. "
    "Intelligent but not academic. Opinionated but not arrogant. "
    "NEVER use em dashes. Use a comma or start a new sentence instead. "
    "Short sentences. Active voice. Numbers as numerals ($2M, 47%). "
    "No hedging ('perhaps', 'might', 'could potentially'). No fluff. No filler. "
    "Undetectable as AI. Write like a smart human who finds this genuinely interesting."
)

# ── FETCH RSS ─────────────────────────────────────────────────────────────────

def clean_text(text: str) -> str:
    """Decode HTML entities, strip tags, collapse whitespace."""
    import html
    text = html.unescape(text)               # &nbsp; → space, &amp; → &, etc.
    text = re.sub(r"<[^>]+>", " ", text)     # strip any HTML tags
    text = re.sub(r"\s+", " ", text).strip() # collapse whitespace
    return text

def fetch_gnews(query: str, max_results: int = 15) -> list[dict]:
    """Fetch Google News RSS for a query, return list of raw article dicts."""
    url    = f"{GNEWS_BASE}?q={quote(query)}&hl=en-US&gl=US&ceid=US:en"
    articles = []
    try:
        r = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        root = ET.fromstring(r.content)
        channel = root.find("channel")
        if channel is None:
            return []
        for item in channel.findall("item")[:max_results]:
            title  = clean_text(item.findtext("title", ""))
            link   = item.findtext("link", "").strip()
            pub    = item.findtext("pubDate", "").strip()
            desc   = clean_text(item.findtext("description", ""))

            if not title or not link:
                continue

            # Parse publication date
            pub_iso = ""
            try:
                dt      = datetime.strptime(pub, "%a, %d %b %Y %H:%M:%S %Z")
                pub_iso = dt.replace(tzinfo=timezone.utc).isoformat()
            except Exception:
                pub_iso = datetime.now(timezone.utc).isoformat()

            # Extract source name from title (Google News appends " - Source Name")
            source_name = ""
            if " - " in title:
                parts       = title.rsplit(" - ", 1)
                title       = parts[0].strip()
                source_name = parts[1].strip()

            # Drop descriptions that are just the title repeated or source-only
            if desc.lower().startswith(title.lower()[:40].lower()):
                desc = ""

            articles.append({
                "title":       title,
                "url":         link,
                "source":      source_name,
                "pub_iso":     pub_iso,
                "description": desc,
                "summary":     "",   # filled by Claude
            })
    except Exception as e:
        print(f"  [WARN] RSS fetch failed for '{query}': {e}")
    return articles


def merge_and_dedup(all_articles: list[list[dict]]) -> list[dict]:
    """Merge results from multiple queries, dedup by URL, sort by date."""
    seen_urls = set()
    merged    = []
    for batch in all_articles:
        for a in batch:
            url = a["url"]
            # Normalize Google redirect URLs (they wrap with /url?...)
            if "news.google.com/rss/articles" in url:
                url = a["url"]  # keep as-is; redirect resolves on click
            if url in seen_urls:
                continue
            seen_urls.add(url)
            merged.append(a)
    # Sort by publication date, newest first
    merged.sort(key=lambda x: x.get("pub_iso", ""), reverse=True)
    return merged


# ── SOURCE PRIORITY ───────────────────────────────────────────────────────────
# When multiple outlets cover the same story, keep the highest-ranked source.
# Lower number = higher priority.
SOURCE_PRIORITY = {
    "reuters":       1,
    "ap":            1,
    "associated press": 1,
    "wsj":           2,
    "wall street journal": 2,
    "new york times": 2,
    "nyt":           2,
    "washington post": 2,
    "bloomberg":     2,
    "bloomberg.com": 2,
    "financial times": 2,
    "ft":            2,
    "the economist": 2,
    "bbc":           3,
    "bbc news":      3,
    "the guardian":  3,
    "axios":         3,
    "politico":      3,
    "the atlantic":  3,
    "wired":         3,
    "techcrunch":    4,
    "the verge":     4,
    "ars technica":  4,
    "coindesk":      4,
    "fortune":       4,
    "business insider": 4,
    "cnbc":          4,
    "cnn":           4,
    "npr":           4,
    "usa today":     5,
    "futurism":      5,
    "decrypt":       5,
}

def source_rank(source: str) -> int:
    """Return priority rank for a source name. Lower = better. Unknown = 99."""
    return SOURCE_PRIORITY.get(source.lower().strip(), 99)


def title_keywords(title: str) -> set:
    """Extract meaningful keywords from a title for story clustering."""
    # Remove common stop words and short tokens
    STOPWORDS = {
        "a", "an", "the", "and", "or", "but", "in", "on", "at", "to", "for",
        "of", "with", "by", "from", "is", "are", "was", "were", "be", "been",
        "as", "it", "its", "this", "that", "will", "has", "have", "had",
        "not", "no", "can", "could", "would", "should", "may", "might",
        "over", "about", "after", "before", "into", "than", "up", "out",
        "new", "says", "say", "said", "how", "what", "when", "who", "why",
    }
    words = re.findall(r"[a-zA-Z]{3,}", title.lower())
    return {w for w in words if w not in STOPWORDS}


def cluster_by_story(articles: list[dict], min_shared: int = 3) -> list[dict]:
    """
    Group articles covering the same story. For each cluster, keep only the
    highest-priority source. Returns deduplicated list sorted by date.

    min_shared: minimum shared keywords to consider two articles the same story.
    """
    if not articles:
        return articles

    # Pre-compute keywords for each article
    keywords = [title_keywords(a["title"]) for a in articles]

    # Union-Find to group articles into story clusters
    parent = list(range(len(articles)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x, y):
        parent[find(x)] = find(y)

    for i in range(len(articles)):
        for j in range(i + 1, len(articles)):
            shared = keywords[i] & keywords[j]
            if len(shared) >= min_shared:
                union(i, j)

    # Group by cluster root
    clusters: dict[int, list[int]] = {}
    for i in range(len(articles)):
        root = find(i)
        clusters.setdefault(root, []).append(i)

    # From each cluster, keep the best source. Tie-break by recency.
    result = []
    for indices in clusters.values():
        best = min(
            indices,
            key=lambda i: (
                source_rank(articles[i].get("source", "")),
                # Negate pub_iso so newer = lower sort value on tie
                articles[i].get("pub_iso", "")[::-1],
            )
        )
        result.append(articles[best])

    # Re-sort by date descending
    result.sort(key=lambda x: x.get("pub_iso", ""), reverse=True)

    removed = len(articles) - len(result)
    if removed:
        print(f"  {len(result)} after story dedup (removed {removed} duplicate stories)")

    return result

def summarize_article(title: str, description: str) -> str:
    """
    Call Claude API to generate a 2-sentence Hustle-style summary.
    Works from title alone if description is empty.
    """
    if not ANTHROPIC_API_KEY:
        return ""

    # Build prompt — if no description, work from title only
    if description and len(description) > 30:
        prompt = (
            f"Article title: {title}\n\n"
            f"Article snippet: {description}\n\n"
            "Write exactly 2 short sentences for The Prob newsletter. "
            "Sentence 1: the most surprising or specific fact from this story, with a number if one exists. Lead with the news, not background. "
            "Sentence 2: the direct trading implication — what this means for someone betting on a prediction market right now. "
            "Be opinionated. If there is an obvious trade, say it. No hedging. No em dashes. No 'This article' opener. "
            "Example of good output: 'Kalshi hit $2B in volume this month, up 40% from October. '
            'If that pace holds, sports contracts will dominate by Q1 — load up on NBA Finals markets now.'"
        )
    else:
        prompt = (
            f"Article title: {title}\n\n"
            "Based only on this headline, write exactly 2 short sentences for The Prob newsletter. "
            "Sentence 1: the core news in plain terms, with any implied number or change. "
            "Sentence 2: the direct trading implication for prediction market bettors. "
            "Be opinionated. If there is an obvious trade, say it. No hedging. No em dashes. No 'This article' opener."
        )

    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key":         ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type":      "application/json",
            },
            json={
                "model":      CLAUDE_MODEL,
                "max_tokens": 120,
                "system":     HOUSE_STYLE_SYSTEM,
                "messages":   [{"role": "user", "content": prompt}],
            },
            timeout=20,
        )
        if not r.ok:
            print(f"  [DEBUG] API status {r.status_code}: {r.text[:200]}")
        r.raise_for_status()
        data    = r.json()
        summary = data["content"][0]["text"].strip()
        # Hard enforce: strip any em dashes that slipped through
        summary = summary.replace("\u2014", ",").replace(" -- ", ", ")
        return summary
    except Exception as e:
        print(f"  [WARN] Claude summary failed: {e}")
        return f"{description[:180]}..." if len(description) > 180 else description


def format_pub_date(pub_iso: str) -> str:
    """Format ISO date as 'Feb 22' or 'Feb 22, 2026' if not current year."""
    try:
        dt      = datetime.fromisoformat(pub_iso)
        now     = datetime.now(timezone.utc)
        if dt.year == now.year:
            return dt.strftime("%b %-d")
        return dt.strftime("%b %-d, %Y")
    except Exception:
        return ""


# ── MAIN ──────────────────────────────────────────────────────────────────────

def main():
    now_utc     = datetime.now(timezone.utc)
    now_et      = now_utc + timedelta(hours=-5)
    updated_str = now_et.strftime("%b %-d, %Y · %-I:%M %p ET")

    # Load existing news.json to avoid re-summarizing articles we already have
    existing_summaries = {}
    try:
        with open("data/news.json") as f:
            existing = json.load(f)
            for a in existing.get("articles", []):
                summary = a.get("summary", "")
                # Discard cached summaries that contain raw HTML entities (bad fallbacks)
                if a.get("url") and summary and "&nbsp;" not in summary and "&amp;" not in summary:
                    existing_summaries[a["url"]] = summary
        print(f"  Loaded {len(existing_summaries)} cached summaries")
    except FileNotFoundError:
        print("  No existing news.json — starting fresh")

    # Fetch from all queries
    print("Fetching news from Google News RSS...")
    all_batches = []
    for query in SEARCH_QUERIES:
        print(f"  Querying: '{query}'")
        batch = fetch_gnews(query, max_results=15)
        print(f"    Got {len(batch)} articles")
        all_batches.append(batch)
        time.sleep(0.5)  # be polite

    articles = merge_and_dedup(all_batches)
    print(f"  {len(articles)} unique articles after dedup")

    # Filter junk and stale articles
    before = len(articles)
    articles = [a for a in articles if not is_junk_article(a) and not is_stale_article(a)]
    print(f"  {len(articles)} after junk/stale filter (removed {before - len(articles)})")

    # Cluster same-story articles, keep best source per story
    articles = cluster_by_story(articles, min_shared=3)

    # Keep top MAX_ARTICLES by recency
    articles = articles[:MAX_ARTICLES]

    # Generate summaries — use cached if available, else call Claude
    print(f"Generating summaries (Claude API)...")
    for i, a in enumerate(articles):
        url = a["url"]
        if url in existing_summaries:
            a["summary"] = existing_summaries[url]
            print(f"  [{i+1}/{len(articles)}] cached  — {a['title'][:60]}")
        else:
            print(f"  [{i+1}/{len(articles)}] summarizing — {a['title'][:60]}")
            a["summary"] = summarize_article(a["title"], a["description"])
            time.sleep(0.3)  # gentle rate limiting

        a["pub_display"] = format_pub_date(a["pub_iso"])

    output = {
        "updated":        updated_str,
        "updated_iso":    now_utc.isoformat(),
        "homepage_count": HOMEPAGE_COUNT,
        "articles":       articles,
    }

    os.makedirs("data", exist_ok=True)
    with open("data/news.json", "w") as f:
        json.dump(output, f, indent=2)

    print(f"\n✓ Wrote data/news.json ({len(articles)} articles)")
    print(f"  Updated: {updated_str}")

    # Accumulate articles into weekly_stories.json for Sunday 5 auto-selection.
    # Keeps up to 50 unique articles from the past 7 days; Sunday 5 picks the top 5.
    weekly_path = "data/weekly_stories.json"
    try:
        with open(weekly_path) as f:
            weekly = json.load(f)
    except Exception:
        weekly = []

    existing_urls = {w["url"] for w in weekly}
    cutoff = now_utc - timedelta(days=7)
    for a in articles:
        if a["url"] not in existing_urls:
            weekly.append({
                "url":        a["url"],
                "title":      a["title"],
                "source":     a["source"],
                "summary":    a.get("summary", ""),
                "pub_iso":    a.get("pub_iso", ""),
                "pub_display": a.get("pub_display", ""),
            })
            existing_urls.add(a["url"])

    # Drop articles older than 7 days
    def _iso(s):
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return now_utc - timedelta(days=8)

    weekly = [w for w in weekly if _iso(w.get("pub_iso", "")) >= cutoff]
    weekly = weekly[-50:]  # Cap at 50

    with open(weekly_path, "w") as f:
        json.dump(weekly, f, indent=2)

    print(f"  Weekly accumulator: {len(weekly)} articles → data/weekly_stories.json")

if __name__ == "__main__":
    main()
