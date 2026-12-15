"""
app.py - Render reachability probe (stdlib only).

GET /             -> "ok" (health check)
GET /probe?key=K  -> runs both adapters against the links in the environment
                     and returns JSON with the OUTCOME only (no names, no
                     account numbers).

Environment variables (set in the Render dashboard):
  PROBE_KEY             secret; /probe returns 404 without the right key
  PROBE_TELEBIRR_LINK   a real Telebirr receipt link
  PROBE_CBE_LINK        a real CBE receipt link
  CBE_APP_ID            read from the CBE page script (see instructions)
  CBE_APP_VERSION       read from the CBE page script
  PORT                  set by Render automatically
"""

import hmac
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import cbe_adapter
import telebirr_adapter
from receipt_common import AdapterError


def run_one(name, fn):
    t0 = time.time()
    out = {"provider": name}
    try:
        f = fn()
        out.update(ok=True, txn_id=f.txn_id, status=f.status)
    except AdapterError as e:
        out.update(ok=False, error_type=type(e).__name__, error=str(e)[:120])
    except Exception as e:  # never leak a traceback
        out.update(ok=False, error_type="Unexpected", error=type(e).__name__)
    out["seconds"] = round(time.time() - t0, 2)
    return out


def probe():
    tb = os.environ.get("PROBE_TELEBIRR_LINK", "")
    cb = os.environ.get("PROBE_CBE_LINK", "")
    results = []
    if tb:
        results.append(run_one("telebirr", lambda: telebirr_adapter.lookup(tb)))
    if cb:
        results.append(run_one("cbe", lambda: cbe_adapter.lookup(cb)))
    return {"results": results}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlsplit(self.path)
        if u.path == "/":
            return self._send(200, "ok", "text/plain")
        if u.path == "/probe":
            want = os.environ.get("PROBE_KEY", "")
            got = (parse_qs(u.query).get("key") or [""])[0]
            if not want or not hmac.compare_digest(want.encode(), got.encode()):
                return self._send(404, "not found", "text/plain")
            return self._send(200, json.dumps(probe(), indent=2))
        return self._send(404, "not found", "text/plain")

    def log_message(self, fmt, *args):  # keep keys out of logs
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
