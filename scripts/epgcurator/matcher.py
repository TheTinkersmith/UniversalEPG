"""Parent grouping, candidate generation, schedule-consensus validation and decisions."""
from __future__ import annotations

import collections
import re
from dataclasses import dataclass, field

import numpy as np

from .epgindex import EPGIndex, Chan
from .normalize import GENERIC_TOKENS, compact_key, core_key, norm_key, split_feed, split_timeshift, strip_prefix

try:
    from rapidfuzz import fuzz, process
except ImportError:  # pragma: no cover
    fuzz = process = None

SLOT = 30  # minutes per grid slot
NETS = {"abc", "nbc", "cbs", "fox", "cw", "pbs", "my", "ion", "univision", "unimas", "telemundo", "metv", "comet",
        "bounce", "antenna", "cozi", "independent", "estrella", "azteca", "grit", "laff", "charge", "heroes", "court",
        "start", "story", "decades", "rewind", "dabl", "mynetwork"}
REGION_COUNTRIES = {
    "uk": {"uk", "ie"}, "en": set(), "alb": {"al", "xk"}, "al": {"al", "xk"}, "exyu": {"rs", "hr", "ba", "si", "me", "mk"},
    "ar": {"ae", "qa", "sa", "eg", "kw", "bh", "om", "jo", "lb", "ma", "dz", "tn", "iq", "ar"},
    "lat": {"mx", "ar", "co", "cl", "pe", "ve", "ec", "uy", "py", "bo", "cr", "pa", "gt", "hn", "sv", "ni", "do", "pr"},
    "swe": {"se"}, "den": {"dk"}, "nor": {"no"}, "fin": {"fi"}, "ger": {"de", "at", "ch"}, "ita": {"it"}, "fra": {"fr"},
    "esp": {"es"}, "por": {"pt"}, "pol": {"pl"}, "rom": {"ro"}, "bul": {"bg"}, "rus": {"ru"}, "tur": {"tr"}, "ind": {"in"},
    "pak": {"pk"}, "ca": {"ca"}, "de": {"de", "at"}, "ch": {"ch"}, "at": {"at", "de"},
}
NET_CANON = {"mytv": "my", "mynetwork": "my", "mnt": "my", "ind": "independent", "me": "metv", "cwplus": "cw"}

W_ID, W_ID_BASE, W_CALL, W_NAME, W_COMPACT, W_IDNAME, W_CORE = 3.0, 2.5, 5.0, 4.0, 3.5, 2.5, 2.5


@dataclass
class Parent:
    key: str
    scope: str
    kind: str
    children: list = field(default_factory=list)
    names: list = field(default_factory=list)
    ids: list = field(default_factory=list)
    callsign: tuple | None = None
    network: str = ""
    shift: int = 0
    feed: str = ""
    region: str = ""
    # result
    status: str = "unresolved"   # resolved | auto | unresolved | user | skipped
    epg_id: str = ""
    epg_shift: int = 0
    confidence: str = ""
    reasons: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    candidates: list = field(default_factory=list)   # dicts for the report
    blocks: dict | None = None                         # decisions.yml {blocks: {title, desc}}: generic 3-hour listings
    user_backups: list = field(default_factory=list)   # decisions.yml {id, backups: [...]}


def build_parents(entries) -> dict[str, Parent]:
    parents: dict[str, Parent] = {}
    for e in entries:
        if e.scope == "ignore" or e.kind == "separator":
            continue
        p = parents.get(e.key)
        if p is None:
            p = parents[e.key] = Parent(key=e.key, scope=e.scope, kind=e.kind, callsign=e.callsign,
                                        shift=e.shift, feed=e.feed, region=e.region, network=e.network)
        if e.scope == "us":
            p.scope = "us"
        p.children.append(e)
        if e.clean and e.clean not in p.names:
            p.names.append(e.clean)
        if e.tvg_id and e.tvg_id not in p.ids:
            p.ids.append(e.tvg_id)
    return parents


def family(cid: str) -> str:
    """Source family of an EPG id: suffix + id shape (feeds from one family share their time-zone errors)."""
    from .epgindex import id_suffix
    base = re.sub(r"\.[A-Za-z0-9_]{1,12}$", "", cid)
    if cid.isdigit():
        shape = "num"
    elif " " in cid:
        shape = "space"
    elif "." in base:
        shape = "dotted"
    elif base.islower():
        shape = "lower"
    elif base.isupper():
        shape = "upper"
    else:
        shape = "mixed"
    return f"{id_suffix(cid) or '-'}/{shape}"


