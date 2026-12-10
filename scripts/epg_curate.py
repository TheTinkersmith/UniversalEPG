#!/usr/bin/env python3
"""
epg_curate.py - build a playlist-specific XMLTV guide from one or more universal EPGs.

The playlist is only read, never modified. For every playlist in config/playlists.yml:
  * live channels are classified (US / US sports -> full matching, international sports -> automatic,
    everything else ignored); movies and series are skipped
  * duplicate entries ("children") are grouped under one "parent" channel
  * each parent is matched to the EPG: call sign, tvg-id, names, fuzzy names; all candidates are then
    cross-checked by comparing their schedules, so mislabeled and wrongly time-zoned feeds are rejected
  * event channels ("ESPN+ 066 : A @ B NOV 30 - 7:00 PM ET") get a guide built from the event in the name
  * every child gets its own guide entry under the identifier the player uses (tvg-id, else tvg-name)
Outputs: epg/<name>.xml.gz and reports/<name>/ (review.md, matches.csv, decisions-auto.yml)

Usage: python scripts/epg_curate.py [--config config/playlists.yml] [--only NAME]
"""
from __future__ import annotations

import argparse
import collections
import csv
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from epgcurator.epgindex import EPGIndex, ts_minutes  # noqa: E402
from epgcurator.events import event_programmes  # noqa: E402
from epgcurator.matcher import Matcher, build_parents  # noqa: E402
from epgcurator.normalize import callsign_from_id, compact_key  # noqa: E402
from epgcurator.playlist import classify, iter_live_entries, learn_prefixes  # noqa: E402
from epgcurator.writer import Output, stream_programmes  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
T0 = time.time()


def log(msg):
    print(f"[{time.time() - T0:6.1f}s] {msg}", flush=True)


def expand(value: str) -> str:
    """Replace ${NAME} with the environment variable NAME (GitHub secrets are passed this way)."""
    def sub(m):
        v = os.environ.get(m.group(1))
        if v is None:
            raise ValueError(f"environment variable {m.group(1)} is not set (add it as a GitHub secret and to the workflow env)")
        return v
    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", sub, value)


def fetch(source: str, work: Path) -> Path:
    shown = source
    source = expand(source)
    if re.match(r"^https?://", source, re.I):
        dest = work / f"{len(list(work.iterdir()))}_download"
        log(f"downloading {shown}")      # the unexpanded form, so secrets never reach the log
        req = urllib.request.Request(source, headers={"User-Agent": "Mozilla/5.0 (epg-curator)"})
        with urllib.request.urlopen(req, timeout=600) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f)
        return dest
    p = Path(source) if os.path.isabs(source) else ROOT / source
    if not p.exists():
        sys.exit(f"source not found: {source}")
    return p


def restore_previous(name, settings, out_dir, gz):
    """Keep serving the last published guide when a playlist fails (Pages rebuilds the site from scratch)."""
    base = settings.get("fallback_url")
    if not base:
        return
    fname = f"{name}.xml{'.gz' if gz else ''}"
    try:
        req = urllib.request.Request(f"{base.rstrip('/')}/{fname}", headers={"User-Agent": "Mozilla/5.0 (epg-curator)"})
        out_dir.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(req, timeout=300) as r, open(out_dir / fname, "wb") as f:
            shutil.copyfileobj(r, f)
        log(f"[{name}] previous guide restored from {base}")
    except Exception as exc:
        log(f"[{name}] no previous guide restored: {exc}")


def load_yaml(path) -> dict:
    p = Path(path) if os.path.isabs(str(path)) else ROOT / path
    if not p.exists():
        return {}
    return yaml.safe_load(p.read_text(encoding="utf-8")) or {}


# ---------------------------------------------------------------- id collisions

WEST_RE = re.compile(r"\b(west|pacific)\b", re.I)


def west_feeds(parents, idx, cfg):
    """West/Pacific feeds of US cable and premium networks. A West feed gets its own guide entry: the real
    West/Pacific listing when one is matched, otherwise the East channel's listings shifted 3 hours later.
    When the playlist gives West the same tvg-id as another channel, the West entry is published under the
    channel's own name instead (one schedule per identifier)."""
    skip_groups = {g.upper() for g in cfg.get("west_shift_skip_groups", [])}
    no_shift = set(cfg.get("west_no_shift", []))
    owners = collections.defaultdict(set)
    for p in parents.values():
        for e in p.children:
            if e.tvg_id:
                owners[e.tvg_id].add(p.key)
    done = []
    for p in list(parents.values()):
        if p.kind not in ("linear", "loop") or p.scope != "us" or not WEST_RE.search(p.key) or p.key in no_shift:
            continue
        if any(e.group.strip().upper() in skip_groups for e in p.children):
            continue
        east = None
        for k in (WEST_RE.sub("east", p.key), WEST_RE.sub("", p.key)):
            k = re.sub(r"\s+", " ", k).strip()
            q = parents.get(k)
            if q is not None and q is not p and q.epg_id and q.status not in ("unresolved", "skipped") and not q.epg_shift:
                east = q
                break
        if east is None:
            continue
        def core(t):
            t = WEST_RE.sub(" ", t.lower().replace("&", " and "))
            t = re.sub(r"\b(us|usa|hd|fhd|uhd|sd|4k|tv|channel|network|east|feed|the)\b|\.us\d*$|^(name|us)\W", " ", t)
            return re.sub(r"[^a-z0-9]", "", t)
        ch = idx.channels.get(p.epg_id) if p.epg_id and p.status not in ("unresolved", "skipped") else None
        own = bool(ch) and bool(ch.names) and bool(WEST_RE.search(ch.names[0])) \
            and core(ch.names[0]) == core(p.key.split(":", 1)[-1])      # the listing's own name, not an alias
        if not own:
            p.epg_id, p.epg_shift, p.status, p.confidence = east.epg_id, 3, "user", "user"
            p.user_backups = [b for b in backup_ids(east, east.epg_id) if b != east.epg_id]
            p.reasons = [f"West feed: East listing ({east.names[0] if east.names else east.key}) shifted +3 h"]
        for e in p.children:
            if e.tvg_id and len(owners[e.tvg_id]) > 1:
                e.out_override = e.tvg_name.strip() or e.name.strip()
        done.append((p.key, "own West listing" if own else "East +3 h"))
    return done


