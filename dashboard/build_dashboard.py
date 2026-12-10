#!/usr/bin/env python3
"""Generate and optionally serve the standalone Keithley-2400 crossbar dashboard.

Usage:
  python3 dashboard/build_dashboard.py [--data DIR] [--out PATH] [--serve] [--port 8785] [--open]
  python3 dashboard/build_dashboard.py --selftest
"""

from __future__ import annotations

import argparse
import http.server
import json
import subprocess
import sys
import tempfile
import threading
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
TEMPLATE_PATH = SCRIPT_DIR / "template.html"

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import intake  # noqa: E402
import keithley_parser  # noqa: E402


def _write_preview_bundles(out_dir: Path, scan: dict[str, Any]) -> None:
    """Write preview JS bundles under <out_dir>/assets/preview/<bundle_key>.js."""
    preview_root = out_dir / "assets/preview"
    preview_root.mkdir(parents=True, exist_ok=True)

    grouped: dict[str, dict[str, Any]] = {}
    previews = scan["previews"]
    for rec in scan["records"]:
        key = rec["bundle_key"]
        grouped.setdefault(key, {})[rec["path"]] = previews[rec["path"]]

    expected_files = {f"{key}.js" for key in grouped}
    for existing in preview_root.glob("*.js"):
        if existing.name not in expected_files:
            existing.unlink()

    for key, bundle_data in grouped.items():
        js_path = preview_root / f"{key}.js"
        payload = json.dumps(bundle_data, ensure_ascii=False).replace("</", "<\\/")
        js_path.write_text(
            f"window.__KEITHLEY_PREVIEW=Object.assign(window.__KEITHLEY_PREVIEW||{{}},{payload});",
            encoding="utf-8",
        )


def build_dashboard(data_dir: Path, out_file: Path) -> Path:
    """Scan data_dir, write preview bundles, and emit the dashboard HTML at out_file."""
    data_dir = Path(data_dir).resolve()
    out_file = Path(out_file).resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)

    scan = keithley_parser.scan_data(data_dir, max_pts=300)
    _write_preview_bundles(out_file.parent, scan)

    try:
        data_rel = data_dir.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        data_rel = str(data_dir)

    data_payload = {
        "title": "Keithley-2400 Crossbar Dashboard",
        "project": data_dir.parent.name if data_dir.name == "data" else data_dir.name,
        "data_dir": data_rel,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "devices": scan["devices"],
        "records": scan["records"],
        "metadata": scan["metadata"],
        "dates": scan["dates"],
        "skipped": scan["skipped"],
    }
    encoded = json.dumps(data_payload, ensure_ascii=False).replace("</", "<\\/")
    html = TEMPLATE_PATH.read_text(encoding="utf-8").replace("__DATA__", encoded)
    out_file.write_text(html, encoding="utf-8")
    return out_file


def reveal_in_finder(data_dir: Path, rel_path: str) -> str:
    """Show a raw data file in macOS Finder, strictly confined inside data_dir."""
    if not rel_path:
        return "path required"
    root = Path(data_dir).resolve()
    target = (root / rel_path).resolve()
    if root not in target.parents or not target.is_file():
        return "path not allowed"
    if sys.platform != "darwin":
        return "Reveal in Finder works on macOS only"
    subprocess.run(["open", "-R", str(target)], check=False)
    return ""