class Matcher:
    def __init__(self, idx: EPGIndex, cfg: dict, now_min: int):
        self.idx = idx
        self.cfg = cfg
        self.w0 = (now_min - int(cfg.get("keep_past_hours", 6) * 60)) // SLOT * SLOT
        self.now_slot = (now_min - self.w0) // SLOT
        days = float(cfg.get("max_days", 7) or 7)
        self.n = int((now_min + days * 1440 - self.w0) // SLOT)
        self.mid = np.arange(self.n, dtype=np.int64) * SLOT + self.w0 + SLOT // 2
        self._grid: dict[str, np.ndarray] = {}
        self._qual: dict[str, dict] = {}
        self._agree: dict[tuple, tuple] = {}
        self.fuzzy_accept = float(cfg.get("fuzzy_accept", 88))
        self.max_offset_h = int(cfg.get("max_offset_hours", 12))
        self.aliases = [(re.compile(a), b) for a, b in (cfg.get("_aliases") or [])]
        self.family_rel: dict[str, float] = {}      # learned after a first pass (see learn_families)
        self.family_off: dict[str, int] = {}
        self.postings = collections.defaultdict(set)
        for k in idx.fuzzy_keys:
            for t in set(k.split()) - GENERIC_TOKENS:
                self.postings[t].add(k)

    # ------------------------------------------------------------ schedules
    def grid(self, cid: str) -> np.ndarray:
        g = self._grid.get(cid)
        if g is None:
            c = self.idx.channels[cid]
            g = np.zeros(self.n, dtype=np.uint32)
            if c.starts:
                st = np.frombuffer(c.starts, dtype=np.int32).astype(np.int64)
                sp = np.frombuffer(c.stops, dtype=np.int32).astype(np.int64)
                hs = np.frombuffer(c.hashes, dtype=np.uint32)
                i = np.searchsorted(st, self.mid, side="right") - 1
                ok = (i >= 0)
                ii = np.where(ok, i, 0)
                ok &= sp[ii] > self.mid
                g = np.where(ok, hs[ii], 0).astype(np.uint32)
            self._grid[cid] = g
        return g

    def quality(self, cid: str) -> dict:
        q = self._qual.get(cid)
        if q is None:
            c = self.idx.channels[cid]
            g = self.grid(cid)
            fut = g[self.now_slot:]
            filled = int(np.count_nonzero(fut))
            cov = filled / max(1, len(fut))
            nz = g[g != 0]
            distinct = len(np.unique(nz)) if len(nz) else 0
            desc = c.n_desc / max(1, len(c.starts))
            factor = {"pluto": 0.85, "": 0.95}.get(c.suffix, 1.0)
            score = cov * (0.6 + 0.4 * desc) * min(1.0, distinct / 8) * factor
            dummy = distinct <= 2 and filled > 0
            if dummy:
                score *= 0.1
            q = {"coverage": cov, "distinct": distinct, "desc": desc, "score": score, "dummy": dummy,
                 "empty": filled == 0}
            self._qual[cid] = q
        return q

    def agreement(self, a: str, b: str) -> tuple[int, float, float, int]:
        """(best offset hours applied to b, best agreement, agreement at 0, overlap slots)."""
        k = (a, b)
        if k in self._agree:
            return self._agree[k]
        ga, gb = self.grid(a), self.grid(b)
        best = (0, 0.0, 0.0, 0)
        at0 = 0.0
        for off_h in range(-self.max_offset_h, self.max_offset_h + 1):
            o = off_h * 60 // SLOT
            if o >= 0:
                x, y = ga[o:], gb[: self.n - o]
            else:
                x, y = ga[: self.n + o], gb[-o:]
            m = (x != 0) & (y != 0)
            ov = int(m.sum())
            if ov < 16:
                continue
            ag = float((x[m] == y[m]).sum()) / ov
            if off_h == 0:
                at0 = ag
            if ag > best[1] + 1e-9 or (abs(ag - best[1]) < 1e-9 and abs(off_h) < abs(best[0])):
                best = (off_h, ag, 0.0, ov)
        res = (best[0], best[1], at0, best[3])
        self._agree[k] = res
        self._agree[(b, a)] = (-res[0], res[1], res[2], res[3])
        return res

    # ------------------------------------------------------------ candidates
    def _allowed(self, c: Chan, p: Parent) -> bool:
        if c.excluded:
            return False
        if p.scope == "us":
            return c.country in ("us", "")
        return True

    def _networks(self, cid: str) -> set:
        c = self.idx.channels[cid]
        toks = set()
        for n in c.names + [c.id]:
            toks |= set(norm_key(re.sub(r"([a-z])([A-Z])", r"\1 \2", n)).split())
            low = re.sub(r"[^a-z]", "", n.lower())
            for w in ("metv", "mynetwork", "unimas", "telemundo", "univision", "comet", "bounce", "antenna", "cozi"):
                if w in low:
                    toks.add(w)
        nets = {NET_CANON.get(t, t) for t in toks if t in NET_CANON or t in NETS}
        return nets

    def _names_related(self, p: Parent, cid: str) -> bool:
        """Does an EPG channel's name share a meaningful word with the playlist channel?"""
        c = self.idx.channels[cid]
        pt = {t for n in p.names for t in norm_key(split_timeshift(n)[0]).split()} - GENERIC_TOKENS
        pc = {norm_key(n).replace(" ", "") for n in p.names}
        if p.callsign:
            pt.add(p.callsign[0].lower())
        for n in c.clean_names + [c.id]:
            nt = set(norm_key(n).split())
            nc = norm_key(n).replace(" ", "")
            if pt & nt or any(x and (x in nc or nc in x) for x in pc if len(nc) >= 3):
                return True
        return False

    def candidates(self, p: Parent) -> dict[str, list]:
        idx = self.idx
        ev: dict[str, list] = collections.defaultdict(list)

        def add(ids, kind, w):
            for cid in ids:
                c = idx.channels.get(cid)
                if c is None or not self._allowed(c, p):
                    continue
                k2, w2 = kind, w
                if kind.startswith("tvg-id") and (p.kind == "local" or not self._names_related(p, cid)):
                    k2, w2 = kind + " (EPG name unrelated)", 1.0
                if p.kind == "local" and p.network:
                    nets = self._networks(cid)
                    if nets and p.network not in nets:
                        k2, w2 = k2 + f" (EPG says {'/'.join(sorted(nets))})", min(w2, 2.0)
                ev[cid].append((k2, w2))

        def add_weak(ids, kind):
            add([c for c in ids if c not in ev], kind + " (secondary EPG name)", 1.5)

        strict = p.kind in ("loop", "numbered")
        if p.scope == "intl_sport" and p.region:
            self._country_filter = REGION_COUNTRIES.get(p.region, {p.region})
        else:
            self._country_filter = None
        if p.kind == "team":
            _, lg, team = p.key.split(":", 2)
            want = set(team.split())
            for cid, toks in idx.by_team.get(lg, ()):
                if want and want <= toks:
                    add([cid], f"{lg} team '{team}'", W_NAME)
            return ev
        for tid in p.ids:
            low = tid.lower()
            add(idx.by_id_lower.get(low, []), "tvg-id", W_ID)
            base = low.split("@", 1)[0]
            if base != low:
                add(idx.by_id_lower.get(base, []), "tvg-id base", W_ID_BASE)
            idname = re.sub(r"[^a-z0-9]", "", re.sub(r"\.[a-z0-9_]{1,12}$", "", base))
            if idname and not strict:
                add(idx.by_compact.get(idname, []), "tvg-id name", W_IDNAME)

        if p.callsign:
            label = f"call sign {p.callsign[0]}" + (f"-{p.callsign[1]}" if p.callsign[1] > 1 else "")
            add(idx.by_call.get(p.callsign, []), label, W_CALL)
            if p.network:   # e.g. "METV (KMBC)": the network says which sub-channel
                for sub in range(1, 10):
                    ids = [c for c in idx.by_call.get((p.callsign[0], sub), ()) if p.network in self._networks(c)]
                    add([c for c in ids if c not in ev], f"call sign {p.callsign[0]} + {p.network}", W_CALL)
            if p.kind == "local":
                return ev   # locals are matched on call sign only

        for raw in p.names:
            base, _ts = split_timeshift(raw)
            nk = norm_key(base)
            variants = [(nk, 0, "")]
            seen_alias = {nk}
            frontier = [nk]
            for _ in range(3):
                nxt = []
                for cur in frontier:
                    for rx, rep in self.aliases:
                        ak = re.sub(r"\s+", " ", rx.sub(rep, cur)).strip()
                        if ak and ak not in seen_alias:
                            seen_alias.add(ak)
                            nxt.append(ak)
                            add(idx.by_norm.get(ak, ()), f"alias '{ak}'", W_NAME * 0.9)
                            add(idx.by_compact.get(ak.replace(" ", ""), ()), f"alias '{ak}'", W_COMPACT * 0.9)
                frontier = nxt
            b2, fs, feed = split_feed(nk)
            if feed:
                variants.append((b2, fs, feed))
            for key, vshift, vfeed in variants:
                tag = f" (without '{vfeed}', +{vshift}h)" if vfeed and vshift else (f" (without '{vfeed}')" if vfeed else "")
                pen = 0.7 if vfeed else 1.0
                add([c for c in idx.by_norm.get(key, ())], "name" + tag, W_NAME * pen)
                add([c for c in idx.by_compact.get(key.replace(" ", ""), ())], "name compact" + tag, W_COMPACT * pen)
                add_weak(idx.weak_norm.get(key, ()), "name" + tag)
                add_weak(idx.weak_compact.get(key.replace(" ", ""), ()), "name compact" + tag)
                if strict:
                    continue
                ck = "".join(t for t in key.split() if t not in {"the", "channel", "network", "tv", "television", "us", "usa", "america", "american", "and"})
                if ck and len(ck) >= 3:
                    add([c for c in idx.by_core.get(ck, ())], "core name" + tag, W_CORE * pen)
                toks = set(key.split()) - GENERIC_TOKENS
                if toks and (len(key.split()) >= 2 or len(key) >= 5) and p.kind != "local":
                    keys = set.intersection(*(self.postings.get(t, set()) for t in toks))
                    for k2 in keys:
                        kt = k2.split()
                        if k2 != key and set(key.split()) <= set(kt) and len(kt) <= len(key.split()) + 2 \
                                and re.findall(r"\d+", k2) == re.findall(r"\d+", key):
                            add(idx.fuzzy_map[k2], f"name subset of '{k2}'" + tag, 2.0 * pen)
                if process and key and p.kind != "local":
                    for cand, score, _ in process.extract(key, idx.fuzzy_keys, scorer=fuzz.token_sort_ratio,
                                                          limit=6, score_cutoff=self.fuzzy_accept):
                        if re.findall(r"\d+", cand) != re.findall(r"\d+", key):
                            continue
                        ka, kb = set(key.split()) - GENERIC_TOKENS, set(cand.split()) - GENERIC_TOKENS
                        if not (ka & kb):
                            continue
                        w = (score - 80) / 20 * 3.0 * pen
                        add(idx.fuzzy_map[cand], f"fuzzy {score:.0f} '{cand}'" + tag, w)
        cf = getattr(self, "_country_filter", None)
        if cf:
            same = {cid for cid in ev if idx.channels[cid].country in cf}
            known_other = {cid for cid in ev if idx.channels[cid].country and idx.channels[cid].country not in cf}
            if same:
                ev = {cid: l for cid, l in ev.items() if cid not in known_other}
            else:   # another country's feed of a sports channel usually carries different events
                ev = {cid: l for cid, l in ev.items() if cid not in known_other or any(k == "tvg-id" for k, _ in l)}
        return ev

    def learn_families(self, parents):
        """How often each source family agrees with the consensus time base (from a first pass)."""
        st = collections.defaultdict(collections.Counter)
        for p in parents:
            cs = [c for c in p.candidates if c["offset"] != ""]
            if len(cs) < 3:
                continue
            for c in cs:
                st[family(c["id"])]["ok" if c["offset"] == 0 else c["offset"]] += 1
        for fam, cn in st.items():
            n = sum(cn.values())
            if n >= 30:
                self.family_rel[fam] = cn["ok"] / n
                off = [(k, v) for k, v in cn.items() if k != "ok"]
                if off:
                    self.family_off[fam] = max(off, key=lambda x: x[1])[0]
        return st

    def rel(self, cid: str) -> float:
        return self.family_rel.get(family(cid), 0.9)

    # ------------------------------------------------------------ decision
    def decide(self, p: Parent, decisions: dict):
        user = decisions.get(p.key)
        if isinstance(user, dict) and user.get("blocks"):
            b = user["blocks"]
            p.status, p.confidence, p.reasons = "blocks", "user", ["decisions.yml: 3-hour blocks"]
            title = b.get("title") or (p.names[0] if p.names else p.key)
            p.blocks = {"title": str(title), "desc": str(b.get("desc") or "")}
            return
        if user is not None:
            if user in (None, "", "none", "skip") or (isinstance(user, dict) and user.get("id") in (None, "", "none")):
                p.status, p.reasons = "skipped", ["decisions.yml: skip"]
                return
            uid = user["id"] if isinstance(user, dict) else str(user)
            backups = [str(b) for b in (user.get("backups") or [])] if isinstance(user, dict) else []
            if uid not in self.idx.channels and backups:
                # a feed can be missing from one Universal EPG build; keep the chosen IDs in order -
                # the guide build uses the first one that has listings at that time
                p.status, p.epg_id, p.confidence = "user", uid, "user"
                p.epg_shift = int(user.get("shift", 0))
                p.user_backups = backups
                p.reasons = ["decisions.yml (primary listing missing from this Universal EPG build)"]
                return
            if uid in self.idx.channels:
                p.status, p.epg_id, p.confidence = "user", uid, "user"
                p.epg_shift = int(user.get("shift", 0)) if isinstance(user, dict) else p.shift
                p.reasons = ["decisions.yml"]
                if isinstance(user, dict):
                    p.user_backups = backups
                return
            p.reasons.append(f"decisions.yml id '{uid}' not in EPG - matched automatically")

        if p.kind == "event":
            return
        ev = self.candidates(p)
        if not ev:
            p.status = "no-epg" if p.kind in ("loop", "numbered") else "unresolved"
            p.reasons.append("no candidate in EPG")
            return

        if p.kind == "local" and p.network:
            same = {cid for cid in ev if p.network in self._networks(cid)}
            other = {cid for cid in ev if self._networks(cid) and p.network not in self._networks(cid)}
            if same:
                main = p.network in {"abc", "nbc", "cbs", "fox", "pbs", "cw", "my", "ion", "univision", "unimas",
                                     "telemundo", "independent", "estrella", "azteca"}
                on_sub = any(any(k.startswith("call sign") and "+" in k for k, _ in ev[c]) and
                             not any(k == f"call sign {p.callsign[0]}" for k, _ in ev[c]) for c in same)
                # unlabeled feeds are the main station: keep them only when the network is on the main channel
                ev = {cid: l for cid, l in ev.items()
                      if cid in same or (main and not on_sub and not self._networks(cid))}
            elif other:
                p.status = "unresolved"
                nets = sorted({n for c in other for n in self._networks(c)})
                p.reasons.append(f"EPG lists {p.callsign[0]}" + (f"-DT{p.callsign[1]}" if p.callsign[1] > 1 else "")
                                 + f" as {'/'.join(nets)}; playlist says {p.network}")
                p.candidates = [{"id": cid, "name": self.idx.channels[cid].names[0], "evidence": [k for k, _ in ev[cid]][:2],
                                 "weight": 0, "quality": 0, "group": "-", "offset": "", "dummy": False} for cid in list(other)[:5]]
                return
        if p.kind == "local" and not any(k.startswith("call sign") and w >= 4 for l in ev.values() for k, w in l):
            p.status = "unresolved"
            p.reasons.append("no EPG channel with this call sign" + (f" and network {p.network}" if p.network else ""))
            p.candidates = [{"id": cid, "name": self.idx.channels[cid].names[0], "evidence": [k for k, _ in l][:2],
                             "weight": max(w for _, w in l), "quality": 0, "group": "-", "offset": "", "dummy": False}
                            for cid, l in list(ev.items())[:5]]
            return
        # evidence weight per candidate (max + half of the rest), feed shift implied by evidence tag
        cands = []
        for cid, lst in ev.items():
            ws = sorted((w for _, w in lst), reverse=True)
            raw = ws[0] + 0.5 * sum(ws[1:3])
            weight = raw * min(1.0, max(0.25, self.rel(cid) / 0.9))
            q = self.quality(cid)
            fshift = 0
            if p.feed == "west":
                cn = " ".join(norm_key(n) for n in self.idx.channels[cid].clean_names + [cid])
                if not re.search(r"\b(?:west|pacific)\b", cn) and "west" not in cid.lower() and "pacific" not in cid.lower():
                    fshift = 3
            cands.append({"id": cid, "weight": weight, "raw": raw, "evidence": [k for k, _ in lst], "q": q, "fshift": fshift})
        usable = [c for c in cands if not c["q"]["empty"] and not c["q"]["dummy"]]
        dropped = [c for c in cands if c not in usable]
        if not usable:
            generic = [c for c in cands if not c["q"]["empty"]]
            if generic:
                best = max(generic, key=lambda c: (c["weight"], c["q"]["coverage"]))
                p.epg_id, p.epg_shift, p.confidence = best["id"], p.shift + best["fshift"], "low"
                p.status = "resolved"
                p.reasons.append("generic schedule (same title all day)")
                p.candidates = self._describe(cands, {}, {})
                return
            p.status = "unresolved"
            p.reasons.append("only empty/placeholder schedules: " + ", ".join(c["id"] for c in cands[:5]))
            p.candidates = self._describe(cands, {}, {})
            return
        usable.sort(key=lambda c: (c["weight"], c["q"]["score"]), reverse=True)
        usable = usable[:14]

        # ---- consensus clustering on schedules
        ids = [c["id"] for c in usable]
        parent = {i: i for i in ids}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        rel = {}  # (a,b) -> offset
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                off, ag, at0, ov = self.agreement(a, b)
                if ag >= 0.55:
                    rel[(a, b)] = off
                    parent[find(a)] = find(b)
        comps = collections.defaultdict(list)
        for c in usable:
            comps[find(c["id"])].append(c)

        # offsets within a component relative to its strongest member
        comp_list = []
        for root, members in comps.items():
            members.sort(key=lambda c: (c["weight"], c["q"]["score"]), reverse=True)
            ref = members[0]["id"]
            offs = {ref: 0}
            frontier = [ref]
            while frontier:
                a = frontier.pop()
                for m in members:
                    b = m["id"]
                    if b in offs:
                        continue
                    if (a, b) in rel or (b, a) in rel:
                        off, ag, _, _ = self.agreement(a, b)
                        offs[b] = offs[a] + off  # schedule of b must be shifted by off to align with a
                        frontier.append(b)
            # majority offset (weighted) defines "correct" time base
            tally = collections.Counter()
            for m in members:   # low-coverage feeds count for less when deciding the correct time base
                tally[offs.get(m["id"], 0)] += m["weight"] * (0.3 + m["q"]["score"])
            maj = tally.most_common(1)[0][0]
            for m in members:
                m["offset"] = offs.get(m["id"], 0) - maj
            score = (max(m["weight"] for m in members) + 0.25 * min(3, len(members) - 1)
                     + 0.5 * max(m["q"]["score"] for m in members))
            comp_list.append((score, members))
        comp_list.sort(key=lambda x: x[0], reverse=True)

        def strong_of(ms):
            return max(m["weight"] for m in ms)

        top_score, top = comp_list[0]
        def west_named(cid):
            cn = " ".join(norm_key(n) for n in self.idx.channels[cid].clean_names) + " " + cid.lower()
            return bool(re.search(r"\b(?:west|pacific)\b|west|pacific", cn))

        def explained(m):
            """Offset explained by an east/west feed label rather than a time-zone error."""
            return m["offset"] == -3 and west_named(m["id"])

        if p.feed == "west":
            aligned = []
            for m in top:
                if m["offset"] == -3 and west_named(m["id"]):
                    m["fshift"] = 0
                    aligned.append(m)
                elif m["offset"] == 0 and not west_named(m["id"]):
                    m["fshift"] = 3
                    aligned.append(m)
        else:
            aligned = [m for m in top if m["offset"] == 0]
        if not aligned:
            aligned = [m for m in top if m["offset"] == 0] or top
        best = max(aligned, key=lambda m: (m["fshift"] == 0, m["q"]["score"] * min(1.0, self.rel(m["id"]) / 0.9), m["weight"]))
        p.epg_id = best["id"]
        p.epg_shift = p.shift + best["fshift"]
        comp_of = {m["id"]: n for n, (_, ms) in enumerate(comp_list) for m in ms}

        # ---- confidence and pin reasons
        strong = max(m["raw"] for m in top)
        corroborated = len(top) >= 2
        reasons, notes = [], []
        if len(comp_list) > 1:
            s2, second = comp_list[1]
            w2 = max(m["weight"] for m in second)
            same_name = {norm_key(n).replace(" ", "") for n in self.idx.channels[best["id"]].clean_names}
            sec_names = {norm_key(n).replace(" ", "") for m in second for n in self.idx.channels[m["id"]].clean_names}
            if (w2 >= strong_of(top) - 0.5) and not (same_name & sec_names) and p.kind != "local":
                reasons.append(f"candidates disagree: chose group of {len(top)} (score {top_score:.1f}) over group of "
                               f"{len(second)} (score {s2:.1f}) - e.g. {second[0]['id']} ({self.idx.channels[second[0]['id']].names[0]})")
            else:
                notes.append(f"weaker disagreeing candidates ignored: {', '.join(m['id'] for m in second[:3])}")
        off_rej = [m for m in top if m["offset"] != 0 and m not in aligned and not explained(m)]
        if off_rej:
            txt = "time-offset feeds rejected: " + ", ".join(f"{m['id']} ({m['offset']:+d}h)" for m in off_rej[:4])
            notes.append(txt)
        ev_best = best["evidence"]
        if all(e.startswith(("fuzzy", "core", "name subset", "alias")) for e in ev_best):
            reasons.append("approximate name only: " + "; ".join(ev_best[:2]))
        if best["fshift"] and not any(west_named(m["id"]) for m in top):
            reasons.append(f"no west-feed listing in the EPG: east schedule used +{best['fshift']}h")
        elif best["fshift"]:
            notes.append(f"east schedule +{best['fshift']}h (agrees with the west listing)")
        if p.kind == "local" and not any(e.startswith("call sign") for e in ev_best):
            reasons.append("local matched without call-sign evidence")
        if p.ids and not any(e.startswith("tvg-id") for m in top for e in m["evidence"]):
            idc = [c for c in cands if any(e.startswith("tvg-id") for e in c["evidence"])]
            if idc:
                reasons.append(f"tvg-id mismatch: playlist tvg-id points to {idc[0]['id']} "
                               f"({self.idx.channels[idc[0]['id']].names[0]}); channel name used instead")

        if self.rel(best["id"]) < 0.6 and not corroborated:
            fam = family(best["id"])
            reasons.append(f"only source is from an unreliable feed family ({fam}: {self.rel(best['id']):.0%} agree, "
                           f"usually {self.family_off.get(fam, 0):+d}h off)")
        if strong < 2 and not corroborated:
            p.status, p.epg_id, p.epg_shift = "unresolved", "", 0
            p.reasons = ["only weak evidence (secondary EPG names / unrelated ids)"]
            p.candidates = self._describe(usable + dropped, comp_of, {m["id"]: m.get("offset", 0) for m in usable})
            return
        if strong >= 4 and corroborated:
            p.confidence = "high"
        elif strong >= 3 or corroborated:
            p.confidence = "medium"
        else:
            p.confidence = "low"
        if p.confidence == "low" and not reasons:
            reasons.append("single weak candidate: " + "; ".join(ev_best[:2]))
        p.status = "auto" if reasons else "resolved"
        p.reasons.extend(reasons)
        p.notes = notes
        p.candidates = self._describe(usable + dropped, comp_of, {m["id"]: m.get("offset", 0) for m in usable})

    def _describe(self, cands, comp_of, offs):
        out = []
        for c in sorted(cands, key=lambda c: (comp_of.get(c["id"], 99), -c["weight"]))[:10]:
            ch = self.idx.channels[c["id"]]
            out.append({"id": c["id"], "name": ch.names[0], "evidence": c["evidence"][:3], "weight": round(c["weight"], 2),
                        "quality": round(c["q"]["score"], 2), "group": comp_of.get(c["id"], "-"),
                        "offset": offs.get(c["id"], ""), "dummy": c["q"]["dummy"] or c["q"]["empty"]})
        return out
