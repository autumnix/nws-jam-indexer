#!/usr/bin/env python3
"""
chapter_renderer — turn captured CRG game data into YouTube chapter markers.

Reads a game captured by jam_capture.py (CRG save format, {"state": {...}})
and emits a chapters text block per the nws bout post-processing spec:

    Period 1:
    00:03:39 P1J01 [29m57s]
    Texecutioners: 218* | 34^ | 55 | 89 | 12
    Hell Marys: 1837* | 21^ | 7 | 88 | 90

    00:14:42 Official Timeout [12m48s]
    00:15:48 P1J08 (Post Timeout) [12m08s]
    ...

Wall-clock jam times from the scoreboard are mapped to video timestamps via
either the video's start wall-time or (more robustly) an anchor: the video
timestamp at which Period 1 Jam 1 starts.

Options: drop timeout entries, player numbers instead of names, jammer marked
``218*`` / pivot ``218^``, and per-jam penalty letters appended (``218*XM``).

Usage (CLI; the web GUI in web.py wraps the same code):
    python3 chapter_renderer.py <game.json | game dir | data dir> \
        --p1j1-at 3:39 [--numbers] [--no-timeouts] [--penalties] ...

No dependencies beyond the Python 3.9+ standard library.
"""

import argparse
import json
import os
import re
import sys
import time
from typing import Dict, List, Optional

GAME_PREFIX_RE = re.compile(r"^ScoreBoard\.Game\(([^)]+)\)\.")
PERIOD_JAM_RE = re.compile(r"\.Period\((\d+)\)\.Jam\((\d+)\)\.")
PERIOD_TIMEOUT_RE = re.compile(r"\.Period\((\d+)\)\.Timeout\(([^)]+)\)\.")
FIELDING_RE = re.compile(
    r"\.Period\((\d+)\)\.Jam\((\d+)\)\.TeamJam\((\d)\)\.Fielding\(([^)]+)\)\.")
SKATER_RE = re.compile(r"\.Team\((\d)\)\.Skater\(([^)]+)\)\.")
PENALTY_RE = re.compile(r"\.Team\((\d)\)\.Skater\(([^)]+)\)\.Penalty\(([^)]+)\)\.")
PREPARED_SKATER_RE = re.compile(
    r"^ScoreBoard\.PreparedTeam\([^)]+\)\.Skater\(([^)]+)\)\.(Name|RosterNumber)$")

POSITION_ORDER = ["Jammer", "Pivot", "Blocker1", "Blocker2", "Blocker3"]
POSITION_MARKS = {"Jammer": "*", "Pivot": "^"}


class RenderError(Exception):
    """Input data is missing or unusable."""


# ---------------------------------------------------------------- data model


class Skater:
    def __init__(self, uuid: str, number: str = "", name: str = ""):
        self.uuid = uuid
        self.number = number
        self.name = name


class FieldedSkater:
    def __init__(self, position: str, number: str = "", uuid: str = ""):
        self.position = position
        self.number = number  # roster number as shown on the scoreboard
        self.uuid = uuid
        self.not_fielded = False


class Jam:
    def __init__(self, period: int, number: int):
        self.period = period
        self.number = number
        self.walltime_start = 0
        self.walltime_end = 0
        self.period_clock_elapsed_start = 0
        self.period_clock_elapsed_end: Optional[int] = None
        self.star_pass = False
        # team number (1/2) -> position -> FieldedSkater
        self.fieldings: Dict[int, Dict[str, FieldedSkater]] = {1: {}, 2: {}}

    kind = "jam"


class Timeout:
    def __init__(self, period: int, tid: str):
        self.period = period
        self.id = tid
        self.walltime_start = 0
        self.walltime_end = 0
        self.period_clock_elapsed_start = 0
        self.period_clock_elapsed_end: Optional[int] = None
        self.owner = ""
        self.review = False

    kind = "timeout"


class Penalty:
    def __init__(self, team: int, skater_uuid: str, pid: str):
        self.team = team
        self.skater_uuid = skater_uuid
        self.id = pid
        self.code = ""
        self.period = 0
        self.jam = 0
        self.number = 0


