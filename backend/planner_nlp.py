"""Deterministic quick-add parser for the Planner's unified bar.

Zero-latency, offline, no model call. static/planner_nlp.js implements the *same* algorithm for
the live preview chips; tests/fixtures/planner_nlp_cases.json is run against both, so they can't
drift. Dates follow relative_dates.py's conventions (the syllabus importer's), so "next tue" or
"week 3" mean the same thing everywhere in Syllabix.

Recognised (case-insensitive), scanned in this order; each piece of text is used at most once:

  dependencies  after "Data Cleaning"  (straight or curly quotes)
  recurrence    every day | daily | every weekday | every week | weekly | every mon/wed | every tue & thu
  durations     30m  45 min  1.5h  2 hours  1h30  1 hour 30 minutes  half an hour  an hour and a half  two hours
                (optional leading "for")
  times         5pm  5:30 pm  at 9am  17:00  noon  midnight
  dates         today tonight tomorrow tmr  day after tomorrow  in 3 days  in a week  next week
                fri  this fri  next tue  end of week (eow)  end of next week  end of month (eom)
                week 3 (needs the semester start)  wed of week 3  dec 5  5 dec  12/5  2027-01-05
                (optional leading "due", "by", "on", "before")
  priorities    p1 p2 p3 | urgent -> 1, critical / important -> 2, nonessential -> 3 |
                high / medium / low priority | standalone !, !!, !!! -> 1, 2, 3
  tags          #bio !calc @lab  (the first becomes the subject/course)
  rule mode     text starting with /rule  -> routed to the Lisp rule compiler

Leading "add / create / new task" (spoken prompts) is dropped from the title.

A time with no date means today, or tomorrow if that time has passed. A weekday written in all
capitals ("SAT prep", "SUN") is treated as a word, not a date.
"""
import calendar
import math
import re
from datetime import date, timedelta

from relative_dates import MAX_OFFSET_DAYS

WEEKDAYS = {
    "monday": 0, "mon": 0, "tuesday": 1, "tues": 1, "tue": 1, "wednesday": 2, "weds": 2, "wed": 2,
    "thursday": 3, "thurs": 3, "thur": 3, "thu": 3, "friday": 4, "fri": 4, "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}
DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3, "april": 4, "apr": 4,
    "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7, "august": 8, "aug": 8, "september": 9,
    "sept": 9, "sep": 9, "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}
NUMBER_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}

WD = r"(monday|mon|tuesday|tues|tue|wednesday|weds|wed|thursday|thurs|thur|thu|friday|fri|saturday|sat|sunday|sun)"
MON = r"(january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|september|sept|sep|october|oct|november|nov|december|dec)"
NUMW = r"(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
PRE = r"(?:(?:due|by|on|before)\s+)?"
END = r"(?![\w])"

