import http.server

class Handler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "max-age=3600")
        super().end_headers()

http.server.ThreadingHTTPServer(("", 8000), Handler).serve_forever()
