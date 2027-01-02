"""What readers did with the last send, plus one proposed change.

The repo and its issues are public: only counts leave this module, never an address.
`python reader_report.py --setup-tracking` turns Resend open and click tracking on.
"""
import json
import os
import re
import sys

import requests

from quality_gate import JUDGE_MODEL, read_log, read_votes
from resend_broadcast import _call

VOTE_API = "https://theprob-subscribe.verifiedchriswilliams.workers.dev/votes"
PROPOSALS_PATH = "data/proposals.json"
DOMAIN = "theprob.ai"


def setup_tracking() -> None:
    """Enable tracking and print the DNS records Resend still needs."""
    domain = next(d for d in _call("GET", "/domains")["data"] if d["name"] == DOMAIN)
    path = f"/domains/{domain['id']}"
    body = {"open_tracking": True, "click_tracking": True}
    if not _call("GET", path).get("tracking_subdomain"):
        body["tracking_subdomain"] = "links"
    _call("PATCH", path, body)
    try:
        _call("POST", path + "/verify")
    except Exception as e:
        print("verify:", e)
    state = _call("GET", path)
    for key in ("open_tracking", "click_tracking", "tracking_subdomain"):
        print(f"{key}: {state.get(key)}")
    for r in state.get("records", []):
        if r.get("record") == "Tracking":
            print(f"DNS needed: {r['type']} {r['name']} -> {r['value']} ({r.get('status')})")


def last_send(today: str):
    sends = [r for r in read_log()
             if r.get("broadcast_id") and not r.get("dry_run") and r["date"] < today]
    return sends[-1] if sends else None


def clicked_links(broadcast_id: str) -> list:
    rows = _call("GET", f"/broadcasts/{broadcast_id}/clicked-links?limit=100").get("data", [])
    out = {}
    for row in rows:
        url = row["url"].split("?")[0]
        # Unsubscribe URLs identify a person; vote links are counted separately
        if "unsubscribe" in url.lower() or url.endswith("/vote.html"):
            continue
        out[url] = out.get(url, 0) + row.get("unique_clicks", 0)
    return sorted(out.items(), key=lambda kv: -kv[1])[:6]


def engagement(record: dict):
    """(delivered, opened, clicked) for one send, from the per-recipient status."""
    events, after = [], ""
    for _ in range(20):
        page = _call("GET", f"/emails?limit=100{after}")
        data = page.get("data", [])
        events += [e.get("last_event") for e in data
                   if e.get("subject") == record["subject"]
                   and str(e.get("created_at", ""))[:10] == record["date"]]
        if not page.get("has_more") or not data:
            break
        after = f"&after={data[-1]['id']}"
    if not events:
        return None
    return (sum(e in ("delivered", "opened", "clicked") for e in events),
            sum(e in ("opened", "clicked") for e in events),
            sum(e == "clicked" for e in events))


def audience() -> tuple:
    """(subscribed, unsubscribed) counts."""
    people, after = [], ""
    for _ in range(100):
        page = _call("GET", f"/audiences/{os.environ['RESEND_AUDIENCE_ID']}/contacts?limit=100{after}")
        data = page.get("data", [])
        people += data
        if not page.get("has_more") or not data:
            break
        after = f"&after={data[-1]['id']}"
    gone = sum(bool(p.get("unsubscribed")) for p in people)
    return len(people) - gone, gone


def gather(today: str) -> dict:
    """Every number is optional: one failed call must not lose the rest."""
    stats = {}
    record = last_send(today)

    def attempt(name, fn):
        try:
            stats[name] = fn()
        except Exception as e:
            print(f"  [WARN] {name} unavailable: {type(e).__name__}")
            stats[name] = None

    attempt("audience", audience)
    if record:
        stats.update(date=record["date"], subject=record["subject"], lead=record.get("lead"))
        lead = next((o for o in record.get("lead_options", []) if o["text"] == record.get("lead")), {})
        stats["lead_promoted_by"] = lead.get("spotlight", [])
        attempt("engagement", lambda: engagement(record))
        attempt("links", lambda: clicked_links(record["broadcast_id"]))
        attempt("votes", lambda: requests.get(VOTE_API, params={"d": record["date"]},
                                              timeout=20).json())
    return stats


