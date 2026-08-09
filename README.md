# nws-jam-indexer

Capture roller derby game data from a [CRG scoreboard](https://github.com/rollerderby/scoreboard) during a livestream, for later generation of YouTube chapter markers (jams, timeouts, lineups, penalties).

This replaces the OCR approach of [nws-bout-indexer](https://github.com/autumnix/nws-bout-indexer): instead of reading the scoreboard overlay out of video frames, `jam_capture.py` polls the scoreboard's own JSON API during the bout and archives the authoritative data — jam wall-clock start/end times, period clocks, timeout records, per-jam lineups, rosters, and penalties — in CRG's native save format.

## Capture (run this during the bout)

```bash
python3 jam_capture.py
```

That's it. Defaults poll `scoreboard.lan:8000` every 3 seconds and write to `./scoreboard-data/` in the current directory. Start it before the first game and leave it running for the whole event:

- **Multiple games in a row** are handled automatically — data is stored per game id, and the tool follows along as scoreboard ops switch games, including switching *back* to an earlier game after a mix-up or crash.
- **Late lineup and penalty entries** are picked up automatically. Every poll re-fetches the full game state, and earlier (non-current) games are re-checked once a minute, so stats corrections entered after the next game started still land in the archive.
- **Scoreboard restarts / network drops** are survived: the tool retries forever and logs when the connection is lost and restored.
- Stop with Ctrl-C when the event is over (a final snapshot of every game is written on the way out).

Requirements: Python 3.9+ standard library only. Works with CRG v4.8 or newer (verified against v2025.9).

### Options

| Flag | Default | Description |
|------|---------|-------------|
| `--host` | `scoreboard.lan` | Scoreboard hostname or `host:port` |
| `--port` | `8000` | Scoreboard port (ignored if `--host` has one) |
| `--out` | `./scoreboard-data` | Output data directory |
| `--interval` | `3` | Seconds between polls of the current game |
| `--snapshot-every` | `300` | Seconds between point-in-time snapshots per game |
| `--refresh-every` | `60` | Seconds between re-fetches of earlier games |
| `--http-timeout` | `5` | HTTP request timeout in seconds |
| `--once` | off | Poll one cycle and exit (connectivity check) |

A quick pre-event connectivity check:

```bash
python3 jam_capture.py --once
```

## Output layout

```
scoreboard-data/
├── index.json                  # all captured games at a glance
├── capture.log                 # everything the tool did, timestamped
└── <game-id>/                  # one directory per CRG game id (uuid)
    ├── game.json               # latest full game state, CRG save format
    ├── meta.json               # capture metadata (teams, timestamps, update count)
    └── snapshots/
        └── 2026-08-08T19-30-00Z.json   # periodic point-in-time copies
```

`game.json` is the same `{"state": {path: value}}` format CRG itself uses for its autosaves and `STATS-*.json` exports, so it can be loaded back into a scoreboard or processed by any CRG-aware tooling. Everything the chapter renderer needs is in there:

- `...Period(p).Jam(j).WalltimeStart` / `WalltimeEnd` — epoch-ms jam boundaries
- `...Period(p).Jam(j).PeriodClockDisplayEnd` — period clock readings
- `...Period(p).Timeout(id).*` — timeouts with walltimes, owner, review info
- `...Jam(j).TeamJam(t).Fielding(pos).*` — lineups (jammer/pivot/blockers, star passes)
- `...Team(t).Skater(id).*` — rosters and penalties

## Chapter rendering (run this after the bout)

Turn a captured game into a YouTube chapters block. Web GUI:

```bash
python3 web.py          # then open http://localhost:9100
```

Point it at the `scoreboard-data` directory, pick the game, tell it where the
first jam starts in your video, choose options, render, copy. The character
counter tracks YouTube's 5000-character description limit.

Or from the command line:

```bash
python3 chapter_renderer.py ./scoreboard-data --game <id> --p1j1-at 3:39 --numbers --penalties
```

Output follows the [bout post-processing spec](https://github.com/autumnix/nws-bout-indexer/blob/main/Bout%20Post%20Processing%20Specs.txt):

```
Period 1:
00:03:39 P1J01 [29m57s]
Texecutioners: 218*XM | 34^ | 55 | 89 | 12
Hell Marys: 1837* | 21^ | 7 | 88 | 90

00:14:42 Official Timeout [12m48s]
00:15:48 P1J03 (Post Timeout) [12m08s]
...
```

### Sync

Scoreboard wall-clock times are mapped to video timestamps one of two ways:

- **First jam anchor** (recommended): scrub the video to the first jam's
  starting whistle and enter that video timestamp (`--p1j1-at 3:39`). Immune
  to clock skew between the scoreboard laptop and the recording machine.
- **Wall-clock start**: the scoreboard-clock time at video 00:00
  (`--video-start "2026-08-08 19:00:03"`).

Per the spec, chapters land where each jam's lineup phase begins (the previous
jam's end, or the timeout's end for post-timeout jams) so viewers see the
lineups form; only the first jam of each period uses the whistle itself.

### Rendering options

| GUI checkbox | CLI flag | Effect |
|--------------|----------|--------|
| Include timeouts *(on)* | `--no-timeouts` | Timeout/review chapter entries; drop them to shrink the description ("(Post Timeout)" jam annotations are kept either way) |
| Include lineups *(on)* | `--no-lineups` | Fielded skaters under each jam, jammer first — `*` marks the jammer, `^` the pivot |
| Include period clock *(on)* | `--no-period-clock` | `[14m06s]` period clock after each entry |
| Player numbers *(off)* | `--numbers` | `218* \| 34^ \| 55 …` instead of skater names — much more compact |
| Penalty letters *(off)* | `--penalties` | Append that jam's penalty codes to the offender, e.g. `218*XM` |
| 00:00 Intro line *(on)* | `--no-intro` | YouTube only activates chapters when the first timestamp is 00:00 |
| Legend line *(on)* | `--no-legend` | One line explaining `*` / `^` / penalty letters to viewers |

## Development

```bash
# unit tests (mock scoreboard, no CRG needed)
python3 -m unittest discover -s tests -v

# end-to-end against a real CRG instance you are OK mutating
# (starts jams, takes timeouts, enters penalties, switches games)
python3 tools/e2e_test.py --host localhost:8000
```

`tools/ws_mini.py` is a minimal stdlib WebSocket client used only by the e2e test to drive the scoreboard the way operator UIs do.

## License

MIT
