#!/usr/bin/env python3
"""Unit tests for chapter_renderer.

Run:  python3 -m unittest tests.test_renderer -v
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from chapter_renderer import (RenderError, RenderOptions, list_games,  # noqa: E402
                              load_game, render_chapters, resolve_game_path)

GID = "cccccccc-1111-2222-3333-444444444444"
G = "ScoreBoard.Game(%s)" % GID

# Video starts at wall-clock T0; first jam whistle 3m39s in.
T0 = 1_775_900_000_000
MIN = 60_000


def fixture_state():
    """A two-period game: jams, an official timeout, a team timeout with an
    official review, rosters, lineups, and penalties."""
    s = {
        "ScoreBoard.Version(release)": "v2025.9-test",
        G + ".Id": GID,
        G + ".Team(1).Name": "Texecutioners",
        G + ".Team(2).Name": "Hell Marys",
        G + ".Clock(Period).MaximumTime": 30 * MIN,
    }

    rosters = {
        1: [("t1a", "218", "Impact Play"), ("t1b", "34", "Nine Lives"),
            ("t1c", "55", "Miso Thorny"), ("t1d", "89", "Olivia SJ"),
            ("t1e", "12", "Blockzilla")],
        2: [("t2a", "1837", "Spread Eagle"), ("t2b", "21", "Lelith"),
            ("t2c", "7", "Truckstop"), ("t2d", "88", "StoneHer"),
            ("t2e", "90", "Hydra")],
    }
    for team, skaters in rosters.items():
        for sid, number, name in skaters:
            s[G + ".Team(%d).Skater(%s).RosterNumber" % (team, sid)] = number
            s[G + ".Team(%d).Skater(%s).Name" % (team, sid)] = name

    def jam(period, number, wall_start, elapsed_start, lineups=True):
        j = G + ".Period(%d).Jam(%d)" % (period, number)
        s[j + ".Number"] = number
        s[j + ".WalltimeStart"] = wall_start
        s[j + ".WalltimeEnd"] = wall_start + 60_000
        s[j + ".PeriodClockElapsedStart"] = elapsed_start
        s[j + ".PeriodClockElapsedEnd"] = elapsed_start + 60_000
        s[j + ".StarPass"] = False
        if not lineups:
            return
        for team, order in ((1, ["t1a", "t1b", "t1c", "t1d", "t1e"]),
                            (2, ["t2a", "t2b", "t2c", "t2d", "t2e"])):
            positions = ["Jammer", "Pivot", "Blocker1", "Blocker2", "Blocker3"]
            for pos, sid in zip(positions, order):
                fp = j + ".TeamJam(%d).Fielding(%s)" % (team, pos)
                number = dict((x[0], x[1]) for x in rosters[team])[sid]
                s[fp + ".SkaterNumber"] = number
                s[fp + ".Skater"] = sid
                s[fp + ".NotFielded"] = False

    # Period 1: J1 whistle at +3:39 (ends +4:39, where J2's chapter goes);
    # J2 whistle at +5:03; official TO at +14:42 ending +15:42; J3 post-TO.
    jam(1, 1, T0 + 219_000, 3_000)          # period clock 29m57s remaining
    jam(1, 2, T0 + 303_000, 87_000)
    to1 = G + ".Period(1).Timeout(to-official)"
    s[to1 + ".WalltimeStart"] = T0 + 882_000
    s[to1 + ".WalltimeEnd"] = T0 + 942_000
    s[to1 + ".PeriodClockElapsedStart"] = 17 * MIN + 12_000   # 12m48s remaining
    s[to1 + ".PeriodClockElapsedEnd"] = 17 * MIN + 12_000     # clock stopped
    s[to1 + ".Owner"] = "O"
    s[to1 + ".Review"] = False
    jam(1, 3, T0 + 948_000, 17 * MIN + 52_000)
    # Ignored: the pregame placeholder and a never-started jam.
    s[G + ".Period(0).Jam(0).WalltimeStart"] = 0
    s[G + ".Period(1).Jam(4).WalltimeStart"] = 0
    s[G + ".Period(1).Timeout(noTimeout).WalltimeStart"] = 0

    # Period 2: team timeout for team 2, official review for team 1
    # (ends +1:04:20, where the post-timeout J2 chapter goes).
    jam(2, 1, T0 + 3_600_000, 0)
    to2 = G + ".Period(2).Timeout(to-team2)"
    s[to2 + ".WalltimeStart"] = T0 + 3_700_000
    s[to2 + ".WalltimeEnd"] = T0 + 3_760_000
    s[to2 + ".PeriodClockElapsedStart"] = 2 * MIN
    s[to2 + ".PeriodClockElapsedEnd"] = 2 * MIN
    s[to2 + ".Owner"] = "%s_2" % GID
    s[to2 + ".Review"] = False
    to3 = G + ".Period(2).Timeout(to-review1)"
    s[to3 + ".WalltimeStart"] = T0 + 3_800_000
    s[to3 + ".WalltimeEnd"] = T0 + 3_860_000
    s[to3 + ".PeriodClockElapsedStart"] = 3 * MIN
    s[to3 + ".PeriodClockElapsedEnd"] = 3 * MIN
    s[to3 + ".Owner"] = "%s_1" % GID
    s[to3 + ".Review"] = True
    jam(2, 2, T0 + 3_900_000, 4 * MIN, lineups=False)

    # Penalties: 218 picks up X and M in P1J1; 7 picks up B in P1J2.
    # Penalty(0) is CRG's foul-out marker and must never render as letters.
    for pid, sid, team, code, period, jam_no, n in [
            ("1", "t1a", 1, "X", 1, 1, 1),
            ("2", "t1a", 1, "M", 1, 1, 2),
            ("0", "t1a", 1, "FO", 1, 1, 0),
            ("1", "t2c", 2, "B", 1, 2, 1)]:
        p = G + ".Team(%d).Skater(%s).Penalty(%s)" % (team, sid, pid)
        s[p + ".Code"] = code
        s[p + ".PeriodNumber"] = period
        s[p + ".JamNumber"] = jam_no
        s[p + ".Number"] = n
    return s


class RendererTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="jamrender-test-")
        cls.game_dir = os.path.join(cls.dir, GID)
        os.makedirs(cls.game_dir)
        with open(os.path.join(cls.game_dir, "game.json"), "w") as f:
            json.dump({"state": fixture_state()}, f)
        with open(os.path.join(cls.game_dir, "meta.json"), "w") as f:
            json.dump({"summary": {"name": "Texies vs Marys",
                                   "teams": ["Texecutioners", "Hell Marys"]}}, f)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def render(self, **kw):
        data = load_game(os.path.join(self.game_dir, "game.json"))
        kw.setdefault("video_start_ms", T0)
        options = RenderOptions(**kw)
        return render_chapters(data, options)

    def test_basic_timeline_and_timestamps(self):
        text, warnings = self.render()
        self.assertIn("00:00 Intro", text)
        self.assertIn("Period 1:", text)
        # First jam of a period: chapter at the whistle.
        self.assertIn("00:03:39 P1J01 [29m57s]", text)
        self.assertIn("00:14:42 Official Timeout [12m48s]", text)
        self.assertIn("Period 2:", text)
        self.assertIn("01:00:00 P2J01 [30m00s]", text)
        self.assertIn("Hell Marys Timeout", text)
        self.assertIn("Official Review (Texecutioners)", text)
        self.assertEqual(warnings, [])
        # never-started jam and pregame placeholder are absent
        self.assertNotIn("P1J04", text)
        self.assertNotIn("P0J", text)

    def test_spec_chapter_placement(self):
        text, _ = self.render()
        # Jam N>1: chapter at the previous jam's end (lineup start), with the
        # period clock reading from that moment.
        self.assertIn("00:04:39 P1J02 [28m57s]", text)
        # Post-timeout jams: chapter at the timeout's end.
        self.assertIn("00:15:42 P1J03 (Post Timeout) [12m48s]", text)
        self.assertIn("01:04:20 P2J02 (Post Timeout) [27m00s]", text)

    def test_names_lineups_with_markers(self):
        text, _ = self.render()
        self.assertIn("Texecutioners: Impact Play* | Nine Lives^ | Miso Thorny "
                      "| Olivia SJ | Blockzilla", text)
        self.assertIn("Hell Marys: Spread Eagle* | Lelith^ | Truckstop "
                      "| StoneHer | Hydra", text)

    def test_numbers_mode_markers(self):
        text, _ = self.render(use_numbers=True)
        self.assertIn("Texecutioners: 218* | 34^ | 55 | 89 | 12", text)
        self.assertIn("Hell Marys: 1837* | 21^ | 7 | 88 | 90", text)
        self.assertNotIn("Impact Play", text)

    def test_penalty_letters(self):
        text, _ = self.render(use_numbers=True, penalty_letters=True)
        # 218 got X then M in P1J1; 7 got B in P1J2 — and only in those jams.
        self.assertIn("218*XM | 34^ | 55 | 89 | 12", text)
        self.assertIn("7B | 88 | 90", text)
        self.assertNotIn("FO", text)  # foul-out marker never leaks as letters
        p1j1 = text.split("P1J01")[1].split("P1J02")[0]
        p1j2 = text.split("P1J02")[1].split("Official Timeout")[0]
        p1j3 = text.split("P1J03")[1].split("Period 2:")[0]
        self.assertIn("218*XM", p1j1)
        self.assertNotIn("218*XM", p1j2)
        self.assertIn("218*", p1j3)
        self.assertNotIn("218*X", p1j3)
        self.assertIn("7B", p1j2)
        self.assertNotIn("7B", p1j1)

    def test_penalty_letters_in_names_mode(self):
        text, _ = self.render(penalty_letters=True)
        self.assertIn("Impact Play*XM", text)

    def test_exclude_timeouts_keeps_post_timeout_annotation(self):
        text, _ = self.render(include_timeouts=False)
        self.assertNotIn("Official Timeout", text)
        self.assertNotIn("Timeout [", text)
        self.assertNotIn("Official Review", text)
        self.assertIn("P1J03 (Post Timeout)", text)

    def test_exclude_timeouts_shrinks_output(self):
        full, _ = self.render()
        small, _ = self.render(include_timeouts=False)
        self.assertLess(len(small), len(full))

    def test_no_lineups(self):
        text, _ = self.render(include_lineups=False)
        self.assertNotIn("Texecutioners:", text)
        self.assertNotIn("Lineups:", text)
        self.assertIn("P1J01", text)

    def test_no_period_clock(self):
        text, _ = self.render(include_period_clock=False)
        self.assertIn("00:03:39 P1J01\n", text)
        self.assertNotIn("[29m57s]", text)

    def test_legend(self):
        text, _ = self.render(use_numbers=True, penalty_letters=True)
        self.assertIn("Lineups: * jammer, ^ pivot, trailing letters = "
                      "penalties that jam", text)
        text2, _ = self.render(include_legend=False)
        self.assertNotIn("Lineups: *", text2)

    def test_anchor_sync(self):
        # Anchor: first jam starts at video 00:03:39 -> same output timestamps.
        text, _ = self.render(video_start_ms=None, anchor_video_seconds=219)
        self.assertIn("00:03:39 P1J01", text)
        self.assertIn("00:14:42 Official Timeout", text)

    def test_events_before_video_start_skipped(self):
        # Video started 10 minutes after T0: P1 J1/J2 fall before 00:00.
        text, warnings = self.render(video_start_ms=T0 + 600_000)
        self.assertNotIn("P1J01", text)
        self.assertIn("P1J03", text)
        self.assertTrue(any("before the video start" in w for w in warnings))

    def test_team_label_override(self):
        text, _ = self.render(team1_label="Texies", use_numbers=True)
        self.assertIn("Texies: 218*", text)
        self.assertIn("Official Review (Texies)", text)

    def test_no_sync_raises(self):
        with self.assertRaises(RenderError):
            self.render(video_start_ms=None)

    def test_missing_jammer_shows_bare_star(self):
        data = load_game(os.path.join(self.game_dir, "game.json"))
        jam = [j for j in data.jams if (j.period, j.number) == (1, 1)][0]
        jam.fieldings[1]["Jammer"].number = "?"
        jam.fieldings[1]["Jammer"].uuid = ""
        text, _ = render_chapters(data, RenderOptions(video_start_ms=T0,
                                                      use_numbers=True))
        self.assertIn("Texecutioners: * | 34^ | 55 | 89 | 12", text)

    def test_period_clock_zero_padded_below_ten_minutes(self):
        from chapter_renderer import fmt_period_clock
        self.assertEqual(fmt_period_clock((30 * 60 - (8 * 60 + 32)) * 1000,
                                          30 * 60 * 1000), "08m32s")

    def test_duplicate_number_resolves_within_own_team(self):
        data = load_game(os.path.join(self.game_dir, "game.json"))
        # Both teams roster a #23; team 2's jam fields #23 by number only.
        data.skaters[1]["dup1"] = type(data.skaters[1]["t1a"])("dup1", "23", "Wrong Team")
        data.skaters[2]["dup2"] = type(data.skaters[1]["t1a"])("dup2", "23", "Right Team")
        jam = [j for j in data.jams if (j.period, j.number) == (1, 1)][0]
        jam.fieldings[2]["Jammer"].number = "23"
        jam.fieldings[2]["Jammer"].uuid = ""
        text, _ = render_chapters(data, RenderOptions(video_start_ms=T0))
        self.assertIn("Hell Marys: Right Team*", text)
        self.assertNotIn("Wrong Team", text)

    def test_not_fielded_position_omitted(self):
        data = load_game(os.path.join(self.game_dir, "game.json"))
        jam = [j for j in data.jams if (j.period, j.number) == (1, 1)][0]
        blocker = jam.fieldings[1]["Blocker3"]
        blocker.not_fielded = True
        blocker.number = "n/a"  # what CRG reports for a NotFielded position
        blocker.uuid = ""
        text, _ = render_chapters(data, RenderOptions(video_start_ms=T0,
                                                      use_numbers=True))
        self.assertIn("Texecutioners: 218* | 34^ | 55 | 89\n", text)
        self.assertNotIn("n/a", text)

    def test_na_sentinel_filtered_even_without_flag(self):
        data = load_game(os.path.join(self.game_dir, "game.json"))
        jam = [j for j in data.jams if (j.period, j.number) == (1, 1)][0]
        jam.fieldings[1]["Blocker3"].number = "n/a"
        jam.fieldings[1]["Blocker3"].uuid = ""
        text, _ = render_chapters(data, RenderOptions(video_start_ms=T0,
                                                      use_numbers=True))
        self.assertNotIn("n/a", text)

    def test_no_intro_warns_about_youtube_activation(self):
        text, warnings = self.render(include_intro=False)
        self.assertNotIn("00:00 Intro", text)
        self.assertTrue(any("first timestamp is not 00:00" in w
                            for w in warnings))
        # with the intro on there is no such warning
        _, warnings_on = self.render()
        self.assertFalse(any("00:00" in w for w in warnings_on))

    def test_too_few_chapters_warns(self):
        data = load_game(os.path.join(self.game_dir, "game.json"))
        data.jams = data.jams[:1]
        data.timeouts = []
        _, warnings = render_chapters(
            data, RenderOptions(video_start_ms=T0, include_intro=False))
        self.assertTrue(any("at least 3" in w for w in warnings))

    def test_list_games_single_game_folder(self):
        games = list_games(self.game_dir)
        self.assertEqual(len(games), 1)
        self.assertEqual(games[0]["game_id"], "")
        self.assertEqual(games[0]["name"], "Texies vs Marys")

    def test_resolve_and_list(self):
        games = list_games(self.dir)
        self.assertEqual(len(games), 1)
        self.assertEqual(games[0]["game_id"], GID)
        self.assertEqual(games[0]["name"], "Texies vs Marys")
        self.assertEqual(resolve_game_path(self.dir),
                         os.path.join(self.game_dir, "game.json"))
        self.assertEqual(resolve_game_path(self.game_dir),
                         os.path.join(self.game_dir, "game.json"))

    def test_real_capture_smoke(self):
        real = ("/Users/autumn/workspaces/streaming/txrg-scoreboard/html/"
                "game-data/json/STATS-2026-04-10_Black_vs_White.json")
        if not os.path.isfile(real):
            self.skipTest("real STATS sample not available")
        data = load_game(real)
        self.assertGreaterEqual(len(data.jams), 3)
        text, _ = render_chapters(data, RenderOptions(anchor_video_seconds=60))
        self.assertIn("00:01:00 P1J01", text)


if __name__ == "__main__":
    unittest.main()
