#!/usr/bin/env python3
"""
jam_capture — poll a CRG scoreboard and archive its game data locally.

Polls the scoreboard's /SaveJSON HTTP endpoint (CRG v4.8+ / v2023+ / v2025)
and maintains an on-disk copy of every game it sees, keyed by game id, in
CRG's own save-file format ({"state": {path: value}}). Run it for the whole
event; it follows the current game as scoreboard ops switch games (including
switching back to an earlier game) and keeps re-fetching previously seen
games so late lineup and penalty edits are captured too.

Usage:
    python3 jam_capture.py                      # scoreboard.lan:8000 -> ./scoreboard-data
    python3 jam_capture.py --host 10.0.0.5      # different scoreboard
    python3 jam_capture.py --out ~/bouts/today  # different data dir

Output layout (per game id):
    <out>/index.json                    summary of all captured games
    <out>/capture.log                   append-only log of this tool
    <out>/<game-id>/game.json           latest full game state (CRG save format)
    <out>/<game-id>/meta.json           capture metadata (teams, timestamps, ...)
    <out>/<game-id>/snapshots/<ts>.json periodic point-in-time copies

No dependencies beyond the Python 3.9+ standard library.
"""

import argparse
import hashlib
import json
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, Optional, Tuple

CAPTURE_VERSION = "1.0"
GAME_ID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
# Keys that tick on their own while a clock runs; changes to only these are
# not worth calling "edits" when re-fetching an earlier game.
CLOCK_TICK_RE = re.compile(r"\.Clock\([^)]*\)\.(Time|InvertedTime)$")


class FetchError(Exception):
    """Scoreboard could not be reached or returned an unusable response."""

    def __init__(self, message: str, not_found: bool = False):
        super().__init__(message)
        self.not_found = not_found


def utc_stamp(ts: Optional[float] = None) -> str:
    """ISO-8601 UTC timestamp, filesystem-safe variant used for snapshot names."""
    t = time.gmtime(ts if ts is not None else time.time())
    return time.strftime("%Y-%m-%dT%H-%M-%SZ", t)


def iso_now(ts: Optional[float] = None) -> str:
    t = time.gmtime(ts if ts is not None else time.time())
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", t)


