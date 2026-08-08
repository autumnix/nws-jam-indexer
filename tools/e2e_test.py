#!/usr/bin/env python3
"""End-to-end test: drive a real CRG scoreboard while jam_capture polls it.

Requires a reachable CRG instance (default localhost:8000) that you are OK
mutating — do NOT point this at a live bout's scoreboard. It starts jams,
takes a timeout, enters a penalty and a late roster edit, switches games and
switches back, then verifies the captured files reflect all of it.

Run:  python3 tools/e2e_test.py [--host localhost:8000]
"""

import argparse
import json
import os
import shutil
import subprocess
import signal
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ws_mini import MiniWS  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def fetch_state(base, path):
    url = "%s/SaveJSON?path=%s" % (base, urllib.parse.quote(path, safe=""))
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.load(r)["state"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="localhost:8000")
    args = ap.parse_args()
    host, _, port = args.host.partition(":")
    port = int(port or 8000)
    base = "http://%s:%d" % (host, port)

    out = tempfile.mkdtemp(prefix="jamcap-e2e-")
    failures = []

    def check(name, cond, detail=""):
        status = "ok " if cond else "FAIL"
        print("  [%s] %s %s" % (status, name, detail))
        if not cond:
            failures.append(name)

    print("e2e: scoreboard %s, capture output %s" % (base, out))

    # Which games exist?
    state = fetch_state(base, "ScoreBoard.CurrentGame.Game")
    game_a = state["ScoreBoard.CurrentGame.Game"]
    all_state = fetch_state(base, "ScoreBoard")
    game_ids = set()
    for k in all_state:
        if k.startswith("ScoreBoard.Game("):
            game_ids.add(k[len("ScoreBoard.Game("):].split(")", 1)[0])
    others = sorted(game_ids - {game_a})
    game_b = others[0] if others else None
    print("  current game A=%s, switch target B=%s" % (game_a[:8], game_b and game_b[:8]))

    capture = subprocess.Popen(
        [sys.executable, os.path.join(REPO, "jam_capture.py"),
         "--host", args.host, "--out", out,
         "--interval", "0.5", "--refresh-every", "1", "--snapshot-every", "10"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    ws = MiniWS(host, port)
    ws.register(["ScoreBoard.CurrentGame.Game"])  # keep the socket busy/alive
    ga = "ScoreBoard.Game(%s)" % game_a

    try:
        time.sleep(2)

        # --- a jam happens
        ws.set("ScoreBoard.CurrentGame.StopJam", True)  # in case autosave was mid-jam
        time.sleep(1)
        ws.set("ScoreBoard.CurrentGame.StartJam", True)
        time.sleep(4)
        ws.set("ScoreBoard.CurrentGame.StopJam", True)
        time.sleep(1)

        # --- a timeout
        ws.set("ScoreBoard.CurrentGame.Timeout", True)
        time.sleep(2)

        # --- a penalty is entered
        skater_id = str(uuid.uuid4())
        ws.set(ga + ".Team(1).Skater(%s).Number" % skater_id, "42")
        ws.set(ga + ".Team(1).Skater(%s).Name" % skater_id, "E2E Test Skater")
        time.sleep(1)
        ws.set(ga + ".Team(1).Skater(%s).Penalty(1).Code" % skater_id, "X")
        time.sleep(2)

        if game_b:
            # --- ops switch to the next game
            ws.set("ScoreBoard.CurrentGame.Game", game_b)
            time.sleep(3)
            # --- late edit to game A while B is current (stats correction)
            ws.set(ga + ".Team(1).Skater(%s).Name" % skater_id, "Edited After Switch")
            time.sleep(4)  # give background refresh time to see it
            # --- ops realize the mistake and switch back
            ws.set("ScoreBoard.CurrentGame.Game", game_a)
            time.sleep(3)

        # --- stop capture gracefully
        capture.send_signal(signal.SIGINT)
        try:
            capture.wait(timeout=10)
        except subprocess.TimeoutExpired:
            capture.kill()
            check("capture exits on SIGINT", False)

        print("--- capture output ---")
        print(capture.stdout.read())
        print("--- checks ---")

        cap_a = json.load(open(os.path.join(out, game_a, "game.json")))["state"]

        check("game A captured", os.path.exists(os.path.join(out, game_a, "game.json")))
        jam_starts = [v for k, v in cap_a.items()
                      if k.endswith(".WalltimeStart") and ".Jam(" in k
                      and isinstance(v, int) and v > 0]
        check("jam walltimes captured", len(jam_starts) > 0, "(%d jams)" % len(jam_starts))
        recent = [v for v in jam_starts if abs(v / 1000 - time.time()) < 300]
        check("our fresh jam captured", len(recent) >= 1)
        timeouts = [k for k in cap_a
                    if ".Timeout(" in k and k.endswith(".WalltimeStart")
                    and isinstance(cap_a[k], int) and cap_a[k] > 0]
        check("timeout walltimes captured", len(timeouts) > 0, "(%d)" % len(timeouts))
        pen_key = ga + ".Team(1).Skater(%s).Penalty(1).Code" % skater_id
        check("penalty captured", cap_a.get(pen_key) == "X", repr(cap_a.get(pen_key)))
        fieldings = [k for k in cap_a if ".Fielding(" in k]
        check("lineup (fielding) data present", len(fieldings) > 0, "(%d keys)" % len(fieldings))

        if game_b:
            check("game B captured after switch",
                  os.path.exists(os.path.join(out, game_b, "game.json")))
            name_key = ga + ".Team(1).Skater(%s).Name" % skater_id
            check("late edit to game A picked up while B was current",
                  cap_a.get(name_key) == "Edited After Switch", repr(cap_a.get(name_key)))

        index = json.load(open(os.path.join(out, "index.json")))
        check("index lists game A", game_a in index["games"])
        check("index current game is A again (switched back)",
              index["current_game"] == game_a)
        snaps = os.listdir(os.path.join(out, game_a, "snapshots"))
        check("snapshots written", len(snaps) >= 1, "(%d)" % len(snaps))

        leftovers = [f for _r, _d, fs in os.walk(out) for f in fs if f.endswith(".tmp")]
        check("no torn/temp files", leftovers == [])

    finally:
        ws.close()
        if capture.poll() is None:
            capture.kill()

    if failures:
        print("E2E FAILED: %s" % ", ".join(failures))
        print("output kept at %s" % out)
        return 1
    print("E2E PASSED")
    shutil.rmtree(out, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
