"""Deterministic quick-add parser for the Planner's unified bar.

Zero-latency, offline, no model call. static/planner_nlp.js implements the *same* algorithm for
the live preview chips; tests/fixtures/planner_nlp_cases.json is run against both, so they can't
drift. Dates follow relative_dates.py's conventions (the syllabus importer's), so "next tue" or
"week 3" mean the same thing everywhere in Syllabix.

Recognised (case-insensitive), scanned in this order; each piece of text is used at most once:

  dependencies  after "Data Cleaning"  (straight or curly quotes)
  recurrence    every day | daily | every weekday | every week | weekly | every mon/wed | every tue & thu
                on Mondays | mon/wed/fri
  from now      in 2 hours  in half an hour   (that is when it's due, not how long it takes)
  durations     30m  45 min  1.5h  2 hours  1h30  1 hour 30 minutes  half an hour  an hour and a half  two hours
                2-3 hours (the longer one)    (optional leading "for")
  times         3-4pm  9am to 5pm (due when it begins, and that long)  5pm  5:30 pm  at 9am  17:00  noon  midnight
                at 3:30  at 4  by 5  five o'clock (without AM or PM: see _guess)
  dates         today tonight tomorrow tmr  day after tomorrow  in 3 days  in a week  next week  this weekend
                fri  this fri  next tue  friday the 8th  by the 8th  end of week (eow)  end of next week  end of month (eom)
                week 3 (needs the semester start)  wed of week 3  dec 5  5 dec  12/5  2027-01-05
                (optional leading "due", "by", "on", "before")
  parts of a day  monday morning  tomorrow evening  this afternoon  in the morning
  priorities    p1 p2 p3 | urgent, asap -> 1, nonessential, not urgent -> 3 | high / medium / low priority |
                ! -> 1 | "Essay, important" -> 1 (but not in "Three important battles")
  tags          #bio !calc @lab  (the first becomes the subject/course)
  rule mode     text starting with /rule  -> routed to the Lisp rule compiler

What stands in quotation marks is left alone: Review "The Day After Tomorrow" by fri. A spoken lead-in such as "add" or
"remind me to" is dropped from the title.

A time with no date means today, or tomorrow if that time has passed; a weekday whose time has passed today is next week's.
A weekday written in all capitals ("SAT prep", "SUN") is treated as a word, not a date, and so are "the sat" and "the sun".
"""
import math
import re
from datetime import date, timedelta

from relative_dates import MAX_OFFSET_DAYS, MON, MONTHS, NUMBER_WORDS, WD, WEEKDAYS, add_months, end_of_month, week_monday

DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
NUMW = r"(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
HOURW = r"(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
MER = r"(a\.?m\.?|p\.?m\.?)"
UNIT = r"(h|hr|hrs|hour|hours|m|min|mins|minute|minutes)"
PRE = r"(?:(?:due|by|on|before)\s+)?"
AT = r"(?<!after )(?:(?:at|by|before|until|till|til)\s+)?"          # what is to happen after 5 isn't due at 5
PART = r"(?:\s+(morning|afternoon|evening|night))?"
END = r"(?!\w|['’]s\b)"          # "today's lecture" is a title, not a due date
STOP = r"(?=$|[\s,.;!?)])"
DAY = WD + r"(?:\.(?=[\s,]|$))?"

