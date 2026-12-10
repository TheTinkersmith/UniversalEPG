"""M3U parsing (read-only) and channel classification."""
from __future__ import annotations

import collections
import re
from dataclasses import dataclass, field

from .normalize import (NOT_CALLS, callsign_from_id, callsign_from_name, norm_key, split_feed,
                        split_timeshift, strip_decor, strip_prefix, tokens)

ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')
VOD_EXT = {"mp4", "mkv", "avi", "mpg", "mpeg", "flv", "mov", "wmv", "m4v", "webm", "3gp", "ts_vod"}
SEPARATOR_RE = re.compile(r"^\s*(?:[#=*~\-_]{3,}|\.{3,})")
EVENT_PAREN_RE = re.compile(r"^(?:[A-Z]{2,3}\s*)?\((?P<svc>[^()|]*?)\s+(?P<num>\d{1,4})\)\s*\|\s*(?P<evt>.*)$")  # "US (ESPN+ 001) | ..."
EVENT_SLOT_RE = re.compile(r"^(?P<svc>[A-Z][A-Z0-9+ ]{1,20}?)\s*\|\s*(?P<num>\d{1,3})\s*-\s*(?P<evt>.*)$")  # "NHL | 01 - 1pm A @ B"
EVENT_BRACKET_RE = re.compile(r"^[A-Z]{2,3}\s*\|\s*(?P<svc>[A-Za-z][^|]{0,40}?)\s+(?P<num>\d{1,4})\s*\[(?P<evt>[^\[\]]*)\]\s*$")  # "US| ESPN+ 001 [A vs. B (2026-12-08 19:00:00)]", "US| NBA LIVE [KM] 03 [...]"
EVENT_RE = re.compile(r"^(?P<svc>.*?)\s*(?P<num>\d{1,4})\s*(?:(?:u|f)?hd|sd|hevc)?\s*:\s*(?P<evt>.*)$", re.I)
RELAY_NOT_RE = re.compile(r"\b(?:vs?\.?|at)\b|@|^\s*(?:no |events? only|tb[ad]\b|off ?air)", re.I)   # matchups / empty slots are not relays
RELAY_TEXT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+&'. ]{1,40}$")   # a bare channel name, no time or matchup
LOOP_RE = re.compile(r"24/7|on[- ]demand|\binfo\s*(?:hd|fhd)?\s*$|\bpremiere\s+\d|\bser(?:ies|eis)\b\s*\d|\breplay\b|\b(?:movies?|originals|series|shows?)\s+\d+\b|cinemania", re.I)
TEAM_RE = re.compile(r"^(?P<lg>NFL|NBA|NHL|MLB|AHL|MLS|WNBA|NWSL|NCAAF|NCAAB|MILB)\s+TEAMS?\s*[-:]\s*(?P<team>.+)$", re.I)
LEADING_CALL_RE = re.compile(r"^([KW][A-Z]{2,3})(?:-?(?:DT|TV|LD|CD))?(\d{0,2})(?:\s+(\d+\w*))?\b")
LOCAL_NETS = {"abc", "nbc", "cbs", "fox", "cw", "pbs", "my", "ion", "univision", "unimas", "telemundo", "metv",
              "comet", "bounce", "antenna", "cozi", "independent", "estrella", "azteca", "grit", "laff", "charge",
              "heroes", "court", "start", "story", "decades", "rewind", "dabl"}
NET_ALIASES = {"mytv": "my", "mynetwork": "my", "mnt": "my", "ind": "independent"}
NET_WORDS = ("abc", "nbc", "cbs", "fox", "cw", "pbs", "mytv", "my", "ion", "univision", "unimas", "telemundo",
             "independent", "ind", "metv", "estrella", "azteca")
NUMBERED_SERVICE_RE = re.compile(
    r"\b(?:league pass|espn plus|ppv|pay per view|flo|dazn|peacock|paramount plus|victory plus|btn plus|"
    r"prime|game|events?|ncaa[fbm]?|milb|sky sports plus|tsn plus|sn plus|kayo|viaplay|tv2play|play plus|"
    r"fanatiz|vix|apple tv|triller|fubo|netflix|sling|asian games|events only|extra)\b", re.I)

