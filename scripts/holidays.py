"""Major US holidays and notable dates: greeting plus words that mark a market as on-theme."""

import os
import re
from datetime import date, datetime, timedelta, timezone


def today() -> date:
    """Email date in US Eastern. EMAIL_DATE=YYYY-MM-DD overrides it for previews."""
    if os.environ.get("EMAIL_DATE"):
        return date.fromisoformat(os.environ["EMAIL_DATE"])
    return (datetime.now(timezone.utc) - timedelta(hours=5)).date()


def _nth(year, month, weekday, n):
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _easter(y):
    a, b, c = y % 19, y // 100, y % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    l = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(y, month, day + 1)


def holiday(d: date = None):
    """Return {"name", "greeting", "keywords"} for a major date, else None."""
    d = d or today()
    y = d.year
    may31 = date(y, 5, 31)
    table = {
        date(y, 1, 1): ("New Year's Day", "Happy New Year.", ["new year", "resolution", "college football", "ncaa football", "cfp", "rose bowl"]),
        date(y, 12, 31): ("New Year's Eve", "Happy New Year's Eve.", ["new year", "times square", "college football", "ncaa football", "cfp", "by december 31"]),
        _nth(y, 2, 6, 2): ("Super Bowl Sunday", "Happy Super Bowl Sunday.", ["super bowl", "halftime"]),
        date(y, 2, 14): ("Valentine's Day", "Happy Valentine's Day.", ["engaged", "engagement", "wedding", "married", "valentine"]),
        _easter(y): ("Easter", "Happy Easter.", ["easter", "masters", "pope"]),
        may31 - timedelta(days=may31.weekday()): ("Memorial Day", "Happy Memorial Day.", ["box office", "indianapolis 500", "indy 500", "gas price"]),
        date(y, 7, 4): ("Independence Day", "Happy Fourth of July.", ["july 4", "fourth of july", "hot dog", "fireworks"]),
        _nth(y, 9, 0, 1): ("Labor Day", "Happy Labor Day.", ["jobs report", "unemployment", "us open"]),
        date(y, 10, 31): ("Halloween", "Happy Halloween.", ["halloween", "horror", "box office"]),
        _nth(y, 11, 3, 4): ("Thanksgiving", "Happy Thanksgiving.", ["thanksgiving", "turkey pardon", "black friday", "lions", "cowboys"]),
        date(y, 12, 24): ("Christmas Eve", "Merry Christmas Eve.", ["christmas", "santa"]),
        date(y, 12, 25): ("Christmas Day", "Merry Christmas.", ["christmas", "box office", "nba"]),
    }
    if y % 2 == 0:
        table[_nth(y, 11, 0, 1) + timedelta(days=1)] = ("Election Day", "It's Election Day.", ["election", "senate", "house", "governor"])
    if d not in table:
        return None
    name, greeting, keywords = table[d]
    return {"name": name, "greeting": greeting, "keywords": keywords}


def matches(question: str, h: dict) -> bool:
    return bool(h) and any(re.search(rf"\b{re.escape(k)}\b", question, re.I) for k in h["keywords"])


def banner_row(h: dict) -> str:
    """Greeting row for the top of an email."""
    if not h:
        return ""
    return ('  <tr><td style="padding:14px 24px;background:#F8F9FA;text-align:center;'
            "font-family:'Instrument Serif',Georgia,serif;font-size:20px;color:#0B0E14;\">"
            + h["greeting"] + "</td></tr>")