# (kind, pattern). Order matters; see the module docstring.
PATTERNS = [
    ("depends", r"\bafter\s+[\"“'‘]([^\"”'’]+)[\"”'’]"),
    ("recurrence", r"\bevery\s+(day|weekday|week|" + WD + r"(?:\s*(?:/|,|&|and)\s*" + WD + r")*)" + END),
    ("recurrence", r"\b(daily|weekly|weekdays)" + END),
    ("duration", r"\b(?:for\s+)?(an?|one)\s+hour\s+and\s+a\s+half" + END),
    ("duration", r"\b(?:for\s+)?(half\s+an\s+hour|a\s+half\s+hour|half\s+hour)" + END),
    ("duration", r"\b(?:for\s+)?(\d+)h(\d{1,2})m?" + END),
    ("duration", r"\b(?:for\s+)?(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours)(?:\s*(?:and\s+)?(\d+)\s*(m|min|mins|minute|minutes))?" + END),
    ("duration", r"\b(?:for\s+)?(\d+)\s*(m|min|mins|minute|minutes)" + END),
    ("duration", r"\b(?:for\s+)?(a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+(hours?|minutes?|mins?)" + END),
    ("time", r"\b(?:at\s+)?(\d{1,2})(?::([0-5]\d))?\s*(a\.?m\.?|p\.?m\.?)(?=$|[\s,.;!?])"),
    ("time", r"\b(?:at\s+)?(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
             r"(?:\s+(o'?clock|fifteen|thirty|forty[\s-]five))?\s*(a\.?m\.?|p\.?m\.?)(?=$|[\s,.;!?])"),
    ("time", r"\b(?:at\s+)?([01]?\d|2[0-3]):([0-5]\d)" + END),
    ("time", r"\b(?:at\s+)?(noon|midnight)" + END),
    ("date", r"\b" + PRE + r"(\d{4})-(\d{1,2})-(\d{1,2})" + END),
    ("date", r"\b" + PRE + r"(day after tomorrow|overmorrow)" + END),
    ("date", r"\b" + PRE + r"(today|tonight)" + END),
    ("date", r"\b" + PRE + r"(tomorrow|tmrw|tmr)" + END),
    ("date", r"\b" + PRE + r"in\s+" + NUMW + r"\s+(days?|weeks?)" + END),
    ("date", r"\b" + PRE + r"(?:end of (this |next |current )?(month|week)|(eow|eom))" + END),
    ("date", r"\b" + PRE + r"next week" + END),
    ("date", r"\b" + PRE + r"(?:" + WD + r"\s+(?:of\s+|in\s+)?)?week\s+(\d{1,2})(?:,?\s+" + WD + r")?" + END),
    ("date", r"\b" + PRE + r"(this coming |this |next |coming )?" + WD + END),
    ("date", r"\b" + PRE + MON + r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?" + END),
    ("date", r"\b" + PRE + r"(\d{1,2})(?:st|nd|rd|th)?\s+" + MON + r"\.?(?:,?\s+(\d{4}))?" + END),
    ("date", r"\b" + PRE + r"(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?" + END),
    ("priority", r"\b(high|medium|low)\s+priority" + END),
    ("priority", r"\bp([1-3])" + END),
    ("priority", r"\b(urgent|critical|important|non-?essential)" + END),
    ("priority", r"(?:^|(?<=\s))(!{1,3})(?=\s|$)"),
    ("tag", r"(?:^|(?<=[\s(]))([#!@])([A-Za-z][\w-]*)"),
]
# ASCII: same \w / \b semantics as the JavaScript twin.
_COMPILED = [(kind, re.compile(p, re.IGNORECASE | re.ASCII)) for kind, p in PATTERNS]
PRIORITY_WORDS = {"urgent": 1, "critical": 2, "important": 2, "nonessential": 3, "non-essential": 3,
                  "high": 1, "medium": 2, "low": 3}
# Spoken / typed lead-ins that aren't part of the task ("Add a physics lab draft").
LEAD_IMPERATIVE = re.compile(r"^(?:please\s+)?(?:add|create|make|new task)(?:\s+(?:a|an|the))?(?:\s+(?:new\s+)?task)?(?:\s+|$)",
                             re.IGNORECASE)
# Dictation disfluencies at the start of a transcript ("um, add a lab report ...").
LEAD_FILLERS = re.compile(r"^(?:(?:u+m+|u+h+m*|e+r+m+|h+m+)\b[\s,.;:-]*)+", re.IGNORECASE)
# Spoken minutes after a spelled-out hour ("five thirty pm").
MINUTE_WORDS = {"oclock": 0, "o'clock": 0, "fifteen": 15, "thirty": 30, "forty five": 45}
# Words left dangling once dates/durations are cut out ("Lab report due", "two hours of reading").
CONNECTORS = re.compile(
    r"^(?:due|by|on|at|for|before|and|every|of|to)\s+|\s+(?:due|by|on|at|for|before|and|every)$"
    r"|^(?:due|by|on|at|for|before|and|every)$",
    re.IGNORECASE,
)


def _iso(d):
    return d.isoformat()


def _monday(d):
    return d - timedelta(days=d.weekday())


def _end_of_month(y, m):
    return date(y, m, calendar.monthrange(y, m)[1])


def _add_months(d, n):
    m = d.month - 1 + n
    return date(d.year + m // 12, m % 12 + 1, 1)


def _num(token):
    token = token.lower()
    return int(token) if token.isdigit() else NUMBER_WORDS.get(token)


def _year_for(month, day, threshold):
    for y in (threshold.year, threshold.year + 1):
        try:
            cand = date(y, month, day)
        except ValueError:
            continue
        if cand >= threshold:
            return cand
    return None


def _is_caps_word(text):
    return re.fullmatch(r"[A-Z]{3,}", text) is not None


def _resolve_date(m, today, semester_start):
    """Return (date|None, warning|None) for a date match."""
    g = [x.lower() if isinstance(x, str) else x for x in m.groups()]
    text = m.group(0).lower()
    body = re.sub(r"^(?:due|by|on|before)\s+", "", text)
    if re.match(r"\d{4}-", body):
        try:
            return date(int(g[0]), int(g[1]), int(g[2])), None
        except ValueError:
            return None, None
    if body in ("day after tomorrow", "overmorrow"):
        return today + timedelta(days=2), None
    if body in ("today", "tonight"):
        return today, None
    if body in ("tomorrow", "tmrw", "tmr"):
        return today + timedelta(days=1), None
    mm = re.fullmatch(r"in\s+" + NUMW + r"\s+(days?|weeks?)", body)
    if mm:
        days = _num(mm.group(1)) * (7 if mm.group(2).startswith("week") else 1)
        return (today + timedelta(days=days) if days <= MAX_OFFSET_DAYS else None), None
    mm = re.fullmatch(r"end of (this |next |current )?(month|week)|(eow|eom)", body)
    if mm:
        which = (mm.group(1) or "").strip()
        unit = mm.group(2) or ("week" if mm.group(3) == "eow" else "month")
        if unit == "month":
            base = _add_months(today, 1) if which == "next" else today
            return _end_of_month(base.year, base.month), None
        friday = _monday(today) + timedelta(days=(7 if which == "next" else 0) + 4)
        return (friday if which == "next" else max(friday, today)), None
    if body == "next week":
        return _monday(today) + timedelta(days=11), None
    mm = re.fullmatch(r"(?:" + WD + r"\s+(?:of\s+|in\s+)?)?week\s+(\d{1,2})(?:,?\s+" + WD + r")?", body)
    if mm:
        week = int(mm.group(2))
        if semester_start is None:
            return None, f"“week {week}” needs your semester start date (Settings → Scheduling)."
        if not 1 <= week <= 30:
            return None, None
        wd = mm.group(1) or mm.group(3)
        return _monday(semester_start) + timedelta(weeks=week - 1, days=WEEKDAYS[wd] if wd else 4), None
    mm = re.fullmatch(r"(this coming |this |next |coming )?" + WD, body)
    if mm:
        wd = WEEKDAYS[mm.group(2)]
        if (mm.group(1) or "").strip() == "next":
            return _monday(today) + timedelta(days=7 + wd), None
        return today + timedelta(days=(wd - today.weekday()) % 7), None
    threshold = (semester_start or today) - timedelta(days=7)
    mm = (re.fullmatch(MON + r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", body))
    if mm:
        month, day, year = MONTHS[mm.group(1)], int(mm.group(2)), mm.group(3)
    else:
        mm = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?\s+" + MON + r"\.?(?:,?\s+(\d{4}))?", body)
        if mm:
            month, day, year = MONTHS[mm.group(2)], int(mm.group(1)), mm.group(3)
        else:
            mm = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?", body)
            if not mm:
                return None, None
            month, day, year = int(mm.group(1)), int(mm.group(2)), mm.group(3)
            if year and len(year) == 2:
                year = "20" + year
    try:
        if year:
            return date(int(year), month, day), None
        return _year_for(month, day, threshold), None
    except ValueError:
        return None, None


def _resolve_time(m):
    g = [x.lower() if isinstance(x, str) else x for x in m.groups()]
    if g[0] in ("noon", "midnight"):
        return "12:00" if g[0] == "noon" else "23:59"
    hour = int(g[0]) if g[0].isdigit() else NUMBER_WORDS[g[0]]
    raw_minute = g[1] or "0"
    minute = int(raw_minute) if raw_minute.isdigit() else MINUTE_WORDS[re.sub(r"[\s-]+", " ", raw_minute)]
    if len(g) > 2 and g[2]:
        mer = g[2].replace(".", "")
        if not 1 <= hour <= 12:
            return None
        if mer == "pm" and hour != 12:
            hour += 12
        if mer == "am" and hour == 12:
            hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}:{minute:02d}"


def _resolve_duration(m):
    text = m.group(0).lower()
    g = [x.lower() if isinstance(x, str) else x for x in m.groups()]
    if "and a half" in text:
        return 90
    if "half" in text:
        return 30
    if re.search(r"\d+h\d", text):
        return int(g[0]) * 60 + int(g[1])
    if g[0] and re.fullmatch(r"\d+(?:\.\d+)?", g[0]):
        if len(g) >= 2 and g[1] and g[1][0] == "h":
            minutes = float(g[0]) * 60 + (int(g[2]) if len(g) > 2 and g[2] else 0)
            return int(math.floor(minutes + 0.5))   # half-up, like Math.round in the JS twin
        return int(g[0])
    n = NUMBER_WORDS.get(g[0])
    if n is None:
        return None
    return n * 60 if g[1].startswith("hour") else n


def _recurrence(m):
    text = m.group(0).lower()
    body = re.sub(r"^every\s+", "", text)
    if body in ("day", "daily"):
        return "daily"
    if body in ("weekday", "weekdays"):
        return "weekly:mon,tue,wed,thu,fri"
    if body in ("week", "weekly"):
        return "weekly"
    days = sorted({WEEKDAYS[w] for w in re.findall(WD, body)})
    return "weekly:" + ",".join(DAY_KEYS[d] for d in days) if days else None


def next_occurrence(recurrence, start):
    """First date on/after ``start`` matching ``recurrence`` (daily | weekly:mon,wed...)."""
    if recurrence == "daily":
        return start
    if recurrence and recurrence.startswith("weekly:"):
        wanted = {DAY_KEYS.index(k) for k in recurrence[7:].split(",") if k in DAY_KEYS}
        for i in range(7):
            d = start + timedelta(days=i)
            if d.weekday() in wanted:
                return d
    return start


def _subject(tag, courses):
    raw = tag[1:]
    name = re.sub(r"[-_]+", " ", raw).strip()
    lower = name.lower()
    for c in courses:
        if c.lower() == lower:
            return c
    starts = [c for c in courses if c.lower().startswith(lower)]
    if len(starts) == 1:
        return starts[0]
    if name != lower:
        return name
    return " ".join(w[:1].upper() + w[1:] for w in name.split(" "))


def _resolve_dep(title, tasks):
    t = title.strip().lower()
    exact = [x for x in tasks if str(x.get("title", "")).strip().lower() == t]
    if len(exact) == 1:
        return exact[0]["id"]
    part = [x for x in tasks if t and t in str(x.get("title", "")).lower()]
    return part[0]["id"] if len(part) == 1 else None


def parse(text, today, now_minutes=0, semester_start=None, courses=(), tasks=()):
    """Parse quick-add text. ``today``/``semester_start`` are ``date`` (user's timezone),
    ``now_minutes`` minutes since local midnight. Returns a JSON-safe dict."""
    text = str(text or "")
    out = {"mode": "task", "title": "", "priority": None, "due_date": None, "due_time": None,
           "estimated_minutes": None, "subject": None, "tags": [], "recurrence": None,
           "depends_on": [], "rule_text": None, "spans": [], "warnings": []}
    rule = re.match(r"^\s*/rule(?:\s+|$)([\s\S]*)$", text, re.IGNORECASE)
    if rule:
        out.update(mode="rule", rule_text=rule.group(1).strip(), title=rule.group(1).strip())
        return out

    masked = list(text)
    date_value = time_value = None

    def consume(m, kind, value):
        s, e = m.span()
        for i in range(s, e):
            masked[i] = " "
        out["spans"].append({"start": s, "end": e, "kind": kind, "text": text[s:e], "value": value})

    for kind, rx in _COMPILED:
        for m in list(rx.finditer("".join(masked))):
            if "".join(masked[m.start():m.end()]) != text[m.start():m.end()]:
                continue  # overlaps something already used
            if kind == "depends":
                title = m.group(1).strip()
                if title:
                    out["depends_on"].append({"title": title, "id": _resolve_dep(title, tasks)})
                    consume(m, kind, title)
            elif kind == "recurrence" and out["recurrence"] is None:
                value = _recurrence(m)
                if value:
                    out["recurrence"] = value
                    consume(m, kind, value)
            elif kind == "duration" and out["estimated_minutes"] is None:
                value = _resolve_duration(m)
                if value and 1 <= value <= 1440:
                    out["estimated_minutes"] = value
                    consume(m, kind, value)
            elif kind == "time" and time_value is None:
                value = _resolve_time(m)
                if value:
                    time_value = value
                    consume(m, kind, value)
            elif kind == "date" and date_value is None:
                words = re.findall(r"[A-Za-z]+", text[m.start():m.end()])
                if any(w.lower() in WEEKDAYS and _is_caps_word(w) for w in words):
                    continue  # "SAT prep", "SUN": acronyms, not dates
                value, warning = _resolve_date(m, today, semester_start)
                if warning and warning not in out["warnings"]:
                    out["warnings"].append(warning)
                if value:
                    date_value = value
                    consume(m, kind, _iso(value))
            elif kind == "priority" and out["priority"] is None:
                g = m.group(1).lower()
                value = int(g) if g.isdigit() else (len(g) if g.startswith("!") else PRIORITY_WORDS.get(g))
                if value:
                    out["priority"] = value
                    consume(m, kind, value)
            elif kind == "tag":
                tag = m.group(1) + m.group(2)
                out["tags"].append(tag)
                if out["subject"] is None:
                    out["subject"] = _subject(tag, courses)
                consume(m, kind, tag)

    if out["recurrence"] == "weekly":
        out["recurrence"] = "weekly:" + DAY_KEYS[(date_value or today).weekday()]
    if date_value is None and (time_value or out["recurrence"]):
        # A time alone means today, or tomorrow once that time has passed; a recurrence starts at
        # its first matching day from there.
        start = today
        if time_value:
            h, mi = map(int, time_value.split(":"))
            start = today if h * 60 + mi > now_minutes else today + timedelta(days=1)
        date_value = next_occurrence(out["recurrence"], start) if out["recurrence"] else start
    out["due_date"] = _iso(date_value) if date_value else None
    out["due_time"] = time_value

    title = re.sub(r"\s+", " ", "".join(masked)).strip()
    title = LEAD_IMPERATIVE.sub("", LEAD_FILLERS.sub("", title))
    for _ in range(3):
        title = CONNECTORS.sub("", title).strip(" ,;:-")
    out["title"] = title
    out["spans"].sort(key=lambda s: s["start"])
    return out