class GameData:
    """Parsed view of one captured CRG game."""

    def __init__(self, game_id: str):
        self.game_id = game_id
        self.team_names = {1: "Team 1", 2: "Team 2"}
        self.skaters: Dict[int, Dict[str, Skater]] = {1: {}, 2: {}}
        self.prepared_skaters: Dict[str, Skater] = {}
        self.jams: List[Jam] = []
        self.timeouts: List[Timeout] = []
        self.penalties: List[Penalty] = []
        self.period_max_ms = 30 * 60 * 1000

    def periods(self) -> List[int]:
        return sorted({j.period for j in self.jams})

    def skater_by_uuid(self, uuid: str) -> Optional[Skater]:
        for team in (1, 2):
            if uuid in self.skaters[team]:
                return self.skaters[team][uuid]
        return self.prepared_skaters.get(uuid)


# ------------------------------------------------------------------- loading


def resolve_game_path(path: str, game_id: Optional[str] = None) -> str:
    """Accept a game.json file, a game directory, or a capture data directory."""
    path = os.path.expanduser(path)
    if os.path.isfile(path):
        return path
    if os.path.isdir(path):
        direct = os.path.join(path, "game.json")
        if os.path.isfile(direct):
            return direct
        if game_id:
            candidate = os.path.join(path, game_id, "game.json")
            if os.path.isfile(candidate):
                return candidate
            raise RenderError("game %s not found under %s" % (game_id, path))
        games = list_games(path)
        if len(games) == 1:
            return os.path.join(path, games[0]["game_id"], "game.json")
        if not games:
            raise RenderError("no captured games found in %s" % path)
        raise RenderError(
            "multiple games in %s; pick one: %s"
            % (path, ", ".join(g["game_id"] for g in games)))
    raise RenderError("no such file or directory: %s" % path)


def list_games(data_dir: str) -> List[dict]:
    """Enumerate captured games in a jam_capture output directory."""
    data_dir = os.path.expanduser(data_dir)
    games = []
    if os.path.isfile(os.path.join(data_dir, "game.json")):
        # The directory IS a single game's folder.
        info = {"game_id": "", "name": os.path.basename(data_dir.rstrip("/")),
                "start": None}
        try:
            with open(os.path.join(data_dir, "meta.json"), encoding="utf-8") as f:
                summary = json.load(f).get("summary", {})
            info["name"] = summary.get("name") or info["name"]
            info["teams"] = summary.get("teams")
            info["state"] = summary.get("state")
            info["event_date"] = summary.get("event_date")
        except (OSError, ValueError):
            pass
        return [info]
    try:
        entries = sorted(os.listdir(data_dir))
    except OSError as e:
        raise RenderError("cannot read %s: %s" % (data_dir, e))
    for name in entries:
        game_path = os.path.join(data_dir, name, "game.json")
        if not os.path.isfile(game_path):
            continue
        info = {"game_id": name, "name": name, "start": None}
        meta_path = os.path.join(data_dir, name, "meta.json")
        try:
            with open(meta_path, encoding="utf-8") as f:
                summary = json.load(f).get("summary", {})
            info["name"] = summary.get("name") or name
            info["teams"] = summary.get("teams")
            info["state"] = summary.get("state")
            info["event_date"] = summary.get("event_date")
        except (OSError, ValueError):
            pass
        games.append(info)
    return games


