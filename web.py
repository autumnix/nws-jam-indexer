#!/usr/bin/env python3
"""
Lightweight web UI for nws-jam-indexer chapter rendering.
Run: python3 web.py [--port 9100]
Open: http://localhost:9100
"""

import argparse
import json
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

from chapter_renderer import (RenderError, RenderOptions, list_games,
                              load_game, parse_video_ts, parse_wallclock,
                              render_chapters, resolve_game_path)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


class Handler(BaseHTTPRequestHandler):
    """Handle API routes and serve the single-page UI.

    Deliberately not a SimpleHTTPRequestHandler subclass: nothing outside the
    explicit routes below (including HEAD requests) should touch the
    filesystem.
    """

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self._serve_file("index.html", "text/html")
        elif parsed.path == "/api/games":
            self._list_games(parse_qs(parsed.query))
        else:
            self.send_error(404)

    def do_POST(self):
        if urlparse(self.path).path == "/api/render":
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length))
            except ValueError:
                self._json_response(400, {"error": "bad JSON body"})
                return
            self._render(body)
        else:
            self.send_error(404)

    def _serve_file(self, filename, content_type):
        filepath = os.path.join(SCRIPT_DIR, filename)
        if not os.path.exists(filepath):
            self.send_error(404)
            return
        with open(filepath, "rb") as f:
            content = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", len(content))
        self.end_headers()
        self.wfile.write(content)

    def _list_games(self, query):
        data_dir = os.path.realpath(os.path.expanduser(
            (query.get("dir") or [""])[0]))
        try:
            games = list_games(data_dir)
        except RenderError as e:
            self._json_response(400, {"error": str(e)})
            return
        self._json_response(200, {"games": games})

    def _render(self, params):
        try:
            data_dir = os.path.realpath(os.path.expanduser(
                params.get("data_dir", "")))
            game_path = resolve_game_path(data_dir, params.get("game_id") or None)
            prepared = os.path.join(os.path.dirname(os.path.dirname(game_path)),
                                    "prepared_teams.json")
            data = load_game(game_path, prepared_teams_path=prepared)

            sync_mode = params.get("sync_mode", "anchor")
            sync_value = str(params.get("sync_value", "")).strip()
            video_start_ms = None
            anchor_seconds = None
            if not sync_value:
                raise RenderError(
                    "enter the video timestamp of the first jam "
                    "(or the video's start wall-time)")
            if sync_mode == "wallclock":
                video_start_ms = parse_wallclock(sync_value)
            else:
                anchor_seconds = parse_video_ts(sync_value)

            options = RenderOptions(
                video_start_ms=video_start_ms,
                anchor_video_seconds=anchor_seconds,
                include_lineups=bool(params.get("include_lineups", True)),
                include_period_clock=bool(params.get("include_period_clock", True)),
                include_timeouts=bool(params.get("include_timeouts", True)),
                use_numbers=bool(params.get("use_numbers", False)),
                penalty_letters=bool(params.get("penalty_letters", False)),
                include_intro=bool(params.get("include_intro", True)),
                include_legend=bool(params.get("include_legend", True)),
                team1_label=str(params.get("team1", "")).strip(),
                team2_label=str(params.get("team2", "")).strip(),
            )
            text, warnings = render_chapters(data, options)
        except (RenderError, argparse.ArgumentTypeError) as e:
            # ArgumentTypeError comes from the parse_video_ts/parse_wallclock
            # input validators; both are user errors, not bugs.
            self._json_response(400, {"error": str(e)})
            return
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._json_response(500, {"error": "internal renderer error — "
                                               "see the web.py terminal"})
            return
        self._json_response(200, {
            "chapters": text,
            "warnings": warnings,
            "chars": len(text),
        })

    def _json_response(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", len(body))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        # Suppress default access logs to keep terminal clean
        pass


def main():
    ap = argparse.ArgumentParser(description="nws-jam-indexer web UI")
    ap.add_argument("--port", type=int, default=9100)
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address; the API browses local paths, so only "
                         "expose beyond loopback deliberately (default: %(default)s)")
    args = ap.parse_args()
    server = HTTPServer((args.host, args.port), Handler)
    print("nws-jam-indexer web UI")
    print("  http://localhost:%d" % args.port)
    print("  Press Ctrl+C to stop")
    print()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.shutdown()


if __name__ == "__main__":
    main()
