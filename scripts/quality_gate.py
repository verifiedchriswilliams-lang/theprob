"""Pre-send quality gate: hard lint rules, then a second model scores the survivors."""
import json
import os
import re
from datetime import date

import requests

import holidays
import spotlight

LOG_PATH = "data/quality_log.jsonl"
VOTES_PATH = "data/votes.json"
JUDGE_MODEL = "claude-sonnet-5-5"
CRITERIA = ("curiosity", "entertainment", "accuracy", "talked_about")
BANNED = ("smart money", "sharp money", "what happened?", "what is the market currently pricing")


def clean_title(q: str) -> str:
    """Repair stitched exchange titles such as 'Golden State wins: Golden State'."""
    m = re.match(r"^(.+?) wins: \1$", q.strip(), re.I)
    if m:
        return f"Will {m.group(1)} win?"
    head, sep, tail = q.partition("?: ")
    if sep and tail.startswith("Will ") and tail.endswith("?"):
        return tail
    return q


def clean_take(take: str) -> str:
    """Drop a bare leading YES./NO. and reject takes that claim unseen money flows."""
    take = re.sub(r"^(YES|NO)\s*[.:,]\s*", "", take.strip())
    return "" if any(b in take.lower() for b in BANNED) else take


def lint_subject(s: str, recent: list) -> list:
    problems = []
    low = s.lower()
    if not 20 <= len(s) <= 75:
        problems.append("length")
    if any(b in low for b in BANNED):
        problems.append("banned phrase")
    if "\u2014" in s or re.search(r"[*_`#]", s):
        problems.append("formatting")
    if low in (r.lower() for r in recent):
        problems.append("repeat")
    return problems


def read_log() -> list:
    try:
        with open(LOG_PATH) as f:
            return [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []


def read_votes() -> list:
    try:
        with open(VOTES_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def judge(kind: str, candidates: list, context: str, require_lead: bool = False,
          extra: dict = None) -> list:
    """Return one {scores..., total} dict per candidate, or [] if the judge is unavailable."""
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key or not candidates:
        return []
    taste = "\n".join(f"- {v['date']}: {v['comment']}" for v in read_votes()[-10:]) or "(no votes yet)"
    prompt = (
        f"You are a tough editor scoring {kind} options for The Prob, a prediction-market email.\n"
        f"Context:\n{context}\n\nThe publisher's recent feedback (weigh it heavily):\n{taste}\n\n"
        "Score every option 1-10 on: curiosity, entertainment, accuracy (only claims the context "
        "supports), talked_about (is the general public discussing this today).\n\nOptions:\n"
        + "\n".join(f"{i}. {c}" for i, c in enumerate(candidates))
        + '\n\nReply with only a JSON array: [{"i":0,"curiosity":0,"entertainment":0,'
        '"accuracy":0,"talked_about":0}, ...]'
    )
    if extra:
        prompt += "\nAlso score 1-10 on each object: " + "; ".join(f"{k} ({v})" for k, v in extra.items())
    if require_lead:
        prompt += ('\nAlso give each object "on_lead": true only if the option is clearly about '
                   'the lead market in the context, false if it is about any other story.')
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": JUDGE_MODEL, "max_tokens": 4000,
                  "messages": [{"role": "user", "content": prompt}]},
            timeout=90,
        )
        r.raise_for_status()
        text = "".join(b.get("text", "") for b in r.json()["content"] if b.get("type") == "text")
        rows = json.loads(re.search(r"\[.*\]", text, re.S).group(0))
        by_i = {int(x["i"]): {k: float(x[k]) for k in (*CRITERIA, *(extra or {}))} for x in rows}
        out = [by_i[i] for i in range(len(candidates))]
        if require_lead:
            for i, s in enumerate(out):
                s["on_lead"] = next(x for x in rows if int(x["i"]) == i).get("on_lead") is True
        for s in out:
            s["total"] = round(sum(s[k] for k in CRITERIA) / len(CRITERIA), 2)
        return out
    except Exception as e:
        print(f"  [WARN] Judge unavailable: {e}")
        return []


def best_index(scores: list) -> int:
    """Highest total among options that pass accuracy; highest total if none do."""
    ok = [i for i, s in enumerate(scores) if s["accuracy"] >= 7] or range(len(scores))
    return max(ok, key=lambda i: scores[i]["total"])


def _stem(q: str) -> str:
    """Collapse dated or numbered variants of one market ('... through January 8?')."""
    q = re.sub(r"\b(january|february|march|april|may|june|july|august|september|october|november|december)\b",
               "", q.lower())
    return re.sub(r"[\d,.$%?]+|\s+", " ", q).strip()


