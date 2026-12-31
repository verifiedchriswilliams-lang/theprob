"""Send a newsletter as a Resend Broadcast, so Resend hosts the unsubscribe."""

import os
import sys

import requests

API = "https://api.resend.com"
PLACEHOLDER = "{{{RESEND_UNSUBSCRIBE_URL}}}"
OLD_LINK = "mailto:newsletter@theprob.ai?subject=Unsubscribe"
REPLY_TO = "chris@theprob.ai"


def _call(method: str, path: str, body: dict = None) -> dict:
    r = requests.request(
        method, API + path, json=body, timeout=30,
        headers={"Authorization": f"Bearer {os.environ['RESEND_API_KEY']}"},
    )
    if not r.ok:
        raise RuntimeError(f"Resend {method} {path} -> {r.status_code}: {r.text}")
    return r.json()


def send_broadcast(subject: str, html: str, sender: str, send: bool = True) -> str:
    """Create a broadcast to the whole audience and (by default) send it now."""
    html = html.replace(OLD_LINK, PLACEHOLDER)
    if PLACEHOLDER not in html:
        raise RuntimeError("Email has no unsubscribe link; refusing to send")
    return _call("POST", "/broadcasts", {
        "segment_id": os.environ["RESEND_AUDIENCE_ID"],
        "from": sender,
        "reply_to": REPLY_TO,
        "subject": subject,
        "name": subject[:70],
        "html": html,
        "send": send,
    })["id"]


if __name__ == "__main__" and "--check" in sys.argv:
    # Creates an unsent draft, reads it back, deletes it. Emails nobody.
    bid = send_broadcast("Draft check", f'<a href="{OLD_LINK}">Unsubscribe</a>',
                         "The Prob <newsletter@theprob.ai>", send=False)
    try:
        b = _call("GET", f"/broadcasts/{bid}")
        print("status:", b.get("status"))
        print("reply_to:", b.get("reply_to"))
        print("segment matches:", os.environ["RESEND_AUDIENCE_ID"] in (b.get("segment_id"), b.get("audience_id")))
        print("placeholder kept:", PLACEHOLDER in (b.get("html") or ""))
    finally:
        _call("DELETE", f"/broadcasts/{bid}")
        print("draft deleted")