def make_handler(data_dir: Path, out_dir: Path, out_file: Path | None = None):
    """Build an HTTP request handler serving out_dir static files and metadata/reveal/intake APIs."""
    data_root = Path(data_dir).resolve()
    serve_root = Path(out_dir).resolve()
    out_target = Path(out_file).resolve() if out_file else serve_root / "index.html"
    intake_lock = threading.Lock()

    class DashboardHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, directory=str(serve_root), **kwargs)

        def _send_json(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            path_only = self.path.split("?", 1)[0]
            if path_only == "/api/health":
                self._send_json(200, {"ok": True})
                return
            super().do_GET()

        def do_POST(self) -> None:
            path_only = self.path.split("?", 1)[0]
            if path_only == "/api/intake":
                with intake_lock:
                    result = intake.run_intake(data_root)
                    build_dashboard(data_root, out_target)
                self._send_json(
                    200,
                    {"ok": True, "renamed": result["renamed"], "items": result["items"]},
                )
                return

            if path_only not in ("/api/metadata", "/api/reveal"):
                self._send_json(404, {"ok": False, "error": "not found"})
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"ok": False, "error": "bad Content-Length"})
                return
            if length <= 0 or length > 2_000_000:
                self._send_json(400, {"ok": False, "error": "invalid body size"})
                return

            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                self._send_json(400, {"ok": False, "error": f"invalid JSON: {exc}"})
                return

            if not isinstance(payload, dict):
                self._send_json(400, {"ok": False, "error": "expected JSON object"})
                return

            if path_only == "/api/metadata":
                device_id = str(payload.get("device", ""))
                saved_path, err = keithley_parser.save_device_metadata(
                    data_root, device_id, payload.get("junctions")
                )
                if err or saved_path is None:
                    self._send_json(400, {"ok": False, "error": err})
                else:
                    self._send_json(200, {"ok": True, "file": saved_path.name})
                return

            err = reveal_in_finder(data_root, str(payload.get("path", "")))
            if err:
                self._send_json(400, {"ok": False, "error": err})
            else:
                self._send_json(200, {"ok": True})

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

    return DashboardHandler


def create_server(data_dir: Path, out_file: Path, port: int) -> http.server.ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound to 127.0.0.1:port."""
    class ReusableThreadingServer(http.server.ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return ReusableThreadingServer(("127.0.0.1", port), make_handler(data_dir, out_file.parent, out_file=out_file))


def serve_dashboard(data_dir: Path, out_file: Path, port: int, open_browser: bool) -> None:
    """Serve the built dashboard and JSON APIs over localhost."""
    with create_server(data_dir, out_file, port) as httpd:
        actual_port = httpd.server_address[1]
        suffix = "" if out_file.name == "index.html" else out_file.name
        url = f"http://127.0.0.1:{actual_port}/{suffix}"
        print(f"Serving Keithley-2400 dashboard at {url} (Ctrl+C to stop)", flush=True)
        if open_browser:
            webbrowser.open(url)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.", flush=True)


def selftest() -> None:
    """Verify dashboard build, JSON contract, bundle loading, and HTTP API endpoints."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        data_dir = root / "data"
        day_dir = data_dir / "2026-12-10" / "SampleX"
        day_dir.mkdir(parents=True)
        (day_dir / "sweep_r1-c2.txt").write_text(
            "LabVIEW Measurement\n"
            "Date\t2026/12/10\n"
            "Time\t10:00:00.250\n"
            "***End_of_Header***\n"
            "X_Value\tUntitled\tUntitled 1\tComment\n"
            "\t0.0\t1e-9\tVoltage list: 0.0;0.5;0.0;-0.5;0.0 | Compliance level: 0.001 | </script>tag\n"
            "\t0.5\t2e-5\n",
            encoding="utf-8",
        )
        (data_dir / "2026-12-10" / "readme.txt").write_text("not labview\n", encoding="utf-8")

        out_file = root / "dashboard/index.html"
        built = build_dashboard(data_dir, out_file)
        assert built.is_file()
        html = built.read_text(encoding="utf-8")
        assert "__DATA__" not in html
        assert "</script>tag" not in html  # escaped as <\/script>tag
        assert "<\\/script>tag" in html
        assert "assets/preview/" in html
        assert 'path.split("/")[2]' not in html

        bundle_js = out_file.parent / "assets/preview/2026-12-10.js"
        assert bundle_js.is_file()
        assert "2026-12-10/SampleX/sweep_r1-c2.txt" in bundle_js.read_text(encoding="utf-8")

        # Exercise live HTTP API endpoints on an ephemeral localhost port
        srv = create_server(data_dir, out_file, 0)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health") as resp:
                assert resp.status == 200
                assert json.loads(resp.read().decode("utf-8")) == {"ok": True}

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as resp:
                assert resp.status == 200
                assert b"Keithley-2400 Crossbar Dashboard" in resp.read()

            req_ok = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/metadata",
                data=json.dumps({
                    "device": "SampleX",
                    "junctions": {"r1-c2": {"status": "ok", "flags": ["volatile"], "note": "good"}},
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_ok) as resp:
                assert resp.status == 200
                assert json.loads(resp.read().decode("utf-8"))["ok"] is True

            meta_file = data_dir / "metadata/SampleX.json"
            assert meta_file.is_file()
            saved_doc = json.loads(meta_file.read_text(encoding="utf-8"))
            assert saved_doc["junctions"]["r1-c2"]["status"] == "ok"

            # Reject bad junction key, bad status, and path traversal on reveal
            for bad_url, bad_body in (
                ("/api/metadata", {"device": "SampleX", "junctions": {"../bad": {"status": "ok"}}}),
                ("/api/metadata", {"device": "SampleX", "junctions": {"r1-c2": {"status": "invalid"}}}),
                ("/api/metadata", {"device": "..", "junctions": {}}),
                ("/api/reveal", {"path": "../../etc/passwd"}),
                ("/api/reveal", {"path": "missing.txt"}),
            ):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{bad_url}",
                    data=json.dumps(bad_body).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    urllib.request.urlopen(req)
                    raise AssertionError(f"Expected HTTP 400 for {bad_url} {bad_body}")
                except urllib.error.HTTPError as err:
                    assert err.code == 400

            # Exercise POST /api/intake on live server
            (data_dir / "incoming_r2-c4.txt").write_text(
                "LabVIEW Measurement\n"
                "Date\t2026/12/10\n"
                "Time\t11:00:00\n"
                "***End_of_Header***\n"
                "X_Value\tV\tI\n"
                "\t0.0\t1e-9\n"
                "\t0.5\t3e-5\n",
                encoding="utf-8",
            )
            req_intake = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/intake",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_intake) as resp:
                assert resp.status == 200
                body = json.loads(resp.read().decode("utf-8"))
                assert body["ok"] is True and body["renamed"] == 2, body
                assert any("20261210-110000_incoming_[r2-c4]_001.txt" in it["new"] for it in body["items"])

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as resp:
                assert resp.status == 200
                assert b"20261210-110000_incoming_[r2-c4]_001.txt" in resp.read()

            req_intake2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/intake",
                data=b"",
                method="POST",
            )
            with urllib.request.urlopen(req_intake2) as resp:
                assert resp.status == 200
                body2 = json.loads(resp.read().decode("utf-8"))
                assert body2["ok"] is True and body2["renamed"] == 0, body2
        finally:
            srv.shutdown()
            srv.server_close()

    print("build_dashboard selftest passed")


