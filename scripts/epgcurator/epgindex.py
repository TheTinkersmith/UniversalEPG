"""Universal EPG loading: channel index + compact per-channel schedules for validation."""
from __future__ import annotations

import collections
import gzip
import re
import xml.etree.ElementTree as ET
from array import array
from dataclasses import dataclass, field

from .normalize import (GENERIC_TOKENS, NETWORK_WORDS, NOT_CALLS, callsign_from_id, callsign_from_name, compact_key,
                        core_key, is_placeholder_title, norm_key, strip_decor, strip_prefix, title_hash, tokens)

TEAM_NAME_RE = re.compile(r"^\s*(NFL|NBA|NHL|MLB|AHL|MLS|WNBA|NWSL|NCAAF|NCAAB|MILB)\s*-\s*(.+)$", re.I)
US_SUFFIXES = {"us", "us2", "us_locals1", "us_locals2", "us_locals", "pluto"}


def open_maybe_gz(path):
    with open(path, "rb") as f:
        magic = f.read(2)
    return gzip.open(path, "rb") if magic == b"\x1f\x8b" else open(path, "rb")


def _days_from_civil(y, m, d):
    y -= m <= 2
    era = (y if y >= 0 else y - 399) // 400
    yoe = y - era * 400
    doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


_day_cache: dict = {}


def ts_minutes(ts: str) -> int | None:
    """XMLTV timestamp -> minutes since epoch (UTC)."""
    if not ts or len(ts) < 12:
        return None
    try:
        dkey = ts[:8]
        days = _day_cache.get(dkey)
        if days is None:
            days = _days_from_civil(int(ts[0:4]), int(ts[4:6]), int(ts[6:8]))
            _day_cache[dkey] = days
        mins = days * 1440 + int(ts[8:10]) * 60 + int(ts[10:12])
        off = ts[14:].strip()
        if off and off[0] in "+-" and len(off) >= 5:
            o = int(off[1:3]) * 60 + int(off[3:5])
            mins -= o if off[0] == "+" else -o
        return mins
    except ValueError:
        return None


@dataclass
class Chan:
    id: str
    names: list
    icon: str = ""
    suffix: str = ""
    country: str = ""
    excluded: str = ""          # reason if not usable as a candidate
    clean_names: list = field(default_factory=list)
    callsigns: set = field(default_factory=set)
    # schedule (filled during load)
    starts: array = field(default_factory=lambda: array("i"))
    stops: array = field(default_factory=lambda: array("i"))
    hashes: array = field(default_factory=lambda: array("I"))
    n_desc: int = 0
    n_placeholder: int = 0
    src: int = 0                # index of the source file that defined this id (first wins)


def _contains(a: str, b: str) -> bool:
    """One compact name inside the other, ignoring short or generic strings."""
    if not a or not b:
        return False
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 5 and short not in GENERIC_TOKENS and short in long_


def id_suffix(cid: str) -> str:
    if cid.startswith("dummy-"):
        return "dummy"
    if "schedulesdirect" in cid.lower():
        return "schedulesdirect"
    if "." in cid:
        s = cid.rsplit(".", 1)[1]
        if 1 <= len(s) <= 12 and re.match(r"^[A-Za-z0-9_]+$", s):
            return s.lower()
    return ""


def country_of(suffix: str) -> str:
    if suffix in US_SUFFIXES or suffix == "schedulesdirect":
        return "us"
    m = re.match(r"^([a-z]{2})\d?$", suffix)
    if m:
        return {"gb": "uk"}.get(m.group(1), m.group(1))
    return ""


