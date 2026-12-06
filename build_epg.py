"""Build one XMLTV guide from authorized feeds; no stream URLs or credentials."""
import bisect
import datetime as dt
import gzip
import io
import json
import re
import sys
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

UTC = dt.timezone.utc
SPORT = re.compile(r'\b(?:sports?|sporting|deportes?|desporto|desportos|sportivi|sportklub|sport1|sport2|sportv|sport tv|sportkanal|sportdigital|eurosport|espn\w*|tsn\d*|sportsnet|supersport\w*|dazn|tudn|tyc sports|be[ i]*n sports|spotv|cricket|rugby|tennis|golf|motogp|f1 tv|racing tv|ufc|wwe|aew|nfl|nba|mlb|nhl|ppv|pay[ -]per[ -]view)\b', re.I)
US_SUFFIX = re.compile(r'\.us(?:\d+)?(?:@[^\s]+)?$', re.I)
API = 'https://iptv-org.github.io/api/channels.json'
MAX_DOWNLOAD = 512 * 1024 * 1024

def fetch(url, target):
    req = urllib.request.Request(url, headers={'User-Agent':'Universal-EPG/1.0 (XMLTV guide builder)'})
    with urllib.request.urlopen(req, timeout=120) as response, open(target, 'wb') as out:
        size = 0
        while chunk := response.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_DOWNLOAD:
                raise ValueError('Download exceeds configured size limit')
            out.write(chunk)

def timestamp(value):
    if not value:
        return None
    for fmt in ('%Y%m%d%H%M%S %z', '%Y%m%d%H%M %z', '%Y%m%d%H%M%S', '%Y%m%d%H%M'):
        try:
            t = dt.datetime.strptime(value.strip(), fmt)
            return t.replace(tzinfo=t.tzinfo or UTC).astimezone(UTC)
        except ValueError:
            pass
    return None

def format_time(t):
    return t.strftime('%Y%m%d%H%M%S +0000')

def read_xml(path):
    with open(path, 'rb') as f:
        magic = f.read(2); f.seek(0)
        stream = gzip.GzipFile(fileobj=f) if magic == b'\x1f\x8b' else f
        parser = ET.iterparse(stream, events=('start','end'))
        _, root = next(parser)
        if root.tag != 'tv':
            raise ValueError('Not an XMLTV <tv> document')
        depth = 1
        for event, elem in parser:
            if event == 'start':
                depth += 1
            else:
                if depth == 2:
                    if elem.tag in ('channel','programme'):
                        yield elem
                    root.remove(elem)
                depth -= 1

def keep_channel(cid, elem, scope, metadata, cfg):
    if cid in cfg.get('exclude_ids', []): return False
    if cid in cfg.get('include_ids', []): return True
    if scope == 'all': return True
    info = metadata.get(cid.split('@',1)[0].casefold(), {})
    if info.get('country') == 'US' or US_SUFFIX.search(cid): return True
    if 'sports' in info.get('categories', []): return True
    names = ' '.join(x.text or '' for x in elem.findall('display-name'))
    return bool(SPORT.search(names + ' ' + re.sub(r'[._-]', ' ', cid)))

def load_source(path, source, cfg, metadata, begin, end):
    channels, programmes = {}, defaultdict(list)
    aliases = cfg.get('aliases', {})
    selected = {}
    for elem in read_xml(path):
        if elem.tag == 'channel':
            old = elem.get('id','')
            if not old: continue
            cid = aliases.get(old, old)
            if keep_channel(cid, elem, source['scope'], metadata, cfg):
                selected[old] = cid
                elem.set('id', cid)
                channels.setdefault(cid, elem)
        else:
            cid = selected.get(elem.get('channel'))
            if not cid: continue
            start, stop = timestamp(elem.get('start')), timestamp(elem.get('stop'))
            if not start or not stop or stop <= start or stop <= begin or start >= end or not elem.findtext('title'):
                continue
            elem.set('channel', cid); elem.set('start', format_time(start)); elem.set('stop', format_time(stop))
            programmes[cid].append((start, stop, elem))
    return channels, programmes

