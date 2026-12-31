"""Local web UI server for iOS Location Setup (opens index.html in a new browser tab).

Reuses device_connect.py and set_location.py. Does NOT start GPS simulation until
you click 'Set Location' in the browser.

Run:
    .\.venv\Scripts\python.exe app.py
"""

from __future__ import annotations

import asyncio
import json
import shutil
import signal
import subprocess
import sys
import threading
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.mobile_image_mounter import (
    DeveloperDiskImageMounter,
    auto_mount,
    image_type_for_device,
)
from pymobiledevice3.usbmux import list_devices

import device_connect
import set_location

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML = BASE_DIR / "index.html"
HOST = "127.0.0.1"
PORT = 8765


class SimController:
    """Thread-safe holder for the active simulation process and recent logs."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._state: dict[str, Any] = {
            "active": False,
            "label": None,
            "lat": None,
            "lon": None,
            "udid": None,
            "ios_version": None,
            "major": None,
            "command": None,
            "started_at": None,
        }
        self._logs: list[dict[str, str]] = []

    def log(self, level: str, message: str) -> None:
        entry = {
            "time": datetime.now().strftime("%H:%M:%S"),
            "level": level,
            "message": message,
        }
        with self._lock:
            self._logs.append(entry)
            if len(self._logs) > 150:
                self._logs = self._logs[-150:]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is not None:
                rc = self._proc.returncode
                self._proc = None
                # On iOS 16, `set` exits 0 once the fake location is applied (stays until clear/reboot).
                if self._state.get("major") is not None and self._state["major"] < 17 and rc == 0:
                    pass
                else:
                    self._state["active"] = False
            return {"state": dict(self._state), "logs": list(self._logs)}

    def _stop_proc_locked(self) -> None:
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()

    def _stream(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            text = line.strip()
            if text:
                self.log("output", text)
        rc = proc.wait()
        with self._lock:
            is_legacy = self._state.get("major") is not None and self._state["major"] < 17
            if self._proc is proc:
                self._proc = None
                if not (is_legacy and rc == 0):
                    self._state["active"] = False
        self.log("info" if rc == 0 else "warn", f"Command finished (exit code {rc}).")

    def start_location(self, lat: float, lon: float, label: str, udid: str | None = None) -> dict[str, Any]:
        set_location.validate_coords(lat, lon)
        dev = asyncio.run(set_location.prepare_device(udid=udid, ensure_ddi=True))
        set_cmd, _ = set_location.build_sim_commands(dev, lat, lon)
        cmd_str = " ".join(set_cmd)

        with self._lock:
            self._stop_proc_locked()
            self.log("cmd", cmd_str)
            proc = subprocess.Popen(
                set_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            self._proc = proc
            self._state = {
                "active": True,
                "label": label,
                "lat": lat,
                "lon": lon,
                "udid": dev["udid"],
                "ios_version": dev["ios_version"],
                "major": dev["major"],
                "command": cmd_str,
                "started_at": datetime.now().strftime("%H:%M:%S"),
            }
            threading.Thread(target=self._stream, args=(proc,), daemon=True).start()

        self.log("info", f"Requested location: {label} ({lat:.6f}, {lon:.6f})")
        return {"ok": True, "device": dev, "command": cmd_str, **self.snapshot()}

    def clear_location(self, udid: str | None = None) -> dict[str, Any]:
        with self._lock:
            target_udid = udid or self._state.get("udid")
            self._stop_proc_locked()
            self._state["active"] = False
            self._state["label"] = None
            self._state["lat"] = None
            self._state["lon"] = None

        dev = asyncio.run(set_location.prepare_device(udid=target_udid, ensure_ddi=False))
        _, clear_cmd = set_location.build_sim_commands(dev)
        cmd_str = " ".join(clear_cmd)
        self.log("cmd", cmd_str)
        proc = subprocess.run(clear_cmd, capture_output=True, text=True, timeout=20)
        if proc.stdout.strip():
            self.log("output", proc.stdout.strip())
        if proc.stderr.strip():
            self.log("warn" if proc.returncode == 0 else "error", proc.stderr.strip())
        if proc.returncode == 0:
            self.log("info", "Cleared simulated location. iPhone returned to real GPS.")
        return {
            "ok": proc.returncode == 0,
            "command": cmd_str,
            "error": proc.stderr.strip() if proc.returncode != 0 else None,
            **self.snapshot(),
        }


controller = SimController()


async def get_connection_snapshot() -> dict[str, Any]:
    drivers = device_connect.check_apple_usb_drivers()
    result: dict[str, Any] = {
        "drivers": drivers,
        "connected": False,
        "device": None,
        "devices": [],
        "error": None,
    }
    try:
        mux = await list_devices()
    except Exception as exc:
        result["error"] = str(exc)
        return result

    if not mux:
        return result

    result["devices"] = [{"udid": d.serial, "connection": str(d.connection_type)} for d in mux]
    target = next((d.serial for d in mux if str(d.connection_type).upper() == "USB"), mux[0].serial)
    try:
        lockdown = await create_using_usbmux(serial=target)
    except Exception as exc:
        result["error"] = str(exc)
        return result

    try:
        short = lockdown.short_info or {}
        name = short.get("DeviceName") or await lockdown.get_value(key="DeviceName") or "iPhone"
        model = short.get("ProductType") or await lockdown.get_value(key="ProductType") or "Unknown"
        ios_ver = lockdown.product_version or "Unknown"
        major, _ = device_connect.parse_major_minor(ios_ver)

        dev_mode: bool | None = None
        if major is not None and major >= 16:
            try:
                dev_mode = await lockdown.get_developer_mode_status()
            except Exception:
                dev_mode = None

        ddi_type = image_type_for_device(lockdown) if ios_ver != "Unknown" else "Developer"
        ddi_mounted: bool | None = None
        try:
            async with DeveloperDiskImageMounter(lockdown) as mounter:
                ddi_mounted = await mounter.is_image_mounted(ddi_type)
        except Exception:
            ddi_mounted = None

        result["connected"] = True
        result["device"] = {
            "udid": target,
            "name": name,
            "model": model,
            "ios_version": ios_ver,
            "major": major,
            "developer_mode": dev_mode,
            "ddi_type": ddi_type,
            "ddi_mounted": ddi_mounted,
            "needs_tunnel": bool(major is not None and major >= 17),
        }
    finally:
        await lockdown.close()
    return result


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        return data if isinstance(data, dict) else {}

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            raw = INDEX_HTML.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
            return
        if path == "/api/presets":
            presets = [
                {"key": k, "label": v[0], "lat": v[1], "lon": v[2]}
                for k, v in set_location.PRESETS.items()
            ]
            self._send_json({"ok": True, "presets": presets})
            return
        if path == "/api/device":
            try:
                self._send_json({"ok": True, **asyncio.run(get_connection_snapshot())})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if path == "/api/status":
            self._send_json({"ok": True, **controller.snapshot()})
            return
        self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        try:
            body = self._read_json()
        except Exception:
            self._send_json({"ok": False, "error": "Invalid JSON body."}, HTTPStatus.BAD_REQUEST)
            return

        try:
            if path == "/api/search":
                query = str(body.get("query") or "").strip()
                if not query:
                    raise ValueError("Enter a city, area, or coordinates.")
                label, lat, lon = set_location.geocode_place(query)
                self._send_json({"ok": True, "label": label, "lat": lat, "lon": lon})
                return

            if path == "/api/mount-ddi":
                udid = str(body.get("udid") or "").strip() or None

                async def _mount() -> str:
                    mux = await list_devices()
                    if not mux:
                        raise RuntimeError("No iPhone connected over USB.")
                    target = udid or mux[0].serial
                    lockdown = await create_using_usbmux(serial=target)
                    try:
                        img_type = image_type_for_device(lockdown)
                        async with DeveloperDiskImageMounter(lockdown) as mounter:
                            if not await mounter.is_image_mounted(img_type):
                                await auto_mount(lockdown)
                        return img_type
                    finally:
                        await lockdown.close()

                img_type = asyncio.run(_mount())
                controller.log("info", f"Developer Disk Image ({img_type}) is mounted.")
                self._send_json({"ok": True, "ddi_type": img_type, **controller.snapshot()})
                return

            if path == "/api/set":
                lat = float(body["lat"])
                lon = float(body["lon"])
                label = str(body.get("label") or f"{lat:.6f}, {lon:.6f}")
                udid = str(body.get("udid") or "").strip() or None
                res = controller.start_location(lat, lon, label, udid=udid)
                self._send_json(res)
                return

            if path == "/api/clear":
                udid = str(body.get("udid") or "").strip() or None
                res = controller.clear_location(udid=udid)
                self._send_json(res)
                return

            self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            controller.log("error", str(exc))
            self._send_json({"ok": False, "error": str(exc), **controller.snapshot()}, HTTPStatus.BAD_REQUEST)


def open_in_new_tab(url: str) -> None:
    """Open URL in a new Microsoft Edge tab (fallback to default browser)."""
    edge_candidates = [
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for exe in edge_candidates:
        if exe and Path(exe).is_file():
            try:
                subprocess.Popen([exe, url])
                return
            except Exception:
                continue
    try:
        webbrowser.open_new_tab(url)
    except Exception:
        pass


def main() -> int:
    url = f"http://{HOST}:{PORT}"
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    controller.log("info", f"Server started at {url} (no mock GPS started automatically).")
    print(f"iOS Location Setup running at {url}")
    print("Opening HTML dashboard in a new browser tab... (Ctrl+C to stop)")

    def _stop(_sig: int, _frame: Any) -> None:
        print("\nStopping server...")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _stop)

    if "--no-browser" not in sys.argv:
        threading.Timer(0.4, open_in_new_tab, args=(url,)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
