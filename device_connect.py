"""iOS 16 iPhone USB connection, compatibility, Developer Mode, and DDI checker.

Does NOT start mock GPS simulation. Intended strictly to verify that a Windows
10/11 laptop and a physical iOS 16 iPhone are ready for pymobiledevice3.

Usage:
    .\.venv\Scripts\python.exe device_connect.py
    .\.venv\Scripts\python.exe device_connect.py --udid <UDID>
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import platform
import re
import subprocess
import sys
from typing import Any

from pymobiledevice3.exceptions import (
    DeviceNotFoundError,
    NoDeviceConnectedError,
    NotPairedError,
    PasswordRequiredError,
    PyMobileDevice3Exception,
    UserDeniedPairingError,
)
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.mobile_image_mounter import (
    PERSONALIZED_IMAGE_MIN_VERSION,
    DeveloperDiskImageMounter,
    uses_personalized_image,
)
from pymobiledevice3.usbmux import list_devices


def _pkg_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "not installed"


def check_apple_usb_drivers() -> dict[str, Any]:
    """Check Windows Apple Mobile Device Service and connected Apple USB devices."""
    if platform.system() != "Windows":
        return {"platform": platform.system(), "service_status": "n/a", "usb_devices": []}

    ps_script = (
        "$svc = Get-Service -Name 'Apple Mobile Device Service' -ErrorAction SilentlyContinue; "
        "$svcStatus = if ($svc) { $svc.Status.ToString() } else { 'NOT_INSTALLED' }; "
        "Write-Output \"SERVICE=$svcStatus\"; "
        "$devs = Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | "
        "Where-Object { $_.FriendlyName -match 'Apple|iPhone|iPad' -or $_.Manufacturer -match 'Apple' } | "
        "ForEach-Object { \"$($_.Status)|$($_.Class)|$($_.FriendlyName)\" }; "
        "foreach ($d in $devs) { Write-Output \"USB=$d\" }"
    )
    service_status = "UNKNOWN"
    usb_devices: list[str] = []
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=15,
        )
        for line in proc.stdout.splitlines():
            if line.startswith("SERVICE="):
                service_status = line.split("=", 1)[1].strip()
            elif line.startswith("USB="):
                usb_devices.append(line.split("=", 1)[1].strip())
    except Exception as exc:
        service_status = f"CHECK_FAILED ({exc})"

    return {
        "platform": platform.platform(),
        "service_status": service_status,
        "usb_devices": usb_devices,
    }


def parse_major_minor(version_str: str | None) -> tuple[int | None, int | None]:
    if not version_str:
        return None, None
    match = re.match(r"^\s*(\d+)(?:\.(\d+))?", str(version_str))
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2) or 0)


async def inspect_device(udid: str | None = None) -> int:
    print("=== iOS 16 Connection Diagnostics (No GPS Simulation) ===")
    print(f"Python              : {platform.python_version()} ({sys.executable})")
    print(f"OS                  : {platform.platform()}")
    print(f"pymobiledevice3     : {_pkg_version('pymobiledevice3')}")
    print(f"developer-disk-image: {_pkg_version('developer-disk-image')}")
    print(f"Personalized DDI >= : iOS {PERSONALIZED_IMAGE_MIN_VERSION}")
    print()

    # Step 4: Check Apple USB drivers
    drv = check_apple_usb_drivers()
    print("--- Step 1: Apple USB Drivers (Windows) ---")
    print(f"Apple Mobile Device Service : {drv['service_status']}")
    if drv["usb_devices"]:
        for dev_line in drv["usb_devices"]:
            print(f"Apple PnP USB device        : {dev_line}")
    else:
        print("Apple PnP USB device        : none detected")

    if drv["service_status"] == "NOT_INSTALLED":
        print(
            "\n[ACTION REQUIRED] Apple Mobile Device Service is NOT installed.\n"
            "  Install iTunes for Windows (Apple installer or Microsoft Store):\n"
            "    winget install -e --id Apple.iTunes\n"
            "  Then reconnect your iPhone via USB, unlock it, and tap 'Trust'."
        )
    elif drv["service_status"].lower() not in ("running", "n/a"):
        print(
            f"\n[ACTION REQUIRED] Apple Mobile Device Service is '{drv['service_status']}'.\n"
            "  Open services.msc and start 'Apple Mobile Device Service' (set to Automatic)."
        )
    print()

    # Step 5: Detect connected iPhone over usbmux
    print("--- Step 2: Detect iPhone via usbmux ---")
    try:
        mux_devices = await list_devices()
    except Exception as exc:
        print(f"[ERROR] Failed to query usbmux: {exc}")
        return 2

    if not mux_devices:
        print("Connected devices   : 0")
        print(
            "\n[STATUS] No iPhone detected over USB yet.\n"
            "Troubleshooting checklist:\n"
            "  1. Ensure iTunes / Apple Mobile Device Service is installed and running.\n"
            "  2. Use a data-capable USB cable (not charge-only) directly into the laptop.\n"
            "  3. Unlock the iPhone screen and tap 'Trust This Computer' when prompted.\n"
            "  4. Re-run: .\\.venv\\Scripts\\python.exe device_connect.py"
        )
        return 1

    print(f"Connected devices   : {len(mux_devices)}")
    for idx, dev in enumerate(mux_devices, start=1):
        print(f"  [{idx}] serial={dev.serial}  connection={dev.connection_type}")
    print()

    # Connect via lockdown
    print("--- Step 3: Lockdown Pairing & Device Info ---")
    target_serial = udid or next(
        (d.serial for d in mux_devices if str(d.connection_type).upper() == "USB"),
        mux_devices[0].serial,
    )
    try:
        lockdown = await create_using_usbmux(serial=target_serial)
    except PasswordRequiredError:
        print("[ACTION REQUIRED] Unlock your iPhone screen and enter the passcode, then retry.")
        return 3
    except UserDeniedPairingError:
        print("[ACTION REQUIRED] Pairing was denied on the iPhone. Unplug, replug, and tap 'Trust'.")
        return 3
    except NotPairedError:
        print(
            "[ACTION REQUIRED] Device is not paired yet.\n"
            "  Unlock the iPhone and run: .\\.venv\\Scripts\\pymobiledevice3.exe lockdown pair"
        )
        return 3
    except (DeviceNotFoundError, NoDeviceConnectedError) as exc:
        print(f"[ERROR] Device disappeared during connect: {exc}")
        return 2
    except PyMobileDevice3Exception as exc:
        print(f"[ERROR] Lockdown connection failed: {exc}")
        return 2

    try:
        short = lockdown.short_info or {}
        device_name = short.get("DeviceName") or await lockdown.get_value(key="DeviceName") or "Unknown"
        product_type = short.get("ProductType") or await lockdown.get_value(key="ProductType") or "Unknown"
        ios_version = lockdown.product_version or "Unknown"
        build_version = lockdown.product_build_version or "Unknown"

        print(f"Device Name         : {device_name}")
        print(f"Model (ProductType) : {product_type}")
        print(f"UDID                : {target_serial}")
        print(f"iOS Version         : {ios_version} (Build {build_version})")
        print()

        # Step 6: Developer Mode (required on iOS 16+)
        print("--- Step 4: Developer Mode Status ---")
        major, minor = parse_major_minor(ios_version)
        if major is not None and major >= 16:
            try:
                dev_mode = await lockdown.get_developer_mode_status()
                print(f"Developer Mode      : {'ENABLED' if dev_mode else 'DISABLED'}")
                if not dev_mode:
                    print(
                        "  [ACTION REQUIRED] On your iPhone go to:\n"
                        "    Settings -> Privacy & Security -> Developer Mode -> ON (reboot required)\n"
                        "  (If the menu is hidden, run: .\\.venv\\Scripts\\pymobiledevice3.exe amfi reveal-developer-mode)"
                    )
            except Exception as exc:
                print(f"Developer Mode      : UNKNOWN ({exc})")
        else:
            print("Developer Mode      : Not required (iOS < 16)")
        print()

        # Step 7: iOS 16 compatibility
        print("--- Step 5: iOS 16 Compatibility Check ---")
        personalized = uses_personalized_image(lockdown) if ios_version != "Unknown" else False
        if major == 16:
            print(f"Compatibility       : SUPPORTED (iOS {ios_version} native lockdown path)")
            print("Tunnel required     : NO (iOS 17+ RSD/QUIC tunnel is NOT needed on iOS 16)")
            print("Future CLI family   : pymobiledevice3 developer simulate-location (do not run yet)")
        elif major is not None and major >= 17:
            print(f"Compatibility       : Device is iOS {ios_version} (newer than iOS 16)")
            print("Tunnel required     : YES (iOS 17+ uses DVT + userspace tunnel automatically)")
            print("Future CLI family   : pymobiledevice3 developer dvt simulate-location")
        else:
            print(f"Compatibility       : iOS {ios_version} (legacy lockdown path)")
        print()

        # Step 8: Developer Disk Image status (read-only check; does NOT mount automatically)
        print("--- Step 6: Developer Disk Image (DDI) Check ---")
        if personalized:
            print("DDI Type Required   : Personalized DDI (iOS 17+)")
        else:
            print("DDI Type Required   : Classic DeveloperDiskImage.dmg + .signature (iOS <= 16)")
        try:
            async with DeveloperDiskImageMounter(lockdown) as mounter:
                mounted = await mounter.is_image_mounted("Developer")
            print(f"Developer DDI State : {'MOUNTED' if mounted else 'NOT MOUNTED'}")
            if not mounted:
                print(
                    "  To mount later when ready (requires internet the first time):\n"
                    "    .\\.venv\\Scripts\\pymobiledevice3.exe mounter auto-mount"
                )
        except Exception as exc:
            print(f"Developer DDI State : COULD NOT QUERY ({exc})")
            if major == 16:
                print(
                    "  Note: Make sure Developer Mode is enabled and the iPhone is unlocked.\n"
                    "  To mount when ready: .\\.venv\\Scripts\\pymobiledevice3.exe mounter auto-mount"
                )

        print("\n[OK] Connection check complete. No mock GPS simulation was started.")
        return 0
    finally:
        await lockdown.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Windows + iOS 16 iPhone connection (no GPS simulation).")
    parser.add_argument("--udid", help="Optional target device UDID")
    args = parser.parse_args()
    return asyncio.run(inspect_device(udid=args.udid))


if __name__ == "__main__":
    sys.exit(main())
