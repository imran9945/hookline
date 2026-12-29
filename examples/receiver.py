"""A small receiver that checks signatures and fails now and then, to try Hookline with.

uv run python examples/receiver.py --secret whsec_... --fail 0.3
"""

from __future__ import annotations

import argparse
import json
import random
from http.server import BaseHTTPRequestHandler, HTTPServer

from hookline.signing import SignatureError, verify

parser = argparse.ArgumentParser()
parser.add_argument("--secret", required=True, help="shown once, when you add the endpoint")
parser.add_argument("--port", type=int, default=9000)
parser.add_argument("--fail", type=float, default=0.0, help="share of requests to refuse, 0 to 1")
args = parser.parse_args()
seen: set[str] = set()


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["content-length"]))
        try:
            verify(args.secret, {k.lower(): v for k, v in self.headers.items()}, body)
        except SignatureError as error:
            return self.reply(401, str(error))
        if random.random() < args.fail:  # noqa: S311 - not used for anything secret
            return self.reply(503, "pretending to be busy")
        event = json.loads(body)
        # Delivery is at-least-once, so a receiver has to recognise an event it already handled.
        repeat = event["id"] in seen
        seen.add(event["id"])
        self.reply(204, f"{event['type']} {'(repeat, ignored)' if repeat else event['data']}")

    def reply(self, status: int, note: str) -> None:
        print(status, note, flush=True)
        self.send_response(status)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None: ...


HTTPServer(("0.0.0.0", args.port), Receiver).serve_forever()  # noqa: S104 - reachable from Docker
