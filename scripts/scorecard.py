"""Daily scorecard GitHub issue. `collect` stores the owner's votes, `publish` opens today's."""
import json
import os
import subprocess
import sys

import reader_report
from quality_gate import CRITERIA, VOTES_PATH, read_log, read_votes

LABEL = "scorecard"


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def collect() -> None:
    # The repo is public, so only the owner's comments count as votes.
    owner = os.environ["GITHUB_REPOSITORY_OWNER"]
    issues = json.loads(gh("issue", "list", "--label", LABEL, "--state", "open",
                           "--json", "number,title,comments"))
    votes = read_votes()
    for issue in issues:
        mine = [c["body"].strip() for c in issue["comments"] if c["author"]["login"] == owner]
        if mine:
            votes.append({"date": issue["title"].split()[-1], "comment": " / ".join(mine)[:500]})
        if mine:
            proposals = reader_report.read_proposals()
            for item in proposals:
                if item["date"] == issue["title"].split()[-1]:
                    item["reply"] = " / ".join(mine)[:500]
            with open(reader_report.PROPOSALS_PATH, "w") as f:
                json.dump(proposals, f, indent=1)
        gh("issue", "close", str(issue["number"]))
    with open(VOTES_PATH, "w") as f:
        json.dump(votes[-60:], f, indent=1)


def table(options: list, chosen: str) -> str:
    rows = ["| | Option | " + " | ".join(CRITERIA) + " | total |", "|" + "---|" * 7]
    for n, o in enumerate(sorted(options, key=lambda o: -o["total"]), 1):
        mark = "**SENT**" if o["text"] == chosen else str(n)
        cells = " | ".join(f"{o[k]:g}" for k in CRITERIA)
        rows.append(f"| {mark} | {o['text'].replace('|', '/')} | {cells} | {o['total']} |")
    return "\n".join(rows) if options else "_Judge did not run; nothing was scored._"


def publish() -> None:
    log = read_log()
    if not log:
        return
    r = log[-1]
    week = [x["score"] for x in log[-7:] if x.get("score")]
    leaders = "\n".join(f"- {k}: " + ("; ".join(v) or "no ranking data")
                        for k, v in r["leaders"].items())
    stats = reader_report.gather(r["date"])
    # A dry run must not add to the proposal history
    change = "" if r.get("dry_run") else reader_report.propose(r["date"], stats, r)
    body = (
        f"{reader_report.render(stats)}\n\n"
        + (f"## One change to make\n{change}\n\n**Reply yes, no, or your own note.**\n\n"
           if change else "")
        + f"## Subject\n{r['subject']}\n\n{table(r['subject_options'], r['subject'])}\n\n"
        f"## Lead\n{r['lead']}\n\n{table(r['lead_options'], r['lead'])}\n\n"
        f"## What the exchanges ranked highest\n{leaders}\n\n"
        f"**Today's score:** {r.get('score') or 'n/a'} | **7-send average:** "
        f"{round(sum(week) / len(week), 2) if week else 'n/a'}\n\n"
        "**Also welcome:** which option you would have sent, and why. "
        "Your comment is read before the next send."
    )
    title = f"{'[dry run] ' if r.get('dry_run') else ''}Daily report {r['date']}"
    gh("label", "create", LABEL, "--force")
    print(gh("issue", "create", "--title", title, "--label", LABEL, "--body", body))


if __name__ == "__main__":
    {"collect": collect, "publish": publish}[sys.argv[1]]()
