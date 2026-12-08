"""Offline D09 smoke: actual generator, synthetic packages, local-only HTTP mirror, actual verifier CLI."""
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
VERSION = "1.2.3"
# This URL is a manifest identity ONLY. All HTTP traffic below uses literal loopback.
BASE = "https://assets.example.invalid/releases/v" + VERSION
EXE = f"Studiolo_{VERSION}_x64-setup.exe"
APK = f"Studiolo_{VERSION}_arm64-release.apk"


def main():
    routes = {}

    class Mirror(BaseHTTPRequestHandler):
        def do_GET(self):
            data = routes.get(self.path)
            self.send_response(404 if data is None else 200)
            self.send_header("Content-Length", str(len(data or b"")))
            self.end_headers()
            self.wfile.write(data or b"")

        def log_message(self, *_):
            pass

    with tempfile.TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Mirror) as server:
        stage = Path(tmp)
        release, channel = stage / "release", stage / "channel"
        release.mkdir()
        channel.mkdir()
        packages = {EXE: b"fixture-win-X", EXE + ".sig": b"fixture-signature\n", APK: b"fixture-apk-X"}
        for name, data in packages.items():
            (release / name).write_bytes(data)
        (stage / "SHA256SUMS.txt").write_text("".join(
            f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in packages.items()))
        subprocess.run(["node", str(ROOT / "scripts/make-latest-json.mjs"), "--release-dir", str(release),
                        "--version", VERSION, "--base-url", BASE], capture_output=True, check=True)
        routes.update({"/updater-feed/latest.json": (release / "latest.json").read_bytes(),
                       "/android.json": (release / "android.json").read_bytes(), "/apk": packages[APK]})
        win_url = json.loads(routes["/updater-feed/latest.json"])["platforms"]["windows-x86_64"]["url"]
        if win_url != BASE + "/" + EXE:
            raise AssertionError("generator produced a different Windows URL")
        win_route = urlsplit(win_url).path
        routes[win_route] = packages[EXE]

        def capture(route, name):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request("GET", route)
                resp = conn.getresponse()
                content = resp.read()
                if resp.status == 200:
                    (channel / name).write_bytes(content)
                else:
                    # A prior successful fetch must not stand in for the current 404.
                    (channel / name).unlink(missing_ok=True)
                return resp.status
            finally:
                conn.close()

        def check(case, expected):
            statuses = {name: capture(route, name) for route, name in [
                ("/updater-feed/latest.json", "latest.json"), ("/android.json", "android.json"),
                (win_route, "windows-download.exe"), ("/apk", "android-proxy.apk")]}
            run = subprocess.run([sys.executable, str(ROOT / "scripts/verify_release_candidate.py"),
                                  "--stage", str(stage), "--asset-base-url", BASE, "--version", VERSION],
                                 capture_output=True, text=True)
            result = json.loads(run.stdout)
            states = tuple(result[key]["status"] for key in ("windows", "android"))
            good = states == ("PASS", "PASS")
            if states != expected or (result["status"], run.returncode) != (("PASS", 0) if good else ("BLOCKED", 1)):
                raise AssertionError(f"{case}: {run.returncode} {result}")
            print(json.dumps({"case": case, "http": statuses, "windows": states[0],
                              "android": states[1], "candidate": result["status"]}))

        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            check("match", ("PASS", "PASS"))
            routes["/apk"] = b"fixture-apk-Y"  # same length, stale cache, HTTP 200
            check("stale-android-proxy", ("PASS", "BLOCKED"))
            routes["/apk"] = packages[APK]
            routes.pop(win_route)              # manifest and signature still present, payload HTTP 404
            check("missing-windows-download", ("BLOCKED", "PASS"))
            routes[win_route] = packages[EXE]
            good_manifest = routes["/updater-feed/latest.json"]
            stale = json.loads(good_manifest)
            stale["version"] = "1.2.2"
            routes["/updater-feed/latest.json"] = json.dumps(stale).encode()
            check("stale-desktop-feed", ("BLOCKED", "PASS"))
            routes["/updater-feed/latest.json"] = good_manifest
            check("recovered", ("PASS", "PASS"))
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