def load_game(game_json_path: str,
              prepared_teams_path: Optional[str] = None) -> GameData:
    try:
        with open(game_json_path, encoding="utf-8") as f:
            state = json.load(f)["state"]
    except (OSError, ValueError, KeyError) as e:
        raise RenderError("cannot load %s: %s" % (game_json_path, e))

    game_id = None
    for key in state:
        m = GAME_PREFIX_RE.match(key)
        if m:
            game_id = m.group(1)
            break
    if not game_id:
        raise RenderError("no ScoreBoard.Game(...) keys in %s" % game_json_path)

    g = "ScoreBoard.Game(%s)" % game_id
    data = GameData(game_id)

    for team in (1, 2):
        name = state.get("%s.Team(%d).Name" % (g, team))
        if isinstance(name, str) and name:
            data.team_names[team] = name

    max_ms = state.get(g + ".Clock(Period).MaximumTime")
    if isinstance(max_ms, int) and max_ms > 0:
        data.period_max_ms = max_ms

    jams: Dict[tuple, Jam] = {}
    timeouts: Dict[tuple, Timeout] = {}
    penalties: Dict[tuple, Penalty] = {}

    for key, value in state.items():
        if not key.startswith(g):
            continue
        rest = key[len(g):]

        m = PENALTY_RE.match(rest)
        if m:
            team, sid, pid = int(m.group(1)), m.group(2), m.group(3)
            if pid == "0":
                # Penalty(0) is CRG's reserved foul-out/expulsion marker
                # (Skater.FO_EXP_ID), not a real penalty for letter output.
                continue
            pen = penalties.setdefault((team, sid, pid), Penalty(team, sid, pid))
            field = rest[m.end():]
            if field == "Code":
                pen.code = str(value)
            elif field == "PeriodNumber":
                pen.period = int(value or 0)
            elif field == "JamNumber":
                pen.jam = int(value or 0)
            elif field == "Number":
                pen.number = int(value or 0)
            continue

        m = SKATER_RE.match(rest)
        if m:
            team, sid = int(m.group(1)), m.group(2)
            field = rest[m.end():]
            if field in ("Name", "RosterNumber"):
                sk = data.skaters[team].setdefault(sid, Skater(sid))
                if field == "Name":
                    sk.name = str(value)
                else:
                    sk.number = str(value)
            continue

        m = FIELDING_RE.match(rest)
        if m:
            period, jam_no, team, pos = (int(m.group(1)), int(m.group(2)),
                                         int(m.group(3)), m.group(4))
            if period < 1:
                continue
            jam = jams.setdefault((period, jam_no), Jam(period, jam_no))
            fielded = jam.fieldings[team].setdefault(pos, FieldedSkater(pos))
            field = rest[m.end():]
            if field == "SkaterNumber":
                fielded.number = str(value)
            elif field == "Skater":
                fielded.uuid = str(value)
            elif field == "NotFielded" and value:
                # Flag, not a field clear: key order in the save is not
                # guaranteed, so SkaterNumber may arrive after NotFielded.
                fielded.not_fielded = True
            continue

        m = PERIOD_JAM_RE.search(rest)
        if m:
            period, jam_no = int(m.group(1)), int(m.group(2))
            if period < 1:
                continue
            jam = jams.setdefault((period, jam_no), Jam(period, jam_no))
            field = rest[m.end():]
            if field == "WalltimeStart":
                jam.walltime_start = int(value or 0)
            elif field == "WalltimeEnd":
                jam.walltime_end = int(value or 0)
            elif field == "PeriodClockElapsedStart":
                jam.period_clock_elapsed_start = int(value or 0)
            elif field == "PeriodClockElapsedEnd":
                jam.period_clock_elapsed_end = int(value or 0)
            elif field == "StarPass":
                jam.star_pass = bool(value)
            continue

        m = PERIOD_TIMEOUT_RE.search(rest)
        if m:
            period, tid = int(m.group(1)), m.group(2)
            if period < 1 or tid == "noTimeout":
                continue
            to = timeouts.setdefault((period, tid), Timeout(period, tid))
            field = rest[m.end():]
            if field == "WalltimeStart":
                to.walltime_start = int(value or 0)
            elif field == "WalltimeEnd":
                to.walltime_end = int(value or 0)
            elif field == "PeriodClockElapsedStart":
                to.period_clock_elapsed_start = int(value or 0)
            elif field == "PeriodClockElapsedEnd":
                to.period_clock_elapsed_end = int(value or 0)
            elif field == "Owner":
                to.owner = str(value)
            elif field == "Review":
                to.review = bool(value)
            continue

    data.jams = sorted((j for j in jams.values() if j.walltime_start > 0),
                       key=lambda j: j.walltime_start)
    data.timeouts = sorted((t for t in timeouts.values() if t.walltime_start > 0),
                           key=lambda t: t.walltime_start)
    data.penalties = list(penalties.values())

    if prepared_teams_path and os.path.isfile(prepared_teams_path):
        try:
            with open(prepared_teams_path, encoding="utf-8") as f:
                pstate = f.read()
            pstate = json.loads(pstate)["state"]
            for key, value in pstate.items():
                m = PREPARED_SKATER_RE.match(key)
                if m:
                    sid, field = m.group(1), m.group(2)
                    sk = data.prepared_skaters.setdefault(sid, Skater(sid))
                    if field == "Name":
                        sk.name = str(value)
                    else:
                        sk.number = str(value)
        except (OSError, ValueError, KeyError):
            pass  # prepared teams are a best-effort fallback

    return data