COUNTRY_TAGS = set("""
AD AE AF AG AL AM AO AR AT AU AZ BA BB BD BE BF BG BH BI BJ BN BO BR BS BT BW BY BZ CA CD CF CG CH CI CL CM CN CO CR
CU CV CY CZ DE DJ DK DM DO DZ EC EE EG ER ES ET FI FJ FR GA GB GD GE GH GM GN GQ GR GT GW GY HK HN HR HT HU ID IE IL IN
IQ IR IS IT JM JO JP KE KG KH KM KN KP KR KW KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MG MK ML MM MN MO MR MT MU
MV MW MX MY MZ NA NE NG NI NL NO NP NZ OM PA PE PG PH PK PL PR PS PT PY QA RO RS RU RW SA SB SC SD SE SG SI SK SL SM SN
SO SR SS SV SY SZ TD TG TH TJ TL TM TN TO TR TT TW TZ UA UG UY UZ VA VE VN YE ZA ZM ZW UK EN LAT ALB EXYU ARB AFR ASIA
EU KU KUR LATAM LATINO MENA CAR SWE DEN NOR FIN GER ITA FRA ESP POR POL ROM BUL RUS TUR IND PAK
""".split())

DEFAULT_SPORT_RE = (
    r"sport|espn|\bnfl\b|\bnba\b|\bnhl\b|\bmlb\b|\bmls\b|ncaa|\bmilb\b|\bahl\b|\bufc\b|\bmma\b|\bwwe\b|boxing|"
    r"\bppv\b|\bf1\b|formula|motogp|nascar|\bindycar|golf|tennis|cricket|rugby|uefa|\bliga|laliga|premier league|"
    r"bundesliga|serie a|ligue 1|euroleague|football|soccer|futbol|hockey|basketball|baseball|dazn|\bflo\b|"
    r"\bbtn\b|big ten|sec network|acc network|pac-12|\btsn\b|sportsnet|bein|eurosport|fanduel|bally|golazo|"
    r"\btudn|deportes|esportes|sportski|olympic|racing|darts|snooker|wrestling|victory|redzone|nfl network|"
    r"nba tv|nhl network|mlb network|tennis channel|marquee|yes network|nesn|\bmsg\b|masn|root sports|"
    r"altitude|monumental|spectrum sportsnet|sny\b|kayo|supersport|arena sport|polsat sport|canal\+ sport|"
    r"cbs sports|fox soccer|fs1|fs2|world cup|champions league|europa league|eredivisie|fight"
)


@dataclass
class Entry:
    idx: int
    tvg_id: str
    tvg_name: str
    name: str
    group: str
    logo: str
    # classification
    region: str = ""            # "us" | country tag | ""
    sport: bool = False
    scope: str = "ignore"       # "us" | "intl_sport" | "ignore"
    kind: str = "linear"        # linear | local | team | event | numbered | loop | separator
    key: str = ""               # parent key
    shift: int = 0              # timeshift / feed hours implied by the name
    feed: str = ""
    callsign: tuple | None = None
    network: str = ""
    event: dict = field(default_factory=dict)
    clean: str = ""             # display name with prefixes stripped
    sid: str = ""               # provider stream id (last URL path segment), stable across renames

    @property
    def label(self) -> str:
        return self.name or self.tvg_name

    @property
    def out_id(self) -> str:
        """Identifier a player uses to link this entry to the guide (playlist is never modified)."""
        return self.__dict__.get("out_override") or self.tvg_id or self.tvg_name or self.name


def iter_live_entries(path):
    """Yield Entry objects for live channels; VOD (movie/series) entries are skipped."""
    idx = 0
    cur = None
    with open(path, "rb") as fb:
        for raw in fb:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            if line.startswith("#EXTINF"):
                cur = line
                continue
            if line.startswith("#") or cur is None:
                continue
            url = line
            extinf, cur = cur, None
            idx += 1
            path_part = url.split("?", 1)[0]
            if re.search(r"/(?:movie|movies|series|vod)/", path_part, re.I):
                continue
            last = path_part.rsplit("/", 1)[-1]
            if "." in last and last.rsplit(".", 1)[-1].lower() in VOD_EXT:
                continue
            body = extinf[len("#EXTINF:"):]
            in_q, cut = False, -1
            for i, ch in enumerate(body):
                if ch == '"':
                    in_q = not in_q
                elif ch == "," and not in_q:
                    cut = i
                    break
            head, name = (body[:cut], body[cut + 1:]) if cut >= 0 else (body, "")
            a = dict(ATTR_RE.findall(head))
            sid = last.rsplit(".", 1)[0] if "." in last else last
            yield Entry(idx=idx, tvg_id=a.get("tvg-id", "").strip(), tvg_name=a.get("tvg-name", "").strip(),
                        name=name.strip(), group=a.get("group-title", "").strip(), logo=a.get("tvg-logo", ""), sid=sid)