def resolve_collisions(parents, events_ok):
    """Several parents can share one tvg-id/tvg-name. The guide can carry only one schedule per identifier."""
    by_out = collections.defaultdict(list)
    for p in parents.values():
        for e in p.children:
            by_out[e.out_id].append((p, e))
    assign, collisions = {}, []
    for out_id, lst in by_out.items():
        targets = {}
        for p, e in lst:
            if p.kind == "event":
                if e.idx in events_ok:
                    targets.setdefault(("event", e.idx), []).append((p, e))
            elif p.status == "blocks":
                targets.setdefault(("blocks", p.key), []).append((p, e))
            elif p.epg_id and p.status not in ("unresolved", "skipped"):
                targets.setdefault((p.epg_id, p.epg_shift), []).append((p, e))
        if not targets:
            continue
        if len(targets) == 1:
            (t, members), = targets.items()
            assign[out_id] = (t, members)
            continue
        # choose the target whose parent name best agrees with the identifier
        oc = re.sub(r"\.[a-z0-9_]{1,12}$", "", out_id.lower().split("@")[0])
        oc = re.sub(r"[^a-z0-9]", "", oc)
        ocs = callsign_from_id(out_id)

        def fit(item):
            t, members = item
            p = members[0][0]
            score = 0.0
            if ocs and p.callsign and ocs[0] == p.callsign[0]:
                score += 3
            pk = compact_key(p.names[0] if p.names else p.key)
            if pk and (pk == oc or pk in oc or oc in pk):
                score += 2
            score += {"user": 3, "high": 1.5, "medium": 1, "low": 0.5}.get(p.confidence, 0)
            score += 0.1 * len(members)
            return score

        ranked = sorted(targets.items(), key=fit, reverse=True)
        assign[out_id] = ranked[0]
        collisions.append({"out_id": out_id, "chosen": ranked[0], "losers": ranked[1:]})
    return assign, collisions


# ---------------------------------------------------------------- reports

def esc(s):
    return str(s).replace("|", "\\|").replace("\n", " ")


def alt_label(c):
    off = "" if c["offset"] in ("", 0) else f" {c['offset']:+d}h"
    flag = " placeholder" if c.get("dummy") else ""
    return f"{c['id']} [group {c['group']}{off}{flag}]"


def child_examples(p, n=4):
    labels = list(dict.fromkeys(e.label for e in p.children))
    more = f" (+{len(labels) - n} more)" if len(labels) > n else ""
    return "; ".join(labels[:n]) + more


