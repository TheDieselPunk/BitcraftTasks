"""
GET /api/search?username=X

Returns player ID, username, position (locationX/locationZ), regionId,
current claimName and claimId via two-step BitJita lookup.
"""

import sys
import os
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, os.path.dirname(__file__))
CACHE_S = 30   # seconds Vercel's CDN may serve this response from cache

from _lib import get_player, send_json


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        self._send(200, {})

    def do_GET(self):
        params   = parse_qs(urlparse(self.path).query)
        username = params.get('username', [''])[0].strip()

        if not username:
            self._send(400, {'error': 'username parameter is required'})
            return

        try:
            player = get_player(username)
            if not player:
                self._send(404, {'error': f'Player "{username}" not found'})
                return
            self._send(200, player)
        except Exception as e:
            self._send(500, {'error': str(e)})

    def _send(self, status, body):
        send_json(self, status, body, CACHE_S)

    def log_message(self, format, *args):
        pass
