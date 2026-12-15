from http.server import BaseHTTPRequestHandler

from lib import web


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            web.vouchers_get(self)
        except Exception as error:
            web.fail(self, error)

    def do_POST(self):
        try:
            web.vouchers_post(self)
        except Exception as error:
            web.fail(self, error)
