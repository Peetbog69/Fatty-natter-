#!/usr/bin/env python3
"""
PlotBot Portal Server — serves the Proof-First Field Book dashboard and the
multi-county parcel-to-plat engine over HTTP.

Routes
  GET  /                    -> dashboard.html (Mic-Drop portal)
  GET  /legacy              -> index.html (original single-county UI)
  GET  /health              -> service + jurisdiction manifest
  GET  /presets             -> output/presets.json (pre-rendered fixtures index)
  GET  /output/<filename>   -> generated artifacts (DXF/PDF/PNG/CSV/TXT/JSON)
  POST /plat | /api/plat    -> {"address","county","force_live"} -> full bundle JSON
  POST /query               -> legacy plotbot_query report (backward compatible)

Run:  python3 server.py            # binds 127.0.0.1:8090
      HOST=0.0.0.0 PORT=8090 python3 server.py
"""
from __future__ import annotations

import http.server
import json
import math
import os
import sys
import traceback
from typing import Any, Dict, Optional
from urllib.parse import unquote, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import county_sources  # noqa: E402
import plotbot_query

OUTPUT_DIR = os.path.join(BASE_DIR, "output")
DASHBOARD_HTML = os.path.join(BASE_DIR, "dashboard.html")
LEGACY_HTML = os.path.join(BASE_DIR, "index.html")
PRESETS_JSON = os.path.join(BASE_DIR, "output", "presets.json")

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", 8090))

JURISDICTIONS = ["joco", "greene", "leavenworth", "kcmo", "jackson", "cass", "douglas"]

COUNTY_ALIASES = {
    "": None,
    "auto": None,
    "auto-detect": None,
    "auto detect": None,
    "auto-detect (from address)": None,
    "joco": "joco",
    "johnson": "joco",
    "johnson co. ks": "joco",
    "johnson county ks": "joco",
    "johnson county, ks": "joco",
    "leavenworth": "leavenworth",
    "leavenworth co. ks": "leavenworth",
    "leavenworth county ks": "leavenworth",
    "kcmo": "kcmo",
    "kansas city mo": "kcmo",
    "kansas city, mo": "kcmo",
    "jackson": "jackson",
    "jackson co. mo": "jackson",
    "jackson county mo": "jackson",
    "cass": "cass",
    "cass co. mo": "cass",
    "cass county mo": "cass",
    "douglas": "douglas",
    "douglas co. ks": "douglas",
    "douglas county ks": "douglas",
    "greene": "greene",
    "greene co. mo": "greene",
    "greene county mo": "greene",
}

MIME_TYPES = {
    ".html": "text/html",
    ".htm": "text/html",
    ".css": "text/css",
    ".js": "application/javascript",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".dxf": "application/dxf",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".md": "text/plain",
    ".json": "application/json",
    ".log": "text/plain",
}
ATTACHMENT_EXTS = {".dxf", ".csv"}