def write_reports(name, rdir: Path, idx, parents, collisions, stats, ev_stats):
    rdir.mkdir(parents=True, exist_ok=True)
    P = list(parents.values())
    us = [p for p in P if p.scope == "us" and p.kind != "event"]
    intl = [p for p in P if p.scope == "intl_sport" and p.kind != "event"]

    def ch_name(cid):
        c = idx.channels.get(cid)
        return c.names[0] if c else ""

    L = [f"# EPG review: {name}", "", f"Generated {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC", ""]
    L += ["## Summary", ""]
    for k, v in stats.items():
        L.append(f"- {k}: **{v}**")
    L += ["", "Linear channels (events are counted separately below):", "",
          "| Scope | Parents | Resolved | Auto-resolved (pinned) | Unresolved | No EPG expected (24/7, on-demand, numbered) | Entries with a guide |",
          "|---|---|---|---|---|---|---|"]
    for label, group in (("US + US sports", us), ("International sports", intl)):
        c = collections.Counter(p.status for p in group)
        kids = sum(len(p.children) for p in group if p.status in ("resolved", "auto", "user"))
        L.append(f"| {label} | {len(group)} | {c['resolved'] + c['user']} | {c['auto']} | {c['unresolved']} | {c['no-epg']} | "
                 f"{kids} / {sum(len(p.children) for p in group)} |")
    L += ["", "Event channels (guide built from the event in the channel name): " +
          ", ".join(f"{k}: {v}" for k, v in sorted(ev_stats.items())), ""]

    # ---- unresolved (US only - international sports are not asked about)
    un = sorted([p for p in us if p.status == "unresolved"], key=lambda p: (-len(p.children), p.key))
    L += ["## 1. Unresolved - US (needs your input)", "",
          "Add an entry to `config/decisions.yml` (`\"<parent key>\": <EPG channel id>` or `none`).", "",
          "| Parent key | Kind | Children | Examples | Why | Best candidates |", "|---|---|---|---|---|---|"]
    for p in un:
        cands = "; ".join(f"{c['id']} ({esc(c['name'])})" for c in p.candidates[:3]) or "-"
        L.append(f"| `{esc(p.key)}` | {p.kind} | {len(p.children)} | {esc(child_examples(p))} | {esc('; '.join(p.reasons))} | {esc(cands)} |")

    # ---- auto-resolved conflicts
    au = [p for p in us if p.status == "auto"]
    cats = [("Approximate name match (alias, subset, core or fuzzy name)", lambda r: r.startswith("approximate")),
            ("Candidates disagree (different channels claim this name)", lambda r: r.startswith("candidates disagree")),
            ("West feed: no west listing in the EPG, east schedule shifted +3h", lambda r: r.startswith("no west-feed")),
            ("Provider tvg-id points to another channel (channel name used)", lambda r: r.startswith("tvg-id mismatch")),
            ("Other", lambda r: True)]
    L += ["", "## 2. Auto-resolved conflicts - US (review the decision)", "",
          "Each parent is listed once, under its first reason. Override any line in `config/decisions.yml`.", ""]
    placed = set()
    for title, test in cats:
        rows = [p for p in au if p.key not in placed and p.reasons and test(p.reasons[0])]
        if not rows:
            continue
        placed |= {p.key for p in rows}
        rows.sort(key=lambda p: ({"low": 0, "medium": 1, "high": 2}.get(p.confidence, 3), p.key))
        L += [f"### {title} ({len(rows)})", "",
              "| Parent key | Children | Examples | Chosen EPG channel | Shift | Confidence | Why it was pinned | Alternatives |",
              "|---|---|---|---|---|---|---|---|"]
        for p in rows:
            alts = "; ".join([alt_label(c) for c in p.candidates if c["id"] != p.epg_id][:4]) or "-"
            L.append(f"| `{esc(p.key)}` | {len(p.children)} | {esc(child_examples(p, 3))} | {esc(p.epg_id)} ({esc(ch_name(p.epg_id))}) | "
                     f"{'+%dh' % p.epg_shift if p.epg_shift else ''} | {p.confidence} | {esc('; '.join(p.reasons))} | {esc(alts)} |")
        L.append("")

    # ---- identifier collisions
    L += ["", "## 3. Shared tvg-id / tvg-name collisions (playlist cannot be changed)", "",
          "Different channels in the playlist use the same identifier; the guide can only carry one schedule for it.", "",
          "| Identifier | Guide given to | Also used by (gets the wrong guide) |", "|---|---|---|"]
    for c in sorted(collisions, key=lambda c: c["out_id"]):
        (t, members) = c["chosen"]
        win = f"{members[0][0].key} -> {t[0] if t[0] != 'event' else 'event'}"
        lose = "; ".join(f"{m[0][0].key} ({esc(m[0][1].label)})" for _, m in c["losers"])
        L.append(f"| `{esc(c['out_id'])}` | {esc(win)} | {esc(lose)} |")

    # ---- resolved (compact)
    rs = sorted([p for p in us if p.status in ("resolved", "user")], key=lambda p: p.key)
    L += ["", "## 4. Resolved automatically - US (for spot checks)", "",
          "| Parent key | Children | Chosen EPG channel | Shift | Confidence | Evidence |", "|---|---|---|---|---|---|"]
    for p in rs:
        evid = next((c["evidence"] for c in p.candidates if c["id"] == p.epg_id), ["decisions.yml"])
        L.append(f"| `{esc(p.key)}` | {len(p.children)} | {esc(p.epg_id)} ({esc(ch_name(p.epg_id))}) | "
                 f"{'+%dh' % p.epg_shift if p.epg_shift else ''} | {p.confidence} | {esc('; '.join(evid[:2]))} |")

    # ---- international sports
    L += ["", "## 5. International sports (automatic, not asked)", "",
          "| Parent key | Children | Status | EPG channel | Confidence | Note |", "|---|---|---|---|---|---|"]
    for p in sorted(intl, key=lambda p: (p.status, p.key)):
        L.append(f"| `{esc(p.key)}` | {len(p.children)} | {p.status} | {esc(p.epg_id)} {('(' + esc(ch_name(p.epg_id)) + ')') if p.epg_id else ''} | "
                 f"{p.confidence} | {esc('; '.join(p.reasons)[:160])} |")
    # ---- EPG source reliability (from schedule cross-checks)
    from epgcurator.epgindex import id_suffix
    rel = collections.defaultdict(lambda: {"chosen": 0, "agreed": 0, "offset": collections.Counter()})
    for p in P:
        for c in p.candidates:
            src = id_suffix(c["id"]) or "(numeric id)"
            if c["id"] == p.epg_id:
                rel[src]["chosen"] += 1
            if c["offset"] == 0:
                rel[src]["agreed"] += 1
            elif c["offset"] not in ("", None):
                rel[src]["offset"][c["offset"]] += 1
    L += ["", "## 6. EPG source reliability (schedule cross-checks)", "",
          "| Source (id suffix) | Chosen | In agreement | Time-offset | Typical offset |", "|---|---|---|---|---|"]
    for src, r in sorted(rel.items(), key=lambda x: -(x[1]["chosen"] + x[1]["agreed"] + sum(x[1]["offset"].values())))[:25]:
        n_off = sum(r["offset"].values())
        typ = ", ".join(f"{k:+d}h x{v}" for k, v in r["offset"].most_common(2))
        L.append(f"| {src} | {r['chosen']} | {r['agreed']} | {n_off} | {typ} |")
    (rdir / "review.md").write_text("\n".join(L) + "\n", encoding="utf-8")

    # ---- CSV of every child
    with open(rdir / "matches.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["scope", "kind", "parent_key", "status", "confidence", "channel", "group", "tvg-id", "guide_id",
                    "epg_id", "epg_name", "shift_h", "reasons"])
        for p in sorted(P, key=lambda p: (p.scope, p.key)):
            for e in p.children:
                w.writerow([p.scope, p.kind, p.key, p.status, p.confidence, e.label, e.group, e.tvg_id, e.out_id,
                            p.epg_id, ch_name(p.epg_id), p.epg_shift, "; ".join(p.reasons)])

    # ---- current automatic decisions, ready to copy into config/decisions.yml
    auto = {p.key: ({"id": p.epg_id, "shift": p.epg_shift} if p.epg_shift else p.epg_id)
            for p in sorted(P, key=lambda p: p.key) if p.epg_id and p.kind != "event"}
    (rdir / "decisions-auto.yml").write_text(
        "# Automatic decisions from the last run (for reference). Copy any line into config/decisions.yml to pin it.\n"
        + yaml.safe_dump(auto, sort_keys=True, allow_unicode=True, width=200), encoding="utf-8")


