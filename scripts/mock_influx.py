"""Tiny stand-in for the InfluxDB write API, for testing the pipeline offline.

    python scripts/mock_influx.py           # listens on :8086
    INFLUX_URL=http://127.0.0.1:8086 python -m app.main --simulate
"""

from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        lines = body.decode().splitlines()
        print(f"[mock-influx] {self.path}")
        print(f"[mock-influx] auth={self.headers.get('Authorization')}")
        for line in lines:
            print("  " + line)
        print(f"[mock-influx] {len(lines)} point(s)\n", flush=True)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print("mock influx listening on http://127.0.0.1:8086", flush=True)
    HTTPServer(("127.0.0.1", 8086), Handler).serve_forever()
