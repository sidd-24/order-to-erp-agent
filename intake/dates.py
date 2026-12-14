"""
Delivery dates are parsed deterministically from the text the LLM copied out of the document.
LLMs are unreliable at calendar arithmetic (which Friday is CW 48?), so the LLM's own ISO date
is only used when the written form is something this parser does not know.
"""
import re
from datetime import date

WEEK = re.compile(r"\b(?:kw|cw|wk|week|woche|kalenderwoche|calendar week)\.?\s*(\d{1,2})(?:\s*[/.-]\s*(\d{2,4}))?\b", re.I)
ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
GERMAN = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{2,4})\b")


def _year(value: str | None, today: date) -> int:
    if value is None:
        return today.year
    year = int(value)
    return year + 2000 if year < 100 else year


def parse_delivery(text: str | None, today: date) -> date | None:
    if not text:
        return None
    if match := WEEK.search(text):
        week = int(match.group(1))
        year = _year(match.group(2), today)
        if match.group(2) is None and week < today.isocalendar().week - 8:
            year += 1          # "KW 2" written in November means next year
        try:
            return date.fromisocalendar(year, week, 5)   # deliveries "in week N" are due by Friday
        except ValueError:
            return None
    if match := ISO.search(text):
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None
    if match := GERMAN.search(text):
        try:
            return date(_year(match.group(3), today), int(match.group(2)), int(match.group(1)))
        except ValueError:
            return None
    return None
