"""Pre-send quality gate: hard lint rules, then a second model scores the survivors."""
import json
import os
import re
from datetime import date

import requests

import holidays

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


def lead_pool(markets: dict, day, hol: dict, limit: int = 24) -> list:
    """Candidates for the email's lead, drawn from the whole board."""
    everything = markets.get("all_markets", [])
    by_volume = sorted(everything, key=lambda m: -(m.get("volume_24h") or 0))
    ranked = [m for m in everything if (m.get("poly_trend_rank") or 99) <= 10
              or (m.get("kalshi_trend_rank") or 99) <= 10]
    swings = sorted(everything, key=lambda m: -abs(m.get("change_pts") or 0))[:10]
    themed = [m for m in by_volume if holidays.matches(m.get("question", ""), hol)][:8]
    featured = [markets.get("hero")] + markets.get("hero_trending", [])

    pool, seen = [], set()
    for m in themed + featured + ranked + swings + by_volume:
        if not m or len(pool) >= limit:
            continue
        q = clean_title(m.get("question", ""))
        end = str(m.get("end_date_raw") or "")[:10]
        days = (date.fromisoformat(end) - day).days if re.match(r"\d{4}-\d\d-\d\d$", end) else None
        prob, move = m.get("prob", 50), abs(m.get("change_pts") or 0)
        if _stem(q) in seen or not 3 <= prob <= 97 or (days is not None and days < 0):
            continue
        # A far-off market that barely moved is not today's story
        if days is not None and days > 120 and move < 5:
            continue
        if m.get("is_sports") and not holidays.matches(q, hol):
            continue
        seen.add(_stem(q))
        pool.append({**m, "question": q})
    return pool


def pick_lead(markets: dict, headlines: list = ()):
    """Choose the email's lead. Returns (market, options)."""
    day = holidays.today()
    hol = holidays.holiday(day)
    pool = lead_pool(markets, day, hol)
    if not pool:
        return markets.get("hero"), []
    labels = [f"{m['question']} ({m.get('prob')}%, {m.get('change_pts')} pts today, "
              f"{m.get('volume_fmt')}, resolves {m.get('end_date')})" for m in pool]
    context = (f"Today is {day:%A, %B %-d, %Y}." + (f" It is {hol['name']}." if hol else "")
               + " Pick what should open today's email. Readers want what people are talking about "
                 "right now, not a slow long-range race."
               + ("\nRecent headlines:\n" + "\n".join(headlines) if headlines else ""))
    extra = {"timely": "tied to today or this week's events"}
    if hol:
        extra["holiday"] = f"fits {hol['name']}; 1 if unrelated"
    scores = judge("lead story", labels, context, extra=extra)
    if not scores:
        return pool[0], []
    for s in scores:
        s["lead_score"] = round((2 * s["timely"] + 2 * s["talked_about"] + s["curiosity"]
                                 + s["entertainment"] + s.get("holiday", 0)) / (7 if hol else 6), 2)
    best = max(range(len(pool)), key=lambda i: scores[i]["lead_score"])
    options = sorted(({"text": m["question"], **s} for m, s in zip(pool, scores)),
                     key=lambda o: -o["lead_score"])
    return pool[best], options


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