# ----------------------------------------------------------------- rendering


class RenderOptions:
    def __init__(
        self,
        video_start_ms: Optional[int] = None,
        anchor_video_seconds: Optional[float] = None,
        include_lineups: bool = True,
        include_period_clock: bool = True,
        include_timeouts: bool = True,
        use_numbers: bool = False,
        penalty_letters: bool = False,
        include_intro: bool = True,
        include_legend: bool = True,
        team1_label: str = "",
        team2_label: str = "",
    ):
        self.video_start_ms = video_start_ms
        self.anchor_video_seconds = anchor_video_seconds
        self.include_lineups = include_lineups
        self.include_period_clock = include_period_clock
        self.include_timeouts = include_timeouts
        self.use_numbers = use_numbers
        self.penalty_letters = penalty_letters
        self.include_intro = include_intro
        self.include_legend = include_legend
        self.team1_label = team1_label
        self.team2_label = team2_label


def fmt_video_ts(seconds: float) -> str:
    seconds = int(seconds)
    return "%02d:%02d:%02d" % (seconds // 3600, (seconds % 3600) // 60, seconds % 60)


def fmt_period_clock(elapsed_ms: int, max_ms: int) -> str:
    remaining = max(0, max_ms - elapsed_ms) // 1000
    return "%02dm%02ds" % (remaining // 60, remaining % 60)


def resolve_video_start(data: GameData, options: RenderOptions) -> int:
    """Return the wall-clock epoch-ms at video time 00:00."""
    if options.video_start_ms is not None:
        return options.video_start_ms
    if options.anchor_video_seconds is not None:
        if not data.jams:
            raise RenderError("game has no started jams to anchor against")
        first = data.jams[0]
        return first.walltime_start - int(options.anchor_video_seconds * 1000)
    raise RenderError(
        "no sync given: set the video timestamp of the first jam, "
        "or the video's start wall-time")


def timeout_title(to: Timeout, data: GameData, options: RenderOptions) -> str:
    team = None
    m = re.match(r"^%s_([12])$" % re.escape(data.game_id), to.owner)
    if m:
        team = int(m.group(1))
    team_label = _team_label(team, data, options) if team else None
    if to.review:
        return "Official Review (%s)" % team_label if team_label else "Official Review"
    if to.owner == "O":
        return "Official Timeout"
    if team_label:
        return "%s Timeout" % team_label
    return "Timeout"


def _team_label(team: int, data: GameData, options: RenderOptions) -> str:
    override = options.team1_label if team == 1 else options.team2_label
    return override or data.team_names[team]


def _skater_label(fielded: FieldedSkater, team: int, data: GameData,
                  options: RenderOptions) -> str:
    """Roster number or name for one fielded skater ('' if unknown)."""
    if fielded.not_fielded:
        return ""
    # CRG emits '?' for an unidentified skater and 'n/a' for a not-fielded one.
    number = fielded.number if fielded.number not in ("?", "n/a") else ""
    skater = data.skater_by_uuid(fielded.uuid) if fielded.uuid else None
    if skater:
        number = number or skater.number
    if options.use_numbers:
        return number
    if skater and skater.name:
        return skater.name
    if number:
        # No name known; look the number up on this team's roster only —
        # opposing teams may both field the same number.
        for sk in data.skaters[team].values():
            if sk.number == number and sk.name:
                return sk.name
        return number
    return ""


def _penalty_codes(data: GameData, jam: Jam, team: int,
                   fielded: FieldedSkater) -> str:
    codes = []
    for pen in data.penalties:
        if pen.team != team or pen.period != jam.period or pen.jam != jam.number:
            continue
        if not pen.code:
            continue
        skater = data.skater_by_uuid(pen.skater_uuid)
        number = skater.number if skater else ""
        if (fielded.uuid and pen.skater_uuid == fielded.uuid) or (
                number and fielded.number and number == fielded.number):
            codes.append((pen.number, pen.code))
    return "".join(code for _n, code in sorted(codes))


def _lineup_line(jam: Jam, team: int, data: GameData,
                 options: RenderOptions) -> Optional[str]:
    entries = []
    fieldings = jam.fieldings.get(team, {})
    positions = POSITION_ORDER + sorted(set(fieldings) - set(POSITION_ORDER))
    for pos in positions:
        fielded = fieldings.get(pos)
        mark = POSITION_MARKS.get(pos, "")
        label = _skater_label(fielded, team, data, options) if fielded else ""
        if not label:
            # Old-spec behavior: an unknown jammer still shows its star so the
            # reader can see a star pass/unidentified jammer; other empty
            # positions are omitted entirely.
            if pos == "Jammer" and any(
                    _skater_label(f, team, data, options)
                    for f in fieldings.values() if f):
                entries.append("*")
            continue
        suffix = ""
        if options.penalty_letters and fielded:
            suffix = _penalty_codes(data, jam, team, fielded)
        entries.append(label + mark + suffix)
    if not entries:
        return None
    return "%s: %s" % (_team_label(team, data, options), " | ".join(entries))


def render_chapters(data: GameData, options: RenderOptions):
    """Return (chapters_text, warnings: [str])."""
    warnings = []
    video_start = resolve_video_start(data, options)

    # Chapter placement per the bout post-processing spec: a jam's chapter
    # starts when its lineup phase appears on the scoreboard — the previous
    # jam's end, or for post-timeout jams the timeout's end — not at the jam
    # whistle. The first jam of a period keeps its whistle time (there is no
    # earlier datum in CRG saves). The period clock shown is the reading at
    # that moment. Derived from the COMPLETE event sequence so annotations and
    # placement survive when timeout entries are excluded from output.
    all_events = sorted(list(data.jams) + list(data.timeouts),
                        key=lambda e: e.walltime_start)
    placement = {}  # id(event) -> (chapter_ms, clock_elapsed_ms, post_timeout)
    prev = None
    for event in all_events:
        chapter_ms = event.walltime_start
        clock_elapsed = event.period_clock_elapsed_start
        post = False
        if event.kind == "jam" and prev is not None and prev.period == event.period:
            post = prev.kind == "timeout"
            if prev.walltime_end and prev.walltime_end <= event.walltime_start:
                chapter_ms = prev.walltime_end
                if prev.period_clock_elapsed_end is not None:
                    clock_elapsed = prev.period_clock_elapsed_end
        placement[id(event)] = (chapter_ms, clock_elapsed, post)
        prev = event

    events = all_events if options.include_timeouts else list(data.jams)

    lines = []
    if options.include_intro:
        lines.append("00:00 Intro")
        lines.append("")
    if options.include_lineups and options.include_legend:
        legend = "Lineups: * jammer, ^ pivot"
        if options.penalty_letters:
            legend += ", trailing letters = penalties that jam"
        lines.append(legend)
        lines.append("")

    current_period = None
    skipped_before_start = 0
    emitted_timestamps = [0.0] if options.include_intro else []

    for event in events:
        chapter_ms, clock_elapsed, post_timeout = placement[id(event)]
        seconds = (chapter_ms - video_start) / 1000.0
        if seconds < 0:
            skipped_before_start += 1
            continue

        if event.period != current_period:
            if current_period is not None:
                lines.append("")
            lines.append("Period %d:" % event.period)
            current_period = event.period

        clock = ""
        if options.include_period_clock:
            clock = " [%s]" % fmt_period_clock(clock_elapsed, data.period_max_ms)

        emitted_timestamps.append(seconds)
        if event.kind == "jam":
            post = " (Post Timeout)" if post_timeout else ""
            lines.append("%s P%dJ%02d%s%s" % (
                fmt_video_ts(seconds), event.period, event.number, post, clock))
            if options.include_lineups:
                for team in (1, 2):
                    line = _lineup_line(event, team, data, options)
                    if line:
                        lines.append(line)
            lines.append("")
        else:
            lines.append("%s %s%s" % (
                fmt_video_ts(seconds), timeout_title(event, data, options), clock))
            lines.append("")

    if emitted_timestamps and int(emitted_timestamps[0]) > 0:
        warnings.append("first timestamp is not 00:00 — YouTube only activates "
                        "chapters when the list starts at 00:00; re-enable the "
                        "00:00 Intro line or add your own 00:00 entry")
    if len(emitted_timestamps) < 3:
        warnings.append("only %d timestamp(s) — YouTube needs at least 3 to "
                        "show chapters" % len(emitted_timestamps))
    if skipped_before_start:
        warnings.append("%d event(s) happened before the video start and were "
                        "omitted" % skipped_before_start)
    if not data.jams:
        warnings.append("game contains no started jams")
    if options.include_lineups:
        have_names = any(sk.name for team in (1, 2)
                         for sk in data.skaters[team].values())
        if not options.use_numbers and not have_names:
            warnings.append("no skater names in this game's roster — "
                            "lineups fall back to numbers (or enable "
                            "'player numbers' explicitly)")

    while lines and lines[-1] == "":
        lines.pop()
    text = "\n".join(lines) + "\n"

    if len(text) > 5000:
        warnings.append("output is %d characters — YouTube descriptions cap at "
                        "5000; consider excluding timeouts or lineups"
                        % len(text))
    return text, warnings


# ----------------------------------------------------------------------- CLI


def parse_video_ts(value: str) -> float:
    """'SS', 'MM:SS' or 'HH:MM:SS' -> seconds."""
    parts = value.strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(p.strip().isdigit() for p in parts):
        raise argparse.ArgumentTypeError("expected HH:MM:SS, MM:SS or SS")
    parts = [int(p) for p in parts]
    while len(parts) < 3:
        parts.insert(0, 0)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def parse_wallclock(value: str) -> int:
    """'YYYY-MM-DD HH:MM:SS' (local time) -> epoch ms."""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return int(time.mktime(time.strptime(value.strip(), fmt)) * 1000)
        except ValueError:
            continue
    raise argparse.ArgumentTypeError("expected local time as YYYY-MM-DD HH:MM:SS")


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Render YouTube chapters from captured CRG game data.")
    p.add_argument("data", help="game.json, a captured game dir, or the data dir")
    p.add_argument("--game", help="game id when the data dir holds several games")
    sync = p.add_mutually_exclusive_group()
    sync.add_argument("--p1j1-at", type=parse_video_ts, metavar="MM:SS",
                      help="video timestamp at which the first jam starts")
    sync.add_argument("--video-start", type=parse_wallclock,
                      metavar="'YYYY-MM-DD HH:MM:SS'",
                      help="wall-clock time (scoreboard clock) at video 00:00")
    p.add_argument("--no-lineups", action="store_true", help="omit lineup lines")
    p.add_argument("--no-period-clock", action="store_true",
                   help="omit [NNmNNs] period clock readings")
    p.add_argument("--no-timeouts", action="store_true",
                   help="omit timeout chapter entries (smaller description)")
    p.add_argument("--numbers", action="store_true",
                   help="player numbers instead of names (218* jammer, 218^ pivot)")
    p.add_argument("--penalties", action="store_true",
                   help="append penalty letters to lineup entries (218*XM)")
    p.add_argument("--no-intro", action="store_true", help="omit the 00:00 Intro line")
    p.add_argument("--no-legend", action="store_true", help="omit the legend line")
    p.add_argument("--team1", default="", help="override team 1 label")
    p.add_argument("--team2", default="", help="override team 2 label")
    p.add_argument("--output", help="write to file instead of stdout")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        game_path = resolve_game_path(args.data, args.game)
        prepared = os.path.join(os.path.dirname(os.path.dirname(game_path)),
                                "prepared_teams.json")
        data = load_game(game_path, prepared_teams_path=prepared)
        options = RenderOptions(
            video_start_ms=args.video_start,
            anchor_video_seconds=args.p1j1_at,
            include_lineups=not args.no_lineups,
            include_period_clock=not args.no_period_clock,
            include_timeouts=not args.no_timeouts,
            use_numbers=args.numbers,
            penalty_letters=args.penalties,
            include_intro=not args.no_intro,
            include_legend=not args.no_legend,
            team1_label=args.team1,
            team2_label=args.team2,
        )
        text, warnings = render_chapters(data, options)
    except RenderError as e:
        print("error: %s" % e, file=sys.stderr)
        return 1
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(text)
        print("wrote %s (%d chars)" % (args.output, len(text)), file=sys.stderr)
    else:
        sys.stdout.write(text)
    for w in warnings:
        print("warning: %s" % w, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
