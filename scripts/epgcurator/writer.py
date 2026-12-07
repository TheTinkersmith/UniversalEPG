"""Curated XMLTV output."""
from __future__ import annotations

import gzip
import io
import os
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape, quoteattr

from .epgindex import open_maybe_gz, ts_minutes

FMT = "%Y%m%d%H%M%S +0000"


def _shift(ts: str, hours: int) -> str:
    m = ts_minutes(ts)
    if m is None:
        return ts
    d = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=m + hours * 60)
    return d.strftime(FMT)


class Output:
    def __init__(self, path, gz=True):
        self.path = path
        self.tmp = str(path) + ".tmp"
        os.makedirs(os.path.dirname(self.tmp) or ".", exist_ok=True)
        if gz:
            self.raw = open(self.tmp, "wb")
            self.fh = io.TextIOWrapper(gzip.GzipFile(filename="", mode="wb", fileobj=self.raw, mtime=0, compresslevel=9),
                                       encoding="utf-8")
        else:
            self.raw = None
            self.fh = open(self.tmp, "w", encoding="utf-8")
        self.fh.write('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE tv SYSTEM "xmltv.dtd">\n'
                      '<tv generator-info-name="epg-curator">\n')
        self.programmes = 0
        self.channels = 0

    def channel(self, out_id, names, icon):
        self.fh.write(f"  <channel id={quoteattr(out_id)}>\n")
        for n in dict.fromkeys(x for x in names if x):
            self.fh.write(f"    <display-name>{escape(n)}</display-name>\n")
        if icon:
            self.fh.write(f"    <icon src={quoteattr(icon)} />\n")
        self.fh.write("  </channel>\n")
        self.channels += 1

    def synthetic(self, out_id, start, stop, title, desc, category="Sports"):
        self.fh.write(f"  <programme start=\"{start.strftime(FMT)}\" stop=\"{stop.strftime(FMT)}\" channel={quoteattr(out_id)}>\n"
                      f"    <title lang=\"en\">{escape(title)}</title>\n"
                      + (f"    <desc lang=\"en\">{escape(desc)}</desc>\n" if desc else "")
                      + (f"    <category lang=\"en\">{escape(category)}</category>\n" if category else "")
                      + "  </programme>\n")
        self.programmes += 1

    def close(self):
        self.fh.write("</tv>\n")
        self.fh.close()
        if self.raw:
            self.raw.close()
        os.replace(self.tmp, self.path)


def stream_programmes(paths, idx, outputs, window):
    """outputs: list of (Output, {epg_id: [(out_id, shift)]})."""
    lo, hi = window
    wanted = set()
    for _, t in outputs:
        wanted |= set(t)
    for src_no, p in enumerate(paths):
        with open_maybe_gz(p) as f:
            for _, el in ET.iterparse(f, events=("end",)):
                if el.tag != "programme":
                    if el.tag == "channel":
                        el.clear()
                    continue
                cid = el.get("channel", "")
                if cid in wanted and idx.channels[cid].src == src_no:
                    t = el.find("title")
                    if t is None or not (t.text or "").strip():   # some sources list the episode only in <desc>
                        d = (el.findtext("desc") or "").strip().split("\n")[0]
                        if t is None:
                            t = ET.Element("title")
                            el.insert(0, t)
                        t.set("lang", "en")
                        t.text = d[:120] or (idx.channels[cid].names or ["On air"])[0]
                    start, stop = el.get("start", ""), el.get("stop", "")
                    for out, targets in outputs:
                        for out_id, shift in targets.get(cid, ()):
                            s = _shift(start, shift) if shift else start
                            e = _shift(stop, shift) if (shift and stop) else stop
                            sm, em = ts_minutes(s), ts_minutes(e) if e else None
                            if sm is None or (hi is not None and sm > hi) or (lo is not None and em is not None and em < lo):
                                continue
                            el.set("channel", out_id)
                            el.set("start", s)
                            if stop:
                                el.set("stop", e)
                            el.tail = "\n"
                            out.fh.write("  " + ET.tostring(el, encoding="unicode"))
                            out.programmes += 1
                el.clear()