class EPGIndex:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.channels: dict[str, Chan] = {}
        self.order: list[str] = []
        self.exclude_suffixes = {s.lower() for s in cfg.get("exclude_epg_suffixes",
                                 ["v", "v2", "v3", "dko", "rtv", "vig", "p13", "sxm", "dummy"])}
        self.by_id_lower: dict[str, list] = collections.defaultdict(list)
        self.by_norm = collections.defaultdict(set)
        self.by_compact = collections.defaultdict(set)
        self.by_core = collections.defaultdict(set)
        self.by_call = collections.defaultdict(set)
        self.fuzzy_keys: list[str] = []
        self.fuzzy_map: dict[str, set] = collections.defaultdict(set)
        self.prefixes: set[str] = set()
        self.by_team: dict[str, list] = collections.defaultdict(list)
        self.weak_norm = collections.defaultdict(set)
        self.weak_compact = collections.defaultdict(set)

    # ------------------------------------------------------------------ load
    def load(self, paths, log=print):
        for src_no, p in enumerate(paths):
            n_prog = 0
            with open_maybe_gz(p) as f:
                for _, el in ET.iterparse(f, events=("end",)):
                    tag = el.tag
                    if tag == "programme":
                        pid = el.get("channel", "")
                        ch = self.channels.get(pid)
                        if ch is None and pid:   # programme before its <channel> element
                            ch = self.channels[pid] = Chan(id=pid, names=[], suffix=id_suffix(pid),
                                                           country=country_of(id_suffix(pid)), src=src_no)
                            ch.placeholder_decl = True
                            self.order.append(pid)
                        if ch is not None and ch.src == src_no:
                            s, e = ts_minutes(el.get("start", "")), ts_minutes(el.get("stop", ""))
                            if s is not None:
                                t = el.find("title")
                                title = t.text if t is not None and t.text else ""
                                if not title.strip():   # same fallback the writer uses: first line of <desc>
                                    title = (el.findtext("desc") or "").strip().split("\n")[0]
                                ch.starts.append(s)
                                ch.stops.append(e if e and e > s else s + 30)
                                if is_placeholder_title(title):
                                    ch.n_placeholder += 1
                                    ch.hashes.append(0)
                                else:
                                    ch.hashes.append(title_hash(title))
                                d = el.find("desc")
                                if d is not None and d.text:
                                    ch.n_desc += 1
                                n_prog += 1
                        el.clear()
                    elif tag == "channel":
                        cid = (el.get("id") or "").strip()
                        prev = self.channels.get(cid)
                        if prev is not None and getattr(prev, "placeholder_decl", False) and prev.src == src_no:
                            prev.names = [(d.text or "").strip() for d in el.findall("display-name") if (d.text or "").strip()] or [cid]
                            icon = el.find("icon")
                            prev.icon = icon.get("src", "") if icon is not None else ""
                            prev.placeholder_decl = False
                        elif cid and cid not in self.channels:
                            names = [(d.text or "").strip() for d in el.findall("display-name") if (d.text or "").strip()]
                            icon = el.find("icon")
                            suf = id_suffix(cid)
                            c = Chan(id=cid, names=names or [cid], icon=icon.get("src", "") if icon is not None else "",
                                     suffix=suf, country=country_of(suf), src=src_no)
                            self.channels[cid] = c
                            self.order.append(cid)
                        el.clear()
            log(f"  {p.name if hasattr(p, 'name') else p}: {len(self.channels)} channels, {n_prog} programmes")
        for c in self.channels.values():
            if not c.names:
                c.names = [c.id]
            self._sort(c)
        self._build_indexes()

    @staticmethod
    def _sort(c: Chan):
        if len(c.starts) > 1 and any(c.starts[i] > c.starts[i + 1] for i in range(len(c.starts) - 1)):
            z = sorted(zip(c.starts, c.stops, c.hashes))
            c.starts = array("i", (a for a, _, _ in z))
            c.stops = array("i", (b for _, b, _ in z))
            c.hashes = array("I", (h for _, _, h in z))

    # --------------------------------------------------------------- indexes
    def reindex(self):
        for name in ("by_id_lower", "by_norm", "by_compact", "by_core", "by_call", "fuzzy_map", "by_team",
                     "weak_norm", "weak_compact"):
            setattr(self, name, collections.defaultdict(list if name in ("by_id_lower", "by_team") else set))
        self.fuzzy_keys = []
        for c in self.channels.values():
            c.callsigns, c.clean_names, c.excluded = set(), [], ""
        self._build_indexes()

    def _build_indexes(self):
        pc = collections.Counter()
        for c in self.channels.values():
            for n in c.names:
                m = re.match(r"^\s*([A-Za-z0-9+]{1,12})\s*(?:-|:|\|)\s+", strip_decor(n))
                if m:
                    pc[m.group(1).upper()] += 1
        self.prefixes = {k for k, v in pc.items() if v >= 20} | {"US", "USA", "UK", "CA"}

        for c in self.channels.values():
            if c.suffix in self.exclude_suffixes or c.id.lower().startswith("dummy-"):
                c.excluded = f"source .{c.suffix}"
            low = c.id.lower()
            self.by_id_lower[low].append(c.id)
            self.by_id_lower[low.split("@", 1)[0]].append(c.id)
            names = []
            for n in c.names:
                n2 = re.sub(r"\.(us\d?|us_locals\d*|[a-z]{2})$", "", n.strip(), flags=re.I) if n.strip() == c.id else n
                n2 = re.sub(r"^\d{1,5}\s+(?=\D)", "", n2)          # "206 ESPN" (lineup channel number)
                names.append(strip_prefix(n2, self.prefixes))
            idbase = re.sub(r"\.[A-Za-z0-9_]{1,12}$", "", c.id)
            if "." in idbase or " " in idbase:
                names.append(idbase.replace(".", " "))
            c.clean_names = [n for n in dict.fromkeys(names) if n]
            # call signs
            cs = callsign_from_id(c.id)
            if cs:
                c.callsigns.add(cs)
            for n in c.names:
                x = callsign_from_name(n, strict=False)
                if x:
                    c.callsigns.add(x)
                toks = tokens(n)
                if any(t in NETWORK_WORDS for t in toks):
                    for t in re.findall(r"\b([KW][A-Z]{2,3})\b", strip_decor(n)):
                        if t not in NOT_CALLS:
                            c.callsigns.add((t, 1))
                for t in re.findall(r"(?<![A-Za-z])([KW][A-Z]{2,3})\s*\d{1,2}(?!\d)", strip_decor(n)):
                    if t not in NOT_CALLS and not re.search(rf"{t}\s*\d{{1,2}}\s*(?:[-.]\s*\d|plus)", n, re.I):
                        c.callsigns.add((t, 1))      # "WGN 9 Chicago", "WSVN7"
            subs = {cs for cs in c.callsigns if cs[1] > 1}
            for call, sub in subs:          # "ABC WALB WALB-DT2": a sub-channel, not the main station
                c.callsigns.discard((call, 1))
            if c.excluded:
                continue
            for n in c.names:
                tm = TEAM_NAME_RE.match(strip_decor(n))
                if tm:
                    self.by_team[tm.group(1).upper()].append((c.id, frozenset(tokens(tm.group(2)))))
                    break
            for cs in c.callsigns:
                self.by_call[cs].add(c.id)
            idk = re.sub(r"[^a-z0-9]", "", idbase.lower())
            if idk:
                self.by_compact[idk].add(c.id)
            primary = None
            for i, n in enumerate(c.clean_names):
                nk = norm_key(n)
                if not nk:
                    continue
                if primary is None:
                    primary = nk
                    ptoks = set(nk.split()) - GENERIC_TOKENS
                    pcomp = nk.replace(" ", "")
                ncomp = nk.replace(" ", "")
                consistent = (nk == primary or (set(nk.split()) - GENERIC_TOKENS) & ptoks
                              or _contains(pcomp, ncomp) or _contains(idk, ncomp))
                if not consistent:   # e.g. "Discovery Channel US" also listing "Cook's Country Channel"
                    self.weak_norm[nk].add(c.id)
                    self.weak_compact[nk.replace(" ", "")].add(c.id)
                    continue
                self.by_norm[nk].add(c.id)
                self.by_compact[nk.replace(" ", "")].add(c.id)
                ck = core_key(n)
                if ck:
                    self.by_core[ck].add(c.id)
                if nk not in self.fuzzy_map:
                    self.fuzzy_keys.append(nk)
                self.fuzzy_map[nk].add(c.id)
