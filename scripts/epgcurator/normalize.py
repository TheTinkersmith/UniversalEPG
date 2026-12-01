"""Name normalisation, call-sign parsing and title hashing."""
from __future__ import annotations

import re
import unicodedata
import zlib

# Superscript / small-cap decorations used by providers (ᴿᴬᵂ, ᴴᴰ, ᴺᵉʷ, ², ...)
SUPERSCRIPT_RE = re.compile(r"[ᴬ-ᵪᶛ-ᶿʰ-˿⁰-₟²³¹]+")

QUALITY_TOKENS = {
    "hd", "fhd", "uhd", "sd", "hq", "lq", "4k", "8k", "2k", "hevc", "h264", "h265", "x264", "x265",
    "1080p", "1080i", "720p", "576p", "480p", "60fps", "50fps", "fps", "hdr", "dolby",
    "backup", "bkp", "bk", "alt", "raw", "multi", "multiaudio", "vip", "geo", "blocked", "geoblocked",
    "uhdplus", "fhdplus", "hdplus", "direct", "feed", "tv720", "tv1080", "lowbit", "mobile",
}
SYNONYMS = {
    "natl": "national", "intl": "international", "ent": "entertainment", "chan": "channel",
    "ntwk": "network", "ntwrk": "network", "nat": "national", "st": "saint", "mt": "mount", "&": "and",
    "pacific": "west", "pac": "west", "western": "west", "eastern": "east",
}
FEED_WORDS = {"east": 0, "west": 3}
GENERIC_TOKENS = {"the", "channel", "network", "tv", "television", "us", "usa", "plus", "news", "sports", "sport",
                  "live", "hd", "and", "of", "1", "2", "3", "east", "west", "america", "american", "national"}
CORE_DROP = {"the", "channel", "network", "tv", "television", "us", "usa", "america", "american", "and"}
NETWORK_WORDS = {
    "abc", "nbc", "cbs", "fox", "cw", "pbs", "my", "mytv", "mynetwork", "ion", "telemundo", "univision",
    "unimas", "independent", "ind", "metv", "antenna", "estrella", "azteca", "cozi", "grit", "bounce",
    "court", "heroes", "laff", "start", "story", "this", "comet", "charge", "decades", "news",
}
MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def strip_decor(s: str) -> str:
    s = SUPERSCRIPT_RE.sub(" ", s or "")
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c))


def tokens(s: str) -> list[str]:
    s = strip_decor(s).lower()
    s = re.sub(r"\b(?:u|f)?hd\s*\+", " ", s)       # "UHD+" decoration
    s = s.replace("&", " and ").replace("+", " plus ")
    s = re.sub(r"\(\s*\d{2,5}\s*\)", " ", s)      # channel numbers "(650)" "(1808)"
    s = re.sub(r"[^a-z0-9]+", " ", s)
    out = []
    for t in s.split():
        if t in QUALITY_TOKENS:
            continue
        t = SYNONYMS.get(t, t)
        out.append(t)
    return out


def strip_prefix(name: str, prefixes: set[str]) -> str:
    """Remove leading region/source tags such as 'US - ', 'PLUTO - ', '|US|', 'UK: '."""
    s = (name or "").strip()
    for _ in range(2):
        m = re.match(r"^\s*(?:\|([^|]{1,12})\||\[([^\]]{1,8})\]|([A-Za-z0-9+]{1,12})\s*(?:-|:|\|)\s+|([A-Za-z]{2,3})\s*:)", s)
        if not m:
            break
        tag = (m.group(1) or m.group(2) or m.group(3) or m.group(4) or "").strip().upper()
        if tag in prefixes:
            s = s[m.end():].strip()
        else:
            break
    return s


def norm_key(name: str) -> str:
    return " ".join(tokens(name))


def compact_key(name: str) -> str:
    return norm_key(name).replace(" ", "")


def core_key(name: str) -> str:
    t = [x for x in tokens(name) if x not in CORE_DROP]
    return "".join(t)


def split_feed(key: str) -> tuple[str, int, str]:
    """'usa network west' -> ('usa network', 3, 'west')"""
    t = key.split()
    if len(t) > 1 and t[-1] in FEED_WORDS:
        return " ".join(t[:-1]), FEED_WORDS[t[-1]], t[-1]
    return key, 0, ""


TIMESHIFT_RE = re.compile(r"\s*\+\s*(\d{1,2})\s*(?:h|hr|hrs|hour|hours)?\s*$", re.I)


def split_timeshift(name: str) -> tuple[str, int]:
    m = TIMESHIFT_RE.search(name or "")
    if not m:
        return name, 0
    return name[: m.start()].strip(), int(m.group(1))


# ---------------------------------------------------------------- call signs