def render(stats: dict) -> str:
    lines = ["## Readers: last send"]
    if stats.get("date"):
        lines += [f"**{stats['date']}:** {stats['subject']}",
                  f"Lead: {stats['lead']} (promoted by: "
                  f"{', '.join(stats['lead_promoted_by']) or 'nobody'})", ""]
        e, v = stats.get("engagement"), stats.get("votes")
        if e:
            lines.append(f"- Delivered {e[0]}, opened {e[1]}, clicked {e[2]}" if e[1] or e[2]
                         else f"- Delivered {e[0]}. No opens or clicks recorded, check tracking is live")
        else:
            lines.append("- Opens and clicks: no data")
        lines.append(f"- Good {v.get('good', 0)}, meh {v.get('meh', 0)}" if v
                     else "- Good/meh: no data")
        links = stats.get("links")
        if links:
            lines.append("- Most clicked:")
            lines += [f"  - {n}: {url}" for url, n in links]
        else:
            lines.append("- Link clicks: none recorded")
    else:
        lines.append("No earlier send to report on yet.")
    a = stats.get("audience")
    if a:
        lines.append(f"- Subscribers {a[0]}, unsubscribed to date {a[1]}")
    return "\n".join(lines)


def read_proposals() -> list:
    try:
        with open(PROPOSALS_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def propose(today: str, stats: dict, record: dict) -> str:
    """One change for today, informed by the numbers and the owner's past answers."""
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key:
        return ""
    past = read_proposals()[-14:]
    e = stats.get("engagement")
    if e and not (e[1] or e[2]):
        # Nothing recorded at all means tracking was off, not that nobody read or clicked
        stats = {k: v for k, v in stats.items() if k not in ("engagement", "links")}
        stats["note"] = "Opens and clicks were not tracked for this send. Draw no conclusion from them."
    todays = {k: record.get(k) for k in ("subject", "lead", "score", "leaders")}
    todays["lead_options"] = [o["text"] for o in record.get("lead_options", [])[:5]]
    prompt = (
        "You improve a daily prediction-market email (about 65 readers) and its website. Goals: "
        "relevance, entertainment, and insight that helps readers trade better. Propose exactly ONE "
        "small change that can be built in a day. Cite the evidence below and never invent any. "
        "You cannot see the email itself, which already links to the website, so never claim "
        "something is missing from it. "
        "With this few readers, one day of numbers is noise, so say so when evidence is thin. "
        "Do not repeat a past proposal, and respect the owner's replies. No em dashes.\n\n"
        f"Last send: {json.dumps(stats)}\nToday's send: {json.dumps(todays)}\n"
        f"Past proposals and replies: {json.dumps(past)}\n"
        f"Owner feedback: {json.dumps(read_votes()[-10:])}\n\n"
        "Reply in under 90 words, three lines: 'Change:', 'Why:', 'Check tomorrow:'.")
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": JUDGE_MODEL, "max_tokens": 2000,
                  "messages": [{"role": "user", "content": prompt}]},
            timeout=90)
        r.raise_for_status()
        text = "".join(b.get("text", "") for b in r.json()["content"]
                       if b.get("type") == "text").strip()
    except Exception as e:
        print(f"  [WARN] No proposal: {type(e).__name__}")
        return ""
    # '@name' in a public issue would notify a stranger
    text = re.sub(r"@(?=\w)", "", text.replace("\u2014", ", "))
    with open(PROPOSALS_PATH, "w") as f:
        json.dump((read_proposals() + [{"date": today, "proposal": text, "reply": ""}])[-90:],
                  f, indent=1)
    return text


if __name__ == "__main__" and "--setup-tracking" in sys.argv:
    setup_tracking()
