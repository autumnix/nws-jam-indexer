#!/usr/bin/env python3
"""Unit tests for jam_capture against a mock CRG /SaveJSON server.

Run:  python3 -m unittest discover -s tests -v
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import jam_capture  # noqa: E402
from jam_capture import (Capture, CaptureBusyError, Logger,  # noqa: E402
                         build_base_url)

GAME_A = "aaaaaaaa-1111-2222-3333-444444444444"
GAME_B = "bbbbbbbb-1111-2222-3333-444444444444"

VERSION_KEYS = {"ScoreBoard.Version(release)": "v2025.9-test"}


def make_game(game_id, team1="Home", team2="Away", jam=1, score1=0, score2=0,
              jammer="Slammer", with_rosters=True):
    g = "ScoreBoard.Game(%s)" % game_id
    state = {
        g + ".Id": game_id,
        g + ".State": "Running",
        g + ".Name": "%s vs %s" % (team1, team2),
        g + ".Filename": "STATS-test",
        g + ".CurrentPeriodNumber": 1,
        g + ".InJam": False,
        g + ".Clock(Jam).Number": jam,
        g + ".Team(1).Name": team1,
        g + ".Team(2).Name": team2,
        g + ".Team(1).Score": score1,
        g + ".Team(2).Score": score2,
        g + ".Period(1).Jam(%d).WalltimeStart" % jam: 1775926744792,
        g + ".Period(1).Jam(%d).TeamJam(1).Fielding(Jammer).SkaterNumber" % jam: jammer,
    }
    if with_rosters:
        state[g + ".Team(1).Skater(sk1).Name"] = "Skater One"
        state[g + ".Team(2).Skater(sk2).Name"] = "Skater Two"
    return state


class MockCRG:
    """Tiny stand-in for CRG's SaveJsonScoreBoard servlet."""

    def __init__(self):
        self.state = dict(VERSION_KEYS)
        self.fail_mode = None  # None | "refuse" | "500" | "truncate"
        self.lock = threading.Lock()

        mock = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                with mock.lock:
                    fail = mock.fail_mode
                    state = dict(mock.state)
                if fail == "refuse":
                    self.connection.close()
                    return
                if fail == "500":
                    self.send_error(500)
                    return
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/SaveJSON":
                    self.send_error(404)
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                prefixes = qs.get("path", [""])[0].split(",")
                # Mirrors the real servlet: prefix match, Version always kept.
                result = {k: v for k, v in state.items()
                          if any(k.startswith(p) for p in prefixes if p)
                          or k.startswith("ScoreBoard.Version")}
                body = json.dumps({"state": result}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                if fail == "truncate":
                    # Advertise more than we send, then hang up: the client
                    # sees http.client.IncompleteRead.
                    self.send_header("Content-Length", str(len(body) + 1000))
                    self.end_headers()
                    self.wfile.write(body[: max(1, len(body) // 2)])
                    self.connection.close()
                    return
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    def set_current(self, game_id):
        with self.lock:
            if game_id is None:
                self.state.pop("ScoreBoard.CurrentGame.Game", None)
            else:
                self.state["ScoreBoard.CurrentGame.Game"] = game_id

    def put_game(self, game_state):
        with self.lock:
            self.state.update(game_state)

    def drop_game(self, game_id):
        prefix = "ScoreBoard.Game(%s)" % game_id
        with self.lock:
            for k in [k for k in self.state if k.startswith(prefix)]:
                del self.state[k]

    def set_key(self, key, value):
        with self.lock:
            self.state[key] = value

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class QuietLogger(Logger):
    def __init__(self):
        super().__init__(None)
        self.lines = []

    def log(self, message, console=True):
        self.lines.append(message)


class CaptureTest(unittest.TestCase):
    def setUp(self):
        self.crg = MockCRG()
        self.out = tempfile.mkdtemp(prefix="jamcap-test-")
        self.logger = QuietLogger()
        self.captures = []

    def tearDown(self):
        self.crg.close()
        for cap in self.captures:
            cap._release_lock()
        shutil.rmtree(self.out, ignore_errors=True)

    def new_capture(self, **kw):
        defaults = dict(base_url=self.crg.url, out_dir=self.out, interval=0.05,
                        snapshot_every=9999, refresh_every=0, http_timeout=2,
                        logger=self.logger)
        defaults.update(kw)
        cap = Capture(**defaults)
        self.captures.append(cap)
        return cap

    def read_json(self, *parts):
        with open(os.path.join(self.out, *parts)) as f:
            return json.load(f)

    def test_basic_capture(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap = self.new_capture()
        cap.poll_once()
        game = self.read_json(GAME_A, "game.json")
        self.assertIn("ScoreBoard.Game(%s).Team(1).Name" % GAME_A, game["state"])
        meta = self.read_json(GAME_A, "meta.json")
        self.assertEqual(meta["summary"]["teams"], ["Home", "Away"])
        index = self.read_json("index.json")
        self.assertEqual(index["current_game"], GAME_A)
        self.assertIn(GAME_A, index["games"])

    def test_no_rewrite_when_unchanged(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap = self.new_capture()
        cap.poll_once()
        self.assertEqual(cap.total_updates, 1)
        cap.poll_once()
        cap.poll_once()
        self.assertEqual(cap.total_updates, 1)

    def test_retroactive_lineup_update(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap = self.new_capture()
        cap.poll_once()
        key = ("ScoreBoard.Game(%s).Period(1).Jam(1)"
               ".TeamJam(2).Fielding(Pivot).SkaterNumber" % GAME_A)
        self.crg.set_key(key, "LateEntry")
        cap.poll_once()
        game = self.read_json(GAME_A, "game.json")
        self.assertEqual(game["state"][key], "LateEntry")
        self.assertEqual(cap.total_updates, 2)

    def test_game_switch_and_switch_back(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.put_game(make_game(GAME_B, team1="Third", team2="Fourth"))
        self.crg.set_current(GAME_A)
        cap = self.new_capture()
        cap.poll_once()
        self.crg.set_current(GAME_B)
        cap.poll_once()
        self.assertTrue(os.path.exists(os.path.join(self.out, GAME_B, "game.json")))
        # ops go back to the earlier game
        self.crg.set_current(GAME_A)
        self.crg.set_key("ScoreBoard.Game(%s).Team(1).Score" % GAME_A, 42)
        cap.poll_once()
        game = self.read_json(GAME_A, "game.json")
        self.assertEqual(game["state"]["ScoreBoard.Game(%s).Team(1).Score" % GAME_A], 42)
        self.assertTrue(any("switched BACK" in l for l in self.logger.lines))
        # both games retained
        self.assertTrue(os.path.exists(os.path.join(self.out, GAME_B, "game.json")))

    def test_background_refresh_picks_up_edits_to_earlier_game(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap = self.new_capture()
        cap.poll_once()
        self.crg.put_game(make_game(GAME_B))
        self.crg.set_current(GAME_B)
        cap.poll_once()
        # penalties for game A entered after game B started
        key = "ScoreBoard.Game(%s).Team(1).Skater(sk1).Penalty(1).Code" % GAME_A
        self.crg.set_key(key, "X")
        cap.poll_once()  # refresh_every=0 -> refresh runs every cycle
        game = self.read_json(GAME_A, "game.json")
        self.assertEqual(game["state"][key], "X")

    def test_scoreboard_down_and_recovery(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap = self.new_capture()
        cap.poll_once()
        self.crg.fail_mode = "refuse"
        for _ in range(5):
            cap.poll_once()  # must not raise
        self.assertGreater(cap.consecutive_failures, 0)
        self.crg.fail_mode = None
        self.crg.set_key("ScoreBoard.Game(%s).Team(2).Score" % GAME_A, 7)
        cap.poll_once()
        self.assertEqual(cap.consecutive_failures, 0)
        game = self.read_json(GAME_A, "game.json")
        self.assertEqual(game["state"]["ScoreBoard.Game(%s).Team(2).Score" % GAME_A], 7)
        self.assertTrue(any("restored" in l for l in self.logger.lines))

    def test_server_500_does_not_crash(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap = self.new_capture()
        self.crg.fail_mode = "500"
        cap.poll_once()
        self.assertEqual(cap.consecutive_failures, 1)

    def test_truncated_response_does_not_crash(self):
        # A scoreboard restart or WiFi drop mid-body raises
        # http.client.IncompleteRead; it must become a FetchError, not death.
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap = self.new_capture()
        self.crg.fail_mode = "truncate"
        cap.poll_once()  # must not raise
        self.assertEqual(cap.consecutive_failures, 1)
        self.crg.fail_mode = None
        cap.poll_once()
        self.assertEqual(cap.consecutive_failures, 0)
        self.assertTrue(os.path.exists(os.path.join(self.out, GAME_A, "game.json")))

    def test_disk_error_does_not_crash(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap = self.new_capture()
        real_write = jam_capture.atomic_write_json

        def broken_write(path, data):
            raise OSError(28, "No space left on device")

        jam_capture.atomic_write_json = broken_write
        try:
            cap.poll_once()  # must not raise
        finally:
            jam_capture.atomic_write_json = real_write
        self.assertEqual(cap.consecutive_disk_errors, 1)
        self.assertFalse(os.path.exists(os.path.join(self.out, GAME_A, "game.json")))
        # disk recovers -> the same state is re-fetched and written
        cap.poll_once()
        self.assertEqual(cap.consecutive_disk_errors, 0)
        self.assertTrue(os.path.exists(os.path.join(self.out, GAME_A, "game.json")))

    def test_second_instance_refused(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap1 = self.new_capture()
        with self.assertRaises(CaptureBusyError):
            self.new_capture()
        cap1.shutdown()  # releases the lock
        cap3 = self.new_capture()
        cap3.poll_once()

    def test_dangling_current_game_keeps_loop_alive(self):
        # CurrentGame points at a game that is not on the scoreboard: not a
        # connectivity failure, and background refresh must keep running.
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap = self.new_capture()
        cap.poll_once()
        ghost = "cccccccc-1111-2222-3333-444444444444"
        self.crg.set_current(ghost)
        self.crg.set_key("ScoreBoard.Game(%s).Team(1).Score" % GAME_A, 13)
        cap.poll_once()
        self.assertEqual(cap.consecutive_failures, 0)
        game = self.read_json(GAME_A, "game.json")  # refresh still ran
        self.assertEqual(game["state"]["ScoreBoard.Game(%s).Team(1).Score" % GAME_A], 13)

    def test_deleted_game_keeps_local_copy(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap = self.new_capture()
        cap.poll_once()
        self.crg.put_game(make_game(GAME_B))
        self.crg.set_current(GAME_B)
        cap.poll_once()
        self.crg.drop_game(GAME_A)
        cap.poll_once()
        self.assertTrue(os.path.exists(os.path.join(self.out, GAME_A, "game.json")))
        rec = cap.games[GAME_A]
        self.assertIsNotNone(rec.missing_since)
        index = self.read_json("index.json")
        self.assertFalse(index["games"][GAME_A]["present_on_scoreboard"])

    def test_resume_from_previous_run(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap1 = self.new_capture()
        cap1.poll_once()
        cap1.shutdown()
        # fresh process, same out dir: unchanged state must not rewrite
        cap2 = self.new_capture()
        self.assertIn(GAME_A, cap2.games)
        cap2.poll_once()
        self.assertEqual(cap2.total_updates, 0)
        # ...but a change still lands
        self.crg.set_key("ScoreBoard.Game(%s).Team(1).Score" % GAME_A, 99)
        cap2.poll_once()
        self.assertEqual(cap2.total_updates, 1)

    def test_no_tmp_files_left_behind(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap = self.new_capture()
        cap.poll_once()
        cap.shutdown()
        leftovers = []
        for root, _dirs, files in os.walk(self.out):
            leftovers += [f for f in files if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_first_snapshot_is_immediate(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap = self.new_capture(snapshot_every=9999)
        cap.poll_once()
        snaps = os.listdir(os.path.join(self.out, GAME_A, "snapshots"))
        self.assertEqual(len(snaps), 1)

    def test_snapshot_on_switch_and_shutdown(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        cap = self.new_capture(snapshot_every=9999)
        cap.poll_once()  # first snapshot fires immediately (sentinel is None)
        self.crg.set_key("ScoreBoard.Game(%s).Team(1).Score" % GAME_A, 4)
        self.crg.put_game(make_game(GAME_B))
        cap.poll_once()
        self.crg.set_current(GAME_B)
        cap.poll_once()  # switch forces a snapshot of A's latest
        snaps = os.listdir(os.path.join(self.out, GAME_A, "snapshots"))
        self.assertGreaterEqual(len(snaps), 2)
        cap.shutdown()
        snaps_b = os.listdir(os.path.join(self.out, GAME_B, "snapshots"))
        self.assertGreaterEqual(len(snaps_b), 1)

    def test_no_current_game(self):
        self.crg.set_current(None)
        cap = self.new_capture()
        cap.poll_once()  # must not raise
        self.assertIsNone(cap.current_game_id)

    def test_rosterless_game_warns(self):
        self.crg.put_game(make_game(GAME_A, with_rosters=False))
        self.crg.set_current(GAME_A)
        cap = self.new_capture()
        cap.poll_once()
        self.assertTrue(any("NO skater rosters" in l for l in self.logger.lines))

    def test_rostered_game_does_not_warn(self):
        self.crg.put_game(make_game(GAME_A, with_rosters=True))
        self.crg.set_current(GAME_A)
        cap = self.new_capture()
        cap.poll_once()
        self.assertFalse(any("NO skater rosters" in l for l in self.logger.lines))

    def test_prepared_teams_captured(self):
        self.crg.put_game(make_game(GAME_A))
        self.crg.set_current(GAME_A)
        key = "ScoreBoard.PreparedTeam(pt1).Skater(sk9).Name"
        self.crg.set_key(key, "Prepared Skater")
        cap = self.new_capture()
        cap.poll_once()
        prepared = self.read_json("prepared_teams.json")
        self.assertEqual(prepared["state"][key], "Prepared Skater")
        # unchanged rosters are not rewritten, changed ones are
        cap2_updates_before = cap.prepared_hash
        cap.last_prepared_fetch = None  # force the next fetch window
        cap.poll_once()
        self.assertEqual(cap.prepared_hash, cap2_updates_before)


class BuildBaseUrlTest(unittest.TestCase):
    def test_plain_host_gets_port(self):
        self.assertEqual(build_base_url("scoreboard.lan", 8000),
                         "http://scoreboard.lan:8000")

    def test_host_with_port_kept(self):
        self.assertEqual(build_base_url("sb.lan:8100", 8000), "http://sb.lan:8100")

    def test_ipv4(self):
        self.assertEqual(build_base_url("10.0.0.5", 8000), "http://10.0.0.5:8000")

    def test_ipv6_literal_bracketed(self):
        self.assertEqual(build_base_url("fd00::5", 8000), "http://[fd00::5]:8000")

    def test_ipv6_already_bracketed_with_port(self):
        self.assertEqual(build_base_url("[fd00::5]:9000", 8000), "http://[fd00::5]:9000")

    def test_ipv6_already_bracketed_without_port(self):
        self.assertEqual(build_base_url("[fd00::5]", 8000), "http://[fd00::5]:8000")


if __name__ == "__main__":
    unittest.main()
