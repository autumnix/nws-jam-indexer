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
- **Scoreboard restarts / network drops / disk hiccups** are survived: the tool retries forever, logs when the connection is lost and restored, and a last-resort guard keeps the poll loop alive through anything unexpected.
- **macOS sleep is prevented** automatically (`caffeinate` is spawned for the life of the process; disable with `--no-caffeinate`). Still don't close the lid. If the system does manage to sleep, a loud `CAPTURE GAP` warning is logged on wake.
- **Roster check**: if the current game has no skater rosters loaded (teams not connected on the scoreboard), a warning is logged and repeated — fix it at the scoreboard before first whistle or lineups will be nameless. `ScoreBoard.PreparedTeam` rosters are captured to `prepared_teams.json` as a fallback.
- **Accidental double-start is refused**: a lock file prevents two captures from fighting over the same output directory.
- Stop with Ctrl-C when the event is over (a final snapshot of every game is written on the way out). A dying terminal or dropped SSH session will *not* kill the capture (SIGHUP is ignored).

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
| `--no-caffeinate` | off | Don't spawn `caffeinate` to keep macOS awake |
| `--once` | off | Poll one cycle and exit (connectivity check) |

A quick pre-event connectivity check:

```bash
python3 jam_capture.py --once
```

## Output layout

```
scoreboard-data/
├── index.json                  # all captured games at a glance
├── prepared_teams.json         # ScoreBoard.PreparedTeam rosters (skater names/numbers)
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

## Chapter rendering

Not built yet — the next phase adds a renderer (reusing the nws-bout-indexer web GUI) that takes a captured game directory plus the video's start wall-time and emits the YouTube chapters file per the [bout post-processing spec](https://github.com/autumnix/nws-bout-indexer/blob/main/Bout%20Post%20Processing%20Specs.txt).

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
