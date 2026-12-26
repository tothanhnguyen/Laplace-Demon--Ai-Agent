"""Relay the OAuth callback to your own HTTPS dashboard. Python 3, no dependencies."""

import argparse
import re
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qsl, urlencode, urlsplit

ADDRESS = ('127.0.0.1', 18453)


class Callback(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # The request target contains a one-time code.

    def do_GET(self):
        if self.headers.get_all('Host') != ['127.0.0.1:18453'] or not self.path.startswith(
            '/auth/callback?'
        ) or len(self.path) > 16384:
            self.send_error(404)
            return
        try:
            pairs = parse_qsl(urlsplit(self.path).query, max_num_fields=16, keep_blank_values=True)
        except ValueError:
            self.send_error(400)
            return
        params = {k: v for k, v in pairs if k in {'code', 'state', 'client_id', 'iss', 'error'}}
        if not params.get('state') or not (params.get('code') or params.get('error')) or (
            len(dict(pairs)) != len(pairs)
        ):
            self.send_error(400)
            return
        # Fragments stay in the browser, never in the reverse proxy's request URL.
        self.send_response(303)
        self.send_header('Location', self.server.origin + '/ai/openai/return#' + urlencode(params))
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.server.finished = True


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('origin', help='Your own Laplace dashboard, https://hostname')
    origin = parser.parse_args().origin
    if not re.fullmatch(r'https://[a-z0-9.-]+', origin):
        parser.error('Expected https://hostname without a trailing slash')
    with HTTPServer(ADDRESS, Callback) as server:
        server.origin = origin
        server.finished = False
        Callback.timeout = 4
        end = time.monotonic() + 900
        print(f'Ready for one OpenAI sign-in at {origin}/ai?provider=openai (15 min)', flush=True)
        while not server.finished and time.monotonic() < end:
            server.timeout = max(0, end - time.monotonic())
            server.handle_request()
