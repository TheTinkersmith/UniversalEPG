#!/usr/bin/env python3
"""Universal EPG master workbook: every channel in master.xml.gz, which feed(s) supplied it, and how far its listings run.

Run by the PC run (Run-EPGCurator.ps1) when settings.json "workbooks" has a "universal" entry, so it is regenerated
every run from the Universal EPG as currently built.

  python scripts/universal_workbook.py --master master.xml.gz --provenance channel-sources.json.gz \
      --sources sources.json --out "...\\Universal Master Files\\Universal EPG Master.xlsx"
"""
from __future__ import annotations

import argparse
import collections
import gzip
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from epgcurator.workbook import _q, _sheet_title  # noqa: E402

FONT = "Arial"
CH_RE = re.compile(r'<channel id="([^"]+)"')
NAME_RE = re.compile(r"<display-name[^>]*>([^<]*)")
PROG_RE = re.compile(r'<programme start="(\d{14})\s*([+-]\d{4})?" stop="(\d{14})\s*([+-]\d{4})?" channel="([^"]+)"')
COLUMNS = [("Channel ID", 34), ("Channel name", 34), ("Source feed(s)", 40), ("Programmes", 12),
           ("Listings from", 17), ("Listings through", 17), ("Days ahead", 11), ("Status", 22)]


def unesc(s: str) -> str:
    return s.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&apos;", "'")


def to_utc(stamp: str, off: str | None) -> datetime:
    t = datetime.strptime(stamp, "%Y%m%d%H%M%S")
    if off:
        sign = 1 if off[0] == "+" else -1
        t -= sign * timedelta(hours=int(off[1:3]), minutes=int(off[3:5]))
    return t.replace(tzinfo=timezone.utc)