def sanitize(obj: Any) -> Any:
    """Strip NaN/Infinity so the payload is strict JSON (browser JSON.parse safe)."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {str(k): sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize(v) for v in obj]
    return obj


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "live"}
    return False


class PlotBotHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PlotBot/2.0"

    # ---------------------------------------------------------------- helpers
    def _send_bytes(self, code: int, body: bytes, content_type: str,
                    extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, code: int, data: Any) -> None:
        payload = json.dumps(sanitize(data), default=str, allow_nan=False).encode("utf-8")
        self._send_bytes(code, payload, "application/json; charset=utf-8")

    def _send_json_error(self, code: int, message: str, **extra: Any) -> None:
        body = {"error": message, "status": code}
        body.update(extra)
        self._send_json(code, body)

    def _send_file(self, path: str, download_name: Optional[str] = None) -> None:
        ext = os.path.splitext(path)[1].lower()
        ctype = MIME_TYPES.get(ext, "application/octet-stream")
        if ctype.startswith("text/") or ext in {".dxf", ".json"}:
            ctype += "; charset=utf-8"
        disposition = "attachment" if ext in ATTACHMENT_EXTS else "inline"
        fname = download_name or os.path.basename(path)
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError as exc:
            self._send_json_error(404, f"cannot read {fname}: {exc}")
            return
        if ext == ".json":
            # Engine bundles can carry Infinity/NaN (exact-closure ratios).
            # Re-emit strict JSON so browser JSON.parse() never throws.
            try:
                body = json.dumps(sanitize(json.loads(body)),
                                  default=str, allow_nan=False).encode("utf-8")
            except (ValueError, TypeError):
                pass
        self._send_bytes(200, body, ctype,
                         {"Content-Disposition": f'{disposition}; filename="{fname}"'})

    def _resolve_output(self, raw_path: str) -> Optional[str]:
        """Map /output/<name> to a real file inside OUTPUT_DIR, rejecting traversal."""
        name = unquote(raw_path.split("?", 1)[0])
        name = name[len("/output/"):] if name.startswith("/output/") else name.lstrip("/")
        if not name or name.startswith(".") or "/" in name or "\\" in name:
            return None
        root = os.path.realpath(OUTPUT_DIR)
        candidate = os.path.realpath(os.path.join(root, name))
        if os.path.dirname(candidate) != root or not os.path.isfile(candidate):
            return None
        return candidate

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON body: {exc.msg} at char {exc.pos}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    # -------------------------------------------------------------------- GET
    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        path = urlparse(self.path).path
        if path in ("/", "/dashboard.html", "/index"):
            if not os.path.isfile(DASHBOARD_HTML):
                self._send_json_error(500, "dashboard.html missing")
                return
            self._send_file(DASHBOARD_HTML, download_name="dashboard.html")
            return
        if path in ("/legacy", "/index.html", "/legacy.html"):
            if os.path.isfile(LEGACY_HTML):
                self._send_file(LEGACY_HTML)
            else:
                self._send_json_error(404, "index.html missing")
            return
        if path == "/health":
            self._send_json(200, {
                "status": "ok",
                "service": "plotbot-multi-county",
                "jurisdictions": JURISDICTIONS,
                "presets_available": os.path.isfile(PRESETS_JSON),
                "output_dir": OUTPUT_DIR,
                "bind": f"{HOST}:{PORT}",
            })
            return
        if path in ("/presets", "/presets.json", "/api/presets"):
            if not os.path.isfile(PRESETS_JSON):
                self._send_json(200, {"count": 0, "presets": [],
                                      "warning": "prebuild_fixtures.py has not been run"})
                return
            try:
                with open(PRESETS_JSON, "r", encoding="utf-8") as fh:
                    self._send_json(200, json.load(fh))
            except (OSError, json.JSONDecodeError) as exc:
                self._send_json_error(500, f"presets.json unreadable: {exc}")
            return
        if path.startswith("/output/"):
            target = self._resolve_output(path)
            if not target:
                self._send_json_error(404, f"output file not found: {path}")
                return
            self._send_file(target)
            return
        if path == "/favicon.ico":
            self._send_bytes(204, b"", "image/x-icon")
            return
        self._send_json_error(404, f"no route for GET {path}")

    do_HEAD = do_GET

    # ------------------------------------------------------------------- POST
    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        path = urlparse(self.path).path
        if path in ("/plat", "/api/plat"):
            self._handle_plat()
            return
        if path in ("/query", "/api/query"):
            self._handle_legacy_query()
            return
        self._send_json_error(404, f"no route for POST {path}")

    def _handle_plat(self) -> None:
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json_error(400, str(exc))
            return
        address = str(body.get("address") or "").strip()
        if not address:
            self._send_json_error(400, "No address provided")
            return
        raw_county = body.get("county", body.get("county_key"))
        county = COUNTY_ALIASES.get(str(raw_county or "").strip().lower(), None)
        if raw_county not in (None, "") and county is None:
            hint = str(raw_county).strip().lower()
            county = hint if hint in JURISDICTIONS else None
        force_live = _as_bool(body.get("force_live", False))

        try:
            bundle = county_sources.generate_plat_bundle(
                address, county_key=county, force_live=force_live
            )
        except Exception as exc:  # noqa: BLE001 - live county REST failures are data
            traceback.print_exc()
            self._send_json_error(502, f"{type(exc).__name__}: {exc}",
                                  address=address, county=county, force_live=force_live)
            return
        self._send_json(200, bundle)

    def _handle_legacy_query(self) -> None:
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json_error(400, str(exc))
            return
        address = str(body.get("address") or "").strip()
        if not address:
            self._send_json_error(400, "No address provided")
            return
        try:
            report = plotbot_query.generate_report(address)
            report["report_text"] = plotbot_query.format_report_text(report)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._send_json_error(500, f"{type(exc).__name__}: {exc}")
            return
        self._send_json(200, report)

    def do_OPTIONS(self) -> None:  # noqa: N802 - stdlib naming
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ------------------------------------------------------------------- logs
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), format % args))


class ThreadingServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def run(host: str = HOST, port: int = PORT) -> None:
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    httpd = ThreadingServer((host, port), PlotBotHandler)
    print(f"PlotBot portal -> http://{host}:{port}  (dashboard: {DASHBOARD_HTML})", flush=True)
    print(f"  output dir  : {OUTPUT_DIR}", flush=True)
    print(f"  presets.json: {PRESETS_JSON} "
          f"({'present' if os.path.isfile(PRESETS_JSON) else 'MISSING'})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nPlotBot portal stopped.", flush=True)
    finally:
        httpd.server_close()


if __name__ == "__main__":
    run()