AFTER = re.compile(r"\bafter\s+[\"“'‘]([^\"”'’]+)[\"”'’]", re.IGNORECASE | re.ASCII)
QUOTED = re.compile(r"\"[^\"]*\"|“[^”]*”")
# (kind, pattern). Order matters; see the module docstring.
PATTERNS = [
    ("recurrence", r"\bevery\s+(day|weekday|week|" + WD + r"(?:\s*(?:/|,|&|and)\s*" + WD + r")*)" + END),
    ("recurrence", r"\b(daily|weekly|weekdays)" + END),
    ("recurrence", r"\b(?:on\s+)?((?:mon|tues|wednes|thurs|fri|satur|sun)days(?:\s*(?:/|,|&|and)\s*(?:mon|tues|wednes|thurs|fri|satur|sun)days)*)" + END),
    ("recurrence", r"\b(" + WD + r"(?:\s*/\s*" + WD + r")+)" + END),
    ("soon", r"\bin\s+(half\s+an|an?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\d{1,3})\s*" + UNIT + END),
    ("duration", r"\b(?:for\s+)?(an?|one)\s+hour\s+and\s+a\s+half" + END),
    ("duration", r"\b(?:for\s+)?(half\s+an\s+hour|a\s+half\s+hour|half\s+hour)" + END),
    ("duration", r"\b(?:for\s+)?(\d+)h(\d{1,2})m?" + END),
    ("duration", r"\b(?:for\s+)?\d+(?:\.\d+)?\s*(?:-|–|to)\s*(\d+(?:\.\d+)?)\s*" + UNIT + END),
    ("duration", r"\b(?:for\s+)?(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours)(?:\s*(?:and\s+)?(\d+)\s*(m|min|mins|minute|minutes))?" + END),
    ("duration", r"\b(?:for\s+)?(\d+)\s*(m|min|mins|minute|minutes)" + END),
    ("duration", r"\b(?:for\s+)?(a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+(hours?|minutes?|mins?)" + END),
    ("range", r"\b(?:(?:from|at)\s+)?(\d{1,2})(?::([0-5]\d))?\s*" + MER + r"?\s*(?:-|–|to|until|till)\s*(\d{1,2})(?::([0-5]\d))?\s*" + MER + r"?" + STOP),
    ("time", r"\b" + AT + r"(\d{1,2})(?::([0-5]\d))?\s*" + MER + STOP),
    ("time", r"\b" + AT + r"(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
             r"(?:\s+(o'?clock|fifteen|thirty|forty[\s-]five))?\s*" + MER + STOP),
    ("time", r"\b" + AT + HOURW + r"\s+(o['’]?clock)()" + END),
    ("time", r"\bat\s+(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+(fifteen|thirty|forty[\s-]five)()" + END),
    ("time", r"\b" + AT + r"([01]?\d|2[0-3]):([0-5]\d)()" + END),
    ("time", r"\b" + AT + r"(noon|midnight)" + END),
    ("date", r"\b" + PRE + r"(\d{4})-(\d{1,2})-(\d{1,2})" + END),
    ("date", r"\b" + PRE + r"(day after tomorrow|overmorrow)" + END),
    ("date", r"\b" + PRE + r"(this\s+(morning|afternoon|evening)|today|tonight)" + END),
    ("date", r"\b" + PRE + r"(tomorrow|tmrw|tmr)" + PART + END),
    ("date", r"\b" + PRE + r"in\s+" + NUMW + r"\s+(days?|weeks?)" + END),
    ("date", r"\b" + PRE + r"(?:end of (this |next |current )?(month|week)|(eow|eom))" + END),
    ("date", r"\b" + PRE + r"next week" + END),
    ("date", r"\b" + PRE + r"(this|next|the)\s+weekend" + END),
    ("date", r"\b" + PRE + r"(?:" + WD + r"\s+(?:of\s+|in\s+)?)?week\s+(\d{1,2})(?:,?\s+" + WD + r")?" + END),
    ("date", r"\b" + PRE + DAY + r",?\s+(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)" + END),
    ("date", r"\b(?<!other )" + PRE + r"(this coming |this |next |coming )?" + DAY + PART + END),
    ("date", r"\b" + PRE + MON + r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?" + END),
    ("date", r"\b" + PRE + r"(\d{1,2})(?:st|nd|rd|th)?\s+" + MON + r"\.?(?:,?\s+(\d{4}))?" + END),
    ("date", r"\b" + PRE + r"(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?" + END + r"(?!\s*(?:of|pages?|hours?|cups?|way|done)\b)"),
    ("part", r"\bin\s+the\s+(morning|afternoon|evening)" + END),
    ("priority", r"\b(high|medium|low)\s+priority" + END),
    ("priority", r"\bp([1-3])" + END + r"(?![-–]\d)"),
    ("priority", r"\b(not urgent|urgent|asap|non-?essential)" + END),
    ("priority", r"(?:^|(?<=\s))(!{1,3})(?=\s|$)"),
    ("tag", r"(?:^|(?<=[\s(]))([#!@])([A-Za-z][\w-]*)"),
    # These could be anything in the middle of a sentence. They count where nothing of the title follows.
    ("last time", r"\b(?:at|by|before|until|till|til)\s+" + HOURW + r"()()" + END),
    ("last date", r"\b(?:due|by|on|before)\s+the\s+(\d{1,2})(?:st|nd|rd|th)" + END),
    ("last priority", r"\b(important|critical)" + END),
]
# ASCII: same \w / \b semantics as the JavaScript twin.
_COMPILED = [(kind, re.compile(p, re.IGNORECASE | re.ASCII)) for kind, p in PATTERNS]
PRIORITY_WORDS = {"urgent": 1, "asap": 1, "important": 1, "critical": 1, "not urgent": 3, "nonessential": 3, "non-essential": 3,
                  "high": 1, "medium": 2, "low": 3}
PART_TIMES = {"morning": 9 * 60, "afternoon": 15 * 60, "evening": 19 * 60, "night": 21 * 60}
# After "at 4" one of these may follow: "at 4 with Sam" is a time, "at 4 degrees" isn't.
GOES_ON = re.compile(r"(?:with|in|on|for|and|to|near|sharp|then)\b", re.IGNORECASE)
A_NAME = re.compile(r"\b(?:USA|Physics|Psychology|History)\s$")          # ... Today
TEST_WORDS = re.compile(r"\s+(?:prep|practice|test|exam|math|vocab|vocabulary|words|scores?|tutor|tutoring|registration|sections?|book)\b", re.IGNORECASE)
# Spoken / typed lead-ins that aren't part of the task ("Add a physics lab draft").
LEAD_IMPERATIVE = re.compile(
    r"^(?:please\s+)?(?:add(?:\s+(?:a|an|the))?(?:\s+(?:new\s+)?task)?|(?:create|make)(?:\s+(?:a|the))?\s+(?:new\s+)?task|new\s+task"
    r"|remind\s+me\s+to|don['’]?t\s+forget\s+to|i\s+(?:need|have)\s+to)(?:\s+|:|$)", re.IGNORECASE)
# Dictation disfluencies at the start of a transcript ("um, add a lab report ...").
LEAD_FILLERS = re.compile(r"^(?:(?:u+m+|u+h+m*|e+r+m+|h+m+)\b[\s,.;:-]*)+", re.IGNORECASE)
# Spoken minutes after a spelled-out hour ("five thirty pm").
MINUTE_WORDS = {"oclock": 0, "o'clock": 0, "o’clock": 0, "fifteen": 15, "thirty": 30, "forty five": 45}
# Words left dangling once dates/durations are cut out ("Lab report due", "two hours of reading").
CONNECTORS = re.compile(
    r"^(?:due|by|on|at|for|before|and|every|of|to)\s+|\s+(?:due|by|on|at|for|before|and|every)$"
    r"|^(?:due|by|on|at|for|before|and|every)$",
    re.IGNORECASE,
)
LONELY = re.compile(r"(?:^|(?<=\s))(?:[.,;:]+|\(\s*\))(?=\s|$)")              # what is left of "Wed." and "(fri)"
DAY_MINUTES = 24 * 60


def _iso(d):
    return d.isoformat()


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


def _next_day(number, today, weekday=None):
    """The next 8th, or the next Friday the 8th."""
    for months in range(13):
        first = add_months(today, months)
        try:
            day = first.replace(day=number)
        except ValueError:
            continue
        if day >= today and weekday in (None, day.weekday()):
            return day
    return None


def _is_a_word(text, m):
    """"SAT prep", "SUN", "study for the sat", "the sun", "USA Today": no dates."""
    words = re.findall(r"[A-Za-z]+", m.group(0))
    if any(w.lower() in WEEKDAYS and re.fullmatch(r"[A-Z]{3,}", w) for w in words):
        return True
    before, after, said = text[:m.start()], text[m.end():], m.group(0).lower()
    if said in ("sat", "sun") and re.search(r"\b(?:the|my)\s+$", before, re.IGNORECASE):
        return True
    return (said == "sat" and TEST_WORDS.match(after) is not None) or (m.group(0) == "Today" and A_NAME.search(before) is not None)


def _resolve_date(text, today, semester_start):
    """Return (date|None, warning|None) for the words of a date."""
    body = re.sub(r"^(?:due|by|on|before)\s+(?:the\s+(?=\d))?", "", text.lower())
    mm = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", body)
    if mm:
        try:
            return date(int(mm.group(1)), int(mm.group(2)), int(mm.group(3))), None
        except ValueError:
            return None, None
    if body in ("day after tomorrow", "overmorrow"):
        return today + timedelta(days=2), None
    if body in ("today", "tonight", "this"):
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
            base = add_months(today, 1) if which == "next" else today
            return end_of_month(base.year, base.month), None
        friday = week_monday(today) + timedelta(days=(7 if which == "next" else 0) + 4)
        return (friday if which == "next" else max(friday, today)), None
    if body == "next week":
        return week_monday(today) + timedelta(days=11), None
    mm = re.fullmatch(r"(this|next|the)\s+weekend", body)
    if mm:
        return week_monday(today) + timedelta(days=13 if mm.group(1) == "next" else 6), None
    mm = re.fullmatch(r"(?:" + WD + r"\s+(?:of\s+|in\s+)?)?week\s+(\d{1,2})(?:,?\s+" + WD + r")?", body)
    if mm:
        week = int(mm.group(2))
        if semester_start is None:
            return None, f"“week {week}” needs your semester start date (Syllabix AI → Rebalance week → Scheduling preferences)."
        if not 1 <= week <= 30:
            return None, None
        wd = mm.group(1) or mm.group(3)
        return week_monday(semester_start) + timedelta(weeks=week - 1, days=WEEKDAYS[wd] if wd else 4), None
    mm = re.fullmatch(r"(?:" + WD + r"\.?,?\s+(?:the\s+)?)?(\d{1,2})(?:st|nd|rd|th)", body)
    if mm:
        return _next_day(int(mm.group(2)), today, WEEKDAYS[mm.group(1)] if mm.group(1) else None), None
    mm = re.fullmatch(r"(this coming |this |next |coming )?" + WD + r"\.?", body)
    if mm:
        wd = WEEKDAYS[mm.group(2)]
        if (mm.group(1) or "").strip() == "next":
            return week_monday(today) + timedelta(days=7 + wd), None
        return today + timedelta(days=(wd - today.weekday()) % 7), None
    mm = (re.fullmatch(MON + r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", body))
    if mm:
        month, day, year = MONTHS[mm.group(1)], int(mm.group(2)), mm.group(3)
    else:
        mm = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?\s+" + MON + r"\.?(?:,?\s+(\d{4}))?", body)
        if mm:
            month, day, year = MONTHS[mm.group(2)], int(mm.group(1)), mm.group(3)
        else:
            mm = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?", body)
            month, day, year = int(mm.group(1)), int(mm.group(2)), mm.group(3)
            if year and len(year) == 2:
                year = "20" + year
    try:
        if year:
            return date(int(year), month, day), None
        return _year_for(month, day, today - timedelta(days=7)), None            # (written down a few days late)
    except ValueError:
        return None, None


def _guess(hour, minute, part):
    """A time without AM or PM, as students mean it: 7 to 11 is in the morning, 12 to 6 in the afternoon, and 11:59 is the end
    of the day. ``part``: the part of the day that the text names, if any."""
    if part == "morning":
        return hour % 12 * 60 + minute
    if part == "night" and hour == 12:
        return DAY_MINUTES - 1
    late = hour < 7 or (part and hour < 12) or (hour, minute) == (11, 59)
    return (hour + 12 if late else hour) * 60 + minute


def _times(hour, minute, meridiem):
    """The minutes of the day that ``3:30`` can stand for: one, or one in the morning and one in the afternoon."""
    h, m = int(hour), int(minute or 0)
    if meridiem:
        return [(h % 12 + (12 if meridiem.lower().startswith("p") else 0)) * 60 + m] if 1 <= h <= 12 else []
    if h > 12 or h == 0 or len(hour) == 2 and hour[0] == "0":              # a 24-hour clock
        return [h * 60 + m] if h < 24 else []
    return [h % 12 * 60 + m, (h % 12 + 12) * 60 + m]


def _resolve_time(m, part):
    """Minutes since midnight, or None."""
    g = [x.lower() if isinstance(x, str) else x for x in m.groups()]
    if g[0] in ("noon", "midnight"):
        return 12 * 60 if g[0] == "noon" else DAY_MINUTES - 1
    hour = g[0] if g[0].isdigit() else str(NUMBER_WORDS[g[0]])
    minute = g[1] or "0"
    minute = int(minute) if minute.isdigit() else MINUTE_WORDS[re.sub(r"[\s-]+", " ", minute)]
    can_be = _times(hour, minute, g[2])
    return _guess(int(hour), minute, part) if len(can_be) == 2 else can_be[0] if can_be else None


def _resolve_range(m, part):
    """(start, minutes) of "3-4pm", "9am to 5pm" or "3:30-4:30". None for "3-4", which may be chapters."""
    h1, m1, mer1, h2, m2, mer2 = m.groups()
    if not (mer1 or mer2 or (m1 and m2)):
        return None
    first, second = _times(h1, m1, mer1), _times(h2, m2, mer2)
    if not first or not second:
        return None
    if len(first) == 1:
        start = first[0]
    elif mer2:                                          # the later one that is over by then: 11-1pm, 3-4pm
        start = max([t for t in first if t < second[0]] or first)
    else:
        start = _guess(int(h1), int(m1), part)
    end = min([t for t in second if t > start] or second)
    minutes = (end - start) % DAY_MINUTES
    return (start, minutes) if 0 < minutes <= 16 * 60 else None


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
        if g[1][0] == "h":
            minutes = float(g[0]) * 60 + (int(g[2]) if len(g) > 2 and g[2] else 0)
            return int(math.floor(minutes + 0.5))   # half-up, like Math.round in the JS twin
        return int(float(g[0]))
    n = NUMBER_WORDS[g[0]]
    return n * 60 if g[1].startswith("hour") else n


def _recurrence(m):
    text = m.group(0).lower()
    body = re.sub(r"^(?:every|on)\s+", "", text)
    if body in ("day", "daily"):
        return "daily"
    if body in ("weekday", "weekdays"):
        return "weekly:mon,tue,wed,thu,fri"
    if body in ("week", "weekly"):
        return "weekly"
    days = sorted({WEEKDAYS[w] for w in re.findall(WD, body)})
    return "weekly:" + ",".join(DAY_KEYS[d] for d in days)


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


def _hhmm(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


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

    used, quoted = [False] * len(text), [False] * len(text)
    date_value = time_value = of_day = None                 # of_day: (start, end, minutes) of "morning" and the like
    may_be_next_week = False

    def rest():
        return "".join(" " if u else "\x01" if q else c for c, u, q in zip(text, used, quoted))

    def consume(start, end, kind, value):
        used[start:end] = [True] * (end - start)
        out["spans"].append({"start": start, "end": end, "kind": kind, "text": text[start:end], "value": value})

    def nothing_follows(m, but=None):
        after = rest()[m.end():].lstrip()
        return not after or after[0] in ",.;:!?)" or bool(but and but.match(after))

    for m in AFTER.finditer(text):
        title = m.group(1).strip()
        if title:
            out["depends_on"].append({"title": title, "id": _resolve_dep(title, tasks)})
            consume(*m.span(), "depends", title)
    for m in QUOTED.finditer(text):
        quoted[m.start():m.end()] = [True] * (m.end() - m.start())
    part = re.search(r"\b(?:(morning|afternoon|evening)|(?:to)?(night))\b", rest(), re.IGNORECASE)
    part = part and (part.group(1) or part.group(2)).lower()

    for kind, rx in _COMPILED:
        for m in list(rx.finditer(rest())):
            if any(used[m.start():m.end()]):
                continue  # overlaps something already used
            if kind == "recurrence" and out["recurrence"] is None:
                out["recurrence"] = _recurrence(m)
                consume(*m.span(), kind, out["recurrence"])
            elif kind == "soon" and time_value is None:
                count, unit = m.group(1).lower(), m.group(2).lower()
                minutes = 30 if count.startswith("half") else _num(count) * (60 if unit[0] == "h" else 1)
                days, time_value = divmod(now_minutes + minutes, DAY_MINUTES)
                date_value = today + timedelta(days=days)
                consume(*m.span(), "time", _hhmm(time_value))
            elif kind == "duration" and out["estimated_minutes"] is None:
                value = _resolve_duration(m)
                if value and 1 <= value <= 1440:
                    out["estimated_minutes"] = value
                    consume(*m.span(), kind, value)
            elif kind == "range" and time_value is None:
                value = _resolve_range(m, part)
                if value:
                    time_value = value[0]
                    out["estimated_minutes"] = out["estimated_minutes"] or value[1]
                    consume(*m.span(), kind, f"{_hhmm(value[0])}-{_hhmm(sum(value) % DAY_MINUTES)}")
            elif kind.endswith("time") and time_value is None:
                if kind == "last time" and not nothing_follows(m, GOES_ON):
                    continue
                value = _resolve_time(m, part)
                if value is not None:
                    time_value = value
                    consume(*m.span(), "time", _hhmm(value))
            elif kind == "part" and of_day is None:
                of_day = (*m.span(), PART_TIMES[m.group(1).lower()])
                used[m.start():m.end()] = [True] * (m.end() - m.start())
            elif kind.endswith("date") and date_value is None:
                if _is_a_word(text, m) or (kind == "last date" and not nothing_follows(m, GOES_ON)):
                    continue
                start, end = m.span()
                tail = re.search(r"\s+(morning|afternoon|evening|night)$", m.group(0), re.IGNORECASE)
                split = start + tail.start() if tail else end
                value, warning = _resolve_date(text[start:split], today, semester_start)
                if warning and warning not in out["warnings"]:
                    out["warnings"].append(warning)
                if not value:
                    continue
                date_value = value
                may_be_next_week = value == today and m.group(0).lower().rstrip(".").split()[-1] in WEEKDAYS
                consume(start, split, "date", _iso(value))
                if tail:
                    of_day = of_day or (split, end, PART_TIMES[tail.group(1).lower()])
                    used[split:end] = [True] * (end - split)
            elif kind.endswith("priority") and out["priority"] is None:
                if kind == "last priority" and not nothing_follows(m):
                    continue
                g = m.group(1).lower()
                out["priority"] = int(g) if g.isdigit() else 1 if g[0] == "!" else PRIORITY_WORDS[g]
                consume(*m.span(), "priority", out["priority"])
            elif kind == "tag":
                tag = m.group(1) + m.group(2)
                out["tags"].append(tag)
                if out["subject"] is None:
                    out["subject"] = _subject(tag, courses)
                consume(*m.span(), kind, tag)

    if of_day and time_value is None:                       # ("monday morning at 8" has a time)
        time_value = of_day[2]
        consume(*of_day[:2], "time", _hhmm(time_value))
    if out["recurrence"] == "weekly":
        out["recurrence"] = "weekly:" + DAY_KEYS[(date_value or today).weekday()]
    passed = time_value is not None and time_value <= now_minutes
    if date_value is None and (time_value is not None or out["recurrence"]):
        # A time alone means today, or tomorrow once that time has passed; a recurrence starts at
        # its first matching day from there.
        start = today + timedelta(days=1) if passed else today
        date_value = next_occurrence(out["recurrence"], start) if out["recurrence"] else start
    elif may_be_next_week and passed:
        date_value += timedelta(days=7)
        for span in out["spans"]:
            if span["kind"] == "date":
                span["value"] = _iso(date_value)
    out["due_date"] = _iso(date_value) if date_value else None
    out["due_time"] = _hhmm(time_value) if time_value is not None else None

    title = re.sub(r"\s+", " ", "".join(" " if u else c for c, u in zip(text, used))).strip()
    title = LEAD_IMPERATIVE.sub("", LEAD_FILLERS.sub("", re.sub(r"\s+", " ", LONELY.sub("", title)).strip()))
    for _ in range(3):
        title = CONNECTORS.sub("", title).strip(" ,;:-")
    out["title"] = title
    out["spans"].sort(key=lambda s: s["start"])
    return out
