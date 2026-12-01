# EPG curator

Builds a curated XMLTV guide for each IPTV playlist from the Universal EPG (`master.xml.gz`) in the same workflow run, and publishes it next to it on GitHub Pages. Playlists are read only, never changed.

## What it does

For each playlist in `config/playlists.yml`:

1. **Reads the live channels.** Movies and series are skipped.
2. **Classifies each channel:**
   - US channels and US sports get full matching.
   - International sports are matched automatically.
   - All other channels are ignored.
   - 24/7, on-demand and numbered PPV channels are marked "no EPG expected".
3. **Groups duplicates under one parent.** For example, `US - ESPN FHD`, `US - ESPN HD ◉` and `US - ESPN UHD` become parent `name:espn`.
   - Locals are grouped by call sign and network (`local:WSAZ:nbc`).
   - Team channels are grouped by league and team (`team:NFL:texans`).
4. **Finds EPG candidates for each parent**, using call sign (+ network), tvg-id, name, renamed-channel aliases, partial names and fuzzy names.
5. **Cross-checks the candidates' schedules** against each other:
   - Mislabeled channels and feeds with a time-zone error are rejected.
   - East/West feeds are recognized (a West feed with no West listing uses the East schedule +3h).
6. **Builds event channels** (`ESPN+ 066 : A @ B NOV 30 – 7:00 PM ET`) from the event and start time in the channel name.
7. **Writes a guide entry for every child**, under the identifier the player uses: its `tvg-id`, or `tvg-name` when there is no tvg-id.

## How it runs

| Where | When | What |
|---|---|---|
| Your PC (task "EPG Curator") | Daily 4:00 AM | Downloads the playlists and `master.xml.gz`, matches every channel, uploads `maps/<name>.json` |
| GitHub (this workflow) | Every 6 h and on each map upload | Builds `epg/<name>.xml.gz` from the maps and the new `master.xml.gz` |

Playlist links stay on the PC (`%USERPROFILE%\EPGCurator\settings.json`); the maps hold only channel ids.

| Output | Where |
|---|---|
| Curated guide | `https://thetinkersmith.github.io/UniversalEPG/epg/<name>.xml.gz` |
| Match report | PC: `%USERPROFILE%\EPGCurator\repo\epg-reports\<name>\review.md` |
| Run log | PC: `%USERPROFILE%\EPGCurator\logs` |

Each map lists, per guide id, the chosen universal EPG channel plus up to two backups that carried the same schedule; GitHub uses the first one that has listings. Event channels carry the events read from the playlist at the PC run.

## Adding a playlist

1. Add it to `config/playlists.yml`:
   ```yaml
     - name: living-room
       playlist: ${LIVING_ROOM_PLAYLIST_URL}
   ```
2. Add it to `%USERPROFILE%\EPGCurator\settings.json` under `playlists`: `{"name": "living-room", "url": "<M3U link>"}`.

## Decisions

`config/decisions.yml` overrides the automatic match for any parent key shown in `review.md`. It applies to every playlist.

```yaml
"local:KMBC:metv": KMBC-DT2.us_locals1          # use this EPG channel
"name:usa network west": {id: usanetwork.us, shift: 3}
"name:bosch": none                              # leave out of the guide
```

`config/aliases.yml` holds renamed channels (`at&t sportsnet pittsburgh` → `sportsnet pittsburgh`) as regex → replacement on the normalised name.

## Settings (`config/playlists.yml`)

| Setting | Default | Meaning |
|---|---|---|
| `keep_past_hours` | 6 | Drop programmes that ended more than N hours ago |
| `max_days` | 7 | Drop programmes starting more than N days ahead |
| `intl_sports` | true | Match international sports channels |
| `fuzzy_accept` | 88 | Minimum fuzzy name score for a candidate |
| `max_offset_hours` | 12 | Largest time-zone error searched for in schedule cross-checks |
| `event_hours` | 3 | Length given to a parsed event |
| `event_lead_hours` | 24 | "Upcoming: …" block shown before an event |
| `event_filler` | false | "No event scheduled" listing on empty event channels |
| `exclude_epg_suffixes` | v, v2, v3, dko, rtv, vig, p13, sxm, dummy | EPG id suffixes never used (other providers' event slots, radio) |

A playlist entry can carry its own `settings:` and `decisions:` file.

## Run by hand

```
cd %USERPROFILE%\EPGCurator
powershell -ExecutionPolicy Bypass -File .\Run-EPGCurator.ps1
```
