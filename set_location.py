"""Set a simulated GPS location (e.g., Bengaluru) on a USB-connected iPhone.

Designed for iOS 16 (and automatically supports iOS 17+ too).
Works interactively or via CLI flags. Does NOT simulate until you run it.

Examples:
    .\.venv\Scripts\python.exe set_location.py
    .\.venv\Scripts\python.exe set_location.py --place "Bengaluru"
    .\.venv\Scripts\python.exe set_location.py --place "Koramangala, Bengaluru"
    .\.venv\Scripts\python.exe set_location.py --lat 12.971599 --lon 77.594566
    .\.venv\Scripts\python.exe set_location.py --clear
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from typing import Any

from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.mobile_image_mounter import (
    DeveloperDiskImageMounter,
    auto_mount,
    image_type_for_device,
)
from pymobiledevice3.usbmux import list_devices

PRESETS: dict[str, tuple[str, float, float]] = {
    "bengaluru": ("Bengaluru (MG Road / City Center)", 12.971599, 77.594566),
    "koramangala": ("Bengaluru (Koramangala)", 12.935193, 77.624481),
    "indiranagar": ("Bengaluru (Indiranagar)", 12.978369, 77.640836),
    "whitefield": ("Bengaluru (Whitefield)", 12.969820, 77.749972),
    "electronic_city": ("Bengaluru (Electronic City)", 12.839939, 77.677003),
    "kempegowda": ("Bengaluru (Airport - BLR)", 13.198635, 77.706593),
    "hyderabad": ("Hyderabad, Telangana (HITEC City)", 17.443465, 78.377195),
}


def geocode_place(query: str) -> tuple[str, float, float]:
    """Resolve a city or area name to (display_name, lat, lon)."""
    q_norm = query.strip().lower().replace(" ", "_")
    if q_norm in PRESETS:
        return PRESETS[q_norm]
    if query.strip().lower() in ("bangalore", "blr"):
        return PRESETS["bengaluru"]

    # Direct "lat, lon" input
    coord_match = re.match(
        r"^\s*(-?\d+(?:\.\d+)?)\s*[,\s]\s*(-?\d+(?:\.\d+)?)\s*$", query
    )
    if coord_match:
        lat, lon = float(coord_match.group(1)), float(coord_match.group(2))
        validate_coords(lat, lon)
        return (f"Custom ({lat:.6f}, {lon:.6f})", lat, lon)

    url = (
        "https://nominatim.openstreetmap.org/search?"
        + urllib.parse.urlencode({"format": "json", "limit": 1, "q": query})
    )
    req = urllib.request.Request(
        url, headers={"User-Agent": "iOSLocationSetup/1.0 (local dev check)"}
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not data:
        raise ValueError(f"Could not find coordinates for '{query}'.")
    hit = data[0]
    lat, lon = float(hit["lat"]), float(hit["lon"])
    validate_coords(lat, lon)
    return (hit.get("display_name", query), lat, lon)


def validate_coords(lat: float, lon: float) -> None:
    if not (-90.0 <= lat <= 90.0):
        raise ValueError("Latitude must be between -90 and 90.")
    if not (-180.0 <= lon <= 180.0):
        raise ValueError("Longitude must be between -180 and 180.")


def parse_major_version(version_str: str | None) -> int | None:
    if not version_str:
        return None
    m = re.match(r"^\s*(\d+)", str(version_str))
    return int(m.group(1)) if m else None


def pmd3_cmd(*args: str) -> list[str]:
    return [sys.executable, "-m", "pymobiledevice3", *args]


async def prepare_device(udid: str | None = None, ensure_ddi: bool = True) -> dict[str, Any]:
    """Detect USB iPhone, verify Developer Mode, and optionally mount DDI."""
    mux_devices = await list_devices()
    if not mux_devices:
        raise RuntimeError(
            "No iPhone detected over USB.\n"
            "  1. Make sure iTunes / Apple Mobile Device Service is installed and running.\n"
            "  2. Connect your iPhone with a data USB cable, unlock it, and tap 'Trust'.\n"
            "  3. Run .\\.venv\\Scripts\\python.exe device_connect.py to diagnose."
        )

    target_serial = udid or next(
        (d.serial for d in mux_devices if str(d.connection_type).upper() == "USB"),
        mux_devices[0].serial,
    )
    lockdown = await create_using_usbmux(serial=target_serial)
    try:
        short = lockdown.short_info or {}
        name = short.get("DeviceName") or await lockdown.get_value(key="DeviceName") or "iPhone"
        ios_version = lockdown.product_version or "Unknown"
        major = parse_major_version(ios_version)

        print(f"Connected : {name} (iOS {ios_version}, UDID {target_serial})")

        if major is not None and major >= 16:
            dev_mode = await lockdown.get_developer_mode_status()
            if not dev_mode:
                raise RuntimeError(
                    "Developer Mode is OFF on your iPhone.\n"
                    "  Go to Settings -> Privacy & Security -> Developer Mode -> ON (reboot required)."
                )
            print("Dev Mode  : ENABLED")

        if ensure_ddi:
            img_type = image_type_for_device(lockdown)
            async with DeveloperDiskImageMounter(lockdown) as mounter:
                mounted = await mounter.is_image_mounted(img_type)
            if not mounted:
                print(f"DDI ({img_type}): Not mounted yet. Mounting now (needs internet first time)...")
                await auto_mount(lockdown)
                print("DDI       : Mounted.")
            else:
                print(f"DDI ({img_type}): Already mounted.")

        return {
            "udid": target_serial,
            "name": name,
            "ios_version": ios_version,
            "major": major,
        }
    finally:
        await lockdown.close()


def build_sim_commands(dev: dict[str, Any], lat: float | None = None, lon: float | None = None) -> tuple[list[str], list[str]]:
    is_legacy = dev["major"] is None or dev["major"] < 17
    base = ["developer", "simulate-location"] if is_legacy else ["developer", "dvt", "simulate-location"]
    set_cmd = pmd3_cmd(*base, "set", "--udid", dev["udid"], "--", f"{lat:.6f}", f"{lon:.6f}") if lat is not None and lon is not None else []
    clear_cmd = pmd3_cmd(*base, "clear", "--udid", dev["udid"])
    return set_cmd, clear_cmd


def prompt_location() -> tuple[str, float, float]:
    print("\nChoose a location to simulate on your iPhone:")
    keys = list(PRESETS.keys())
    for i, key in enumerate(keys, start=1):
        label, lat, lon = PRESETS[key]
        print(f"  [{i}] {label:<36} ({lat:.6f}, {lon:.6f})")
    print("  [Enter any city/area name, e.g. 'MG Road Bengaluru', or 'lat, lon']")
    choice = input("\nLocation (default 1 = Bengaluru): ").strip() or "1"

    if choice.isdigit() and 1 <= int(choice) <= len(keys):
        return PRESETS[keys[int(choice) - 1]]
    return geocode_place(choice)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Set a simulated GPS location (e.g., Bengaluru) on a connected iPhone."
    )
    parser.add_argument("--place", help="City/area name or preset (e.g. 'Bengaluru', 'Koramangala')")
    parser.add_argument("--lat", type=float, help="Latitude (decimal degrees)")
    parser.add_argument("--lon", type=float, help="Longitude (decimal degrees)")
    parser.add_argument("--udid", help="Target device UDID (optional)")
    parser.add_argument("--clear", action="store_true", help="Clear simulated location and restore real GPS")
    args = parser.parse_args()

    try:
        dev = asyncio.run(prepare_device(udid=args.udid, ensure_ddi=not args.clear))
    except Exception as exc:
        print(f"\n[ERROR] {exc}")
        return 1

    if args.clear:
        _, clear_cmd = build_sim_commands(dev)
        print(f"\nClearing simulated location:\n  {' '.join(clear_cmd)}")
        rc = subprocess.call(clear_cmd)
        if rc == 0:
            print("[OK] Simulated location cleared. iPhone will return to real GPS.")
        return rc

    try:
        if args.lat is not None and args.lon is not None:
            validate_coords(args.lat, args.lon)
            label, lat, lon = (f"Custom ({args.lat:.6f}, {args.lon:.6f})", args.lat, args.lon)
        elif args.place:
            label, lat, lon = geocode_place(args.place)
        else:
            label, lat, lon = prompt_location()
    except Exception as exc:
        print(f"\n[ERROR] {exc}")
        return 1

    set_cmd, clear_cmd = build_sim_commands(dev, lat, lon)
    is_legacy = dev["major"] is None or dev["major"] < 17

    print(f"\nTarget    : {label}")
    print(f"Coords    : {lat:.6f}, {lon:.6f}")
    print(f"Command   : {' '.join(set_cmd)}")
    print("\nOpen Apple Maps or Google Maps on your iPhone to confirm the blue dot.")

    if is_legacy:
        rc = subprocess.call(set_cmd)
        if rc != 0:
            print(f"[ERROR] Simulation command exited with code {rc}.")
            return rc
        print("\n[ACTIVE] Location is now set on your iPhone (iOS 16 keeps it until cleared or rebooted).")
        try:
            input("Press Enter when you want to restore your real GPS location (or Ctrl+C to leave it set)... ")
        except KeyboardInterrupt:
            print("\nLeaving simulated location active. Run with --clear later to restore real GPS.")
            return 0
        print(f"Restoring real GPS:\n  {' '.join(clear_cmd)}")
        subprocess.call(clear_cmd)
        print("[OK] Real GPS restored.")
        return 0

    # iOS 17+: command stays alive until Ctrl+C
    print("[ACTIVE] Keep this window open to hold the location. Press Ctrl+C to restore real GPS.")
    try:
        return subprocess.call(set_cmd)
    except KeyboardInterrupt:
        subprocess.call(clear_cmd)
        print("\n[OK] Real GPS restored.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
