"""Daily scorecard GitHub issue. `collect` stores the owner's votes, `publish` opens today's."""
import json
import os
import subprocess
import sys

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
    body = (
        f"## Subject\n{r['subject']}\n\n{table(r['subject_options'], r['subject'])}\n\n"
        f"## Lead\n{r['lead']}\n\n{table(r['lead_options'], r['lead'])}\n\n"
        f"## What the exchanges ranked highest\n{leaders}\n\n"
        f"**Today's score:** {r.get('score') or 'n/a'} | **7-send average:** "
        f"{round(sum(week) / len(week), 2) if week else 'n/a'}\n\n"
        "**Vote:** comment with the option you would have sent and one line on why. "
        "Your comment is read before the next send."
    )
    title = f"{'[dry run] ' if r.get('dry_run') else ''}Scorecard {r['date']}"
    gh("label", "create", LABEL, "--force")
    print(gh("issue", "create", "--title", title, "--label", LABEL, "--body", body))


if __name__ == "__main__":
    {"collect": collect, "publish": publish}[sys.argv[1]]()
