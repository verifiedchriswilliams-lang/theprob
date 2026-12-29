"""Pre-send quality gate: hard lint rules, then a second model scores the survivors."""
import json
import os
import re

import requests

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


def judge(kind: str, candidates: list, context: str, require_lead: bool = False) -> list:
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
        by_i = {int(x["i"]): {k: float(x[k]) for k in CRITERIA} for x in rows}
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


def pick_lead(markets: dict):
    """Choose the email's lead from the hero and trending markets. Returns (market, options)."""
    pool, seen = [], set()
    for m in [markets.get("hero")] + markets.get("hero_trending", []):
        if m and m.get("question") not in seen:
            seen.add(m.get("question"))
            pool.append(m)
    moving = [m for m in pool if abs(m.get("change_pts", 0)) >= 2]
    if len(moving) < 2:
        moving = pool
    labels = [f"{m['question']} ({m.get('prob')}%, {m.get('change_pts')} pts today, "
              f"{m.get('volume_fmt')})" for m in moving]
    scores = judge("lead story", labels, "Pick what should open today's email.")
    if not scores:
        return markets.get("hero"), []
    options = [{"text": m["question"], **s} for m, s in zip(moving, scores)]
    return moving[best_index(scores)], options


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