def atomic_write_json(path: str, data: dict) -> None:
    """Write JSON to path via a temp file + rename so readers never see a torn file."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class Logger:
    """Console + append-only file logging with timestamps."""

    def __init__(self, log_path: Optional[str] = None):
        self.log_path = log_path
        self._fh = None
        if log_path:
            self._fh = open(log_path, "a", encoding="utf-8", buffering=1)

    def log(self, message: str, console: bool = True) -> None:
        line = "%s  %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), message)
        if console:
            print(line, flush=True)
        if self._fh:
            self._fh.write(line + "\n")

    def close(self) -> None:
        if self._fh:
            self._fh.close()
            self._fh = None


class GameRecord:
    """In-memory bookkeeping for one captured game."""

    def __init__(self, game_id: str, out_dir: str):
        self.game_id = game_id
        self.dir = os.path.join(out_dir, game_id)
        self.state_hash: Optional[str] = None
        self.significant_hash: Optional[str] = None  # ignores bare clock ticks
        self.last_refresh = 0.0    # monotonic time of last successful fetch
        self.last_snapshot = 0.0   # monotonic time of last snapshot written
        self.snapshot_dirty = False
        self.missing_since: Optional[float] = None  # monotonic; game gone from scoreboard
        self.meta: dict = {}

    @property
    def game_path(self) -> str:
        return os.path.join(self.dir, "game.json")

    @property
    def meta_path(self) -> str:
        return os.path.join(self.dir, "meta.json")

    @property
    def snapshot_dir(self) -> str:
        return os.path.join(self.dir, "snapshots")


class Capture:
    """Polls one CRG scoreboard and mirrors its games to disk."""

    def __init__(
        self,
        base_url: str,
        out_dir: str,
        interval: float = 3.0,
        snapshot_every: float = 300.0,
        refresh_every: float = 60.0,
        missing_retry: float = 600.0,
        http_timeout: float = 5.0,
        heartbeat_every: float = 60.0,
        logger: Optional[Logger] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.out_dir = out_dir
        self.interval = interval
        self.snapshot_every = snapshot_every
        self.refresh_every = refresh_every
        self.missing_retry = missing_retry
        self.http_timeout = http_timeout
        self.heartbeat_every = heartbeat_every
        self.logger = logger or Logger()

        self.games: Dict[str, GameRecord] = {}
        self.current_game_id: Optional[str] = None
        self.scoreboard_version: Optional[str] = None
        self.consecutive_failures = 0
        self.total_updates = 0
        self.last_summary: Optional[Tuple] = None
        self.last_heartbeat = 0.0
        self.last_refresh_cycle = 0.0
        self.stop_requested = False

        os.makedirs(self.out_dir, exist_ok=True)
        self._load_existing_games()

    # ------------------------------------------------------------- fetching

    def fetch_state(self, path: str) -> Dict[str, object]:
        """GET /SaveJSON?path=<path> and return the 'state' dict."""
        url = "%s/SaveJSON?path=%s" % (self.base_url, urllib.parse.quote(path, safe=""))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "nws-jam-indexer/" + CAPTURE_VERSION})
            with urllib.request.urlopen(req, timeout=self.http_timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as e:
            raise FetchError("HTTP %d from %s" % (e.code, url), not_found=(e.code == 404))
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            raise FetchError("cannot reach scoreboard: %s" % e)
        try:
            data = json.loads(body.decode("utf-8"))
            state = data["state"]
        except (ValueError, KeyError, UnicodeDecodeError) as e:
            raise FetchError("bad JSON from scoreboard: %s" % e)
        if not isinstance(state, dict):
            raise FetchError("unexpected response shape from scoreboard")
        return state

    def fetch_current_game_id(self) -> Optional[str]:
        state = self.fetch_state("ScoreBoard.CurrentGame.Game")
        version = state.get("ScoreBoard.Version(release)")
        if isinstance(version, str):
            self.scoreboard_version = version
        game_id = state.get("ScoreBoard.CurrentGame.Game")
        if isinstance(game_id, str) and game_id:
            return game_id
        return None

    def fetch_game(self, game_id: str) -> Dict[str, object]:
        state = self.fetch_state("ScoreBoard.Game(%s)" % game_id)
        # The servlet always includes ScoreBoard.Version(*); make sure the game
        # itself actually came back (deleted games return only Version keys).
        prefix = "ScoreBoard.Game(%s)" % game_id
        if not any(k.startswith(prefix) for k in state):
            raise FetchError("game %s not on scoreboard" % game_id, not_found=True)
        return state

    # ------------------------------------------------------------ persistence

    def _load_existing_games(self) -> None:
        """Pick up games captured by a previous run so refresh + dedupe still work."""
        try:
            entries = os.listdir(self.out_dir)
        except OSError:
            return
        for name in entries:
            if not GAME_ID_RE.match(name):
                continue
            rec = GameRecord(name, self.out_dir)
            if os.path.exists(rec.game_path):
                try:
                    with open(rec.game_path, encoding="utf-8") as f:
                        state = json.load(f)["state"]
                    rec.state_hash = self._hash_state(state)
                    rec.significant_hash = self._hash_significant(state)
                except (OSError, ValueError, KeyError):
                    rec.state_hash = None
            if os.path.exists(rec.meta_path):
                try:
                    with open(rec.meta_path, encoding="utf-8") as f:
                        rec.meta = json.load(f)
                except (OSError, ValueError):
                    rec.meta = {}
            self.games[name] = rec
        if self.games:
            self.logger.log("resuming: found %d previously captured game(s) in %s"
                            % (len(self.games), self.out_dir))

    @staticmethod
    def _hash_state(state: Dict[str, object]) -> str:
        payload = json.dumps(state, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    @staticmethod
    def _hash_significant(state: Dict[str, object]) -> str:
        trimmed = {k: v for k, v in state.items() if not CLOCK_TICK_RE.search(k)}
        return Capture._hash_state(trimmed)

    @staticmethod
    def _game_summary(game_id: str, state: Dict[str, object]) -> dict:
        g = "ScoreBoard.Game(%s)" % game_id

        def get(suffix, default=None):
            return state.get(g + suffix, default)

        if get(".InJam"):
            phase = "JAM"
        elif get(".Clock(Timeout).Running"):
            phase = "TIMEOUT"
        elif get(".Clock(Lineup).Running"):
            phase = "LINEUP"
        elif get(".Clock(Intermission).Running"):
            phase = "INTERMISSION"
        else:
            phase = str(get(".State") or "?")

        return {
            "phase": phase,
            "name": get(".Name"),
            "filename": get(".Filename"),
            "state": get(".State"),
            "teams": [get(".Team(1).Name"), get(".Team(2).Name")],
            "scores": [get(".Team(1).Score"), get(".Team(2).Score")],
            "period": get(".CurrentPeriodNumber"),
            "jam": get(".Clock(Jam).Number"),
            "in_jam": get(".InJam"),
            "event_date": get(".EventInfo(Date)"),
            "event_start_time": get(".EventInfo(StartTime)"),
        }

    def update_game(self, game_id: str, state: Dict[str, object], is_current: bool) -> bool:
        """Persist a freshly fetched game state. Returns True if data changed."""
        now = time.monotonic()
        rec = self.games.get(game_id)
        if rec is None:
            rec = GameRecord(game_id, self.out_dir)
            self.games[game_id] = rec
        rec.last_refresh = now
        rec.missing_since = None

        new_hash = self._hash_state(state)
        if new_hash == rec.state_hash:
            return False
        sig_hash = self._hash_significant(state)
        significant = sig_hash != rec.significant_hash

        os.makedirs(rec.dir, exist_ok=True)
        atomic_write_json(rec.game_path, {"state": state})
        rec.state_hash = new_hash
        rec.significant_hash = sig_hash
        rec.snapshot_dirty = True
        self.total_updates += 1

        summary = self._game_summary(game_id, state)
        meta = rec.meta or {}
        meta.setdefault("game_id", game_id)
        meta.setdefault("first_captured", iso_now())
        meta.update({
            "last_updated": iso_now(),
            "updates": int(meta.get("updates", 0)) + 1,
            "scoreboard": self.base_url,
            "scoreboard_version": self.scoreboard_version,
            "capture_version": CAPTURE_VERSION,
            "summary": summary,
        })
        rec.meta = meta
        atomic_write_json(rec.meta_path, meta)
        self._write_index()

        if is_current:
            self._log_status_line(game_id, summary)
        self._maybe_snapshot(rec)
        return significant

    def _maybe_snapshot(self, rec: GameRecord, force: bool = False) -> None:
        if not rec.snapshot_dirty:
            return
        now = time.monotonic()
        if not force and (now - rec.last_snapshot) < self.snapshot_every:
            return
        if rec.state_hash is None or not os.path.exists(rec.game_path):
            return
        os.makedirs(rec.snapshot_dir, exist_ok=True)
        snap_path = os.path.join(rec.snapshot_dir, utc_stamp() + ".json")
        try:
            with open(rec.game_path, "rb") as src:
                data = src.read()
            tmp = snap_path + ".tmp"
            with open(tmp, "wb") as dst:
                dst.write(data)
            os.replace(tmp, snap_path)
            rec.last_snapshot = now
            rec.snapshot_dirty = False
            self.logger.log("snapshot %s -> %s" % (rec.game_id[:8], os.path.basename(snap_path)),
                            console=False)
        except OSError as e:
            self.logger.log("WARNING: snapshot failed for %s: %s" % (rec.game_id[:8], e))

    def _write_index(self) -> None:
        index = {
            "captured_from": self.base_url,
            "scoreboard_version": self.scoreboard_version,
            "capture_version": CAPTURE_VERSION,
            "updated": iso_now(),
            "current_game": self.current_game_id,
            "games": {
                gid: {
                    "summary": rec.meta.get("summary", {}),
                    "first_captured": rec.meta.get("first_captured"),
                    "last_updated": rec.meta.get("last_updated"),
                    "present_on_scoreboard": rec.missing_since is None,
                }
                for gid, rec in self.games.items()
            },
        }
        atomic_write_json(os.path.join(self.out_dir, "index.json"), index)

    # --------------------------------------------------------------- logging

    def _log_status_line(self, game_id: str, summary: dict) -> None:
        key = (
            game_id,
            summary.get("state"),
            summary.get("phase"),
            summary.get("period"),
            summary.get("jam"),
            tuple(summary.get("scores") or ()),
            tuple(summary.get("teams") or ()),
        )
        if key == self.last_summary:
            return
        self.last_summary = key
        phase = summary.get("phase") or "?"
        teams = summary.get("teams") or ["?", "?"]
        scores = summary.get("scores") or ["?", "?"]
        self.logger.log("P%s J%s %-8s | %s %s - %s %s | game %s" % (
            summary.get("period", "?"), summary.get("jam", "?"), phase,
            teams[0], scores[0], scores[1], teams[1], game_id[:8]))

    def _heartbeat(self) -> None:
        now = time.monotonic()
        if (now - self.last_heartbeat) < self.heartbeat_every:
            return
        self.last_heartbeat = now
        gid = (self.current_game_id or "none")[:8]
        self.logger.log("capturing (game %s, %d game(s) on disk, %d update(s) written)"
                        % (gid, len(self.games), self.total_updates))

    # ----------------------------------------------------------- poll cycle

    def poll_once(self) -> None:
        """One capture cycle: current game, then maybe one background refresh."""
        try:
            game_id = self.fetch_current_game_id()
            if game_id != self.current_game_id:
                self._handle_game_switch(game_id)
            if game_id is not None:
                state = self.fetch_game(game_id)
                self.update_game(game_id, state, is_current=True)
            self._note_success()
        except FetchError as e:
            self._note_failure(e)
            return
        self._refresh_background_game()
        self._heartbeat()

    def _handle_game_switch(self, new_id: Optional[str]) -> None:
        old_id = self.current_game_id
        if old_id and old_id in self.games:
            # Preserve the final state of the game we're leaving.
            self._maybe_snapshot(self.games[old_id], force=True)
        self.current_game_id = new_id
        self.last_summary = None
        if new_id is None:
            self.logger.log("scoreboard reports no current game")
        elif new_id in self.games and old_id is not None:
            self.logger.log("switched BACK to previously captured game %s" % new_id[:8])
        else:
            self.logger.log("current game: %s" % new_id)

    def _refresh_background_game(self) -> None:
        """Re-fetch one previously captured, non-current game per refresh window.

        Lineups and penalties are often entered or corrected after the next
        game has started; this keeps earlier games' files up to date.
        """
        now = time.monotonic()
        if (now - self.last_refresh_cycle) < self.refresh_every:
            return
        candidates = []
        for gid, rec in self.games.items():
            if gid == self.current_game_id:
                continue
            if rec.missing_since is not None and (now - rec.missing_since) < self.missing_retry:
                continue
            candidates.append(rec)
        if not candidates:
            return
        self.last_refresh_cycle = now
        rec = min(candidates, key=lambda r: r.last_refresh)
        try:
            state = self.fetch_game(rec.game_id)
        except FetchError as e:
            if e.not_found:
                if rec.missing_since is None:
                    self.logger.log("game %s no longer on scoreboard; keeping local copy"
                                    % rec.game_id[:8])
                rec.missing_since = now
                self._write_index()
            # Connectivity errors: the main poll path will report those.
            return
        if self.update_game(rec.game_id, state, is_current=False):
            self.logger.log("picked up edits to earlier game %s" % rec.game_id[:8])

    def _note_success(self) -> None:
        if self.consecutive_failures:
            self.logger.log("scoreboard connection restored")
        self.consecutive_failures = 0

    def _note_failure(self, err: FetchError) -> None:
        self.consecutive_failures += 1
        # Log the first failure, then remind once a minute-ish, not every poll.
        remind_every = max(1, int(60 / max(self.interval, 0.1)))
        if self.consecutive_failures == 1 or self.consecutive_failures % remind_every == 0:
            self.logger.log("WARNING: %s (attempt %d; will keep retrying)"
                            % (err, self.consecutive_failures))

    # ----------------------------------------------------------------- main

    def shutdown(self) -> None:
        for rec in self.games.values():
            self._maybe_snapshot(rec, force=True)
        self._write_index()
        self.logger.log("capture stopped (%d game(s), %d update(s) written)"
                        % (len(self.games), self.total_updates))

    def run(self) -> None:
        self.logger.log("polling %s every %.1fs -> %s"
                        % (self.base_url, self.interval, os.path.abspath(self.out_dir)))
        while not self.stop_requested:
            started = time.monotonic()
            self.poll_once()
            if self.stop_requested:
                break
            elapsed = time.monotonic() - started
            delay = max(0.2, self.interval - elapsed)
            # Sleep in small slices so Ctrl-C / SIGTERM stops promptly.
            end = time.monotonic() + delay
            while not self.stop_requested and time.monotonic() < end:
                time.sleep(min(0.2, max(0.0, end - time.monotonic())))
        self.shutdown()


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Capture CRG scoreboard game data (jams, lineups, penalties) by polling.")
    p.add_argument("--host", default="scoreboard.lan",
                   help="scoreboard hostname or host:port (default: %(default)s)")
    p.add_argument("--port", type=int, default=8000,
                   help="scoreboard port, ignored if --host includes one (default: %(default)s)")
    p.add_argument("--out", default="./scoreboard-data",
                   help="output data directory (default: %(default)s)")
    p.add_argument("--interval", type=float, default=3.0,
                   help="seconds between polls of the current game (default: %(default)s)")
    p.add_argument("--snapshot-every", type=float, default=300.0,
                   help="seconds between point-in-time snapshots per game (default: %(default)s)")
    p.add_argument("--refresh-every", type=float, default=60.0,
                   help="seconds between re-fetches of earlier games (default: %(default)s)")
    p.add_argument("--http-timeout", type=float, default=5.0,
                   help="HTTP request timeout in seconds (default: %(default)s)")
    p.add_argument("--once", action="store_true",
                   help="poll a single cycle and exit (for testing)")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    host = args.host
    if ":" in host:
        base_url = "http://" + host
    else:
        base_url = "http://%s:%d" % (host, args.port)

    out_dir = os.path.expanduser(args.out)
    os.makedirs(out_dir, exist_ok=True)
    logger = Logger(os.path.join(out_dir, "capture.log"))
    capture = Capture(
        base_url=base_url,
        out_dir=out_dir,
        interval=args.interval,
        snapshot_every=args.snapshot_every,
        refresh_every=args.refresh_every,
        http_timeout=args.http_timeout,
        logger=logger,
    )

    def request_stop(signum, frame):
        capture.stop_requested = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    try:
        if args.once:
            capture.poll_once()
            capture.shutdown()
        else:
            capture.run()
    finally:
        logger.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