def merge(channels, schedules, new_channels, new_programmes, per_channel=None):
    accepted_count = rejected_overlap_count = 0
    rejected_overlap_seconds = 0
    for cid, rows in new_programmes.items():
        accepted = schedules[cid]
        starts = [row[0] for row in accepted]
        for start, stop, elem in sorted(rows, key=lambda x:(x[0],x[1])):
            i = bisect.bisect_left(starts, start)
            conflict = None
            if i and accepted[i-1][1] > start:
                conflict = accepted[i-1]
            if i < len(accepted) and accepted[i][0] < stop:
                if conflict is None or accepted[i][0] < conflict[0]:
                    conflict = accepted[i]
            if conflict is not None:
                rejected_overlap_count += 1
                rejected_overlap_seconds += max(0, int((min(stop, conflict[1]) - max(start, conflict[0])).total_seconds()))
                continue
            starts.insert(i,start); accepted.insert(i,(start,stop,elem))
            accepted_count += 1
            if per_channel is not None: per_channel[cid] += 1
        if accepted:
            channels.setdefault(cid, new_channels[cid])
    return accepted_count, rejected_overlap_count, rejected_overlap_seconds

def build(config='sources.json', output='_site'):
    cfg = json.loads(Path(config).read_text(encoding='utf-8'))
    now = dt.datetime.now(UTC)
    begin = now - dt.timedelta(days=cfg['days_back']); end = now + dt.timedelta(days=cfg['days_ahead'])
    channels, schedules = {}, defaultdict(list)
    report = []
    provenance = defaultdict(dict)   # channel id -> {source name: programmes accepted} (published as channel-sources.json.gz)
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / 'download'
        fetch(API, p)
        metadata = {item['id'].casefold():item for item in json.loads(p.read_text(encoding='utf-8'))}
        for source in cfg['sources']:
            if not source.get('enabled'): continue
            try:
                t0 = dt.datetime.now(UTC)
                print(f"{t0:%Y-%m-%d %H:%M:%S} UTC  start  {source['name']}  {source['url']}", flush=True)
                try:
                    fetch(source['url'], p)
                finally:
                    t1 = dt.datetime.now(UTC)
                    size = p.stat().st_size if p.exists() else 0
                    print(f"{t1:%Y-%m-%d %H:%M:%S} UTC  done   {source['name']}  {(t1 - t0).total_seconds():.0f}s  {size:,} bytes", flush=True)
                ch, pg = load_source(p, source, cfg, metadata, begin, end)
                count = sum(map(len,pg.values()))
                if not count: raise ValueError('No current matching programmes')
                per = defaultdict(int)
                added, rejected, overlap_seconds = merge(channels, schedules, ch, pg, per)
                for cid, n in per.items(): provenance[cid][source['name']] = n
                report.append(f"{source['name']}: {len(ch)} selected channels; {count} programmes in date window; {added} accepted; {rejected} rejected for overlap ({overlap_seconds:,} overlapping seconds)")
            except Exception as exc:
                report.append(f"{source['name']}: FAILED ({exc})")
                print(report[-1], file=sys.stderr)
                if source.get('required'): raise
    total = sum(map(len,schedules.values()))
    if not total: raise RuntimeError('No current programmes; not publishing an empty guide')
    out = Path(output); out.mkdir(exist_ok=True)
    with gzip.open(out/'master.xml.gz','wb',compresslevel=6) as f:
        f.write(b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="Universal EPG">\n')
        for cid in sorted(channels): f.write(ET.tostring(channels[cid],encoding='utf-8')+b'\n')
        for cid in sorted(schedules):
            for _, _, elem in schedules[cid]: f.write(ET.tostring(elem,encoding='utf-8')+b'\n')
        f.write(b'</tv>\n')
    # Validate generated gzip and XML before Pages upload.
    parsed = sum(1 for e in read_xml(out/'master.xml.gz') if e.tag == 'programme')
    if parsed != total: raise RuntimeError('Output validation failed')
    with gzip.open(out/'channel-sources.json.gz','wt',encoding='utf-8') as f:
        json.dump({cid: provenance[cid] for cid in sorted(channels) if cid in provenance}, f, ensure_ascii=False, separators=(',',':'))
    summary = f'Generated {now.isoformat()}: {len(channels)} channel IDs; {total} programmes; {(out/"master.xml.gz").stat().st_size:,} bytes.'
    print(summary, *report, sep='\n')
    # Only the guide is a feed; the small landing page supplies provenance and links.
    (out/'index.html').write_text('<!doctype html><meta charset="utf-8"><title>Universal EPG</title><h1>Universal EPG</h1><p><a href="master.xml.gz">Download XMLTV guide</a></p><p>Channel classifications: <a href="https://github.com/iptv-org/database">iptv-org database</a>. Primary feed: <a href="https://github.com/dearbulut/iptv">IPTV Nexus</a>.</p>',encoding='utf-8')

if __name__ == '__main__': build()