# ---------------------------------------------------------------- maps (local matching -> GitHub)

def block_times(lo, hi, hours=3, tz="America/New_York"):
    """Generic listing slots aligned to 12/3/6/9 o'clock local time, covering minutes lo..hi (UTC epoch minutes)."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    z = ZoneInfo(tz)
    start = datetime.fromtimestamp(lo * 60, timezone.utc).astimezone(z)
    start = start.replace(minute=0, second=0, microsecond=0, hour=start.hour - start.hour % hours)
    end = datetime.fromtimestamp(hi * 60, timezone.utc)
    out, cur = [], start
    while cur.astimezone(timezone.utc) < end:
        nxt = (cur + timedelta(hours=hours)).astimezone(z)       # wall-clock aware across DST changes
        nxt = nxt.replace(hour=nxt.hour - nxt.hour % hours, minute=0)
        if nxt <= cur:
            nxt = cur + timedelta(hours=hours)
        out.append((cur.astimezone(timezone.utc), nxt.astimezone(timezone.utc)))
        cur = nxt
    return out


def backup_ids(p, primary):
    """Other feeds that agreed with the chosen one (the guide falls back to them automatically)."""
    if getattr(p, "user_backups", None):
        return list(p.user_backups)
    if p.feed == "west":
        return []
    return [c["id"] for c in p.candidates
            if c["id"] != primary and c["group"] == 0 and c["offset"] == 0 and not c.get("dummy")][:2]


def load_provenance(path):
    import json
    if not path or not os.path.exists(path):
        return {}
    try:
        from epgcurator.epgindex import open_maybe_gz
        with open_maybe_gz(path) as f:
            return json.loads(f.read().decode("utf-8"))
    except Exception as exc:
        log(f"provenance not read ({exc})")
        return {}


PH_EVENT, PH_CHANNEL = "No Event Scheduled", "No EPG Available"


def write_map(name, maps_dir, assign, ev_progs, idx, now, parents=None, pcfg=None):
    """Static associations for one playlist: guide id -> universal EPG channel(s), plus event listings.
    Every other playlist channel in the guide's scope gets a placeholder entry under its own identifier,
    so players always find an exact match instead of borrowing a look-alike channel's guide."""
    import json
    channels, events = [], []
    seen = set(assign)
    for p in (parents or {}).values():
        for e in p.children:
            if not e.out_id or e.out_id in seen:
                continue
            seen.add(e.out_id)
            names = [e.label] + ([e.tvg_name] if e.tvg_name and e.tvg_name != e.label else [])
            channels.append({"id": e.out_id, "names": names, "icon": e.logo, "src": [], "shift": 0, "key": p.key,
                             "placeholder": PH_EVENT if p.kind == "event" else PH_CHANNEL, "sids": [e.sid]})
    for out_id, (t, members) in sorted(assign.items()):
        p, e = members[0]
        sids = sorted({m[1].sid for m in members if getattr(m[1], "sid", "")})
        names = [e.label] + ([e.tvg_name] if e.tvg_name and e.tvg_name != e.label else [])
        if t[0] == "event":
            events.append({"id": out_id, "names": names, "icon": e.logo, "sids": sids,
                           "programmes": [[s.strftime("%Y%m%d%H%M%S +0000"), st.strftime("%Y%m%d%H%M%S +0000"), title, desc]
                                          for s, st, title, desc in ev_progs[t[1]]]})
            continue
        if t[0] == "blocks":
            channels.append({"id": out_id, "names": names, "icon": e.logo, "src": [], "shift": 0, "key": p.key,
                             "blocks": p.blocks, "sids": sids})
            continue
        src = [t[0]] + backup_ids(p, t[0])
        ch = idx.channels.get(t[0])
        channels.append({"id": out_id, "names": names, "icon": (ch.icon if ch else "") or e.logo,
                         "src": src, "shift": t[1], "key": p.key, "sids": sids})
    final = os.environ.get(f"{name.upper()}_FINAL_PLAYLIST")
    if final and os.path.exists(final):
        channels, events, n0, n1, na = align_final(channels, events, final)
        log(f"[{name}] trimmed to the final playlist ({final}): {n1} of {n0} guide channels kept, {na} renamed-channel aliases added")
        inh = (pcfg or {}).get("inherit_from")
        if inh:
            channels, n_in = inherit_channels(channels, events, maps_dir / f"{inh}.json", final)
            log(f"[{name}] {n_in} channels take the guide assignment of playlist '{inh}' (same tvg-id or name in both final playlists)")
    maps_dir.mkdir(parents=True, exist_ok=True)
    data = {"playlist": name, "generated": now.strftime("%Y-%m-%d %H:%M UTC"),
            "channels": channels, "events": events}
    (maps_dir / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")



def inherit_channels(channels, events, other_map, final):
    """Give each final-playlist channel the guide of the same channel (same tvg-id, else same name) in another
    playlist's map, e.g. a backup playlist whose channels were named after the main one. Event channels and
    separators keep their own guide. The other playlist's assignment wins, so its decisions carry over.
    A channel with the other playlist's tvg-id gets that entry under the tvg-id; one matched by name gets it under
    its tvg-id when no other channel in the final playlist shares it, else under its name."""
    import json
    if not other_map.exists():
        log(f"inherit: {other_map} not found; skipped")
        return channels, 0
    other = json.loads(other_map.read_text(encoding="utf-8"))
    by_id, by_name = {}, {}
    for c in other.get("channels", []):
        if not (c.get("src") or (c.get("blocks") and c.get("key") != "separator")):
            continue            # placeholders and separators are not inherited
        by_id.setdefault(c["id"], c)
        for n in c.get("names", []):
            by_name.setdefault(n.strip(), c)
    ev_ids = {e["id"] for e in events}
    rows, cur = [], None
    with open(final, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if line.startswith("#EXTINF"):
                cur = line
                continue
            if not cur or not line or line.startswith("#"):
                continue
            ext, cur = cur, None
            disp = ext.rsplit(",", 1)[-1].strip()
            if re.match(r"https?://localhost/dummy", line) or disp.startswith("#####"):
                continue
            tid = (re.search(r'tvg-id="([^"]*)"', ext) or [None, ""])[1].strip()
            tnm = (re.search(r'tvg-name="([^"]*)"', ext) or [None, ""])[1].strip() or disp
            last = line.split("?", 1)[0].rsplit("/", 1)[-1]
            rows.append((tid, tnm, disp, last.rsplit(".", 1)[0] if "." in last else last))
    tid_n = collections.Counter(t for t, _, _, _ in rows if t)
    new = {}
    for tid, tnm, disp, sid in rows:
        if (tid and tid in ev_ids) or tnm in ev_ids:
            continue
        if tid and tid in by_id:            # same tvg-id as the other playlist: mirror its entry exactly
            src, oid = by_id[tid], tid
        else:
            src = by_name.get(tnm) or by_name.get(disp)
            oid = tid if tid and tid_n[tid] == 1 else tnm
        if not src:
            continue
        if not oid:
            continue
        c = {k: v for k, v in src.items() if k != "alias_of"}
        if oid in new:
            continue
        c["id"], c["names"] = oid, [tnm] + ([disp] if disp != tnm else [])
        c["sids"], c["inherited"] = [sid], True
        new[oid] = c
    channels = [c for c in channels if c["id"] not in new] + list(new.values())
    return channels, len(new)


def align_final(channels, events, final):
    """Keep only guide channels present in the final (IPTVBoss) playlist. Channels are matched by tvg-id, by name,
    or by provider stream id (URL), so channels renamed in IPTVBoss still match. A renamed channel with no tvg-id
    gets an alias guide channel under its new name, because players link those by name."""
    ids, nms, by_sid, by_sid_all = set(), set(), {}, {}
    cur = None
    with open(final, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if line.startswith("#EXTINF"):
                cur = line
                m = re.search(r'tvg-id="([^"]*)"', line)
                if m and m.group(1).strip():
                    ids.add(m.group(1).strip())
                m = re.search(r'tvg-name="([^"]*)"', line)
                if m:
                    nms.add(m.group(1).strip())
                nms.add(line.rsplit(",", 1)[-1].strip())
                continue
            if cur and line and not line.startswith("#"):
                last = line.split("?", 1)[0].rsplit("/", 1)[-1]
                sid = last.rsplit(".", 1)[0] if "." in last else last
                tid = (re.search(r'tvg-id="([^"]*)"', cur) or [None, ""])[1].strip()
                tnm = (re.search(r'tvg-name="([^"]*)"', cur) or [None, ""])[1].strip()
                by_sid.setdefault(sid, []).append((tid, tnm or cur.rsplit(",", 1)[-1].strip(), cur.rsplit(",", 1)[-1].strip()))
                by_sid_all.setdefault(sid, []).append((tid, tnm or cur.rsplit(",", 1)[-1].strip(), cur.rsplit(",", 1)[-1].strip(), line))
                cur = None
    n0 = len(channels) + len(events)
    if not (ids or nms):
        return channels, events, n0, n0, 0

    def keep(c):
        return (c["id"] in ids or c["id"].strip() in nms or any(n.strip() in nms for n in c["names"])
                or any(s in by_sid for s in c.get("sids", [])))
    channels = [c for c in channels if keep(c)]
    events = [c for c in events if keep(c)]
    taken = {c["id"] for c in channels} | {c["id"] for c in events}
    aliases = []
    for lst, out in ((channels, aliases), (events, aliases)):
        for c in lst:
            for s in c.get("sids", []):
                for tid, tnm, disp in by_sid.get(s, []):
                    if tnm and ((tid and tid == c["id"]) or (not tid and tnm == c["id"])):
                        if tnm not in c["names"]:
                            c["names"] = c["names"] + [tnm]
                        continue
                    if not tnm:
                        continue
                    # players link by tvg-id first, then by name: give the renamed channel a guide entry under
                    # its final tvg-id (if no other guide channel uses it) or else under its new name
                    aid = tid if tid and tid not in taken else tnm
                    if aid in taken:
                        continue
                    a = dict(c)
                    a["id"], a["names"] = aid, [tnm] + ([disp] if disp and disp != tnm else [])
                    a["alias_of"] = c["id"]
                    taken.add(tnm)
                    out.append((lst is events, a))
    for is_ev, a in aliases:
        (events if is_ev else channels).append(a)
    # separator (dummy) channels from the PLACEHOLDERS source: 3-hour blocks titled with the category name
    seps = 0
    for s, lst in by_sid_all.items():
        for tid, tnm, disp, url in lst:
            if not (re.match(r"https?://localhost/dummy", url) or disp.startswith("#####")):
                continue
            title = re.sub(r"^[#\s]+|[#\s]+$", "", disp or tnm) or "Category"
            sid_ = tid or tnm or disp
            if not sid_ or sid_ in taken:
                continue
            taken.add(sid_)
            channels.append({"id": sid_, "names": [disp or tnm], "icon": "", "src": [], "shift": 0, "key": "separator",
                             "blocks": {"title": title, "desc": ""}, "sids": []})
            seps += 1
    aliases = aliases + [None] * seps
    return channels, events, n0, len(channels) + len(events), len(aliases)

def apply_maps(cfg, settings, args, out_dir, maps_dir, gz, lo, hi):
    """Build each playlist's guide from its map and the universal EPG (no playlist download)."""
    import json
    import xml.etree.ElementTree as ET
    from xml.sax.saxutils import escape
    from epgcurator.epgindex import open_maybe_gz
    from epgcurator.writer import _shift

    names = [p["name"] for p in cfg.get("playlists", []) if not args.only or p["name"] == args.only]
    maps = {}
    for n in names:
        f = maps_dir / f"{n}.json"
        if f.exists():
            maps[n] = json.loads(f.read_text(encoding="utf-8"))
        else:
            log(f"[{n}] no map yet ({f}); skipped")
    if not maps:
        sys.exit("no maps found")
    need = {s for m in maps.values() for c in m["channels"] for s in c.get("src", [])}
    progs = collections.defaultdict(list)    # epg id -> [(start, stop, xml with placeholders)]
    sources = cfg.get("sources") or []
    sources = [sources] if isinstance(sources, str) else list(sources)
    if args.epg:
        sources = [args.epg] + sources[1:]
    with tempfile.TemporaryDirectory() as td:
        seen_ids = set()
        for src in sources:
            try:
                path = fetch(src, Path(td))
            except Exception as exc:
                log(f"EPG source skipped ({src}): {exc}")
                continue
            log(f"reading {src}")
            local_ids = set()
            with open_maybe_gz(path) as f:
                for _, el in ET.iterparse(f, events=("end",)):
                    if el.tag == "channel":
                        local_ids.add(el.get("id", ""))
                        el.clear()
                    elif el.tag == "programme":
                        cid = el.get("channel", "")
                        if cid in need and cid not in seen_ids:
                            st, sp = el.get("start", ""), el.get("stop", "")
                            el.set("channel", "\x01"); el.set("start", "\x02"); el.set("stop", "\x03")
                            el.tail = "\n"
                            progs[cid].append((st, sp, ET.tostring(el, encoding="unicode")))
                        el.clear()
            seen_ids |= local_ids       # first source wins for an id

    def in_window(st, sp):
        a, b = ts_minutes(st), ts_minutes(sp) if sp else None
        return a is not None and not (hi is not None and a > hi) and not (lo is not None and b is not None and b < lo)

    now_m = int(datetime.now(timezone.utc).timestamp() // 60)
    for n, m in maps.items():
        path = out_dir / f"{n}.xml{'.gz' if gz else ''}"
        out = Output(path, gz)
        used_backup = empty = 0

        def placeholder(cid_, names_, icon_, title_):
            out.channel(cid_, names_, icon_)
            for s_, st_ in block_times(lo, hi):
                out.synthetic(cid_, s_, st_, title_, "", "")
        for c in m["channels"]:
            if c.get("blocks"):
                out.channel(c["id"], c["names"], c["icon"])
                for s, st in block_times(lo, hi):
                    out.synthetic(c["id"], s, st, c["blocks"]["title"], c["blocks"].get("desc", ""), "Entertainment")
                continue
            if c.get("placeholder"):
                placeholder(c["id"], c["names"], c["icon"], c["placeholder"])
                continue
            # every source's listings inside the window (shifted); pick the source that covers the next
            # 24 h best, then fill its holes from the other sources (listings that don't overlap)
            cands = []
            for i, s in enumerate(c["src"]):
                items = []
                for a, b, xml in progs.get(s, ()):
                    if c["shift"]:
                        a, b = _shift(a, c["shift"]), (_shift(b, c["shift"]) if b else b)
                    if not in_window(a, b):
                        continue
                    am = ts_minutes(a)
                    bm = ts_minutes(b) if b else None
                    if am is None:
                        continue
                    items.append((am, bm if bm and bm > am else am + 30, a, b, xml))
                if items:
                    cands.append((i, s, items))
            if not cands:
                empty += 1
                placeholder(c["id"], c["names"], c["icon"], PH_CHANNEL)
                continue

            def covered(items, s0, s1):
                tot, end = 0, s0
                for am, bm, *_ in sorted(items):
                    a0, b0 = max(am, end), min(bm, s1)
                    if b0 > a0:
                        tot += b0 - a0
                        end = b0
                return tot

            best = max(cands, key=lambda x: (covered(x[2], now_m, now_m + 1440),
                                             covered(x[2], lo, hi if hi else now_m + 10080), -x[0]))
            used_backup += best[0] > 0
            final = list(best[2])
            spans = sorted((am, bm) for am, bm, *_ in final)
            for i, s, items in cands:
                if s == best[1]:
                    continue
                for it in items:
                    if not any(it[0] < b0 and a0 < it[1] for a0, b0 in spans):
                        final.append(it)
                        spans.append((it[0], it[1]))
            final.sort(key=lambda x: x[0])
            out.channel(c["id"], c["names"], c["icon"])
            cid = escape(c["id"], {'"': "&quot;"})
            for am, bm, a, b, xml in final:
                out.fh.write("  " + xml.replace("\x01", cid).replace("\x02", a).replace("\x03", b or ""))
                out.programmes += 1
        for ev in m["events"]:
            if not any(in_window(a, b) for a, b, *_ in ev["programmes"]):
                placeholder(ev["id"], ev["names"], ev["icon"], PH_EVENT)
                continue
            out.channel(ev["id"], ev["names"], ev["icon"])
            for a, b, title, desc in ev["programmes"]:
                if not in_window(a, b):
                    continue
                out.fh.write(f'  <programme start="{a}" stop="{b}" channel="{escape(ev["id"], {chr(34): "&quot;"})}">\n'
                             f'    <title lang="en">{escape(title)}</title>\n'
                             + (f'    <desc lang="en">{escape(desc)}</desc>\n' if desc else "")
                             + '    <category lang="en">Sports</category>\n  </programme>\n')
                out.programmes += 1
        out.close()
        if gz:      # also publish an uncompressed copy (<name>.xml) for players that need it
            import gzip
            with gzip.open(path, "rb") as fi, open(out_dir / f"{n}.xml", "wb") as fo:
                shutil.copyfileobj(fi, fo, 1024 * 1024)
        log(f"[{n}] map from {m['generated']}: {out.channels} guide channels, {out.programmes} programmes, "
            f"{used_backup} on backup source, {empty} with no listings -> {path}")


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="config/playlists.yml")
    ap.add_argument("--only")
    ap.add_argument("--cache", help=argparse.SUPPRESS)       # dev: pickle the parsed EPG index
    ap.add_argument("--no-write", action="store_true", help="match and report only; skip writing the guide")
    ap.add_argument("--mode", choices=["full", "map", "apply"], default="full",
                    help="full: match and write guides; map: match and write maps/<name>.json; "
                         "apply: write guides from maps/*.json (no playlist needed)")
    ap.add_argument("--epg", help="universal EPG path or URL (overrides sources: in the config)")
    ap.add_argument("--workbook", action="append", default=[], metavar="NAME=PATH",
                    help="map mode: also write the master workbook (.xlsx) for playlist NAME")
    ap.add_argument("--provenance", help="channel-sources.json(.gz) from the Universal EPG build (feed names per channel)")
    args = ap.parse_args()

    cfg = load_yaml(args.config)
    settings = cfg.get("settings", {}) or {}
    out_dir = ROOT / settings.get("output_dir", "epg")
    rep_dir = ROOT / settings.get("report_dir", "reports")
    gz = bool(settings.get("compress", True))
    global_dec = load_yaml(cfg.get("decisions", "config/decisions.yml"))
    workbooks = dict(w.split("=", 1) for w in args.workbook)
    provenance = load_provenance(args.provenance)
    al = Path(cfg.get("aliases", "config/aliases.yml"))
    al = al if al.is_absolute() else ROOT / al
    settings["_aliases"] = (yaml.safe_load(al.read_text(encoding="utf-8")) or []) if al.exists() else []

    now = datetime.now(timezone.utc)
    now_min = int(now.timestamp() // 60)
    lo = now_min - int(float(settings.get("keep_past_hours", 6)) * 60)
    hi = now_min + int(float(settings.get("max_days", 7) or 7) * 1440)

    maps_dir = ROOT / settings.get("maps_dir", "maps")
    if args.mode == "apply":
        return apply_maps(cfg, settings, args, out_dir, maps_dir, gz, lo, hi)

    playlists = [p for p in cfg.get("playlists", []) if not args.only or p["name"] == args.only]
    if not playlists:
        sys.exit("no playlists configured")

    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        sources = cfg.get("sources") or []
        sources = [sources] if isinstance(sources, str) else list(sources)
        if args.epg:   # --epg replaces the first source (the universal EPG); extra sources still load
            sources = [args.epg] + sources[1:]
        log("loading EPG")
        epg_paths, src_used = [], []
        for src in sources:
            try:
                epg_paths.append(fetch(src, work))
                src_used.append(expand(src) if not args.epg or src != sources[0] else src)
            except Exception as exc:   # an optional extra source (e.g. the vendor EPG) may be unreachable
                if not epg_paths and src == sources[0]:
                    raise
                log(f"EPG source skipped ({src}): {exc}")
        import pickle
        if args.cache and os.path.exists(args.cache):
            with open(args.cache, "rb") as f:
                idx = pickle.load(f)
            idx.cfg = settings
            idx.exclude_suffixes = {x.lower() for x in settings.get("exclude_epg_suffixes", [])} or idx.exclude_suffixes
            idx.reindex()
        else:
            idx = EPGIndex(settings)
            idx.load(epg_paths, log=log)
            if args.cache:
                with open(args.cache, "wb") as f:
                    pickle.dump(idx, f, protocol=pickle.HIGHEST_PROTOCOL)
        log(f"EPG indexed: {len(idx.channels)} channels")

        outputs, summaries = [], []
        failed, pending = [], None
        for pl in playlists:
            name = pl["name"]
            try:
                pcfg = {**settings, **(pl.get("settings") or {})}
                log(f"[{name}] reading playlist")
                entries = list(iter_live_entries(fetch(pl["playlist"], work)))
                prefixes = learn_prefixes([e.name or e.tvg_name for e in entries]) | {"US", "USA"}
                classify(entries, pcfg, prefixes)
                parents = build_parents(entries)
                dec = {**global_dec, **load_yaml(pl["decisions"])} if pl.get("decisions") else dict(global_dec)
                m = Matcher(idx, pcfg, now_min)
                log(f"[{name}] {len(entries)} live entries, {len(parents)} parents in scope - matching")
                for i, p in enumerate(parents.values()):
                    m.decide(p, dec)
                    if i and i % 2000 == 0:
                        log(f"[{name}]   pass 1: {i} parents")
                # pass 2: learn which source families carry time-zone errors, then decide again
                fam_stats = m.learn_families(parents.values())
                for p in parents.values():
                    p.status, p.epg_id, p.epg_shift, p.confidence, p.reasons, p.candidates, p.notes = \
                        "unresolved", "", 0, "", [], [], []
                    m.decide(p, dec)
                log(f"[{name}] pass 2 done; unreliable source families: " +
                    ", ".join(f"{k} {v:.0%}" for k, v in sorted(m.family_rel.items(), key=lambda x: x[1]) if v < 0.8))

                # events
                ev_progs, ev_stats, events_ok = {}, collections.Counter(), set()
                for p in parents.values():
                    if p.kind != "event":
                        continue
                    for e in p.children:
                        progs, kind = event_programmes(e, now, pcfg)
                        ev_stats[kind] += 1
                        if progs:
                            ev_progs[e.idx] = progs
                            events_ok.add(e.idx)
                    p.status = "resolved" if any(e.idx in events_ok for e in p.children) else "unresolved"
                    p.confidence = "event"

                wf = west_feeds(parents, idx, settings)
                log(f"[{name}] West feeds: {sum(1 for _, h in wf if h == 'East +3 h')} on East +3 h, "
                    f"{sum(1 for _, h in wf if h != 'East +3 h')} on their own West listing")
                assign, collisions = resolve_collisions(parents, events_ok)

                if args.mode == "map":
                    write_map(name, maps_dir, assign, ev_progs, idx, now, parents, pcfg)
                    out = None
                    wb_path = workbooks.get(name)
                    if wb_path:
                        try:
                            from epgcurator.workbook import write_workbook
                            n_tabs = write_workbook(wb_path, name, entries, parents, assign, events_ok, idx, src_used,
                                                    provenance, dec, backup_ids, now)
                            log(f"[{name}] master workbook written ({n_tabs} group tabs): {wb_path}")
                        except Exception as exc:   # e.g. the file is open in Excel - the guide still updates
                            log(f"[{name}] master workbook NOT updated: {exc.__class__.__name__}: {exc}")
                else:
                    path = out_dir / f"{name}.xml{'.gz' if gz else ''}"
                    out = Output(path, gz)
                targets = collections.defaultdict(list)
                for out_id, (t, members) in sorted(assign.items()) if out else ():
                    p, e = members[0]
                    names = [e.label] + ([e.tvg_name] if e.tvg_name and e.tvg_name != e.label else [])
                    if t[0] == "blocks":
                        out.channel(out_id, names, e.logo)
                        for s, st in block_times(lo, hi):
                            out.synthetic(out_id, s, st, p.blocks["title"], p.blocks.get("desc", ""), "Entertainment")
                    elif t[0] == "event":
                        out.channel(out_id, names, e.logo)
                        for s, st, title, desc in ev_progs[t[1]]:
                            out.synthetic(out_id, s, st, title, desc)
                    else:
                        c = idx.channels.get(t[0])
                        out.channel(out_id, names, (c.icon if c else "") or e.logo)
                        targets[t[0]].append((out_id, t[1]))
                pending = (out, targets) if out else None

                ent_scope = collections.Counter(e.scope for e in entries if e.kind != "separator")
                stats = {
                    "Live entries in playlist": len(entries),
                    "US + US sports entries": ent_scope["us"],
                    "International sports entries": ent_scope["intl_sport"],
                    "Ignored (other international)": ent_scope["ignore"],
                    "Parent channels (after grouping duplicates)": len(parents),
                    "Guide identifiers written": len(assign),
                    "Identifier collisions": len(collisions),
                }
                write_reports(name, rep_dir / name, idx, parents, collisions, stats, ev_stats)
                summaries.append((name, stats))
                if pending:
                    outputs.append(pending)
                pending = None
            except Exception as exc:  # one bad playlist must not stop the others
                log(f"[{name}] FAILED: {exc.__class__.__name__}: {exc}")
                if pending:
                    pending[0].fh.close()
                    if pending[0].raw:
                        pending[0].raw.close()
                    os.remove(pending[0].tmp)
                    pending = None
                failed.append(name)
                restore_previous(name, settings, out_dir, gz)

        if args.mode == "map":
            for name, stats in summaries:
                log(f"[{name}] map written: {maps_dir / (name + '.json')}")
            if failed:
                sys.exit(f"failed playlists: {', '.join(failed)}")
            return
        if args.no_write:
            for out, _ in outputs:
                out.fh.close()
                if out.raw:
                    out.raw.close()
                os.remove(out.tmp)
            return
        log("writing programmes")
        stream_programmes(epg_paths, idx, outputs, (lo, hi))
        for out, _ in outputs:
            out.close()

    for (name, stats), (out, _) in zip(summaries, outputs):
        log(f"[{name}] {out.channels} guide channels, {out.programmes} programmes -> {out.path}")
    if failed:
        sys.exit(f"failed playlists: {', '.join(failed)}")


if __name__ == "__main__":
    main()
