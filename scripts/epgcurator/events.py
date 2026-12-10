"""Event channels ("ESPN+ 066 : TEAM A @ TEAM B NOV 30 – 7:00 PM ET / ..."): guide built from the name."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .normalize import MONTHS

ET_TZ = ZoneInfo("America/New_York")
MON = r"(?P<mon>JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*"
A_RE = re.compile(MON + r"\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?\s*[–—\-,]?\s*(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>AM|PM)\s*(?:ET|EST|EDT)", re.I)
B_RE = re.compile(r"(?:^|[–—\-]\s*)(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>AM|PM)\s*(?:ET|EST|EDT)", re.I)
C_RE = re.compile(r"(?P<day>\d{1,2})/(?P<mon>\d{1,2})\s+(?P<h>\d{1,2}):(?P<m>\d{2})\s*(?:ET|EST|EDT)", re.I)
D_RE = re.compile(r"\((?P<y>\d{4})-(?P<mon>\d{2})-(?P<day>\d{2})\s+(?P<h>\d{2}):(?P<m>\d{2})(?::\d{2})?\)")
LEAD_RE = re.compile(r"^(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)\b", re.I)   # "1pm Senators @ Predators" (ET assumed)
A2_RE = re.compile(MON + r"\.?\s+\d{1,2}\s*[–—\-,]?\s*(?P<t1>\d{1,2}(?::\d{2})?\s*(?:AM|PM))\s*/\s*(?P<t2>\d{1,2}(?::\d{2})?\s*(?:AM|PM)\s*(?:ET|EST|EDT))", re.I)
CET_RE = re.compile(r"(?P<h>\d{1,2}):(?P<m>\d{2})\s*(?:CET|CEST)\b", re.I)
CE_TZ = ZoneInfo("Europe/Madrid")
EMPTY_RE = re.compile(r"^(?:no event|no match|no events?|off ?air|nothing|tba|tbd|coming soon|offline|events? only|name)\b", re.I)
# no time-zone label (ET assumed): "A vs B @ Dec 8 7:30 PM", "Thu May 15th 7:00PM", trailing "... 6pm" / "... 8:00 pm"
A3_RE = re.compile(r"(?:@\s*|\|\s*|\b(?:MON|TUE|WED|THU|FRI|SAT|SUN)[A-Z]*\.?\s+)?" + MON + r"\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?\s*[–—\-,]?\s*(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>AM|PM)\b", re.I)
TRAIL_RE = re.compile(r"\s(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)\s*$", re.I)
PIPE_TAGS_RE = re.compile(r"\s*\|\s*(?:UPCOMING|GAME REPLAYS?|REPLAY|LIVE)\s*(?=\||$)", re.I)


def _year_for(month: int, day: int, now: datetime) -> int:
    best = now.year
    for y in (now.year - 1, now.year, now.year + 1):
        try:
            d = datetime(y, month, day, tzinfo=ET_TZ)
        except ValueError:
            continue
        if abs((d - now).days) < abs((datetime(best, month, min(day, 28), tzinfo=ET_TZ) - now).days):
            best = y
    return best


def parse_event(text: str, now: datetime):
    """Return (title, start_utc or None). now must be timezone-aware."""
    t = PIPE_TAGS_RE.sub("", (text or "")).strip(" :-–—|*")
    if not t or EMPTY_RE.match(t) or re.fullmatch(r"(?i)tbd\s+vs\.?\s+tbd.*", t):
        return "", None
    now_et = now.astimezone(ET_TZ)
    start = None
    m2 = A2_RE.search(t)        # "DEC 5 - 11:30 AM / 2:00 PM ET": keep the ET-labelled time
    if m2:
        t = t[:m2.start("t1")] + t[m2.start("t2"):]
    m3 = None if (A_RE.search(t) or C_RE.search(t) or D_RE.search(t) or B_RE.search(t)) else CET_RE.search(t)
    if m3:                      # "GETAFE CF 18:00 CET": Central European time, occurrence nearest to now
        now_ce = now.astimezone(CE_TZ)
        st = now_ce.replace(hour=int(m3.group("h")), minute=int(m3.group("m")), second=0, microsecond=0)
        st = min((st + timedelta(days=d) for d in (-1, 0, 1)), key=lambda x: abs(x - now_ce))   # nearest occurrence
        title = re.sub(r"\s+", " ", re.sub(r"[\s\-–—:/]+$", "", t[:m3.start()])).strip() or t
        return title, st.astimezone(timezone.utc)
    m = A_RE.search(t)
    if m:
        mon = MONTHS[m.group("mon")[:3].upper()]
        day = int(m.group("day"))
        h = int(m.group("h")) % 12 + (12 if m.group("ap").upper() == "PM" else 0)
        y = _year_for(mon, day, now_et)
        start = datetime(y, mon, day, h, int(m.group("m") or 0), tzinfo=ET_TZ)
        cut = m.start()
    else:
        m = C_RE.search(t)
        if m:
            mon, day = int(m.group("mon")), int(m.group("day"))
            y = _year_for(mon, day, now_et)
            start = datetime(y, mon, day, int(m.group("h")), int(m.group("m")), tzinfo=ET_TZ)
            cut = m.start()
        else:
            m = D_RE.search(t)
            if m:
                start = datetime(int(m.group("y")), int(m.group("mon")), int(m.group("day")),
                                 int(m.group("h")), int(m.group("m")), tzinfo=ET_TZ)
                cut = m.start()
            else:
                m = B_RE.search(t)
                if m:
                    h = int(m.group("h")) % 12 + (12 if m.group("ap").upper() == "PM" else 0)
                    start = now_et.replace(hour=h, minute=int(m.group("m") or 0), second=0, microsecond=0)
                    if start < now_et - timedelta(hours=12):
                        start += timedelta(days=1)
                    cut = m.start()
                elif A3_RE.search(t):
                    m = A3_RE.search(t)
                    mon = MONTHS[m.group("mon")[:3].upper()]
                    day = int(m.group("day"))
                    h = int(m.group("h")) % 12 + (12 if m.group("ap").upper() == "PM" else 0)
                    start = datetime(_year_for(mon, day, now_et), mon, day, h, int(m.group("m") or 0), tzinfo=ET_TZ)
                    cut = m.start()
                elif TRAIL_RE.search(t):
                    m = TRAIL_RE.search(t)
                    h = int(m.group("h")) % 12 + (12 if m.group("ap").upper() == "PM" else 0)
                    start = now_et.replace(hour=h, minute=int(m.group("m") or 0), second=0, microsecond=0)
                    if start < now_et - timedelta(hours=12):
                        start += timedelta(days=1)
                    cut = m.start()
                else:
                    m = LEAD_RE.match(t)
                    if m:
                        h = int(m.group("h")) % 12 + (12 if m.group("ap").upper() == "PM" else 0)
                        start = now_et.replace(hour=h, minute=int(m.group("m") or 0), second=0, microsecond=0)
                        if start < now_et - timedelta(hours=12):
                            start += timedelta(days=1)
                        t = t[m.end():].strip()
                    cut = len(t)
    title = re.sub(r"[\s\-–—:/@|*]+$", "", t[:cut]).strip()
    title = re.sub(r"\s+", " ", title) or t
    return title, (start.astimezone(timezone.utc) if start else None)


def event_programmes(entry, now: datetime, cfg: dict):
    """List of (start_utc, stop_utc, title, desc) for one event channel."""
    hours = float(cfg.get("event_hours", 3))
    lead = float(cfg.get("event_lead_hours", 24))
    filler = cfg.get("event_filler", False)
    svc = entry.event.get("service", "")
    title, start = parse_event(entry.event.get("text", ""), now)
    w0 = now - timedelta(hours=float(cfg.get("keep_past_hours", 6)))
    w1 = now + timedelta(days=float(cfg.get("max_days", 7) or 7))
    out = []
    if not title:
        if filler:
            out.append((w0, now + timedelta(hours=24), f"{svc}: no event scheduled", ""))
        return out, "empty"
    if start is None:
        if cfg.get("event_untimed", False):
            out.append((w0, now + timedelta(hours=24), title, f"{svc} {entry.event.get('num')}"))
        return out, "untimed"
    stop = start + timedelta(hours=hours)
    if stop < w0 or start > w1:
        return out, "outside window"
    pre0 = max(w0, start - timedelta(hours=lead))
    if pre0 < start:
        local = start.astimezone(ET_TZ).strftime("%a %b %d %I:%M %p ET").replace(" 0", " ")
        out.append((pre0, start, f"Upcoming: {title}", f"Starts {local}"))
    out.append((start, stop, title, f"{svc} {entry.event.get('num')}"))
    return out, "timed"
