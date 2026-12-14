"""Local dashboard for Restock Radar (stdlib http.server).

Run:  python3 -m skylrk_monitor serve   ->  http://127.0.0.1:8765
Local only: binds to 127.0.0.1. Lets you view live stock, add/remove
monitored products, and trigger a check without editing JSON by hand.
"""

import html
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import core

# One lock for checks and config mutations: concurrent POSTs must not
# double-send Discord alerts or overwrite each other's config/state writes.
_LOCK = threading.Lock()
_ROWS_CACHE = {"at": 0.0, "rows": None}


def _cached_rows(config):
    now = time.time()
    if _ROWS_CACHE["rows"] is not None and now - _ROWS_CACHE["at"] < 20:
        return _ROWS_CACHE["rows"]
    rows = core.status_rows(config)
    _ROWS_CACHE.update(at=now, rows=rows)
    return rows

PAGE = """<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<title>Restock Radar</title><style>
body{font-family:system-ui,sans-serif;margin:2rem auto;max-width:860px;padding:0 1rem}
table{border-collapse:collapse;width:100%}th,td{border:1px solid #ddd;padding:.45rem .6rem;text-align:left}
.in{color:#0a7d2c;font-weight:600}.out{color:#b00}
form.inline{display:inline}input[type=text]{width:60%;padding:.45rem}button{padding:.45rem .9rem}
.note{color:#666;font-size:.9em}</style></head><body>
<h1>Restock Radar</h1>
<p class="note">監測目標與即時庫存（頁面載入時查詢）。補貨、上新、降價時會透過 Discord / Telegram 通知。</p>
<table><tr><th>商店</th><th>商品</th><th>款式</th><th>價格</th><th>庫存</th><th>連結</th><th></th></tr>
{rows}</table>
<h2>新增監測商品</h2>
<form method="post" action="/add"><input type="text" name="target" placeholder="貼上任何 Shopify 商店的商品網址，例如 https://shop.example.com/products/xxx">
<button type="submit">加入監測</button></form>
<h2>立即檢查一次</h2>
<form method="post" action="/check"><button type="submit">檢查庫存（如有補貨會發通知）</button></form>
</body></html>"""


def _rows_html(config):
    out = []
    for r in _cached_rows(config):
        if "error" in r:
            out.append(f"<tr><td>{html.escape(r['store'])}</td><td>{html.escape(r['handle'])}</td><td colspan='4'>查詢失敗：{html.escape(r['error'])}</td>"
                       f"<td>{_remove_form(r['store'], r['handle'])}</td></tr>")
            continue
        stock = "<span class='in'>有貨</span>" if r["available"] else "<span class='out'>缺貨</span>"
        out.append(
            f"<tr><td>{html.escape(r['store'])}</td><td>{html.escape(r['product'] or '')}</td><td>{html.escape(r['label'])}</td>"
            f"<td>{r['price']}</td><td>{stock}</td>"
            f"<td><a href='{r['url']}'>商品頁</a> · <a href='{r['cart_url']}'>直接結帳</a></td>"
            f"<td>{_remove_form(r['store'], r['handle'])}</td></tr>"
        )
    return "\n".join(out) or "<tr><td colspan='7'>尚無監測目標</td></tr>"


def _remove_form(store, handle):
    url = f"https://{store}/products/{handle}"
    return (f"<form class='inline' method='post' action='/remove'>"
            f"<input type='hidden' name='target' value='{html.escape(url)}'>"
            f"<button type='submit'>移除</button></form>")


def make_handler(config_path, state_path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep console quiet
            pass

        def _send(self, body, code=200):
            data = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if urlparse(self.path).path != "/":
                return self._send("Not found", 404)
            config = core.load_config(config_path)
            self._send(PAGE.replace("{rows}", _rows_html(config)))

        def do_POST(self):
            path = urlparse(self.path).path
            length = int(self.headers.get("Content-Length") or 0)
            form = parse_qs(self.rfile.read(length).decode("utf-8")) if length else {}
            target = (form.get("target") or [""])[0]
            try:
                with _LOCK:
                    config = core.load_config(config_path)
                    if path == "/add":
                        if core.add_target(config, target):
                            core.save_json(config_path, config)
                            _ROWS_CACHE["rows"] = None
                    elif path == "/remove":
                        if core.remove_target(config, target):
                            core.save_json(config_path, config)
                            _ROWS_CACHE["rows"] = None
                    elif path == "/check":
                        core.run_check(config_path, state_path)
                        _ROWS_CACHE["rows"] = None
                    else:
                        return self._send("Not found", 404)
            except ValueError as e:
                return self._send(f"<p>{html.escape(str(e))}</p><p><a href='/'>返回</a></p>", 400)
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()

    return Handler


def serve(config_path=core.DEFAULT_CONFIG, state_path=core.DEFAULT_STATE, host="127.0.0.1", port=8765):
    server = ThreadingHTTPServer((host, port), make_handler(config_path, state_path))
    print(f"{core.APP_NAME} 介面：http://{host}:{port}（Ctrl+C 結束）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