CALL_CORE = r"[KW][A-Z]{2,3}"
CALL_SUFFIX = r"(?:-?(?:DT|LD|CD|TV|LP|CA|D|HD))?(\d)?"
PAREN_CALL_RE = re.compile(rf"\(\s*({CALL_CORE})(?:[-\s]?(?:DT|LD|CD|TV|LP|CA|D))?(\d)?\s*(?:/[^)]*)?\)")
TOKEN_CALL_RE = re.compile(rf"(?<![A-Z0-9])({CALL_CORE})-(?:DT|LD|CD|TV|LP|CA|D)(\d)?(?![A-Z0-9])")
BARE_CALL_RE = re.compile(rf"^({CALL_CORE})(?:-?(?:DT|LD|CD|TV|LP|CA|D))?(\d)?$")
NET_PREFIX_RE = re.compile(r"^(?:abc|nbc|cbs|fox|cw|pbs|mytv|my|ion|tel|telemundo|univision|uni|ind)?\d{0,3}([kw][a-z]{2,3})(?:dt|ld|cd|tv|lp|ca)?(\d)?$")
NOT_CALLS = {"WEST", "WILD", "KIDS", "WORLD", "WARS", "WINE", "WORD", "WAVE", "WOMEN", "KING", "KIND",
             "WIDE", "WIRE", "WISE", "WILL", "WHAT", "WITH", "WEEK", "WELL", "WORK", "WAR", "WAY", "WEB",
             "KEY", "KIX", "WIN", "WOW", "KOOL", "WWE", "WHOS", "WKRP", "WOULD", "WHO", "WHY", "WHEN", "KILL"}


def _sub(d) -> int:
    return int(d) if d and d not in ("0", "1") else 1


def callsign_from_name(name: str, strict: bool = True) -> tuple[str, int] | None:
    """'US - NBC 3 HUNTINGTON WV (WSAZ) FHD' -> ('WSAZ', 1); 'FOX WCHS-DT2' -> ('WCHS', 2)."""
    s = strip_decor(name or "").upper()
    m = PAREN_CALL_RE.search(s)
    if m:                                   # "(WEEK-DT2)": parentheses make it unambiguous
        return m.group(1), _sub(m.group(2))
    m = TOKEN_CALL_RE.search(s)
    if m and m.group(1) not in NOT_CALLS:
        return m.group(1), _sub(m.group(2))
    if not strict:
        m = BARE_CALL_RE.match(s.strip())
        if m and m.group(1) not in NOT_CALLS:
            return m.group(1), _sub(m.group(2))
    return None


def callsign_from_id(tvg_id: str) -> tuple[str, int] | None:
    """'nbcwsaz.us' -> WSAZ; 'WCHS-DT2.us_locals1' -> (WCHS, 2); 'cbs11khou.us' -> KHOU."""
    if not tvg_id:
        return None
    base = tvg_id.split("@", 1)[0]
    base = re.sub(r"\.(us|us2|us_locals\d*)$", "", base, flags=re.I)
    m = BARE_CALL_RE.match(base.upper())
    if m and m.group(1) not in NOT_CALLS:
        return m.group(1), _sub(m.group(2))
    low = re.sub(r"[^a-z0-9]", "", base.lower())
    m = NET_PREFIX_RE.match(low)
    if m and (m.group(1).upper() not in NOT_CALLS or m.start(1) > 0):   # "NBCKING": network prefix makes it safe
        return m.group(1).upper(), _sub(m.group(2))
    return None


# ---------------------------------------------------------------- titles

TITLE_NOISE_RE = re.compile(r"\[(?:new|live|hd|cc|r)\]|\b(?:new|live|premiere|repeat)\b\s*$", re.I)


def title_hash(title: str) -> int:
    s = strip_decor(title or "")
    s = re.split(r"\s+[-–—|]\s+", s, maxsplit=1)[0]          # "Hot Bench - Gone Girl" -> "Hot Bench"
    s = TITLE_NOISE_RE.sub(" ", s).lower()
    s = re.sub(r"^(?:live|new|en vivo)\s*[:\-]\s*", "", s)
    s = re.sub(r"[^a-z0-9]+", "", s)[:24]
    if not s:
        return 0
    return zlib.crc32(s.encode()) or 1


PLACEHOLDER_RE = re.compile(
    r"^(?:to be announced|tba|tbd|no event|no event today|no event streaming|no information|no programme|"
    r"no program|off air|sign off|paid programming|offline|coming soon|stay tuned|upcoming|next event|"
    r"ended|nothing scheduled|channel no longer available|channel unavailable|not available|"
    r"(?:movie|film|programming|program|programme|special|tv show|show|news|sports)$)", re.I)


def is_placeholder_title(title: str) -> bool:
    return bool(PLACEHOLDER_RE.match(strip_decor(title or "").strip()))