def main() -> None:
    if sys.argv[1:] == ["--selftest"]:
        selftest()
        return

    ap = argparse.ArgumentParser(
        description="Build (and optionally serve) the standalone Keithley-2400 crossbar dashboard."
    )
    ap.add_argument(
        "--data",
        default=str(REPO_ROOT / "data"),
        help="Root directory containing YYYY-MM-DD/ measurement folders (default: ../data)",
    )
    ap.add_argument(
        "--out",
        default=str(SCRIPT_DIR / "index.html"),
        help="Output HTML file path (default: dashboard/index.html)",
    )
    ap.add_argument(
        "--intake",
        action="store_true",
        help="Run raw-intake file renaming before building the dashboard",
    )
    ap.add_argument(
        "--serve",
        action="store_true",
        help="Serve the dashboard over localhost with live JSON metadata saving",
    )
    ap.add_argument("--port", type=int, default=8785, help="Server port for --serve (default: 8785)")
    ap.add_argument("--open", action="store_true", help="Open the dashboard in the default browser")
    args = ap.parse_args()

    data_dir = Path(args.data).resolve()
    out_file = Path(args.out).resolve()
    if args.intake:
        res = intake.run_intake(data_dir)
        if res["renamed"] > 0:
            print(f"intake: renamed {res['renamed']} file(s)", flush=True)
    build_dashboard(data_dir, out_file)
    print(f"wrote {out_file}", flush=True)

    if args.serve:
        serve_dashboard(data_dir, out_file, args.port, args.open)
    elif args.open:
        webbrowser.open(out_file.as_uri())


if __name__ == "__main__":
    main()
