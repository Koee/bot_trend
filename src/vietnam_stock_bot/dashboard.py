"""Loopback-only offline dashboard server."""

import argparse
import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from .chart_cli import REASONS
from .dashboard_data import Dashboard
from .providers.dnse_client import DnseError
from .settings import PROJECT_ROOT, load_settings

STATIC = Path(__file__).with_name("dashboard_web")
PUBLIC = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}


def make_server(port, dashboard, *, test_fixture=False):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, status, body, content_type="application/json; charset=utf-8"):
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if test_fixture:
                self.send_header("X-Bot-Trend-Fixture", "isolated")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; "
                             "style-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            self.end_headers()
            self.wfile.write(body)

        def valid_host(self):
            return self.headers.get("Host") in {f"{host}:{self.server.server_port}"
                                                for host in ("127.0.0.1", "localhost")}

        def do_GET(self):
            if not self.valid_host():
                return self.respond(403, {"error": "Chỉ hỗ trợ truy cập localhost"})
            try:
                url = urlsplit(self.path)
                query = dict(parse_qsl(url.query, max_num_fields=8))
                if url.path == "/favicon.ico":
                    return self.respond(204, b"")
                if url.path in PUBLIC:
                    filename, media = PUBLIC[url.path]
                    return self.respond(200, (STATIC / filename).read_bytes(), media + "; charset=utf-8")
                if url.path == "/api/watchlist":
                    result = dashboard.watchlist()
                elif url.path == "/api/overview":
                    now, start, end, latest, rows, signals, source, contract = dashboard.overview(query)
                    result = dict(now=now, start=start, end=end, latest=latest, rows=rows, signals=signals,
                                  watchlist_source=source, source="MOCK", contract=contract,
                                  reasons=REASONS, days=dashboard.settings.analysis_window_days)
                elif url.path == "/api/stock":
                    result = dashboard.stock(query) | {"reasons": REASONS}
                elif url.path == "/api/backtest":
                    result = dashboard.backtest(query)
                elif url.path == "/api/paper":
                    result = dashboard.paper(query.get("account", "practice"))
                elif url.path == "/api/telegram":
                    result = dashboard.previews(query)
                elif url.path == "/api/financial":
                    result = dashboard.financial(query)
                elif url.path == "/api/analyst":
                    result = dashboard.analyst(query)
                elif url.path == "/api/preview.png":
                    return self.respond(200, dashboard.png(query), "image/png")
                else:
                    return self.respond(404, {"error": "Không tìm thấy trang"})
                return self.respond(200, result)
            except (ValueError, DnseError) as error:
                return self.respond(400, {"error": str(error)})
            except (OSError, sqlite3.Error):
                return self.respond(503, {"error": "Tệp dữ liệu cục bộ chưa sẵn sàng"})

        def do_POST(self):
            origin = self.headers.get("Origin")
            if (not self.valid_host() or origin != f"http://{self.headers.get('Host')}"
                    or self.headers.get_content_type() != "application/json"):
                return self.respond(403, {"error": "Yêu cầu cùng nguồn localhost"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4096:
                    raise ValueError("Yêu cầu quá dài hoặc rỗng")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError("Yêu cầu phải là JSON object")
                if self.path == "/api/watchlist":
                    result = dashboard.edit(body)
                elif self.path == "/api/backtest":
                    result = dashboard.backtest(body, run=True)
                else:
                    return self.respond(404, {"error": "Không tìm thấy thao tác"})
                return self.respond(200, result)
            except (ValueError, TypeError, DnseError) as error:
                return self.respond(400, {"error": str(error)})
            except (OSError, sqlite3.Error):
                return self.respond(503, {"error": "Tệp dữ liệu cục bộ chưa sẵn sàng"})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--config", type=Path, default=PROJECT_ROOT / "config/application.toml")
    parser.add_argument("--sessions", type=Path, default=PROJECT_ROOT / "config/hose-sessions.csv")
    args = parser.parse_args()
    dashboard = Dashboard(load_settings(args.config), sessions=args.sessions,
                          contract=PROJECT_ROOT / "config/dnse-contract.toml")
    with make_server(args.port, dashboard) as server:
        print(f"BOT_TREND http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