def read_master(path):
    names, order = {}, []
    count = collections.Counter()
    first, last = {}, {}
    cur = None
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            if "<channel " in line:
                m = CH_RE.search(line)
                if m:
                    cur = unesc(m.group(1))
                    if cur not in names:
                        names[cur] = ""
                        order.append(cur)
            if cur is not None and "<display-name" in line and not names.get(cur):
                m = NAME_RE.search(line)
                if m:
                    names[cur] = unesc(m.group(1)).strip()
            if "<programme " in line:
                cur = None
                m = PROG_RE.search(line)
                if m:
                    cid = unesc(m.group(5))
                    st, sp = to_utc(m.group(1), m.group(2)), to_utc(m.group(3), m.group(4))
                    count[cid] += 1
                    if cid not in first or st < first[cid]:
                        first[cid] = st
                    if cid not in last or sp > last[cid]:
                        last[cid] = sp
    for cid in count:
        if cid not in names:
            names[cid] = ""
            order.append(cid)
    return names, order, count, first, last


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--master", required=True)
    ap.add_argument("--provenance", help="channel-sources.json(.gz) from the Universal EPG build")
    ap.add_argument("--sources", required=True, help="sources.json of the Universal EPG build")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    now = datetime.now(timezone.utc)
    names, order, count, first, last = read_master(a.master)
    prov = {}
    if a.provenance and os.path.exists(a.provenance):
        opener = gzip.open if a.provenance.endswith(".gz") else open
        with opener(a.provenance, "rt", encoding="utf-8") as f:
            prov = json.load(f)
    cfg = json.load(open(a.sources, encoding="utf-8"))
    sources = cfg.get("sources", cfg) if isinstance(cfg, dict) else cfg

    def feeds(cid):
        p = prov.get(cid) or {}
        return [k for k, _ in sorted(p.items(), key=lambda x: -x[1])]

    def status(cid):
        if not count[cid]:
            return "No listings"
        if last[cid] < now:
            return "Listings ended"
        if last[cid] < now + timedelta(hours=24):
            return "Under 24 h ahead"
        return "OK"

    hdr_font = Font(name=FONT, bold=True, color="FFFFFF")
    hdr_fill = PatternFill("solid", fgColor="1F4E78")
    body = Font(name=FONT, size=10)
    fills = {"No listings": "F8CBAD", "Listings ended": "F8CBAD", "Under 24 h ahead": "FFF2CC"}
    et = lambda t: t.astimezone().strftime("%Y-%m-%d %H:%M") if t else ""  # noqa: E731

    wb = Workbook()
    rd = wb.active
    rd.title = "Read Me"
    rows = [("Universal EPG - master channel list", Font(name=FONT, bold=True, size=14)),
            (f"Generated {now.astimezone().strftime('%a %b %d %Y %I:%M %p')} from the Universal EPG (master.xml.gz) "
             "as built on GitHub. Regenerated by every PC run.", body),
            ("", body),
            ("Tabs", Font(name=FONT, bold=True)),
            ("Summary - channels, channels with current listings and programmes per source feed.", body),
            ("Sources - every feed in sources.json (enabled or not) and how many Universal EPG channels it supplied.", body),
            ("All Channels - every channel in the Universal EPG.", body),
            ("One tab per source feed - the channels that feed supplied (a channel can come from more than one feed).", body),
            ("", body),
            ("Columns", Font(name=FONT, bold=True)),
            ("Channel ID / Channel name - as in the Universal EPG. Source feed(s) - feeds that supplied listings, "
             "largest first.", body),
            ("Listings from / through - earliest start and latest end, local time. Days ahead - from generation time.", body),
            ("Status - OK / Under 24 h ahead / Listings ended / No listings.", body)]
    for i, (txt, ft) in enumerate(rows, 1):
        c = rd.cell(row=i, column=1, value=txt)
        c.font = ft
    rd.column_dimensions["A"].width = 120

    summ = wb.create_sheet("Summary")
    srcs = wb.create_sheet("Sources")

    def channel_sheet(title, cids):
        ws = wb.create_sheet(title)
        for c, (h, w) in enumerate(COLUMNS, 1):
            cell = ws.cell(row=1, column=c, value=h)
            cell.font, cell.fill = hdr_font, hdr_fill
            ws.column_dimensions[get_column_letter(c)].width = w
        for r, cid in enumerate(cids, 2):
            st = status(cid)
            ahead = round((last[cid] - now).total_seconds() / 86400, 1) if count[cid] else None
            vals = [cid, names.get(cid, ""), ", ".join(feeds(cid)), count[cid] or 0,
                    et(first.get(cid)), et(last.get(cid)), ahead, st]
            for c, v in enumerate(vals, 1):
                cell = ws.cell(row=r, column=c, value=v)
                cell.font = body
            if st in fills:
                ws.cell(row=r, column=8).fill = PatternFill("solid", fgColor=fills[st])
        ws.freeze_panes = "B2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{max(ws.max_row, 2)}"
        return ws

    all_ids = sorted(order, key=lambda x: (names.get(x) or x).lower())
    channel_sheet("All Channels", all_ids)

    by_feed = collections.defaultdict(list)
    for cid in all_ids:
        for fd in feeds(cid) or ["(feed not recorded)"]:
            by_feed[fd].append(cid)
    used = {"read me", "summary", "sources", "all channels"}
    feed_tab = {}
    for fd in sorted(by_feed, key=lambda x: -len(by_feed[x])):
        t = _sheet_title(fd, used)
        feed_tab[fd] = t
        channel_sheet(t, by_feed[fd])

    # Summary: formulas over each feed tab
    heads = [("Source feed", 34), ("Channels", 11), ("With current listings", 20), ("Under 24 h ahead", 16),
             ("Ended / none", 14), ("Programmes", 13)]
    for c, (h, w) in enumerate(heads, 1):
        cell = summ.cell(row=1, column=c, value=h)
        cell.font, cell.fill = hdr_font, hdr_fill
        summ.column_dimensions[get_column_letter(c)].width = w
    r = 2
    for fd, t in feed_tab.items():
        q = _q(t)
        cell = summ.cell(row=r, column=1, value=fd)
        cell.hyperlink = f"#{q}!A1"
        cell.font = Font(name=FONT, color="0563C1", underline="single")
        summ.cell(row=r, column=2, value=f"=COUNTA({q}!A:A)-1")
        summ.cell(row=r, column=3, value=f'=COUNTIF({q}!H:H,"OK")+COUNTIF({q}!H:H,"Under 24 h ahead")')
        summ.cell(row=r, column=4, value=f'=COUNTIF({q}!H:H,"Under 24 h ahead")')
        summ.cell(row=r, column=5, value=f'=COUNTIF({q}!H:H,"Listings ended")+COUNTIF({q}!H:H,"No listings")')
        summ.cell(row=r, column=6, value=f"=SUM({q}!D:D)")
        for c in range(2, 7):
            summ.cell(row=r, column=c).font = body
            summ.cell(row=r, column=c).number_format = "#,##0"
        r += 1
    q = _q("All Channels")
    summ.cell(row=r, column=1, value="All channels (each counted once)").font = Font(name=FONT, bold=True)
    for c, f in [(2, f"=COUNTA({q}!A:A)-1"), (3, f'=COUNTIF({q}!H:H,"OK")+COUNTIF({q}!H:H,"Under 24 h ahead")'),
                 (4, f'=COUNTIF({q}!H:H,"Under 24 h ahead")'),
                 (5, f'=COUNTIF({q}!H:H,"Listings ended")+COUNTIF({q}!H:H,"No listings")'), (6, f"=SUM({q}!D:D)")]:
        cell = summ.cell(row=r, column=c, value=f)
        cell.font = Font(name=FONT, bold=True)
        cell.number_format = "#,##0"
    summ.freeze_panes = "B2"

    # Sources
    sh = [("Source", 30), ("Enabled", 9), ("Scope", 10), ("Channels supplied", 17), ("URL", 70), ("Note", 60)]
    for c, (h, w) in enumerate(sh, 1):
        cell = srcs.cell(row=1, column=c, value=h)
        cell.font, cell.fill = hdr_font, hdr_fill
        srcs.column_dimensions[get_column_letter(c)].width = w
    for r, s in enumerate(sources, 2):
        nm = s.get("name", "")
        vals = [nm, "Yes" if s.get("enabled", True) else "No", s.get("scope", ""), len(by_feed.get(nm, [])),
                s.get("url", ""), s.get("note", "")]
        for c, v in enumerate(vals, 1):
            cell = srcs.cell(row=r, column=c, value=v)
            cell.font = body
            cell.alignment = Alignment(vertical="top")
        if s.get("enabled", True) and not by_feed.get(nm):
            srcs.cell(row=r, column=4).fill = PatternFill("solid", fgColor="F8CBAD")
    srcs.freeze_panes = "B2"
    srcs.auto_filter.ref = f"A1:F{max(srcs.max_row, 2)}"

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(suffix=".xlsx", dir=str(out.parent))
    os.close(fd)
    wb.save(tmp)
    os.replace(tmp, out)
    print(f"Universal master workbook written: {len(all_ids)} channels, {len(feed_tab)} feed tabs -> {out}")


if __name__ == "__main__":
    main()