def lead_pool(items: list, day, hol: dict, limit: int = 30) -> list:
    """Filter promoted markets down to ones that could honestly be today's story."""
    pool, seen = [], set()
    ordered = sorted(items, key=lambda m: (not holidays.matches(m.get("question", ""), hol),
                                           -len(m.get("spotlight", []))))
    for m in ordered:
        if len(pool) >= limit:
            break
        q = clean_title(m.get("question", ""))
        end = str(m.get("end_date_raw") or "")[:10]
        days = (date.fromisoformat(end) - day).days if re.match(r"\d{4}-\d\d-\d\d$", end) else None
        prob, move = m.get("prob", 50), abs(m.get("change_pts") or 0)
        # A near-certain market is old news unless it just got there
        decided = not 3 <= prob <= 97 and not (move >= 30 and 0.5 < prob < 99.5)
        if _stem(q) in seen or decided or (days is not None and days < 0):
            continue
        # A far-off market that barely moved is not today's story
        if days is not None and days > 120 and move < 5:
            continue
        # Sports only when it belongs to the day (holiday match) or both exchanges push it
        if m.get("is_sports") and not (holidays.matches(f"{q} {m.get('category', '')}", hol)
                                       or len({p.split()[0] for p in m.get("spotlight", [])}) > 1):
            continue
        seen.add(_stem(q))
        pool.append({**m, "question": q})
    return pool


def pick_leads(markets: dict, headlines: list = (), n: int = 3):
    """Rank what the exchanges are promoting. Returns (best n markets, scored options)."""
    day = holidays.today()
    hol = holidays.holiday(day)
    pool = lead_pool(spotlight.fetch_spotlight(), day, hol)
    if len(pool) < 3:
        print("  [WARN] Exchange spotlight thin, falling back to the whole board")
        pool = lead_pool(markets.get("all_markets", []), day, hol)
    if not pool:
        return [], []
    labels = [f"{m['question']} ({m.get('prob')}%, {m.get('change_pts')} pts today, "
              f"{m.get('volume_fmt')}, resolves {m.get('end_date')}; promoted by: "
              f"{', '.join(m.get('spotlight', [])) or 'nobody'})" for m in pool]
    context = (f"Today is {day:%A, %B %-d, %Y}." + (f" It is {hol['name']}." if hol else "")
               + " Pick what should open today's email and website. Readers want what people are "
                 "talking about right now, not a slow long-range race."
               + ("\nRecent headlines:\n" + "\n".join(headlines) if headlines else ""))
    extra = {"timely": "tied to today or this week's events"}
    if hol:
        extra["holiday"] = f"fits {hol['name']}; 1 if unrelated"
    scores = judge("lead story", labels, context, extra=extra)
    if not scores:
        return pool[:n], []
    for m, s in zip(pool, scores):
        base = (2 * s["timely"] + 2 * s["talked_about"] + s["curiosity"]
                + s["entertainment"] + s.get("holiday", 0)) / (7 if hol else 6)
        # Front-page placement on the exchanges is evidence people are looking at it
        s["lead_score"] = round(base + min(0.4 * (len(m.get("spotlight", [])) - 1), 0.8)
                                + (0.4 if any("homepage" in p or "trending" in p
                                              for p in m.get("spotlight", [])) else 0), 2)
        # A 50-point day on $1M+ outranks anything merely being promoted
        if "Polymarket surging" in m.get("spotlight", []) and abs(m.get("change_pts") or 0) >= 50:
            s["lead_score"] += 5
    order = sorted(range(len(pool)), key=lambda i: -scores[i]["lead_score"])
    options = [{"text": pool[i]["question"], "spotlight": pool[i].get("spotlight", []), **scores[i]}
               for i in order]
    return [pool[i] for i in order[:n]], options


def pick_lead(markets: dict, headlines: list = ()):
    """The single email lead. Returns (market, options)."""
    best, options = pick_leads(markets, headlines, n=1)
    return (best[0] if best else markets.get("hero")), options


def verify_pairs(pairs: list) -> list:
    """Keep only cross-exchange pairs that ask the same question. Fails closed."""
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key or not pairs:
        return []
    listing = "\n".join(f"{i}. A: {p.get('poly_question')} | B: {p.get('kalshi_question')} "
                        f"| B ticker: {p.get('kalshi_ticker')}" for i, p in enumerate(pairs))
    prompt = (
        "Each line pairs two prediction markets. Return the numbers of the pairs where A and B "
        "would ALWAYS resolve the same way: same subject, same outcome, same threshold and same "
        "time window. A season title is not one game. A candidate is not a group of candidates. "
        "If anything is uncertain, leave the pair out.\n\n" + listing
        + "\n\nReply with only a JSON array of numbers, e.g. [0,3] or [].")
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": JUDGE_MODEL, "max_tokens": 2000,
                  "messages": [{"role": "user", "content": prompt}]},
            timeout=90)
        r.raise_for_status()
        text = "".join(b.get("text", "") for b in r.json()["content"] if b.get("type") == "text")
        keep = json.loads(re.findall(r"\[[\d,\s]*\]", text)[-1])
        return [pairs[i] for i in keep if 0 <= i < len(pairs)]
    except Exception as e:
        print(f"  [WARN] Spread check unavailable, showing no gaps: {e}")
        return []


def platform_leaders(markets: dict) -> dict:
    """What each exchange ranks highest today, for comparison with our lead."""
    out = {}
    for name, key in (("Polymarket", "poly_trend_rank"), ("Kalshi", "kalshi_trend_rank")):
        ranked = [m for m in markets.get("all_markets", []) if m.get(key)]
        ranked.sort(key=lambda m: m[key])
        titles = list(dict.fromkeys(m["question"] for m in ranked))
        out[name] = titles[:3]
    return out


def log_issue(record: dict) -> None:
    with open(LOG_PATH, "a") as f:
        f.write(json.dumps(record) + "\n")