def learn_prefixes(names, min_count=5) -> set[str]:
    c = collections.Counter()
    for n in names:
        m = re.match(r"^\s*(?:\|([^|]{1,12})\||\[([^\]]{1,8})\]|([A-Za-z0-9+]{1,12})\s*(?:-|:|\|)\s+|([A-Za-z]{2,3})\s*:)",
                     strip_decor(n or ""))
        if m:
            c[(m.group(1) or m.group(2) or m.group(3) or m.group(4)).strip().upper()] += 1
    return {k for k, v in c.items() if v >= min_count}


def norm_group(g: str) -> str:
    """Group names compared without case or spacing differences (some use non-breaking spaces)."""
    return re.sub(r"\s+", " ", (g or "").replace("\xa0", " ")).strip().upper()


def classify(entries: list[Entry], cfg: dict, prefixes: set[str]):
    us_tags = {t.upper() for t in cfg.get("us_tags", ["US", "USA"])}
    excluded = {norm_group(g) for g in (cfg.get("exclude_groups") or [])}
    sport_re = re.compile(cfg.get("sport_regex") or DEFAULT_SPORT_RE, re.I)
    include_intl_sports = cfg.get("intl_sports", True)
    relay_groups = {norm_group(g) for g in (cfg.get("relay_groups") or [])}
    event_groups = {norm_group(g) for g in (cfg.get("event_groups") or [])}
    own_groups = {norm_group(g) for g in (cfg.get("own_groups") or [])}

    for e in entries:
        raw = e.name or e.tvg_name
        if excluded and norm_group(e.group) in excluded:
            e.kind, e.scope = "excluded", "ignore"
            continue
        if SEPARATOR_RE.match(raw) or not raw.strip():
            e.kind, e.scope = "separator", "ignore"
            continue
        if event_groups and norm_group(e.group) in event_groups:
            # whole group is event slots titled "VIP - A @ B DEC 5 - 6:00 PM ET / 11:00 PM UK"
            text = re.sub(r"^\s*[A-Za-z]{2,4}\s*-\s*", "", strip_decor(raw)).strip()
            e.kind, e.scope, e.region, e.sport, e.clean = "event", "us", "us", True, text
            e.event = {"service": e.group.split("|")[-1].strip().title(), "num": e.idx, "text": text}
            e.key = f"event:{e.idx}"
            continue

        # ---- region: name prefix tag first, then group tokens, then tvg-id suffix
        m = re.match(r"^\s*(?:\|([^|]{1,12})\||\[([^\]]{1,8})\]|([A-Za-z]{2,4})\s*(?:-|:|\||(?=\())\s*|([A-Za-z]{2,3})\s*:)",
                     strip_decor(raw))
        name_tag = (m and (m.group(1) or m.group(2) or m.group(3) or m.group(4)) or "").strip().upper()
        group_tokens = [t.strip().upper() for t in re.split(r"[|/]", e.group) if t.strip()]
        if name_tag in us_tags:
            e.region = "us"
        elif name_tag in COUNTRY_TAGS:
            e.region = name_tag.lower()
        elif any(t in us_tags or any(w in us_tags for w in t.split()) for t in group_tokens):
            e.region = "us"
        elif re.search(r"\.us\d?$", e.tvg_id.split("@")[0], re.I):
            e.region = "us"
        elif len(group_tokens) >= 2 and len(group_tokens[1]) <= 4:
            e.region = group_tokens[1].lower()
        else:
            e.region = "us" if cfg.get("assume_us") else ""

        if own_groups and norm_group(e.group) in own_groups:
            e.region = "us"     # group brought into the guide; keys are made group-specific after the loop
        e.sport = bool(sport_re.search(e.group) or sport_re.search(raw))
        if e.region == "us":
            e.scope = "us"
        elif e.sport and include_intl_sports:
            e.scope = "intl_sport"
        else:
            e.scope = "ignore"
            continue

        clean = strip_prefix(raw, prefixes)
        e.clean = clean

        # ---- kind
        ev = (EVENT_PAREN_RE.match(strip_decor(raw).strip()) or EVENT_SLOT_RE.match(strip_decor(raw).strip())
              or EVENT_BRACKET_RE.match(strip_decor(raw).strip()) or EVENT_RE.match(clean))
        if ev and ev.group("svc").strip() and relay_groups and norm_group(e.group) in relay_groups \
                and RELAY_TEXT_RE.match(ev.group("evt").strip()) and not RELAY_NOT_RE.search(ev.group("evt")):
            # "NCAAF 01 : ESPN" -- a numbered slot that relays a regular channel: match it as that channel
            # (own parent key, so decisions for these slots don't touch the regular channel)
            e.clean = ev.group("evt").strip()
            e.kind = "linear"
            e.key = "relay:" + re.sub(r"[^a-z0-9+]+", " ", e.clean.lower()).strip()
            continue
        if ev and ev.group("svc").strip():
            e.kind = "event"
            e.event = {"service": ev.group("svc").strip(), "num": int(ev.group("num")), "text": ev.group("evt").strip()}
            e.key = f"event:{e.idx}"
            continue
        tm = TEAM_RE.match(clean)
        if tm:
            e.kind = "team"
            e.key = f"team:{tm.group('lg').upper()}:{norm_key(tm.group('team'))}"
            continue
        cs = callsign_from_name(clean)
        if not cs and e.region == "us":
            m2 = LEADING_CALL_RE.match(strip_decor(clean).upper())
            idcs0 = callsign_from_id(e.tvg_id) if e.tvg_id else None
            if m2 and m2.group(1) not in NOT_CALLS and (m2.group(2) or m2.group(3) or (idcs0 and idcs0[0] == m2.group(1))):
                cs = (m2.group(1), 1)
        if not cs and e.region == "us" and e.tvg_id:
            idcs = callsign_from_id(e.tvg_id)
            if idcs:
                toks = tokens(clean)
                idc = re.sub(r"[^a-z0-9]", "", e.tvg_id.split(".")[0].lower())
                net_ok = any(idc.startswith(w) and w in toks for w in NET_WORDS)
                nums_id = re.findall(r"\d+", idc.replace(idcs[0].lower(), " "))
                nums_nm = [n.lstrip("0") for n in re.findall(r"\d+", clean)]
                num_ok = not nums_id or any(n.lstrip("0") in nums_nm for n in nums_id)
                if (net_ok and num_ok) or idcs[0].lower() in clean.lower():
                    cs = idcs
        if cs and e.region == "us":
            e.kind = "local"
            e.callsign = cs
            toks = tokens(clean)
            compact = re.sub(r"[^a-z]", "", clean.lower())
            net = next((NET_ALIASES.get(t, t) for t in toks if NET_ALIASES.get(t, t) in LOCAL_NETS), "")
            if not net:
                net = next((w for w in ("metv", "mynetwork", "unimas", "telemundo", "univision") if w in compact), "")
                net = NET_ALIASES.get(net, net)
            e.network = net
            e.key = f"local:{cs[0]}" + (f"-{cs[1]}" if cs[1] > 1 else "") + (f":{net}" if net else "")
            continue
        base, ts = split_timeshift(clean)
        k = norm_key(base)
        if NUMBERED_SERVICE_RE.search(k) and re.search(r"\b\d{1,3}\b", k):
            e.kind = "numbered"
        elif LOOP_RE.search(e.group) or LOOP_RE.search(base):
            e.kind = "loop"
        k2, feed_shift, feed = split_feed(k)
        e.feed = feed
        e.shift = ts
        region = "" if e.region == "us" else f"{e.region or 'intl'}:"
        e.key = f"name:{region}{k}" + (f" +{ts}h" if ts else "")

    if own_groups:      # keys like "group:vip christmas:movies" so decisions never touch same-named channels elsewhere
        for e in entries:
            if e.key and e.kind not in ("separator", "excluded", "event") and norm_group(e.group) in own_groups:
                e.key = f"group:{norm_group(e.group).lower()}:{e.key.split(':', 1)[1]}"
